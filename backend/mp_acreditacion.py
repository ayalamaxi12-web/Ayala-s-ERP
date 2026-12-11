"""Acreditación de Mercado Pago en el Sheet «Historial Automatizaciones»: ¿se acreditó el cobro de cada venta de ML y cuándo?

LECTURA sobre Ecom y Mercado Pago (nada se escribe en ML, MP ni Ecom). La ÚNICA escritura es en el Sheet, SOLO en 5 columnas nuevas al final, y apagada por defecto:
  «Id Pago MP» · «Estado de acreditacion» · «Fecha de acreditacion» · «Neto acreditado» · «Ultima verificacion».

Cruce (confirmado con órdenes reales el 11/12): «Numero Orden» del Sheet = `customOrderId` de Ecom (EXACTO) → Ecom `payments[].ownerId` = id del pago de MP (un carrito = una orden por pago:
no hay que repartir) → `GET /v1/payments/{id}` con el token de ML de la cuenta dueña (la cuenta sale de «Usuario Integracion»; si MP responde 404 se prueba la otra).

Estado por fila (varios pagos → se consolidan):
  Acreditado (todos `money_release_status = released`) · No acreditado (ninguno; con fecha ESTIMADA `money_release_date`) · Parcial (algunos sí y otros no) ·
  Devuelto o retenido por reclamo (reembolso, contracargo o mediación) · No aplica (canal que no es Mercado Libre).
«Fecha de acreditacion»: la real si ya se liberó, la estimada si está pendiente (cambia cuando se entrega: por eso se vuelve a mirar). «Neto acreditado»: suma de `net_received_amount` de los pagos.

Recorrido completo, no solo lo nuevo: filas vacías, «No acreditado», «Parcial» y las «Acreditado»/«Devuelto» de los últimos 30 días (puede entrar un reclamo). Si una consulta falla (429/5xx/timeout/403)
NO se cambia el estado: se anota el motivo y se reintenta en la corrida siguiente. Tope de consultas a MP por corrida; ritmo con pausa, reintentos con espera y corte si MP responde 429 seguido.
Una sola corrida a la vez. PRUEBA (por defecto): 20 filas de ejemplo con lo que SE ESCRIBIRÍA, sin escribir nada (ni encabezados) para validar contra el reporte de Liberaciones de MP.
Escribir exige `MP_ACRED_ESCRITURA=1` (Railway) y administrador; la corrida diaria automática, además, `MP_ACRED_AUTO=1`."""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

router = APIRouter(prefix="/mp-acreditacion", tags=["mp-acreditacion"])

COL_CLAVE = "Numero Orden"
COL_CANAL = "Canal De Venta"
COL_USUARIO = "Usuario Integracion"
COL_FECHA_VENTA = "FechaCreacionVenta"
C_ID, C_ESTADO, C_FECHA, C_NETO, C_VERIF = "Id Pago MP", "Estado de acreditacion", "Fecha de acreditacion", "Neto acreditado", "Ultima verificacion"
COLUMNAS_MP = [C_ID, C_ESTADO, C_FECHA, C_NETO, C_VERIF]
ACREDITADO, NO_ACRED, PARCIAL, DEVUELTO, NO_APLICA = "Acreditado", "No acreditado", "Parcial", "Devuelto o retenido por reclamo", "No aplica"
FINALES_DEF = (ACREDITADO, DEVUELTO)

DIAS_RECHEQUEO = 30
TOPE_LLAMADAS_MP = int(os.getenv("MP_ACRED_TOPE", "6000"))
LOTE_ESCRITURA = 200
PAUSA_MP = 0.2
REINTENTOS_MP = 3
CORTE_429 = 3
MAX_PAGINAS_ECOM = 400
DIAS_POR_TRAMO = 7
MUESTRA = 20
_AR = timezone(timedelta(hours=-3))
TABS = ("closed", "active")

_lock = threading.Lock()
_estado: dict = {"corriendo": False, "modo": None, "inicio": None, "log": [], "resultado": None, "error": None}


# ───────────────────────── utilidades ─────────────────────────
def norm_orden(v) -> str:
    return re.sub(r"\.0+$", "", str(v if v is not None else "").strip())


