"""Acreditación de Mercado Pago en el Sheet «Historial Automatizaciones»: ¿se acreditó el cobro de cada venta de ML y cuándo?

LECTURA sobre Ecom y Mercado Pago (nada se escribe en ML, MP ni Ecom). La ÚNICA escritura es en el Sheet, SOLO en 8 columnas nuevas al final, y apagada por defecto:
  «Id Pago MP» · «Estado de acreditacion» · «Fecha de acreditacion» · «Neto liberado» · «Neto pendiente» · «Monto devuelto» · «Ultima verificacion» · «Fila duplicada de».

Cruce (confirmado con órdenes reales el 11/12): «Numero Orden» del Sheet = `customOrderId` de Ecom (EXACTO) → Ecom `payments[].ownerId` = id del pago de MP (un carrito = una orden por pago:
no hay que repartir) → `GET /v1/payments/{id}` con el token de ML de la cuenta dueña (la cuenta sale de «Usuario Integracion»; si MP responde 404 se prueba la otra).

Estado por fila (varios pagos → se consolidan SOLO con los pagos de producto APROBADOS: los de envío y los rejected/cancelled —sin plata— no cuentan):
  Acreditado (todos `money_release_status = released`) · No acreditado (ninguno; con fecha ESTIMADA `money_release_date`) · Parcial (2 o más pagos aprobados y su liberación difiere) ·
  Devuelto o retenido por reclamo (reembolso, contracargo o mediación) · Sin pago aprobado (todos los pagos de la orden son rejected/cancelled; se vuelve a consultar) · No aplica (canal que no es Mercado Libre).
«Fecha de acreditacion»: la real si ya se liberó, la estimada si está pendiente (cambia cuando se entrega: por eso se vuelve a mirar). Montos: «Neto liberado», «Neto pendiente» y «Monto devuelto» (`net_received_amount` de los pagos).

Orden dentro del tope: 1) filas SIN estado (primera pasada), 2) rechequeos con lo que sobre: Parcial/Sin pago/Devuelto siempre; «No acreditado» con liberación futura solo si pasaron 7 días
(`MP_ACRED_RECHEQUEO_FUTURO_DIAS`) o llegó la fecha; Acreditado de 30 días según `MP_ACRED_RECHEQUEO_ACREDITADO_DIAS` (0 = cada corrida).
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
C_ID, C_ESTADO, C_FECHA, C_LIB, C_PEND, C_DEV, C_VERIF, C_DUP = ("Id Pago MP", "Estado de acreditacion", "Fecha de acreditacion", "Neto liberado", "Neto pendiente", "Monto devuelto",
                                                                 "Ultima verificacion", "Fila duplicada de")
COLUMNAS_MP = [C_ID, C_ESTADO, C_FECHA, C_LIB, C_PEND, C_DEV, C_VERIF, C_DUP]
ACREDITADO, NO_ACRED, PARCIAL, DEVUELTO, NO_APLICA, SIN_PAGO = "Acreditado", "No acreditado", "Parcial", "Devuelto o retenido por reclamo", "No aplica", "Sin pago aprobado"
FINALES_DEF = (ACREDITADO, DEVUELTO)

DIAS_RECHEQUEO = 30
# Rechequeo inteligente (ver `planificar`): un «No acreditado» con liberación prevista FUTURA se vuelve a consultar solo si pasaron estos días desde «Ultima verificacion» (o si la fecha prevista ya llegó).
DIAS_RECHEQUEO_FUTURO = int(os.getenv("MP_ACRED_RECHEQUEO_FUTURO_DIAS", "7"))
# Cada cuántos días se vuelve a consultar un «Acreditado»/«Devuelto» de los últimos 30 días. 0 = en cada corrida (comportamiento de siempre); 7 = una vez por semana.
DIAS_RECHEQUEO_ACREDITADO = int(os.getenv("MP_ACRED_RECHEQUEO_ACREDITADO_DIAS", "0"))
TOPE_LLAMADAS_MP = int(os.getenv("MP_ACRED_TOPE", "6000"))
LOTE_ESCRITURA = 200
# Durante la corrida se escribe en el Sheet cada LOTE_CORRIDA filas resueltas (no una sola vez al final): un deploy o un corte no pierde lo ya consultado.
LOTE_CORRIDA = int(os.getenv("MP_ACRED_LOTE_CORRIDA", "200"))
# Una fila de rechequeo ya verificada HOY (por la misma corrida cortada y retomada, o por otra del mismo día) no se vuelve a consultar: retomar sin duplicar trabajo. "0" lo apaga.
SALTAR_VERIFICADAS_HOY = os.getenv("MP_ACRED_SALTAR_VERIFICADAS_HOY", "1") != "0"
MODULO_FOTO, CUENTA_FOTO = "mp_acred", "todas"      # dónde se guarda el resultado de la última corrida (tabla `ml_foto`)
PAUSA_MP = 0.2
REINTENTOS_MP = 3
CORTE_429 = 3
MAX_PAGINAS_ECOM = 400
DIAS_POR_TRAMO = 7
MUESTRA = 20
_AR = timezone(timedelta(hours=-3))
TABS = ("closed", "active")

_lock = threading.Lock()
_estado: dict = {"corriendo": False, "modo": None, "inicio": None, "log": [], "resultado": None, "error": None, "progreso": None, "restaurado_de": None}


# ───────────────────────── utilidades ─────────────────────────
def norm_orden(v) -> str:
    return re.sub(r"\.0+$", "", str(v if v is not None else "").strip())


def parse_verif(v) -> date | None:
    """Fecha de «Ultima verificacion» («2026-12-21 09:30»); None si está vacía o no se entiende (en ese caso la fila se rechequea)."""
    return parse_fecha(str(v or "").strip()[:10]) if v else None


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


# «Usuario Integracion» → cuenta de ML por IGUALDAD EXACTA (nunca «empieza con» ni «contiene»: GLOBALELECTRONICSARGENTINA empieza igual que GLOBALELECTRONICSARG y NO es MT).
USUARIOS_CUENTA = {"GLOBALELECTRONICSGROUP": "IT", "GLOBALELECTRONICSARG": "MT"}
USUARIOS_NO_VINCULADOS = {"MERCADOECOMSA"}          # cuenta de ML que todavía no está conectada al ERP: no se consulta con los tokens de IT/MT
CANAL_MP_EXTERNO = "mp_external_reference"


def _usuario_norm(usuario) -> str:
    return str(usuario or "").strip().upper()


def cuenta_de(usuario: str | None) -> str | None:
    """«Usuario Integracion» → cuenta de ML ('IT' / 'MT') solo si el valor es EXACTAMENTE uno de los dos usuarios; cualquier otro → None."""
    return USUARIOS_CUENTA.get(_usuario_norm(usuario))


def es_no_vinculada(usuario: str | None) -> bool:
    return _usuario_norm(usuario) in USUARIOS_NO_VINCULADOS


def es_mp_externo(canal: str | None) -> bool:
    return str(canal or "").strip().lower() == CANAL_MP_EXTERNO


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
def _lista(j: dict, k: str) -> list:
    v = j.get(k)
    return v if isinstance(v, list) else []


def desglose_pago(j: dict) -> dict:
    """Componentes del pago de MP que explican el neto (montos y NOMBRES de cargos/impuestos; nada del pagador)."""
    td = j.get("transaction_details") if isinstance(j.get("transaction_details"), dict) else {}
    neto_api = _num(td.get("net_received_amount"))
    if neto_api is None:
        neto_api = _num(j.get("net_received_amount"))
    charges = []
    for c in _lista(j, "charges_details"):
        if isinstance(c, dict):
            am = c.get("amounts") if isinstance(c.get("amounts"), dict) else {}
            ac = c.get("accounts") if isinstance(c.get("accounts"), dict) else {}
            charges.append({"nombre": c.get("name"), "tipo": c.get("type"), "monto": _num(am.get("original")), "devuelto": _num(am.get("refunded")), "de": ac.get("from"), "a": ac.get("to")})
    return {"transaction_amount": _num(j.get("transaction_amount")), "total_paid_amount": _num(td.get("total_paid_amount")), "net_received_amount": neto_api,
            "taxes_amount": _num(j.get("taxes_amount")), "shipping_amount": _num(j.get("shipping_amount")), "coupon_amount": _num(j.get("coupon_amount")),
            "fee_details": [{"tipo": f.get("type"), "monto": _num(f.get("amount"))} for f in _lista(j, "fee_details") if isinstance(f, dict)],
            "taxes": [{"tipo": t.get("type") or t.get("name"), "monto": _num(t.get("value"))} for t in _lista(j, "taxes") if isinstance(t, dict)],
            "charges_details": charges}


_RE_ENVIO = re.compile(r"env[ií]o|shipping|shipment|flete|\bship", re.I)


def _texto_envio(j: dict) -> str:
    """Campos de texto del pago de MP donde aparece qué es (nada del pagador)."""
    om = j.get("order") if isinstance(j.get("order"), dict) else {}
    return " | ".join(str(x) for x in (j.get("description"), j.get("operation_type"), j.get("reason"), j.get("statement_descriptor"), om.get("type"),
                                       j.get("payment_type_id"), j.get("payment_method_id")) if x)


def es_pago_de_envio(j: dict, cuenta: str | None = None, tag_ecom: str | None = None, costo_envio: float | None = None) -> tuple[bool, str | None]:
    """¿Es el pago del COSTO DE ENVÍO y no el de la venta? (bool, señal). Señal fuerte: texto de MP o etiqueta de Ecom que dice envío/shipping/flete.
    Señal media: el cobrador no es la cuenta vendedora Y el pago no tiene orden de ML asociada. Una sola señal media no alcanza si no hay `cuenta` conocida."""
    if str(j.get("description") or "").strip().lower() == "marketplace_shipment":
        return True, "description = marketplace_shipment (pago del envío en MP)"
    bruto = _num(j.get("transaction_amount"))
    if costo_envio and bruto is not None and abs(bruto - costo_envio) <= 0.05:
        return True, f"el monto bruto del pago ({bruto}) es el costo de envío de la orden en Ecom ({costo_envio})"
    if tag_ecom and _RE_ENVIO.search(str(tag_ecom)):
        return True, f"etiqueta de Ecom «{tag_ecom}»"
    t = _texto_envio(j)
    if t and _RE_ENVIO.search(t):
        return True, "texto del pago de MP: " + t[:80]
    if cuenta:
        from ml_auth import SELLERS
        om = j.get("order") if isinstance(j.get("order"), dict) else {}
        cob = str(j.get("collector_id") or "")
        if cob and cob != SELLERS.get(cuenta) and not om.get("id"):
            return True, "el cobrador no es la cuenta vendedora y el pago no tiene orden de ML"
    return False, None


def clasificar_pago(j: dict, cuenta: str | None = None, tag_ecom: str | None = None, costo_envio: float | None = None) -> dict:
    """De UN pago de MP: tipo, fecha de liberación y los TRES montos: liberado / pendiente / devuelto. Solo campos no personales.
    El neto es `net_received_amount` tal cual (ya descuenta cargos y retenciones). Con reembolso se reduce en proporción (reembolso total = 0); `in_mediation` queda PENDIENTE aunque ya se haya liberado."""
    st = str(j.get("status") or "").lower()
    det = str(j.get("status_detail") or "").lower()
    mrs = str(j.get("money_release_status") or "").lower()
    dg = desglose_pago(j)
    neto_api, monto = dg["net_received_amount"], dg["transaction_amount"]
    reemb = _num(j.get("transaction_amount_refunded")) or 0.0
    if not reemb and isinstance(j.get("refunds"), list):
        reemb = sum(_num(r.get("amount")) or 0.0 for r in j["refunds"] if isinstance(r, dict))
    contracargo = st == "charged_back" or "chargeback" in det
    devuelto_total = st == "refunded" or contracargo
    if devuelto_total and not reemb:
        reemb = monto or 0.0
    ratio = min(1.0, reemb / monto) if (reemb and monto) else (1.0 if devuelto_total else 0.0)
    envio, senal = es_pago_de_envio(j, cuenta, tag_ecom, costo_envio)
    parcial_no_validado = bool(reemb and monto and reemb < monto - 0.005 and not devuelto_total)
    if st in ("refunded", "charged_back", "in_mediation") or reemb > 0 or contracargo or "refund" in det:
        tipo = "devuelto"
    elif st == "approved" and mrs == "released":
        tipo = "acreditado"
    elif st in ("approved", "pending", "in_process", "authorized"):
        tipo = "pendiente"
    else:
        tipo = "no_acreditable"
    liberado = pendiente = 0.0
    if neto_api is not None and tipo != "no_acreditable":
        efectivo = round(neto_api * (1 - ratio), 2)
        if contracargo:
            efectivo = 0.0
        if st == "in_mediation" or (mrs != "released" and st != "refunded"):
            pendiente = efectivo
        else:
            liberado = efectivo
    return {"tipo": tipo, "status": st, "status_detail": det, "money_release_status": mrs, "fecha": _iso_ar(j.get("money_release_date")), "neto_api": neto_api,
            "liberado": liberado if neto_api is not None else None, "pendiente": pendiente if neto_api is not None else None, "devuelto": round(reemb, 2),
            "desglose": dg, "reembolsado": round(reemb, 2) or None, "contracargo": contracargo, "es_envio": envio, "senal_envio": senal, "reembolso_parcial_no_validado": parcial_no_validado}


def consolidar(pagos: list[dict]) -> dict:
    """Varios pagos de una fila → estado, fecha y los tres montos. Los pagos de ENVÍO se excluyen de todo (el neto de la venta debe dar el «Total recibido» de MP); si fueran todos, no se excluye nada."""
    venta = [p for p in pagos if not p.get("es_envio")] or pagos
    envio = [p for p in pagos if p not in venta]
    # Los pagos rejected/cancelled no tienen plata: no cuentan para el Estado ni la fecha (si no, «cancelled + approved/released» salía Parcial). Los montos no cambian (valen 0).
    contables = [p for p in venta if p["tipo"] != "no_acreditable"]
    tipos = [p["tipo"] for p in contables]
    fechas = [p["fecha"] for p in contables if p["fecha"]]

    def suma(k):
        v = [p[k] for p in venta if p.get(k) is not None]
        return round(sum(v), 2) if v else None
    if not contables:
        estado = SIN_PAGO
    elif "devuelto" in tipos:
        estado = DEVUELTO
    elif all(t == "acreditado" for t in tipos):
        estado = ACREDITADO
    elif not any(t == "acreditado" for t in tipos):
        estado = NO_ACRED
    else:
        estado = PARCIAL
    if estado == PARCIAL:
        fechas = [p["fecha"] for p in contables if p["tipo"] != "acreditado" and p["fecha"]] or fechas
    return {"estado": estado, "fecha": max(fechas) if fechas else None, "liberado": suma("liberado"), "pendiente": suma("pendiente"), "devuelto": suma("devuelto"), "neto_api": suma("neto_api"),
            "reembolso_parcial_no_validado": any(p.get("reembolso_parcial_no_validado") for p in venta), "ids_venta": [p["id"] for p in venta if "id" in p], "envio": [{"id": p.get("id"), "neto_api": p.get("neto_api"), "senal": p.get("senal_envio")} for p in envio]}


# ───────────────────────── Sheet ─────────────────────────
COLS_EXTRA = ("EstadoVenta", "EstadoPago", "Sku's Vendidos", "Precio Final")


def _leer_columnas(hoja) -> tuple[dict, int]:
    """Solo las columnas que hacen falta (no se baja la hoja entera): una llamada por columna. `n` = última fila con datos (n.º de fila del Sheet)."""
    cab = hoja.encabezados
    pedidas = (COL_CLAVE, COL_CANAL, COL_USUARIO, COL_FECHA_VENTA, *COLUMNAS_MP, *COLS_EXTRA)
    cols = {n: (hoja.ws.col_values(cab.index(n) + 1) if n in cab else None) for n in pedidas}
    faltan = [n for n in (COL_CLAVE, COL_CANAL, COL_USUARIO, COL_FECHA_VENTA) if cols[n] is None]
    if faltan:
        raise ValueError("Faltan columnas en la hoja: " + ", ".join(faltan))
    return cols, max(len(v) for v in cols.values() if v)


def _celda(cols: dict, nombre: str, i: int) -> str:
    v = cols.get(nombre)
    return str(v[i]).strip() if v and i < len(v) else ""


def leer_filas(hoja) -> list[dict]:
    """Una fila por venta con «Numero Orden». ÚNICO motivo por el que el lector saltea una fila: «Numero Orden» vacío (ver `auditar`, que las cuenta y explica)."""
    cols, n = _leer_columnas(hoja)
    g = lambda nombre, i: _celda(cols, nombre, i)  # noqa: E731
    out = []
    for i in range(1, n):
        orden = norm_orden(g(COL_CLAVE, i))
        if not orden:
            continue
        out.append({"fila": i + 1, "orden": orden, "canal": g(COL_CANAL, i), "usuario": g(COL_USUARIO, i), "fecha_venta": parse_fecha(g(COL_FECHA_VENTA, i)),
                    "ids": [x.strip() for x in g(C_ID, i).split(",") if x.strip()], "estado": g(C_ESTADO, i), "fecha_acred": parse_fecha(g(C_FECHA, i)), "verif": g(C_VERIF, i),
                    "estado_venta": g("EstadoVenta", i), "estado_pago": g("EstadoPago", i), "sku": g("Sku's Vendidos", i), "precio": g("Precio Final", i)})
    return out


def _col_letras(n: int) -> str:
    from gspread.utils import rowcol_to_a1
    return rowcol_to_a1(1, n).rstrip("1")


def detectar_corridas(hoja) -> dict:
    """Filas con DATOS pero con «Numero Orden» vacío (en la hoja entera, cualquier columna): son filas corridas (p. ej. escritas desde la columna AI en vez de la A) y el ERP las ve vacías.
    Solo lectura. `alerta` es el aviso a mostrar; `filas` cuenta cuántas son."""
    cab = hoja.encabezados
    if COL_CLAVE not in cab:
        return {"filas": 0, "alerta": None}
    k = cab.index(COL_CLAVE)
    try:
        todo = hoja.ws.get_all_values()
    except Exception as e:  # noqa: BLE001
        return {"filas": None, "alerta": f"No pude revisar corrimientos: {type(e).__name__}"}
    malas, ejemplos, desde = 0, [], {}
    for i, fila in enumerate(todo[1:], start=2):
        if (fila[k].strip() if k < len(fila) else "") or not any(str(c).strip() for c in fila):
            continue
        malas += 1
        j = next(x for x, c in enumerate(fila) if str(c).strip())
        col = _col_letras(j + 1)
        desde[col] = desde.get(col, 0) + 1
        if len(ejemplos) < 5:
            ejemplos.append({"fila": i, "primera_columna_con_datos": col, "primer_valor": str(fila[j]).strip()[:20]})
    out = {"filas": malas, "ejemplos": ejemplos, "empiezan_en_la_columna": dict(sorted(desde.items(), key=lambda x: -x[1])[:5]), "alerta": None}
    if malas:
        out["alerta"] = (f"⚠ {malas} fila(s) con datos pero con «Numero Orden» vacío: están corridas (primera columna con datos: "
                         + ", ".join(f"{c} ×{n}" for c, n in out["empiezan_en_la_columna"].items()) + "). El ERP las ve como vacías: movelas a la columna A.")
    return out


def auditar(hoja) -> dict:
    """De las filas que hay en la hoja: cuántas se leen y cuántas se saltean, por motivo, con 3 n.º de fila de ejemplo de cada uno. Solo lectura."""
    cols, n = _leer_columnas(hoja)
    g = lambda nombre, i: _celda(cols, nombre, i)  # noqa: E731
    motivos: dict[str, dict] = {}

    def marca(k, fila):
        m = motivos.setdefault(k, {"cantidad": 0, "ejemplos": []})
        m["cantidad"] += 1
        if len(m["ejemplos"]) < 3:
            m["ejemplos"].append(fila)
    leidas, vistos, canales, cuentas, grupos, usuarios = 0, {}, {}, {}, {}, {}
    otros = (COL_CANAL, COL_USUARIO, COL_FECHA_VENTA, "EstadoVenta", "EstadoPago", "Sku's Vendidos", "Precio Final", *COLUMNAS_MP)
    for i in range(1, n):
        fila, orden = i + 1, norm_orden(g(COL_CLAVE, i))
        if not orden:
            if any(g(c, i) for c in otros):
                marca("SALTEADA: sin Numero Orden pero con otros datos", fila)
                if es_ml(g(COL_CANAL, i)):
                    marca("SALTEADA: de canal ML, sin Numero Orden (no se puede cruzar con Ecom)", fila)
            else:
                marca("SALTEADA: fila vacía", fila)
            continue
        leidas += 1
        if not re.fullmatch(r"\d+", orden):
            marca("aviso: Numero Orden no numérico", fila)
        if orden in vistos:
            marca("aviso: Numero Orden repetido (se procesa cada fila)", fila)
        vistos.setdefault(orden, fila)
        grupos.setdefault(orden, []).append({"fila": fila, "canal": g(COL_CANAL, i), "usuario": g(COL_USUARIO, i), "fecha": g(COL_FECHA_VENTA, i), "sku": g("Sku's Vendidos", i),
                                             "precio": g("Precio Final", i), "estado_venta": g("EstadoVenta", i), "estado_pago": g("EstadoPago", i)})
        canal = g(COL_CANAL, i)
        uk = f"{g(COL_USUARIO, i) or '(vacío)'} · {canal or '(sin canal)'}"
        usuarios[uk] = usuarios.get(uk, 0) + 1
        canales[canal or "(vacío)"] = canales.get(canal or "(vacío)", 0) + 1
        if not canal:
            marca("leída, SIN canal (no se marca «No aplica»: queda sin tocar)", fila)
        elif es_mp_externo(canal):
            marca("leída, canal mp_external_reference: se IGNORA (no es venta; no se consulta ni se escribe nada)", fila)
        elif not es_ml(canal):
            marca("leída, canal que no es ML (→ «No aplica»)", fila)
        else:
            marca("leída, de ML", fila)
            if not g(COL_FECHA_VENTA, i):
                marca("ML sin FechaCreacionVenta (no se puede buscar en Ecom)", fila)
            elif parse_fecha(g(COL_FECHA_VENTA, i)) is None:
                marca("ML con FechaCreacionVenta ilegible: «" + g(COL_FECHA_VENTA, i)[:25] + "»", fila)
            cu = cuenta_de(g(COL_USUARIO, i))
            nv = es_no_vinculada(g(COL_USUARIO, i))
            clave = cu or ("no vinculada" if nv else "no reconocida")
            cuentas[clave] = cuentas.get(clave, 0) + 1
            if nv:
                marca("ML de cuenta NO VINCULADA (" + g(COL_USUARIO, i)[:25] + "): no se consulta ni se cambia el estado", fila)
            elif cu is None:
                marca("ML con «Usuario Integracion» no reconocido: «" + g(COL_USUARIO, i)[:25] + "» (se prueban las dos cuentas)", fila)
    salteadas = sum(m["cantidad"] for k, m in motivos.items() if k in ("SALTEADA: sin Numero Orden pero con otros datos", "SALTEADA: fila vacía"))
    ml_sin = motivos.get("SALTEADA: de canal ML, sin Numero Orden (no se puede cruzar con Ecom)", {}).get("cantidad", 0)
    rep_ = clasificar_repetidas({o: v for o, v in grupos.items() if len(v) > 1})
    return {"repetidas": rep_, "ultima_fila_con_datos": n, "filas_de_datos_hasta_la_ultima": n - 1, "leidas_con_numero_orden": leidas, "salteadas": salteadas, "motivos": motivos,
            "canales": dict(sorted(canales.items(), key=lambda x: -x[1])[:12]), "cuentas_de_ml": cuentas, "usuarios_y_canales": dict(sorted(usuarios.items(), key=lambda x: -x[1])[:40]),
            "datos_corridos": detectar_corridas(hoja),
            "conclusion": (f"El lector saltea SOLO las filas sin Numero Orden: {salteadas}. De esas, {ml_sin} son de canal ML (ventas de ML que no se pueden cruzar con Ecom sin su Numero Orden)."
                           if salteadas else "El lector no saltea ninguna fila: todas las filas con datos tienen Numero Orden.")}


CAT_IDENTICA = "Idénticas (duplicado exacto)"
CAT_LINEAS = "Mismo pedido, SKU distinto (líneas de carrito)"
CAT_REESCRITA = "Mismo SKU, otro precio o estado (fila reescrita o actualizada)"
CAT_CONFLICTO = "Distinto canal, cuenta o fecha (conflicto: revisar)"
PROPUESTA_REPETIDAS = (
    "REGLA para las «idénticas» (ya implementada en la corrida, escritura apagada): las columnas de ESTADO (Id Pago MP, Estado, Fecha, Última verificación) se escriben en todas las filas del mismo Numero Orden, pero los TRES MONTOS (liberado, pendiente, devuelto) "
    "solo en la fila principal de cada grupo (la primera), para que una suma por columna no cuente dos veces el mismo pago. Las «idénticas» son duplicados de carga: conviene limpiarlas a mano o en n8n "
    "(que no agregue una fila si el Numero Orden ya existe). Las «líneas de carrito» tienen un solo pago por orden de Ecom: el monto va una vez. Los «conflictos» se revisan a mano antes de escribir.")


def clasificar_repetidas(grupos: dict) -> dict:
    """Grupos de filas con el mismo Numero Orden → categoría por grupo, con cantidades y 3 ejemplos {orden, filas}. Solo lectura; no cambia qué se escribe."""
    cats = {c: {"grupos": 0, "filas_extra": 0, "ejemplos": []} for c in (CAT_IDENTICA, CAT_LINEAS, CAT_REESCRITA, CAT_CONFLICTO)}
    conflictos: list = []
    for orden, filas in grupos.items():
        firma = lambda campos: {tuple(f[c] for c in campos) for f in filas}  # noqa: E731
        if len(firma(("canal", "usuario", "fecha"))) > 1:
            cat = CAT_CONFLICTO
        elif len({f["sku"] for f in filas}) > 1:
            cat = CAT_LINEAS
        elif len(firma(("sku", "precio", "estado_venta", "estado_pago"))) == 1:
            cat = CAT_IDENTICA
        else:
            cat = CAT_REESCRITA
        c = cats[cat]
        if cat == CAT_CONFLICTO:
            dif = {k: [f[k] for f in filas] for k in ("canal", "usuario", "fecha", "sku", "precio", "estado_venta", "estado_pago") if len({f[k] for f in filas}) > 1}
            conflictos.append({"orden": orden, "filas": [f["fila"] for f in filas], "difieren": dif})
        c["grupos"] += 1
        c["filas_extra"] += len(filas) - 1
        if len(c["ejemplos"]) < 3:
            c["ejemplos"].append({"orden": orden, "filas": [f["fila"] for f in filas][:6]})
    return {"grupos": len(grupos), "filas_extra": sum(len(v) - 1 for v in grupos.values()), "categorias": cats, "conflictos": conflictos[:100], "propuesta": PROPUESTA_REPETIDAS}


def duplicadas_identicas(filas: list[dict]) -> dict[int, int]:
    """{n.º de fila: n.º de la fila PRINCIPAL} para las filas «idénticas» (mismo Numero Orden y mismos canal, cuenta, fecha, SKU, precio y estados). La principal es la primera; ella no figura en el dict."""
    grupos: dict[str, list[dict]] = {}
    for f in filas:
        grupos.setdefault(f["orden"], []).append(f)
    out: dict[int, int] = {}
    campos = ("canal", "usuario", "fecha_venta", "sku", "precio", "estado_venta", "estado_pago")
    for fs in grupos.values():
        if len(fs) > 1 and len({tuple(f.get(c) for c in campos) for f in fs}) == 1:
            fs = sorted(fs, key=lambda f: f["fila"])
            for f in fs[1:]:
                out[f["fila"]] = fs[0]["fila"]
    return out


def aplicar_duplicadas(updates: list[tuple[int, dict]], dup: dict[int, int]) -> list[tuple[int, dict]]:
    """Fila duplicada: Estado, Id y fecha igual que el grupo, los TRES montos vacíos y «Fila duplicada de» = fila principal. Nada se borra."""
    out = []
    for fila, v in updates:
        if fila in dup:
            v = {**v, C_LIB: "", C_PEND: "", C_DEV: "", C_DUP: dup[fila]}
        out.append((fila, v))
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
def _dias_desde_verif(f: dict, hoy: date) -> int | None:
    v = parse_verif(f.get("verif"))
    return (hoy - v).days if v else None


def toca_rechequear_no_acred(f: dict, hoy: date) -> bool:
    """«No acreditado»: si la liberación prevista (Fecha de acreditacion) es FUTURA solo se re-consulta con ≥ DIAS_RECHEQUEO_FUTURO días desde la última verificación; con la fecha ya llegada, sin fecha o sin verificación previa, siempre."""
    prevista = f.get("fecha_acred")
    if prevista is None or prevista <= hoy:
        return True
    d = _dias_desde_verif(f, hoy)
    return d is None or d >= DIAS_RECHEQUEO_FUTURO


def toca_rechequear_acreditado(f: dict, hoy: date) -> bool:
    if DIAS_RECHEQUEO_ACREDITADO <= 0:
        return True
    d = _dias_desde_verif(f, hoy)
    return d is None or d >= DIAS_RECHEQUEO_ACREDITADO


def planificar(filas: list[dict], hoy: date) -> dict:
    """Qué hacer con cada fila. Orden de las que llaman a MP (el tope diario se gasta en este orden):
    1) filas SIN estado (primera pasada, las más recientes primero);
    2) rechequeos con lo que sobre: Parcial / Sin pago aprobado / Devuelto (últimos 30 días), que siempre se consultan →
       «No acreditado» que toca (liberación ya llegada, sin fecha, o ≥ DIAS_RECHEQUEO_FUTURO días sin verificar) → Acreditado de los últimos 30 días (según DIAS_RECHEQUEO_ACREDITADO)."""
    no_aplica, nuevos, finales, sin_canal, no_vinc, mp_ext = [], [], 0, [], [], 0
    siempre, no_acred, no_acred_omitidas, acred, acred_omitidas, pendientes_todas, reclamos_todos = [], [], [], [], [], [], []
    for f in filas:
        if not f["canal"]:
            sin_canal.append(f)          # sin canal no se sabe si es de ML: NO se marca «No aplica» (podría ser una venta de ML real)
            continue
        if es_mp_externo(f["canal"]):                        # pagos de la cuenta nueva para que Future Graphics (mayorista) facture en blanco: NO son ventas del ERP (decisión de Maxx, 29/12/2026): se IGNORAN, no se consulta ni se escribe nada (tampoco «No aplica»)
            mp_ext += 1
            continue
        if not es_ml(f["canal"]):
            if f["estado"] != NO_APLICA:                     # no es una venta de ML: queda «No aplica», no se consulta
                no_aplica.append(f)
            continue
        if es_no_vinculada(f["usuario"]):                    # ML de una cuenta no conectada: no se consulta ni se cambia su estado
            no_vinc.append(f)
            continue
        if not f["estado"]:
            nuevos.append(f)
        elif f["estado"] in (NO_ACRED, PARCIAL, SIN_PAGO):
            pendientes_todas.append(f)
            if f["estado"] != NO_ACRED:
                siempre.append(f)
            elif toca_rechequear_no_acred(f, hoy):
                no_acred.append(f)
            else:
                no_acred_omitidas.append(f)
        elif f["estado"] in FINALES_DEF:
            ref = f["fecha_acred"] or f["fecha_venta"]
            if ref and (hoy - ref).days <= DIAS_RECHEQUEO:
                reclamos_todos.append(f)
                if f["estado"] == DEVUELTO:
                    siempre.append(f)
                elif toca_rechequear_acreditado(f, hoy):
                    acred.append(f)
                else:
                    acred_omitidas.append(f)
            else:
                finales += 1
        else:
            nuevos.append(f)             # estado raro/escrito a mano: se vuelve a calcular
    hoy_verificadas = 0
    if SALTAR_VERIFICADAS_HOY:
        for lst in (siempre, no_acred, acred):
            ya = [f for f in lst if parse_verif(f.get("verif")) == hoy]
            hoy_verificadas += len(ya)
            no_acred_omitidas += ya
            lst[:] = [f for f in lst if parse_verif(f.get("verif")) != hoy]
    por_verif = lambda f: f["verif"] or ""  # noqa: E731 -- la verificación más vieja primero
    nuevos.sort(key=lambda f: f["fecha_venta"] or date.min, reverse=True)
    for lst in (siempre, no_acred, acred):
        lst.sort(key=por_verif)
    rechequeos = siempre + no_acred + acred
    return {"sin_canal": sin_canal, "no_vinculadas": no_vinc, "mp_externas": mp_ext, "no_aplica": no_aplica, "pendientes": pendientes_todas, "nuevos": nuevos, "reclamos": reclamos_todos,
            "finales_omitidas": finales, "rechequeos": rechequeos, "rechequeos_omitidos": no_acred_omitidas + acred_omitidas, "no_acred_omitidas": len(no_acred_omitidas),
            "acreditado_omitidas": len(acred_omitidas), "verificadas_hoy_omitidas": hoy_verificadas, "orden": nuevos + rechequeos}


def elegir_muestra(plan: dict, n: int = MUESTRA, hoy: date | None = None) -> list[dict]:
    """20 filas de ejemplo para validar a mano. Solo se puede validar la cuenta MT contra MP: ~3/4 son MT (de distintas edades) y el resto de IT/desconocida."""
    hoy = hoy or date.today()
    por: dict[tuple, list] = {}
    for f in plan["orden"]:
        edad = (hoy - f["fecha_venta"]).days if f["fecha_venta"] else 999
        por.setdefault((cuenta_de(f["usuario"]) or "?", 0 if edad <= 7 else 1 if edad <= 45 else 2), []).append(f)

    def tomar(claves, cuanto):
        out, i = [], 0
        while len(out) < cuanto and any(por[k] for k in claves):
            k = claves[i % len(claves)]
            if por[k]:
                out.append(por[k].pop(0))
            i += 1
        return out
    mt = sorted(k for k in por if k[0] == "MT")
    resto = sorted(k for k in por if k[0] != "MT")
    out = tomar(mt, (n * 3) // 4) if mt else []
    out += tomar(resto, n - len(out)) if resto else []
    if len(out) < n and mt:
        out += tomar(mt, n - len(out))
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


CAMPOS_COSTO_ENVIO = ("shippingCost",)


def ecom_costos_envio(cliente, dias: set[date]) -> tuple[dict, dict]:
    """{customOrderId: costo de envío} según Ecom (campo `shippingCost` de la orden), pedido APARTE de los pagos y campo por campo: si Ecom no lo tiene devuelve vacío y lo informa; nunca rompe la corrida."""
    info: dict = {}
    if not dias:
        return {}, info
    a0, b0 = _rango(min(dias), min(dias))
    campos = []
    for c in CAMPOS_COSTO_ENVIO:
        try:
            cliente.graphql(_Q_PAGOS.replace("payments { ownerId }", c), {"page": 1, "start": a0, "end": b0, "tab": "closed"})
            campos.append(c)
        except Exception as e:  # noqa: BLE001
            info[c] = f"no disponible: {type(e).__name__}: {str(e)[:80]}"
    if not campos:
        return {}, info
    q = _Q_PAGOS.replace("payments { ownerId }", " ".join(campos))
    out: dict = {}
    for a, b in tramos_de(dias):
        ini, fin = _rango(a, b)
        try:
            for tab in TABS:
                for pagina in range(1, MAX_PAGINAS_ECOM + 1):
                    f = (cliente.graphql(q, {"page": pagina, "start": ini, "end": fin, "tab": tab}).get("orders") or {}).get("find") or {}
                    lote = f.get("data") or []
                    if not lote:
                        break
                    for o in lote:
                        for c in campos:
                            v = _num(o.get(c))
                            if v:
                                out[norm_orden(o.get("customOrderId"))] = v
                                break
                    pc = (f.get("pageInfo") or {}).get("pageCount")
                    if pc and pagina >= int(pc):
                        break
        except Exception as e:  # noqa: BLE001
            info[f"{a}→{b}"] = f"{type(e).__name__}: {str(e)[:80]}"
    return out, info


_Q_MONTOS = _Q_PAGOS.replace("payments { ownerId }", "payments { ownerId netReceivedAmount retenciones }")


def _corto(v, n: int = 300):
    t = v if isinstance(v, (int, float)) or v is None else str(v)
    return t if not isinstance(t, str) or len(t) <= n else t[:n] + "…"


def ecom_montos(cliente, dias: set[date]) -> dict:
    """{ownerId (id de pago de MP): {netReceivedAmount, retenciones}} según Ecom, para comparar con MP en la PRUEBA. Si Ecom no los da, queda vacío (no rompe nada)."""
    out: dict = {}
    for a, b in tramos_de(dias):
        ini, fin = _rango(a, b)
        try:
            for tab in TABS:
                for pagina in range(1, MAX_PAGINAS_ECOM + 1):
                    f = (cliente.graphql(_Q_MONTOS, {"page": pagina, "start": ini, "end": fin, "tab": tab}).get("orders") or {}).get("find") or {}
                    lote = f.get("data") or []
                    if not lote:
                        break
                    for o in lote:
                        for p in o.get("payments") or []:
                            if p and p.get("ownerId"):
                                out[str(p["ownerId"]).strip()] = {"netReceivedAmount": _corto(p.get("netReceivedAmount")), "retenciones": _corto(p.get("retenciones"))}
                    pc = (f.get("pageInfo") or {}).get("pageCount")
                    if pc and pagina >= int(pc):
                        break
        except Exception:  # noqa: BLE001
            continue
    return out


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
    """Lo que se escribe en la fila: ids de los pagos de la VENTA (sin el de envío) y los tres montos."""
    f = lambda k: c[k] if c[k] is not None else ""  # noqa: E731
    return {C_ID: ", ".join(c.get("ids_venta") or ids), C_ESTADO: c["estado"], C_FECHA: c["fecha"].isoformat() if c["fecha"] else "", C_LIB: f("liberado"), C_PEND: f("pendiente"), C_DEV: f("devuelto"),
            C_VERIF: ahora.astimezone(_AR).strftime("%Y-%m-%d %H:%M")}


def procesar(filas: list[dict], cliente_ecom, mp: ClienteMP, ahora: datetime, progreso: Callable[[str], None] = lambda t: None, con_montos: bool = False,
             volcar: Callable[[list], int] | None = None, cada: int | None = None, avance: Callable[[dict], None] = lambda d: None) -> dict:
    """Resuelve las filas (ya elegidas y ordenadas). Devuelve los valores a escribir y el detalle; una fila que falla NO produce valores.
    `volcar(lote)` (si se pasa) escribe cada `cada` filas resueltas y lo que quede al terminar o ante un corte; devuelve cuántas escribió. `avance` recibe el progreso (consultadas / total / escritas)."""
    out = {"updates": [], "detalle": [], "fallas": {}, "sin_pago_en_ecom": [], "pendientes_por_tope": 0, "corte_429": False, "ecom": {}, "ecom_fallos": {}, "envios_excluidos": [], "costo_envio_info": {}, "costo_envio_ordenes": 0}
    sin_ids = [f for f in filas if not f["ids"]]
    por_orden: dict[str, list[str]] = {}
    avance({"fase": "ecom", "consultadas": 0, "total": len(filas), "escritas": 0})
    if sin_ids:
        medir: dict = {}
        por_orden, out["ecom_fallos"] = ecom_pagos(cliente_ecom, {f["fecha_venta"] for f in sin_ids if f["fecha_venta"]}, progreso, medir)
        out["ecom"] = medir
    montos: dict = {}
    if con_montos:
        montos = ecom_montos(cliente_ecom, {f["fecha_venta"] for f in filas if f["fecha_venta"]})
    costos, out["costo_envio_info"] = ecom_costos_envio(cliente_ecom, {f["fecha_venta"] for f in filas if f["fecha_venta"]})
    out["costo_envio_ordenes"] = len(costos)
    cache: dict = {}
    cada = cada or LOTE_CORRIDA
    ctl = {"volcadas": 0, "escritas": 0, "fallo_volcar": False}

    def _volcar(todo: bool = False):
        """Escribe lo resuelto que todavía no se escribió (de a `cada`, o todo lo que quede)."""
        if volcar is None or ctl["fallo_volcar"]:
            return
        pend = out["updates"][ctl["volcadas"]:]
        while pend and (todo or len(pend) >= cada):
            lote = pend[:cada] if not todo else pend
            try:
                ctl["escritas"] += volcar(lote)
            except Exception:
                ctl["fallo_volcar"] = True
                raise
            ctl["volcadas"] += len(lote)
            pend = out["updates"][ctl["volcadas"]:]
            if todo:
                break

    avance({"fase": "mp", "consultadas": 0, "total": len(filas), "escritas": 0})
    try:
        _recorrer(filas, out, por_orden, costos, cache, mp, ahora, con_montos, montos, _volcar, avance, ctl)
    finally:
        if volcar is not None and not ctl["fallo_volcar"]:
            _volcar(todo=True)                       # también ante un corte inesperado: lo ya resuelto queda escrito
            avance({"fase": "mp", "consultadas": len(filas) - out["pendientes_por_tope"] if filas else 0, "total": len(filas), "escritas": ctl["escritas"], "terminada": True})
    out["escritas_durante_la_corrida"] = ctl["escritas"]
    return out


def _recorrer(filas, out, por_orden, costos, cache, mp, ahora, con_montos, montos, _volcar, avance, ctl) -> None:
    for k, f in enumerate(filas):
        avance({"fase": "mp", "consultadas": k, "total": len(filas), "escritas": ctl["escritas"]})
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
                pagos.append({**clasificar_pago(j, j.get("_cuenta") or base["cuenta"], None, costos.get(f["orden"])), "id": pid, "cuenta_mp": j.get("_cuenta")})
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
        out["envios_excluidos"] += [{"orden": f["orden"], **e} for e in c["envio"]]
        v = _valores(c, ids, ahora)
        out["updates"].append((f["fila"], v))
        _volcar()                                   # cada LOTE_CORRIDA filas resueltas se escribe en el Sheet
        out["detalle"].append({**base, "resultado": c["estado"], "estado_anterior": f["estado"] or None, "valores": v,
                               "neto_mp_api": c["neto_api"], "neto_liberado": c["liberado"], "neto_pendiente": c["pendiente"], "monto_devuelto": c["devuelto"], "pagos_de_envio_excluidos": c["envio"], "costo_envio_ecom": costos.get(f["orden"]), "reembolso_parcial_no_validado": c["reembolso_parcial_no_validado"],
                               "pagos": [{"id": p["id"], "cuenta_mp": p["cuenta_mp"], "status": p["status"], "status_detail": p["status_detail"], "money_release_status": p["money_release_status"],
                                          "money_release_date": p["fecha"].isoformat() if p["fecha"] else None, "net_received_amount": p["neto_api"], "liberado": p["liberado"], "pendiente": p["pendiente"],
                                          "devuelto": p["devuelto"], "es_envio": p["es_envio"], "senal_envio": p["senal_envio"], "reembolso_parcial_no_validado": p["reembolso_parcial_no_validado"], "desglose": p["desglose"], "reembolsado": p["reembolsado"], "contracargo": p["contracargo"],
                                          **({"ecom": montos.get(p["id"])} if con_montos else {})} for p in pagos]})


CAT_REEMB_PARCIAL = "Reembolso parcial (proporción NO validada)"
CATEGORIAS_ESPECIALES = ("Parcial", "Devuelto o retenido por reclamo", "Reembolso", CAT_REEMB_PARCIAL, "Contracargo", "Mediación")
BUSQUEDA_TOPE = int(os.getenv("MP_ACRED_BUSQUEDA_TOPE", "400"))
_PISTA = re.compile(r"cancel|devol|reembols|reclam|contracarg|mediac|disput", re.I)


def categorias_de(d: dict) -> set[str]:
    c = set()
    if d.get("resultado") == PARCIAL:
        c.add("Parcial")
    if d.get("resultado") == DEVUELTO:
        c.add("Devuelto o retenido por reclamo")
    for p in d.get("pagos", []):
        if (p.get("reembolsado") or 0) > 0 or p.get("status") == "refunded":
            c.add("Reembolso")
        if p.get("reembolso_parcial_no_validado"):
            c.add(CAT_REEMB_PARCIAL)
        if p.get("contracargo"):
            c.add("Contracargo")
        if p.get("status") == "in_mediation":
            c.add("Mediación")
    return c


def buscar_casos(plan: dict, vistas: list[dict], excluir: set, cliente_ecom, mp: ClienteMP, ahora: datetime, tope: int = BUSQUEDA_TOPE, por_caso: int = 5, lote: int = 25,
                 progreso: Callable[[str], None] = lambda t: None) -> tuple[dict, dict]:
    """Hasta `por_caso` filas de cada caso especial (Parcial, Devuelto/retenido, Reembolso, Contracargo, Mediación). Primero lo que ya salió en la muestra; si falta alguno se busca MÁS ALLÁ
    de las 20 filas, con un tope propio de consultas a MP, MT primero (la única cuenta que se puede validar), con prioridad a las filas cuyo EstadoVenta/EstadoPago sugiere cancelación/devolución."""
    casos: dict[str, list] = {c: [] for c in CATEGORIAS_ESPECIALES}

    def anotar(d):
        for c in categorias_de(d):
            if len(casos[c]) < por_caso:
                casos[c].append({k: d.get(k) for k in ("fila", "orden", "cuenta", "resultado", "valores", "neto_mp_api", "neto_liberado", "neto_pendiente", "monto_devuelto", "pagos_de_envio_excluidos", "costo_envio_ecom", "pagos")})
    for d in vistas:
        anotar(d)
    pend = [f for f in plan["orden"] if f["fila"] not in excluir]
    rank = {"MT": 0, None: 1, "IT": 2}
    pend.sort(key=lambda f: (rank.get(cuenta_de(f["usuario"]), 1), 0 if _PISTA.search(f"{f.get('estado_venta', '')} {f.get('estado_pago', '')}") else 1, -(f["fecha_venta"] or date.min).toordinal()))
    mp2 = ClienteMP(mp.get, tope=tope, pausa=mp.pausa, dormir=mp.dormir)
    exploradas, corte = 0, False
    for i in range(0, len(pend), lote):
        if all(len(v) >= por_caso for v in casos.values()) or mp2.agotado():
            break
        r = procesar(pend[i:i + lote], cliente_ecom, mp2, ahora, con_montos=False)
        exploradas += len(pend[i:i + lote]) - r["pendientes_por_tope"]
        for d in r["detalle"]:
            anotar(d)
        progreso(f"Casos especiales: {exploradas} filas más exploradas, {mp2.llamadas} consultas")
        if r["corte_429"]:
            corte = True
            break
    return casos, {"filas_exploradas_mas_alla_de_la_muestra": exploradas, "llamadas_mp": mp2.llamadas, "tope": tope, "corte_429": corte,
                   "completos": [c for c, v in casos.items() if len(v) >= por_caso], "con_algun_caso": [c for c, v in casos.items() if v], "sin_ningun_caso": [c for c, v in casos.items() if not v]}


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
    out["aclaracion"] = "Cuenta SOLO las filas nuevas (sin estado). Los rechequeos van después en el tope, con lo que sobre; no restan de esta estimación."
    out["nota"] = ("Con GET por pago la primera pasada son ~1 consulta por pago. /v1/payments/search por rango de fechas traería hasta 1000 pagos por consulta (decenas de consultas en total), pero "
                   "necesita validar el paginado, el campo de fecha y si incluye reembolsos con el reporte de Liberaciones: se propone después de validar la PRUEBA.")
    return out


def resumen_corrida(plan: dict, elegidas: list[dict], r: dict) -> dict:
    """«nuevas: X · rechequeos: Y · pendientes por tope: Z» de ESTA corrida. Consultadas = las que llegaron a pedirse a MP (las del final de la lista que no entraron en el tope quedan pendientes); no cambia ningún monto ni estado."""
    nuevas = {f["fila"] for f in plan["nuevos"]}
    rech = {f["fila"] for f in plan["rechequeos"]}
    intentadas = elegidas[:len(elegidas) - r["pendientes_por_tope"]] if r["pendientes_por_tope"] else elegidas
    n_int = sum(1 for f in intentadas if f["fila"] in nuevas)
    r_int = sum(1 for f in intentadas if f["fila"] in rech)
    resueltas = [fila for fila, _ in r["updates"]]
    n_res = sum(1 for x in resueltas if x in nuevas)
    r_res = sum(1 for x in resueltas if x in rech)
    pend_n, pend_r = len(plan["nuevos"]) - n_int, len(plan["rechequeos"]) - r_int
    return {"nuevas_consultadas": n_int, "nuevas_resueltas": n_res, "rechequeos_consultados": r_int, "rechequeos_resueltos": r_res,
            "pendientes_por_tope": pend_n + pend_r, "nuevas_pendientes_por_tope": pend_n, "rechequeos_pendientes_por_tope": pend_r,
            "rechequeos_omitidos_por_regla": len(plan["rechequeos_omitidos"]),
            "texto": f"nuevas: {n_int} · rechequeos: {r_int} · pendientes por tope: {pend_n + pend_r}"}


def correr(hoja, cliente_ecom, mp: ClienteMP, escribir: bool, prueba: bool, ahora: datetime | None = None, progreso: Callable[[str], None] = lambda t: None,
           avance: Callable[[dict], None] = lambda d: None) -> dict:
    ahora = ahora or datetime.now(timezone.utc)
    hoy = ahora.astimezone(_AR).date()
    filas = leer_filas(hoja)
    plan = planificar(filas, hoy)
    ml = [f for f in filas if es_ml(f["canal"])]
    res: dict = {"modo": "PRUEBA" if prueba else ("ESCRITURA" if escribir else "SIN ESCRIBIR"), "filas_en_hoja": len(filas), "filas_de_ml": len(ml),
                 "plan": {"no_aplica_por_escribir": len(plan["no_aplica"]), "sin_estado": len(plan["nuevos"]), "no_acreditado_o_parcial": len(plan["pendientes"]), "rechequeos_a_consultar": len(plan["rechequeos"]), "rechequeos_omitidos_por_regla": len(plan["rechequeos_omitidos"]),
                          "acreditado_ultimos_30_dias": len(plan["reclamos"]), "finales_omitidas": plan["finales_omitidas"], "sin_canal_sin_tocar": len(plan["sin_canal"]),
                          "cuenta_no_vinculada_sin_tocar": len(plan["no_vinculadas"]), "mp_external_reference_no_aplica": plan["mp_externas"]}}
    if prueba:
        elegidas = elegir_muestra(plan, hoy=hoy)
    else:
        elegidas, calls = [], 0
        for f in plan["orden"]:
            if calls >= mp.tope:
                break
            elegidas.append(f)
            calls += max(len(f["ids"]), 1)
    progreso(f"{len(elegidas)} filas a consultar ({res['modo']})")
    dup = duplicadas_identicas(filas)
    volcar, escrito_previo = None, 0
    if escribir and not prueba:
        # Escritura por lotes DURANTE la corrida: las «No aplica» (no necesitan MP) y los encabezados primero; después, cada LOTE_CORRIDA filas resueltas.
        res["columnas_agregadas"] = asegurar_columnas(hoja)
        marca = ahora.astimezone(_AR).strftime("%Y-%m-%d %H:%M")
        escrito_previo = escribir_columnas(hoja, [(f["fila"], {C_ESTADO: NO_APLICA, C_VERIF: marca}) for f in plan["no_aplica"]])
        volcar = lambda lote: escribir_columnas(hoja, aplicar_duplicadas(list(lote), dup))  # noqa: E731
    r = procesar(elegidas, cliente_ecom, mp, ahora, progreso, con_montos=prueba, volcar=volcar, avance=avance)
    res["duplicadas_identicas"] = {"filas": len(dup), "en_esta_corrida": sum(1 for f, _ in r["updates"] if f in dup)}
    res.update(consultadas=len(elegidas), con_resultado=len(r["updates"]), llamadas_mp=mp.llamadas, llamadas_ecom=(r["ecom"] or {}).get("paginas", 0), fallas=r["fallas"],
               sin_pago_en_ecom=len(r["sin_pago_en_ecom"]), pendientes_por_tope=r["pendientes_por_tope"], corte_429=r["corte_429"], ecom_fallos=r["ecom_fallos"])
    res["resumen_corrida"] = resumen_corrida(plan, elegidas, r)
    res["pendientes_por_tope"] = res["resumen_corrida"]["pendientes_por_tope"]
    res["pagos_de_envio_excluidos"] = {"cantidad": len(r["envios_excluidos"]), "ordenes_afectadas": len({e["orden"] for e in r["envios_excluidos"]}), "ejemplos": r["envios_excluidos"][:10]}
    res["costo_de_envio_ecom"] = {"ordenes_con_costo": r["costo_envio_ordenes"], "campos_no_disponibles": r["costo_envio_info"]}
    pm = len([d for d in r["detalle"] if d.get("pagos")]) or 0
    res["pagos_de_envio_excluidos"]["estimacion_hoja"] = (
        {"filas_con_envio_en_la_muestra": len({e["orden"] for e in r["envios_excluidos"]}), "filas_resueltas_en_la_muestra": pm,
         "estimado_filas_de_ml_con_pago_de_envio": round(len({e["orden"] for e in r["envios_excluidos"]}) / pm * len(ml)) if pm else None,
         "aviso": "Extrapolación de la muestra (no es un conteo): la muestra no es aleatoria, es 3/4 de la cuenta MT."} if pm else {"aviso": "sin filas resueltas: no hay estimación"})
    res["por_estado"] = {}
    for _, v in r["updates"]:
        res["por_estado"][v[C_ESTADO]] = res["por_estado"].get(v[C_ESTADO], 0) + 1
    pagos_proc = sum(len(d.get("pagos", [])) for d in r["detalle"])
    nuevas_filas = {f["fila"] for f in plan["nuevos"]}
    det_nuevas = [d for d in r["detalle"] if d.get("pagos") and d.get("fila") in nuevas_filas]
    res["estimacion_primera_vez"] = estimar_primera_vez(plan, r["ecom"], mp, len(det_nuevas) or len([d for d in r["detalle"] if d.get("pagos")]),
                                                        sum(len(d.get("pagos", [])) for d in det_nuevas) or pagos_proc)
    if prueba:
        res["muestra"] = r["detalle"]
        try:
            res["casos_especiales"], res["busqueda_casos"] = buscar_casos(plan, r["detalle"], {f["fila"] for f in elegidas}, cliente_ecom, mp, ahora, progreso=progreso)
        except Exception as e:  # noqa: BLE001 -- la búsqueda de casos no tira abajo la PRUEBA
            res["casos_especiales"], res["busqueda_casos"] = {}, {"error": f"{type(e).__name__}: {str(e)[:120]}"}
        res["escrito"] = 0
        res["aviso"] = "PRUEBA: no se escribió nada (ni encabezados). Validá estas filas contra el reporte de Liberaciones de MP antes de activar la escritura."
    elif escribir:
        res["escrito"] = escrito_previo + r["escritas_durante_la_corrida"]
        res["escrito_en_lotes_durante_la_corrida"] = r["escritas_durante_la_corrida"]
        res["detalle_corto"] = r["detalle"][:50]
    else:
        res["escrito"] = 0
        res["aviso"] = "Escritura apagada (MP_ACRED_ESCRITURA): se calculó pero no se escribió."
        res["detalle_corto"] = r["detalle"][:50]
    return res


def probar_orden(hoja, cliente_ecom, mp: ClienteMP, numero: str, fecha: str | None = None, usuario: str | None = None, ahora: datetime | None = None) -> dict:
    """Un Numero Orden puntual: sus pagos (Ecom → MP) y lo que se escribiría. No escribe nada. Si la orden no está en la hoja y se pasa la fecha de venta, se prueba igual."""
    ahora = ahora or datetime.now(timezone.utc)
    n = norm_orden(numero)
    filas = [f for f in leer_filas(hoja) if f["orden"] == n]
    if not filas and fecha and parse_fecha(fecha):
        filas = [{"fila": None, "orden": n, "canal": "Mercadolibre (manual)", "usuario": usuario or "", "fecha_venta": parse_fecha(fecha), "ids": [], "estado": "", "fecha_acred": None, "verif": "",
                  "estado_venta": "", "estado_pago": ""}]
    nv = [f for f in filas if es_ml(f["canal"]) and es_no_vinculada(f["usuario"])]
    if filas and len(nv) == len(filas):
        return {"encontrada": True, "orden": n, "filas_en_hoja": [f["fila"] for f in filas], "resultado": [], "se_escribiria": [], "cuenta_no_vinculada": True,
                "aviso": f"«{filas[0]['usuario']}» es una cuenta de ML que todavía no está vinculada al ERP: no se consulta con los tokens de IT/MT ni se cambia el estado."}
    if not filas:
        return {"encontrada": False, "aviso": f"El Numero Orden {n} no está en la hoja (se busca EXACTO). Pasá también la fecha de venta (AAAA-MM-DD) para probarlo igual."}
    r = procesar([{**f, "ids": []} for f in filas], cliente_ecom, mp, ahora, con_montos=True)          # ids vacíos: se piden de nuevo a Ecom (pagos reales, no lo guardado)
    return {"encontrada": True, "orden": n, "filas_en_hoja": [f["fila"] for f in filas], "resultado": r["detalle"], "se_escribiria": [v for _, v in r["updates"]], "fallas": r["fallas"],
            "sin_pago_en_ecom": r["sin_pago_en_ecom"], "ecom_fallos": r["ecom_fallos"], "llamadas_mp": mp.llamadas}


def explicar_diferencia(esperado: float, pagos: list[dict]) -> dict:
    """Compara la suma de net_received_amount (API) con lo que MP realmente depositó («Total recibido» de Actividad) y dice qué componente explica la diferencia."""
    venta = [p for p in pagos if not p.get("es_envio")] or pagos
    todos = round(sum(p["neto_api"] for p in pagos if p.get("neto_api") is not None), 2)
    neto_api = round(sum(p["neto_api"] for p in venta if p.get("neto_api") is not None), 2)
    out = {"total_recibido_esperado": esperado, "suma_net_received_amount_api": neto_api, "suma_con_pagos_de_envio": todos,
           "pagos_de_envio_excluidos": [{"id": p["id"], "neto_api": p["neto_api"], "senal": p.get("senal_envio")} for p in pagos if p not in venta],
           "coincide_la_api": abs(neto_api - esperado) <= 0.05, "coincide_con_todos_los_pagos": abs(todos - esperado) <= 0.05}
    if not out["coincide_la_api"]:
        sobra = round(neto_api - esperado, 2)
        comp: list[tuple[str, float]] = []
        for p in venta:
            d = p["desglose"]
            i = p["id"]
            if d.get("taxes_amount"):
                comp.append((f"taxes_amount (pago {i})", d["taxes_amount"]))
            comp += [(f"taxes[{t['tipo']}] (pago {i})", t["monto"]) for t in d["taxes"] if t["monto"]]
            comp += [(f"charges_details[{c['nombre'] or c['tipo']}] (pago {i})", c["monto"]) for c in d["charges_details"] if c["monto"]]
            comp += [(f"fee_details[{f['tipo']}] (pago {i})", f["monto"]) for f in d["fee_details"] if f["monto"]]
            if d.get("shipping_amount"):
                comp.append((f"shipping_amount (pago {i})", d["shipping_amount"]))
        tot_taxes = round(sum(p["desglose"]["taxes_amount"] or sum(t["monto"] or 0 for t in p["desglose"]["taxes"]) for p in pagos), 2)
        if tot_taxes:
            comp.append(("suma de taxes de todos los pagos", tot_taxes))
        out["diferencia_api_menos_esperado"] = sobra
        out["componentes_disponibles"] = [{"componente": n, "monto": m} for n, m in comp]
        out["explica_la_diferencia"] = [n for n, m in comp if abs(m - sobra) <= 0.05] + [f"{a} + {b}" for k, (a, ma) in enumerate(comp) for b, mb in comp[k + 1:] if abs(ma + mb - sobra) <= 0.05][:5]
        out["conclusion"] = ("net_received_amount NO coincide con el depósito: la diferencia la explica " + " | ".join(out["explica_la_diferencia"]) if out["explica_la_diferencia"]
                             else f"net_received_amount NO coincide (sobra {sobra}) y ningún componente de la API la explica: la diferencia hay que buscarla en otra fuente (p. ej. impuesto a créditos y débitos, que MP puede no informar en el pago).")
    else:
        out["conclusion"] = "La suma de net_received_amount coincide con el depósito."
    return out


def probar_pack(pack: str, ml_get, mp: ClienteMP, esperado: float | None = None, cuentas=("MT", "IT")) -> dict:
    """Un pack de ML (el de la pantalla de Ventas): órdenes → pagos → MP, con desglose por pago, la suma de net_received_amount y, si se pasa el «Total recibido» de Actividad, qué falta. Solo lectura."""
    res: dict = {"pack": str(pack), "pasos": []}
    cache: dict = {}
    for cu in cuentas:
        try:
            d = ml_get(f"https://api.mercadolibre.com/packs/{pack}", cu) or {}
        except Exception as e:  # noqa: BLE001
            res["pasos"].append({"paso": f"GET /packs ({cu})", "resultado": type(e).__name__})
            continue
        ordenes = [str(o.get("id")) for o in d.get("orders") or [] if o.get("id")]
        res["pasos"].append({"paso": f"GET /packs ({cu})", "resultado": f"ok, {len(ordenes)} orden(es)"})
        pids = []
        for oid in ordenes:
            try:
                od = ml_get(f"https://api.mercadolibre.com/orders/{oid}", cu) or {}
                pids += [str(p["id"]) for p in od.get("payments") or [] if p.get("id")]
            except Exception as e:  # noqa: BLE001
                res["pasos"].append({"paso": f"GET /orders/{oid} ({cu})", "resultado": type(e).__name__})
        pagos = []
        for pid in dict.fromkeys(pids):
            est, j, mot = consultar_pago(mp, pid, cu, cache)
            if est == "ok":
                pagos.append({**clasificar_pago(j, cu), "id": pid})
            else:
                res["pasos"].append({"paso": f"GET /v1/payments/{pid}", "resultado": f"{est} {mot}"})
        res.update(cuenta=cu, ordenes=ordenes, pagos=[{"id": p["id"], "status": p["status"], "money_release_status": p["money_release_status"],
                                                        "money_release_date": p["fecha"].isoformat() if p["fecha"] else None, "net_received_amount": p["neto_api"],
                                                        "liberado": p["liberado"], "pendiente": p["pendiente"], "devuelto": p["devuelto"], "es_envio": p["es_envio"], "senal_envio": p["senal_envio"],
                                                        "desglose": p["desglose"]} for p in pagos])
        if esperado is not None and pagos:
            res["comparacion"] = explicar_diferencia(float(esperado), pagos)
        return res
    res["aviso"] = "No pude leer el pack en ninguna cuenta (ver pasos)."
    return res


# ───────────────────────── pago de envío: sonda y censo (solo lectura) ─────────────────────────
_NOMBRES = lambda v: [x.get("name") or x.get("type") for x in (v or []) if isinstance(x, dict)]  # noqa: E731


def identidad_pago(j: dict, cuenta: str | None = None) -> dict:
    """Qué ES un pago de MP, sin datos del pagador: tipo de operación, descripción, orden asociada, cobrador, montos, liberación y NOMBRES de cargos/impuestos y claves de metadata."""
    om = j.get("order") if isinstance(j.get("order"), dict) else {}
    td = j.get("transaction_details") if isinstance(j.get("transaction_details"), dict) else {}
    md = j.get("metadata") if isinstance(j.get("metadata"), dict) else {}
    envio, senal = es_pago_de_envio(j, cuenta)
    return {"id": j.get("id"), "cuenta": j.get("_cuenta") or cuenta, "status": j.get("status"), "status_detail": j.get("status_detail"), "operation_type": j.get("operation_type"),
            "description": j.get("description"), "reason": j.get("reason"), "payment_type_id": j.get("payment_type_id"), "payment_method_id": j.get("payment_method_id"),
            "order": {"id": om.get("id"), "type": om.get("type")}, "collector_id": j.get("collector_id"), "es_collector_la_cuenta": (
                str(j.get("collector_id")) == __import__("ml_auth").SELLERS.get(j.get("_cuenta") or cuenta or "")), "date_created": j.get("date_created"),
            "money_release_status": j.get("money_release_status"), "money_release_date": j.get("money_release_date"), "transaction_amount": j.get("transaction_amount"),
            "net_received_amount": td.get("net_received_amount"), "taxes_amount": j.get("taxes_amount"), "fee_details": _NOMBRES(j.get("fee_details")),
            "charges_details": _NOMBRES(j.get("charges_details")), "taxes": _NOMBRES(j.get("taxes")), "metadata_claves": sorted(md.keys())[:30],
            "refunds": len(j.get("refunds") or []), "claves_primer_nivel": sorted(j.keys())[:80], "detectado_como_envio": envio, "senal": senal}


def probar_pago(mp: ClienteMP, pid: str, cuenta: str | None = None) -> dict:
    est, j, mot = consultar_pago(mp, pid, cuenta, {})
    if est != "ok":
        return {"id": pid, "resultado": est, "motivo": mot}
    return {"resultado": "ok", **identidad_pago(j, j.get("_cuenta")), "como_se_clasifica": {k: v for k, v in clasificar_pago(j, j.get("_cuenta")).items() if k in ("tipo", "liberado", "pendiente", "devuelto", "es_envio", "senal_envio")}}


_CAMPOS_ECOM_PAGO = ("paymentTypeTag", "transactionAmount", "status")


def _q_censo(campos: tuple) -> str:
    return _Q_PAGOS.replace("payments { ownerId }", "payments { ownerId " + " ".join(campos) + " }")


def censo_pagos(cliente, dias: int = 60, ahora: datetime | None = None, max_paginas: int = 40) -> dict:
    """Cuántos pagos trae Ecom por orden (distribución 1/2/3+) y, si Ecom los tiene, el histograma de `paymentTypeTag`. Prueba cada campo de Ecom por separado: el que no existe se informa, no rompe."""
    hoy = (ahora or datetime.now(timezone.utc)).astimezone(_AR).date()
    ini, fin = _rango(hoy - timedelta(days=max(1, min(dias, 120))), hoy)
    campos, malos = [], {}
    for c in _CAMPOS_ECOM_PAGO:
        try:
            cliente.graphql(_q_censo((c,)).replace("$tab:ID", "$tab:ID"), {"page": 1, "start": ini, "end": fin, "tab": "closed"})
            campos.append(c)
        except Exception as e:  # noqa: BLE001
            malos[c] = f"{type(e).__name__}: {str(e)[:100]}"
    q = _q_censo(tuple(campos))
    por_cant: dict[str, int] = {}
    tags: dict[str, int] = {}
    ordenes = pagos = con_tres = 0
    ejemplos: dict[str, list] = {}
    for tab in TABS:
        for pagina in range(1, max_paginas + 1):
            f = (cliente.graphql(q, {"page": pagina, "start": ini, "end": fin, "tab": tab}).get("orders") or {}).get("find") or {}
            lote = f.get("data") or []
            if not lote:
                break
            for o in lote:
                ps = [p for p in (o.get("payments") or []) if p]
                ordenes += 1
                pagos += len(ps)
                k = str(len(ps)) if len(ps) < 3 else "3 o más"
                por_cant[k] = por_cant.get(k, 0) + 1
                if len(ps) >= 3:
                    con_tres += 1
                    if len(ejemplos.setdefault("3 o más pagos", [])) < 5:
                        ejemplos["3 o más pagos"].append(norm_orden(o.get("customOrderId")))
                for p in ps:
                    t = str(p.get("paymentTypeTag")) if "paymentTypeTag" in campos else "(campo no disponible)"
                    tags[t] = tags.get(t, 0) + 1
            pc = (f.get("pageInfo") or {}).get("pageCount")
            if pc and pagina >= int(pc):
                break
    return {"dias": dias, "ordenes": ordenes, "pagos": pagos, "ordenes_por_cantidad_de_pagos": por_cant, "ordenes_con_3_o_mas_pagos": con_tres, "paymentTypeTag": dict(sorted(tags.items(), key=lambda x: -x[1])),
            "campos_de_ecom_disponibles": campos, "campos_de_ecom_que_fallaron": malos, "ejemplos": ejemplos,
            "nota": "El censo cuenta TODAS las órdenes de Ecom del período (no solo ML) y es lo máximo que se puede ver desde Ecom: el pago de envío se confirma con «Probar pago» (MP)."}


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


def censo_corriendo() -> bool:
    """El censo del costo de envío (`ml_censo_envio`) y la acreditación no corren a la vez: comparten el Sheet y las consultas a MP."""
    try:
        import ml_censo_envio
        return ml_censo_envio.corriendo()
    except Exception:  # noqa: BLE001
        return False


def correccion_costo_cero_corriendo() -> bool:
    """La corrección de órdenes con costo 0 (`rentabilidad.correccion_costo_cero`) escribe en el mismo Sheet: no corre a la vez que la acreditación."""
    try:
        from rentabilidad import correccion_costo_cero
        return correccion_costo_cero.corriendo()
    except Exception:  # noqa: BLE001
        return False


def lanzar(prueba: bool, origen: str = "manual", hoja_fn=None, ecom_fn=None, mp_get=None, sincrono: bool = False) -> dict:
    """Una sola corrida a la vez. `prueba=True` no escribe nada. Devuelve el estado inicial; el resultado se lee con `estado()`."""
    escribir = (not prueba) and escritura_habilitada()
    with _lock:
        if _estado["corriendo"]:
            return {"status": "ya_corriendo", **estado()}
        if censo_corriendo():
            return {"status": "bloqueada_por_censo", "motivo": "Está corriendo el censo por tipo logístico del costo de envío: la acreditación no arranca mientras tanto (comparten el Sheet y las consultas a MP). Frená el censo o esperá a que termine.", **estado()}
        if correccion_costo_cero_corriendo():
            return {"status": "bloqueada_por_censo", "motivo": "Está corriendo la corrección de órdenes con costo 0: la acreditación no arranca mientras tanto (comparten las escrituras al Sheet). Frenala o esperá a que termine.", **estado()}
        _estado.update(corriendo=True, modo="PRUEBA" if prueba else ("ESCRITURA" if escribir else "SIN ESCRIBIR"), inicio=datetime.now(timezone.utc).isoformat(), log=[f"Inicio ({origen})."],
                       resultado=None, error=None, progreso=None, restaurado_de=None)

    def hilo():
        try:
            r = correr((hoja_fn or _hoja_real)(), (ecom_fn or _ecom_real)(), ClienteMP(mp_get or mp_real()), escribir, prueba, progreso=lambda t: _estado["log"].append(t),
                       avance=lambda d: _estado.__setitem__("progreso", d))
            _estado["resultado"] = r
            _estado["log"].append(f"Listo: {r.get('con_resultado')} filas resueltas, {r.get('escrito')} escritas.")
            if not prueba:
                _guardar_ultima(r, _estado["modo"], _estado["inicio"])
        except Exception as e:  # noqa: BLE001 -- el motivo sin secretos
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _estado["log"].append("Error: " + _estado["error"])
            if not prueba:
                _guardar_fallo(_estado["error"])
        finally:
            _estado["corriendo"] = False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="mp-acreditacion", daemon=True).start()
    return {"status": "started", **estado()}


# ── Persistencia del resultado de la última corrida (tabla `ml_foto`, módulo «mp_acred»): sobrevive a reinicios y deploys. Si la base no responde, no rompe nada. ──
_NO_GUARDAR = ("muestra", "casos_especiales", "busqueda_casos")      # solo de la PRUEBA; pesan y no hacen falta para el resumen


def _guardar_ultima(resultado: dict, modo: str | None, inicio: str | None) -> bool:
    try:
        import ml_foto
        from rentabilidad import db as _db
        payload = {k: v for k, v in resultado.items() if k not in _NO_GUARDAR}
        payload["_corrida"] = {"modo": modo, "inicio": inicio}
        with _db.sesion() as db:
            ml_foto.guardar_exito(db, MODULO_FOTO, CUENTA_FOTO, "", payload, "completa", 0, 0, [])
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[mp_acreditacion] no se pudo guardar el resultado de la corrida: {type(e).__name__}")
        return False


def _guardar_fallo(mensaje: str) -> None:
    try:
        import ml_foto
        from rentabilidad import db as _db
        with _db.sesion() as db:
            ml_foto.guardar_fallo(db, MODULO_FOTO, CUENTA_FOTO, "", mensaje)
    except Exception as e:  # noqa: BLE001
        print(f"[mp_acreditacion] no se pudo guardar el fallo de la corrida: {type(e).__name__}")


def _cargar_ultima() -> dict | None:
    """El resultado guardado de la última corrida real, o None (sin base, sin corridas o error)."""
    try:
        import ml_foto
        from rentabilidad import db as _db
        with _db.sesion() as db:
            f = ml_foto.leer(db, MODULO_FOTO, CUENTA_FOTO, "")
            if f is None or f.payload is None:
                return None
            return {"payload": dict(f.payload), "obtenido_en": f.obtenido_en.isoformat() + "Z" if f.obtenido_en else None}
    except Exception as e:  # noqa: BLE001
        print(f"[mp_acreditacion] no se pudo leer el resultado guardado: {type(e).__name__}")
        return None


def _restaurar_si_hace_falta() -> None:
    """Tras un reinicio `_estado` está vacío: se rellena UNA vez con el resultado guardado (modo, inicio, «por hacer», resumen), marcado como guardado."""
    if _estado["corriendo"] or _estado["resultado"] is not None or _estado.get("restaurado_de") or _estado.get("intento_restaurar"):
        return
    _estado["intento_restaurar"] = True
    g = _cargar_ultima()
    if not g:
        return
    meta = g["payload"].pop("_corrida", {}) or {}
    _estado.update(resultado=g["payload"], modo=meta.get("modo") or g["payload"].get("modo"), inicio=meta.get("inicio"), restaurado_de=g["obtenido_en"])


def estado() -> dict:
    _restaurar_si_hace_falta()
    return {"corriendo": _estado["corriendo"], "modo": _estado["modo"], "inicio": _estado["inicio"], "log": _estado["log"][-30:], "resultado": _estado["resultado"], "error": _estado["error"],
            "progreso": _estado.get("progreso"), "resultado_guardado_de": _estado.get("restaurado_de"),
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
                if ahora.date() != ultimo["dia"] and (ahora.hour, ahora.minute) >= (int(hh), int(mm)) and not _estado["corriendo"] and not censo_corriendo() and not correccion_costo_cero_corriendo():          # con el censo corriendo se espera: el día no se marca como hecho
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


def _o_409(r: dict) -> dict:
    """Si no arrancó porque corre el censo del costo de envío, el motivo llega a la pantalla (la pantalla muestra `detail`)."""
    if r.get("status") == "bloqueada_por_censo":
        raise HTTPException(status_code=409, detail=r["motivo"])
    return r


@router.post("/prueba")
async def ep_prueba(request: Request):
    """PRUEBA: 20 filas de ejemplo con lo que se escribiría; no escribe nada."""
    import ml_consulta
    ml_consulta._admin(request)
    return _o_409(await run_in_threadpool(lanzar, True))


@router.post("/ejecutar")
async def ep_ejecutar(request: Request):
    """Corrida real (escribe las 7 columnas nuevas). Exige `MP_ACRED_ESCRITURA=1` y administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    if not escritura_habilitada():
        raise HTTPException(status_code=403, detail="La escritura está apagada: definí MP_ACRED_ESCRITURA=1 en Railway después de validar la PRUEBA.")
    return _o_409(await run_in_threadpool(lanzar, False))