def parse_fecha(v) -> date | None:
    """Fecha de la hoja: ISO (con o sin hora) o dd/mm/aaaa (con o sin hora)."""
    t = str(v or "").strip()
    if not t:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})", t)
    if m:
        a = int(m[3]) + (2000 if int(m[3]) < 100 else 0)
        try:
            return date(a, int(m[2]), int(m[1]))
        except ValueError:
            return None
    return None


def cuenta_de(usuario: str | None) -> str | None:
    """«Usuario Integracion» → cuenta de ML: ARG = MT, GROUP = IT (None si no se reconoce: se prueban las dos)."""
    t = str(usuario or "").lower()
    if "arg" in t or re.search(r"\bmt\b", t):
        return "MT"
    if "group" in t or re.search(r"\bit\b", t):
        return "IT"
    return None


def es_ml(canal: str | None) -> bool:
    t = str(canal or "").lower()
    return "mercado" in t or t.startswith("ml")


def _iso_ar(txt) -> date | None:
    """Fecha (día argentino) de un timestamp ISO de MP, p. ej. 2026-12-20T10:00:00.000-04:00."""
    if not txt:
        return None
    try:
        d = datetime.fromisoformat(str(txt).replace("Z", "+00:00"))
    except ValueError:
        return parse_fecha(txt)
    if d.tzinfo is None:
        return d.date()
    return d.astimezone(_AR).date()


def _num(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ───────────────────────── clasificación de pagos ─────────────────────────
def clasificar_pago(j: dict) -> dict:
    """De UN pago de MP: tipo (acreditado / pendiente / devuelto / no_acreditable), fecha de liberación, neto y reembolsos. Solo campos no personales."""
    st = str(j.get("status") or "").lower()
    det = str(j.get("status_detail") or "").lower()
    mrs = str(j.get("money_release_status") or "").lower()
    td = j.get("transaction_details") if isinstance(j.get("transaction_details"), dict) else {}
    neto = _num(td.get("net_received_amount"))
    if neto is None:
        neto = _num(j.get("net_received_amount"))
    reemb = _num(j.get("transaction_amount_refunded")) or 0.0
    if not reemb and isinstance(j.get("refunds"), list):
        reemb = sum(_num(r.get("amount")) or 0.0 for r in j["refunds"] if isinstance(r, dict))
    contracargo = st == "charged_back" or "chargeback" in det
    if st in ("refunded", "charged_back", "in_mediation") or reemb > 0 or contracargo or "refund" in det:
        tipo = "devuelto"
    elif st == "approved" and mrs == "released":
        tipo = "acreditado"
    elif st in ("approved", "pending", "in_process", "authorized"):
        tipo = "pendiente"
    else:
        tipo = "no_acreditable"
    return {"tipo": tipo, "status": st, "status_detail": det, "money_release_status": mrs, "fecha": _iso_ar(j.get("money_release_date")), "neto": neto, "reembolsado": round(reemb, 2) or None,
            "contracargo": contracargo}


def consolidar(pagos: list[dict]) -> dict:
    """Varios pagos de una fila → estado, fecha y neto de la fila."""
    tipos = [p["tipo"] for p in pagos]
    fechas = [p["fecha"] for p in pagos if p["fecha"]]
    neto = round(sum(p["neto"] for p in pagos if p["neto"] is not None), 2) if any(p["neto"] is not None for p in pagos) else None
    if "devuelto" in tipos:
        estado = DEVUELTO
    elif all(t == "acreditado" for t in tipos):
        estado = ACREDITADO
    elif not any(t == "acreditado" for t in tipos):
        estado = NO_ACRED
    else:
        estado = PARCIAL
    if estado == PARCIAL:
        fechas = [p["fecha"] for p in pagos if p["tipo"] != "acreditado" and p["fecha"]] or fechas
    return {"estado": estado, "fecha": max(fechas) if fechas else None, "neto": neto}


# ───────────────────────── Sheet ─────────────────────────
def leer_filas(hoja) -> list[dict]:
    """Solo las columnas que hacen falta (no se baja la hoja entera): una llamada por columna."""
    cab = hoja.encabezados
    pedidas = (COL_CLAVE, COL_CANAL, COL_USUARIO, COL_FECHA_VENTA, *COLUMNAS_MP)
    cols = {n: (hoja.ws.col_values(cab.index(n) + 1) if n in cab else None) for n in pedidas}
    faltan = [n for n in (COL_CLAVE, COL_CANAL, COL_USUARIO, COL_FECHA_VENTA) if cols[n] is None]
    if faltan:
        raise ValueError("Faltan columnas en la hoja: " + ", ".join(faltan))
    n = max(len(v) for v in cols.values() if v)

    def g(nombre, i):
        v = cols[nombre]
        return str(v[i]).strip() if v and i < len(v) else ""
    out = []
    for i in range(1, n):
        orden = norm_orden(g(COL_CLAVE, i))
        if not orden:
            continue
        out.append({"fila": i + 1, "orden": orden, "canal": g(COL_CANAL, i), "usuario": g(COL_USUARIO, i), "fecha_venta": parse_fecha(g(COL_FECHA_VENTA, i)),
                    "ids": [x.strip() for x in g(C_ID, i).split(",") if x.strip()], "estado": g(C_ESTADO, i), "fecha_acred": parse_fecha(g(C_FECHA, i)), "verif": g(C_VERIF, i)})
    return out


def asegurar_columnas(hoja) -> list[str]:
    """Agrega al final de la hoja los encabezados que falten (y filas/columnas de la grilla si hace falta). Devuelve los agregados."""
    faltan = [c for c in COLUMNAS_MP if c not in hoja.encabezados]
    if not faltan:
        return []
    from gspread.utils import rowcol_to_a1
    primera = len(hoja.encabezados) + 1
    ultima = primera + len(faltan) - 1
    if getattr(hoja.ws, "col_count", ultima) < ultima:
        hoja.ws.add_cols(ultima - hoja.ws.col_count)
    hoja.ws.update(f"{rowcol_to_a1(1, primera)}:{rowcol_to_a1(1, ultima)}", [faltan])
    hoja.encabezados.extend(faltan)
    return faltan


def escribir_columnas(hoja, updates: list[tuple[int, dict]]) -> int:
    """Escribe SOLO las columnas nuevas de cada fila (por lotes de 200). No toca ninguna otra celda."""
    from gspread.utils import rowcol_to_a1
    if not updates:
        return 0
    idx = [hoja.encabezados.index(c) + 1 for c in COLUMNAS_MP]
    contiguas = idx == list(range(idx[0], idx[0] + len(idx)))
    datos = []
    for fila, v in updates:
        if contiguas:
            datos.append({"range": f"{rowcol_to_a1(fila, idx[0])}:{rowcol_to_a1(fila, idx[-1])}", "values": [[v.get(c, "") for c in COLUMNAS_MP]]})
        else:
            datos += [{"range": rowcol_to_a1(fila, i), "values": [[v.get(c, "")]]} for c, i in zip(COLUMNAS_MP, idx) if c in v]
    for i in range(0, len(datos), LOTE_ESCRITURA):
        hoja.ws.batch_update(datos[i:i + LOTE_ESCRITURA], value_input_option="USER_ENTERED")
    return len(updates)


# ───────────────────────── plan ─────────────────────────
def planificar(filas: list[dict], hoy: date) -> dict:
    """Qué hacer con cada fila. Prioridad de las que llaman a MP: pendientes (No acreditado / Parcial) → filas sin estado (las más recientes primero) → Acreditado/Devuelto de los últimos 30 días."""
    no_aplica, pend, nuevos, reclamo, finales = [], [], [], [], 0
    for f in filas:
        if not es_ml(f["canal"]):
            if f["estado"] != NO_APLICA:
                no_aplica.append(f)
            continue
        if not f["estado"]:
            nuevos.append(f)
        elif f["estado"] in (NO_ACRED, PARCIAL):
            pend.append(f)
        elif f["estado"] in FINALES_DEF:
            ref = f["fecha_acred"] or f["fecha_venta"]
            if ref and (hoy - ref).days <= DIAS_RECHEQUEO:
                reclamo.append(f)
            else:
                finales += 1
        else:
            nuevos.append(f)             # estado raro/escrito a mano: se vuelve a calcular
    nuevos.sort(key=lambda f: f["fecha_venta"] or date.min, reverse=True)
    pend.sort(key=lambda f: f["verif"] or "")
    return {"no_aplica": no_aplica, "pendientes": pend, "nuevos": nuevos, "reclamos": reclamo, "finales_omitidas": finales,
            "orden": pend + nuevos + reclamo}


def elegir_muestra(plan: dict, n: int = MUESTRA) -> list[dict]:
    """20 filas de ejemplo para validar a mano: de ambas cuentas y de distintas edades (recientes, 2-4 semanas, y de ya acreditadas si hay)."""
    cand = plan["orden"]
    por: dict[tuple, list] = {}
    for f in cand:
        edad = (date.today() - f["fecha_venta"]).days if f["fecha_venta"] else 999
        tramo = 0 if edad <= 7 else 1 if edad <= 45 else 2
        por.setdefault((cuenta_de(f["usuario"]) or "?", tramo), []).append(f)
    claves = sorted(por)
    out, i = [], 0
    while len(out) < n and any(por[k] for k in claves):
        k = claves[i % len(claves)]
        if por[k]:
            out.append(por[k].pop(0))
        i += 1
    return out


# ───────────────────────── Ecom ─────────────────────────
_Q_PAGOS = ("query($page:Int,$start:Int!,$end:Int!,$tab:ID){ orders { find(page:$page, tab:$tab, dateRange:{field:\"MtOrder.created\", byDate:{start:$start,end:$end}}) "
            "{ pageInfo { page pageCount count } data { id customOrderId payments { ownerId } } } } }")


def _rango(a: date, b: date) -> tuple[int, int]:
    ini = datetime.combine(a, datetime.min.time(), tzinfo=_AR)
    fin = datetime.combine(b, datetime.min.time(), tzinfo=_AR) + timedelta(days=1)
    return int(ini.timestamp()), int(fin.timestamp()) - 1


def tramos_de(dias: set[date]) -> list[tuple[date, date]]:
    """Días sueltos → tramos de fechas seguidas (hasta 7 días): menos consultas que una por día."""
    out: list[list[date]] = []
    for d in sorted(dias):
        if out and (d - out[-1][1]).days <= 1 and (d - out[-1][0]).days < DIAS_POR_TRAMO:
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a, b) for a, b in out]