@router.get("/auditoria")
async def ep_auditoria(request: Request):
    """Cuántas filas de la hoja se leen y cuántas se saltean, por motivo y con ejemplos. Solo lectura."""
    import ml_consulta
    ml_consulta._admin(request)
    return await run_in_threadpool(lambda: auditar(_hoja_real()))


@router.get("/orden")
async def ep_orden(request: Request, numero: str, fecha: str | None = None, usuario: str | None = None):
    """«Probar una orden»: pagos de un Numero Orden (Ecom → MP) y lo que se escribiría. No escribe nada."""
    import ml_consulta
    ml_consulta._admin(request)
    if not re.fullmatch(r"[A-Za-z0-9-]{3,20}", numero.strip()):
        raise HTTPException(status_code=422, detail="numero: el «Numero Orden» de Ecom.")
    return await run_in_threadpool(lambda: probar_orden(_hoja_real(), _ecom_real(), ClienteMP(mp_real(), tope=60), numero, fecha, usuario))


@router.get("/pago")
async def ep_pago(request: Request, id: str, cuenta: str | None = None):
    """«Probar pago»: qué es un pago de MP (tipo de operación, descripción, orden, cobrador, montos, cargos) y cómo se clasifica. Sin datos del pagador. Solo lectura."""
    import ml_consulta
    ml_consulta._admin(request)
    if not re.fullmatch(r"\d{6,16}", id.strip()):
        raise HTTPException(status_code=422, detail="id: n.º de pago de MP (solo dígitos).")
    cu = cuenta.upper() if cuenta and cuenta.upper() in ("IT", "MT") else None
    return await run_in_threadpool(lambda: probar_pago(ClienteMP(mp_real(), tope=6), id.strip(), cu))


@router.get("/censo")
async def ep_censo(request: Request, dias: int = 60):
    """Cuántos pagos trae Ecom por orden y qué etiqueta tienen. Solo lectura."""
    import ml_consulta
    ml_consulta._admin(request)
    return await run_in_threadpool(lambda: censo_pagos(_ecom_real(), dias))


@router.get("/pack")
async def ep_pack(request: Request, pack: str, esperado: float | None = None):
    """Un pack de ML (el de Ventas): pagos de MP con desglose y, con `esperado` (el «Total recibido» de Actividad), qué componente falta. Solo lectura."""
    import ml_consulta
    ml_consulta._admin(request)
    if not re.fullmatch(r"\d{9,16}", pack.strip()):
        raise HTTPException(status_code=422, detail="pack: número de 9 a 16 dígitos.")
    from ecom_sonda import _ml_get_real
    return await run_in_threadpool(lambda: probar_pack(pack.strip(), _ml_get_real(), ClienteMP(mp_real(), tope=40), esperado))