def ecom_pagos(cliente, dias: set[date], progreso: Callable[[str], None] = lambda t: None, medir: dict | None = None) -> tuple[dict, dict]:
    """{customOrderId exacto: [ownerId, ...]} de las órdenes creadas en esos días + {tramo: motivo} de los que fallaron (esos NO cambian de estado)."""
    pagos: dict[str, list[str]] = {}
    fallos: dict[str, str] = {}
    for a, b in tramos_de(dias):
        ini, fin = _rango(a, b)
        try:
            for tab in TABS:
                for pagina in range(1, MAX_PAGINAS_ECOM + 1):
                    d = None
                    for intento in range(3):
                        try:
                            d = cliente.graphql(_Q_PAGOS, {"page": pagina, "start": ini, "end": fin, "tab": tab})
                            break
                        except Exception:  # noqa: BLE001
                            if intento == 2:
                                raise
                            time.sleep(1.5 * (intento + 1))
                    f = (d.get("orders") or {}).get("find") or {}
                    lote = f.get("data") or []
                    if medir is not None:
                        medir["paginas"] = medir.get("paginas", 0) + 1
                        medir["ordenes"] = medir.get("ordenes", 0) + len(lote)
                    if not lote:
                        break
                    for o in lote:
                        ids = [str(p.get("ownerId")).strip() for p in (o.get("payments") or []) if p and p.get("ownerId")]
                        pagos[norm_orden(o.get("customOrderId"))] = ids
                    pc = (f.get("pageInfo") or {}).get("pageCount")
                    if pc and pagina >= int(pc):
                        break
            progreso(f"Ecom {a}→{b}: {len(pagos)} órdenes leídas")
        except Exception as e:  # noqa: BLE001
            fallos[f"{a}→{b}"] = f"{type(e).__name__}: {str(e)[:100]}"
    return pagos, fallos


# ───────────────────────── Mercado Pago ─────────────────────────
class MPCorte(Exception):
    """MP respondió 429 varias veces seguidas: se corta la corrida (lo que falta queda para la siguiente)."""


def mp_real():
    """GET /v1/payments/{id} con el token de ML de la cuenta (o `MP_ACCESS_TOKEN_<CUENTA>` si existe). Devuelve (código, json|None, segundos de espera pedidos). Nunca muestra el token."""
    import requests
    from ml_full import token_de

    def get(pid: str, cuenta: str):
        tok = os.environ.get(f"MP_ACCESS_TOKEN_{cuenta}") or token_de(cuenta)
        r = requests.get(f"https://api.mercadopago.com/v1/payments/{pid}", headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        try:
            j = r.json() if r.status_code == 200 else None
        except ValueError:
            j = None
        ra = r.headers.get("Retry-After")
        return r.status_code, j, (float(ra) if ra and ra.replace(".", "").isdigit() else None)
    return get


class ClienteMP:
    """Ritmo (pausa entre consultas), reintentos con espera creciente ante 429/5xx/timeout, tope de consultas y corte si MP responde 429 seguido."""

    def __init__(self, get, tope: int = TOPE_LLAMADAS_MP, pausa: float = PAUSA_MP, dormir=time.sleep):
        self.get, self.tope, self.pausa, self.dormir = get, tope, pausa, dormir
        self.llamadas = 0
        self.t_total = 0.0
        self._429 = 0

    def agotado(self) -> bool:
        return self.llamadas >= self.tope

    def pago(self, pid: str, cuenta: str) -> tuple[str, dict | None, str | None]:
        """('ok', json, None) · ('no_encontrado', None, '404') · ('falla', None, motivo). Cada intento cuenta contra el tope."""
        motivo = "sin intentos"
        for intento in range(REINTENTOS_MP):
            if self.agotado():
                return "falla", None, "tope de consultas"
            self.llamadas += 1
            t0 = time.time()
            try:
                cod, j, espera = self.get(pid, cuenta)
            except Exception as e:  # noqa: BLE001
                cod, j, espera = None, None, None
                motivo = "timeout" if "imeout" in type(e).__name__ else type(e).__name__
            self.t_total += time.time() - t0
            self.dormir(self.pausa)
            if cod == 200:
                self._429 = 0
                return "ok", j, None
            if cod == 404:
                self._429 = 0
                return "no_encontrado", None, "404"
            if cod is not None:
                motivo = str(cod)
            if cod == 429:
                self._429 += 1
                if self._429 >= CORTE_429:
                    raise MPCorte("MP respondió 429 seguido")
            if cod in (None, 429) or (cod is not None and cod >= 500):
                self.dormir(min(espera or (2 ** intento) * 2, 30))
                continue
            return "falla", None, motivo                       # 401/403/400: no se reintenta
        return "falla", None, motivo


def consultar_pago(mp: ClienteMP, pid: str, cuenta: str | None, cache: dict) -> tuple[str, dict | None, str | None]:
    """El pago en la cuenta dueña; si MP responde 404 se prueba la otra. Un fallo (no 404) en cualquier cuenta deja el pago SIN resolver."""
    if pid in cache:
        return cache[pid]
    orden = [cuenta] + [c for c in ("IT", "MT") if c != cuenta] if cuenta else ["IT", "MT"]
    res: tuple = ("no_encontrado", None, "404 en IT y MT")
    for cu in orden:
        est, j, mot = mp.pago(pid, cu)
        if est == "ok":
            j = {**j, "_cuenta": cu}
            res = ("ok", j, None)
            break
        if est == "falla":
            res = ("falla", None, f"{mot} ({cu})")
            break
    cache[pid] = res
    return res


# ───────────────────────── proceso ─────────────────────────
def _valores(c: dict, ids: list[str], ahora: datetime) -> dict:
    return {C_ID: ", ".join(ids), C_ESTADO: c["estado"], C_FECHA: c["fecha"].isoformat() if c["fecha"] else "", C_NETO: c["neto"] if c["neto"] is not None else "",
            C_VERIF: ahora.astimezone(_AR).strftime("%Y-%m-%d %H:%M")}


def procesar(filas: list[dict], cliente_ecom, mp: ClienteMP, ahora: datetime, progreso: Callable[[str], None] = lambda t: None) -> dict:
    """Resuelve las filas (ya elegidas y ordenadas). Devuelve los valores a escribir y el detalle; una fila que falla NO produce valores."""
    out = {"updates": [], "detalle": [], "fallas": {}, "sin_pago_en_ecom": [], "pendientes_por_tope": 0, "corte_429": False, "ecom": {}, "ecom_fallos": {}}
    sin_ids = [f for f in filas if not f["ids"]]
    por_orden: dict[str, list[str]] = {}
    if sin_ids:
        medir: dict = {}
        por_orden, out["ecom_fallos"] = ecom_pagos(cliente_ecom, {f["fecha_venta"] for f in sin_ids if f["fecha_venta"]}, progreso, medir)
        out["ecom"] = medir
    cache: dict = {}
    for k, f in enumerate(filas):
        ids = f["ids"] or por_orden.get(f["orden"], [])
        base = {"fila": f["fila"], "orden": f["orden"], "cuenta": cuenta_de(f["usuario"])}
        if not f["ids"]:
            if f["fecha_venta"] is None:
                out["fallas"]["sin fecha de venta"] = out["fallas"].get("sin fecha de venta", 0) + 1
                out["detalle"].append({**base, "resultado": "sin cambio", "motivo": "fila sin fecha de venta"})
                continue
            if any(f["fecha_venta"] >= a and f["fecha_venta"] <= b for a, b in [tuple(map(parse_fecha, t.split("→"))) for t in out["ecom_fallos"]]):
                out["fallas"]["falló Ecom"] = out["fallas"].get("falló Ecom", 0) + 1
                out["detalle"].append({**base, "resultado": "sin cambio", "motivo": "falló la consulta a Ecom (se reintenta)"})
                continue
            if not ids:
                out["sin_pago_en_ecom"].append(f["orden"])
                out["detalle"].append({**base, "resultado": "sin cambio", "motivo": "Ecom no trae pagos para esa orden"})
                continue
        if mp.agotado():
            out["pendientes_por_tope"] = len(filas) - k
            break
        pagos, falla = [], None
        try:
            for pid in ids:
                est, j, mot = consultar_pago(mp, pid, base["cuenta"], cache)
                if est != "ok":
                    falla = f"pago {pid}: {mot}"
                    break
                pagos.append({**clasificar_pago(j), "id": pid, "cuenta_mp": j.get("_cuenta")})
        except MPCorte:
            out["corte_429"] = True
            out["pendientes_por_tope"] = len(filas) - k
            break
        if falla or len(pagos) != len(ids):
            if "tope de consultas" in str(falla):
                out["pendientes_por_tope"] = len(filas) - k
                break
            motivo = (falla or "").split(": ", 1)[-1] or "falló"
            out["fallas"][motivo] = out["fallas"].get(motivo, 0) + 1
            out["detalle"].append({**base, "resultado": "sin cambio", "motivo": falla})
            continue
        c = consolidar(pagos)
        v = _valores(c, ids, ahora)
        out["updates"].append((f["fila"], v))
        out["detalle"].append({**base, "resultado": c["estado"], "estado_anterior": f["estado"] or None, "valores": v,
                               "pagos": [{"id": p["id"], "cuenta_mp": p["cuenta_mp"], "status": p["status"], "status_detail": p["status_detail"], "money_release_status": p["money_release_status"],
                                          "money_release_date": p["fecha"].isoformat() if p["fecha"] else None, "net_received_amount": p["neto"], "reembolsado": p["reembolsado"],
                                          "contracargo": p["contracargo"]} for p in pagos]})
    return out


def estimar_primera_vez(plan: dict, observado_ecom: dict, mp: ClienteMP, filas_proc: int, pagos_proc: int) -> dict:
    """Cuántas consultas son la primera vez (todas las filas de ML sin estado) y cuánto tarda, con lo medido en esta corrida. Sin inventar: si no se midió nada, lo dice."""
    n = len(plan["nuevos"])
    por_fila = (pagos_proc / filas_proc) if filas_proc else None
    seg = (mp.t_total / mp.llamadas + mp.pausa) if mp.llamadas else None
    dias = len({f["fecha_venta"] for f in plan["nuevos"] if f["fecha_venta"]})
    ec = observado_ecom or {}
    out = {"filas_de_ml_sin_estado": n, "dias_distintos": dias, "pagos_por_fila_medido": round(por_fila, 2) if por_fila else None,
           "segundos_por_consulta_mp_medido": round(seg, 2) if seg else None, "tope_por_corrida": mp.tope}
    if por_fila and seg:
        llamadas = int(n * por_fila)
        out.update(llamadas_mp_primera_vez=llamadas, horas_mp=round(llamadas * seg / 3600, 1), corridas_necesarias=-(-llamadas // mp.tope))
    if ec.get("paginas") and ec.get("ordenes"):
        out.update(ordenes_por_pagina_ecom=round(ec["ordenes"] / ec["paginas"], 1))
    out["nota"] = ("Con GET por pago la primera pasada son ~1 consulta por pago. /v1/payments/search por rango de fechas traería hasta 1000 pagos por consulta (decenas de consultas en total), pero "
                   "necesita validar el paginado, el campo de fecha y si incluye reembolsos con el reporte de Liberaciones: se propone después de validar la PRUEBA.")
    return out


def correr(hoja, cliente_ecom, mp: ClienteMP, escribir: bool, prueba: bool, ahora: datetime | None = None, progreso: Callable[[str], None] = lambda t: None) -> dict:
    ahora = ahora or datetime.now(timezone.utc)
    hoy = ahora.astimezone(_AR).date()
    filas = leer_filas(hoja)
    plan = planificar(filas, hoy)
    ml = [f for f in filas if es_ml(f["canal"])]
    res: dict = {"modo": "PRUEBA" if prueba else ("ESCRITURA" if escribir else "SIN ESCRIBIR"), "filas_en_hoja": len(filas), "filas_de_ml": len(ml),
                 "plan": {"no_aplica_por_escribir": len(plan["no_aplica"]), "sin_estado": len(plan["nuevos"]), "no_acreditado_o_parcial": len(plan["pendientes"]),
                          "acreditado_ultimos_30_dias": len(plan["reclamos"]), "finales_omitidas": plan["finales_omitidas"]}}
    if prueba:
        elegidas = elegir_muestra(plan)
    else:
        elegidas, calls = [], 0
        for f in plan["orden"]:
            if calls >= mp.tope:
                break
            elegidas.append(f)
            calls += max(len(f["ids"]), 1)
    progreso(f"{len(elegidas)} filas a consultar ({res['modo']})")
    r = procesar(elegidas, cliente_ecom, mp, ahora, progreso)
    updates = list(r["updates"])
    if not prueba:
        for f in plan["no_aplica"]:
            updates.append((f["fila"], {C_ESTADO: NO_APLICA, C_VERIF: ahora.astimezone(_AR).strftime("%Y-%m-%d %H:%M")}))
    res.update(consultadas=len(elegidas), con_resultado=len(r["updates"]), llamadas_mp=mp.llamadas, llamadas_ecom=(r["ecom"] or {}).get("paginas", 0), fallas=r["fallas"],
               sin_pago_en_ecom=len(r["sin_pago_en_ecom"]), pendientes_por_tope=r["pendientes_por_tope"], corte_429=r["corte_429"], ecom_fallos=r["ecom_fallos"])
    res["por_estado"] = {}
    for _, v in r["updates"]:
        res["por_estado"][v[C_ESTADO]] = res["por_estado"].get(v[C_ESTADO], 0) + 1
    pagos_proc = sum(len(d.get("pagos", [])) for d in r["detalle"])
    res["estimacion_primera_vez"] = estimar_primera_vez(plan, r["ecom"], mp, len([d for d in r["detalle"] if d.get("pagos")]), pagos_proc)
    if prueba:
        res["muestra"] = r["detalle"]
        res["escrito"] = 0
        res["aviso"] = "PRUEBA: no se escribió nada (ni encabezados). Validá estas filas contra el reporte de Liberaciones de MP antes de activar la escritura."
    elif escribir:
        res["columnas_agregadas"] = asegurar_columnas(hoja)
        res["escrito"] = escribir_columnas(hoja, updates)
        res["detalle_corto"] = r["detalle"][:50]
    else:
        res["escrito"] = 0
        res["aviso"] = "Escritura apagada (MP_ACRED_ESCRITURA): se calculó pero no se escribió."
        res["detalle_corto"] = r["detalle"][:50]
    return res


# ───────────────────────── tarea (hilo), estado y endpoints ─────────────────────────
def escritura_habilitada() -> bool:
    return os.getenv("MP_ACRED_ESCRITURA", "0") == "1"


def auto_activa() -> bool:
    return os.getenv("MP_ACRED_AUTO", "0") == "1" and escritura_habilitada()


def _hoja_real():
    from main import get_gs
    from rentabilidad.rechequeo_ecom import HojaSheet
    return HojaSheet.detectar(get_gs())


def _ecom_real():
    from rentabilidad.ingesta_ecom_api import EcomApiClient
    return EcomApiClient()


def lanzar(prueba: bool, origen: str = "manual", hoja_fn=None, ecom_fn=None, mp_get=None, sincrono: bool = False) -> dict:
    """Una sola corrida a la vez. `prueba=True` no escribe nada. Devuelve el estado inicial; el resultado se lee con `estado()`."""
    escribir = (not prueba) and escritura_habilitada()
    with _lock:
        if _estado["corriendo"]:
            return {"status": "ya_corriendo", **estado()}
        _estado.update(corriendo=True, modo="PRUEBA" if prueba else ("ESCRITURA" if escribir else "SIN ESCRIBIR"), inicio=datetime.now(timezone.utc).isoformat(), log=[f"Inicio ({origen})."],
                       resultado=None, error=None)

    def hilo():
        try:
            r = correr((hoja_fn or _hoja_real)(), (ecom_fn or _ecom_real)(), ClienteMP(mp_get or mp_real()), escribir, prueba, progreso=lambda t: _estado["log"].append(t))
            _estado["resultado"] = r
            _estado["log"].append(f"Listo: {r.get('con_resultado')} filas resueltas, {r.get('escrito')} escritas.")
        except Exception as e:  # noqa: BLE001 -- el motivo sin secretos
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _estado["log"].append("Error: " + _estado["error"])
        finally:
            _estado["corriendo"] = False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="mp-acreditacion", daemon=True).start()
    return {"status": "started", **estado()}


def estado() -> dict:
    return {"corriendo": _estado["corriendo"], "modo": _estado["modo"], "inicio": _estado["inicio"], "log": _estado["log"][-30:], "resultado": _estado["resultado"], "error": _estado["error"],
            "escritura_habilitada": escritura_habilitada(), "automatica": auto_activa()}


def iniciar_programador(espera_inicial: float = 120.0, hora: str | None = None) -> threading.Thread | None:
    """Corrida diaria de la madrugada (05:00 hora Argentina, `MP_ACRED_HORA`). Solo con MP_ACRED_AUTO=1 Y MP_ACRED_ESCRITURA=1."""
    if not auto_activa():
        return None
    hh, mm = (hora or os.getenv("MP_ACRED_HORA", "05:00")).split(":")
    ultimo = {"dia": None}

    def bucle():
        time.sleep(espera_inicial)
        while True:
            try:
                ahora = datetime.now(_AR)
                if ahora.date() != ultimo["dia"] and (ahora.hour, ahora.minute) >= (int(hh), int(mm)) and not _estado["corriendo"]:
                    ultimo["dia"] = ahora.date()
                    lanzar(False, "automática", sincrono=True)
            except Exception as e:  # noqa: BLE001
                print(f"[mp_acreditacion] programador: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(300)
    t = threading.Thread(target=bucle, name="mp-acreditacion-diario", daemon=True)
    t.start()
    return t


@router.get("/estado")
async def ep_estado(request: Request):
    import ml_consulta
    ml_consulta._admin(request)
    return estado()


@router.post("/prueba")
async def ep_prueba(request: Request):
    """PRUEBA: 20 filas de ejemplo con lo que se escribiría; no escribe nada."""
    import ml_consulta
    ml_consulta._admin(request)
    return await run_in_threadpool(lanzar, True)


@router.post("/ejecutar")
async def ep_ejecutar(request: Request):
    """Corrida real (escribe las 5 columnas nuevas). Exige `MP_ACRED_ESCRITURA=1` y administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    if not escritura_habilitada():
        raise HTTPException(status_code=403, detail="La escritura está apagada: definí MP_ACRED_ESCRITURA=1 en Railway después de validar la PRUEBA.")
    return await run_in_threadpool(lanzar, False)
