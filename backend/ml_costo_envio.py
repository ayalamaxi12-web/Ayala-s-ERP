"""«Costo Envio» del Historial: de dónde sale y cuánto coincide con lo real. SOLO LECTURA sobre Ecom, Mercado Pago, Mercado Libre y el Sheet (no escribe nada: ni Sheet, ni base, ni ML/MP/Ecom). Solo administrador.

Regla vigente (ver `rentabilidad/ingesta_ecom_api._costo_envio_mercadolibre`): si MP cobró un cargo `shipping` al vendedor → cargo − lo que pagó el comprador; si no cobró y es Full → 0;
si no cobró y NO es Full → `Shipping.listCost − Shipping.cost` de Ecom (ESTIMACIÓN: el listCost es de lista, no lo que ML le cobra realmente al vendedor).

`GET /ml-costo-envio/orden?numeros=` (hasta 5): por orden, Costo Envio del Sheet, `listCost`/`cost` de Ecom, pagos de MP (cuál es de envío, pagos chicos) y el costo real al vendedor según ML
  (`GET /shipments/{id}/costs`), todo comparado. `POST /ml-costo-envio/cruce`: corrida en segundo plano sobre una MUESTRA de ventas ya acreditadas: por cuenta (IT/MT) y por valor de Costo Envio,
  cuántas tienen un pago de envío en MP, cuántas coinciden en monto, cuántas tienen Costo Envio pero MP no cobró envío y cuántas al revés. `GET /ml-costo-envio/estado`: avance y resultado.
El cruce (con `con_ml=true`, por defecto desde el endpoint) agrega `por_tipo_logistico`: por cuenta y `logistic_type / mode` del envío (GET /shipments/{id}), cuántas ventas tienen Costo Envio > 0, la suma, el costo real a cargo del vendedor y la bonificación (GET /shipments/{id}/costs); y la propuesta de regla con las filas que cambiarían por cuenta (solo propuesta, no escribe).
Con tope de consultas por corrida (`MP_CENVIO_TOPE`, 800 por defecto). No devuelve tokens ni claves (ni datos del pagador).
"""
from __future__ import annotations

import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

import mp_acreditacion as MA

router = APIRouter(prefix="/ml-costo-envio", tags=["ml-costo-envio"])

TOPE_MP = int(os.getenv("MP_CENVIO_TOPE", "800"))
TOPE_ML = 60
MAX_MUESTRA, MAX_CEROS, MAX_ORDENES = 400, 100, 5
DIAS_POR_DEFECTO = 30
ESCALERA = (4491.0, 6291.0, 8091.0)
_AR = timezone(timedelta(hours=-3))
_lock = threading.Lock()
_estado: dict = {"corriendo": False, "inicio": None, "log": [], "resultado": None, "error": None}

C_COSTO, C_PRECIO, C_ENTREGA = "Costo Envio", "Precio Final", "Entrega/Envio"
TOPE_ML_CRUCE = int(os.getenv("MP_CENVIO_TOPE_ML", "450"))          # consultas a ML del cruce (3 por venta: orden, envío, costos)
_Q_ENVIO = ("query($page:Int,$start:Int!,$end:Int!,$tab:ID){ orders { find(page:$page, tab:$tab, dateRange:{field:\"MtOrder.created\", byDate:{start:$start,end:$end}}) "
            "{ pageInfo { page pageCount count } data { id customOrderId shipping { listCost cost shippingTag } payments { ownerId transactionAmount } } } } }")


# ───────────────────────── Sheet (solo lectura) ─────────────────────────
def num_es(v) -> float | None:
    """Número de una celda: acepta 6291, 6291.5, «6.291», «6.291,50», «$ 6.291,00»."""
    if isinstance(v, (int, float)):
        return float(v)
    t = re.sub(r"[^\d,.\-]", "", str(v or ""))
    if not t:
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def _col(ws, i: int, crudo: bool = True) -> list:
    """Una columna. `crudo=True` (números: Costo Envio, Precio Final) trae el valor sin formato; las de TEXTO y FECHA se leen como se ven en el Sheet, igual que el lector de acreditación:
    sin formato una fecha llega como número de serie (46000.5) y no se entiende como fecha."""
    if not crudo:
        return ws.col_values(i)
    try:
        return ws.col_values(i, value_render_option="UNFORMATTED_VALUE")
    except TypeError:
        return ws.col_values(i)


def fecha_de_celda(v) -> date | None:
    """Fecha de «FechaCreacionVenta»: texto (ISO o dd/mm/aaaa, con o sin hora) o, si llegó sin formato, el número de serie de Google Sheets (días desde 1899-12-30)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return (date(1899, 12, 30) + timedelta(days=int(v))) if 20000 < float(v) < 80000 else None
    t = str(v or "").strip()
    if re.fullmatch(r"\d{5}(\.\d+)?", t):
        return fecha_de_celda(float(t))
    return MA.parse_fecha(t)


def leer_ventas(hoja) -> list[dict]:
    """Una fila por venta de ML (cuenta IT/MT exacta o no): n.º de fila, orden, usuario, fecha, Costo Envio, Precio Final, ids de pago y estado de acreditación ya escritos."""
    cab = hoja.encabezados
    pedidas = (MA.COL_CLAVE, MA.COL_CANAL, MA.COL_USUARIO, MA.COL_FECHA_VENTA, C_COSTO, C_PRECIO, MA.C_ID, MA.C_ESTADO, C_ENTREGA)
    if MA.COL_CLAVE not in cab or C_COSTO not in cab:
        raise ValueError("La hoja no tiene «Numero Orden» o «Costo Envio».")
    numericas = (C_COSTO, C_PRECIO)
    cols = {n: (_col(hoja.ws, cab.index(n) + 1, crudo=n in numericas) if n in cab else []) for n in pedidas}
    n = max(len(v) for v in cols.values())
    g = lambda nombre, i: cols[nombre][i] if i < len(cols[nombre]) else ""  # noqa: E731
    out = []
    for i in range(1, n):
        orden = MA.norm_orden(g(MA.COL_CLAVE, i))
        if not orden or not MA.es_ml(str(g(MA.COL_CANAL, i))):
            continue
        out.append({"fila": i + 1, "orden": orden, "usuario": str(g(MA.COL_USUARIO, i)).strip(), "cuenta": MA.cuenta_de(str(g(MA.COL_USUARIO, i))), "fecha": fecha_de_celda(g(MA.COL_FECHA_VENTA, i)), "fecha_texto": str(g(MA.COL_FECHA_VENTA, i)).strip()[:25],
                    "costo": num_es(g(C_COSTO, i)) or 0.0, "precio": num_es(g(C_PRECIO, i)), "ids": [x.strip() for x in str(g(MA.C_ID, i)).split(",") if x.strip()], "estado": str(g(MA.C_ESTADO, i)).strip(), "entrega": str(g(C_ENTREGA, i)).strip()})
    return out


def _valor(c: float) -> str:
    return f"{c:.2f}".rstrip("0").rstrip(".")


def poblacion(filas: list[dict]) -> dict:
    """Conteos de TODA la hoja (sin consultar nada): por cuenta y por valor de Costo Envio, y cuántas ya tienen estado de acreditación."""
    por: dict = {}
    for f in filas:
        cu = f["cuenta"] or "otra/no vinculada"
        d = por.setdefault(cu, {"ventas_ml": 0, "con_costo_envio": 0, "valores": {}})
        d["ventas_ml"] += 1
        if f["costo"] > 0:
            d["con_costo_envio"] += 1
            v = d["valores"].setdefault(_valor(f["costo"]), {"filas": 0, "con_acreditacion": 0, "sin_acreditacion": 0})
            v["filas"] += 1
            v["con_acreditacion" if f["estado"] else "sin_acreditacion"] += 1
    por_entrega: dict = {}
    for f in filas:
        d = por_entrega.setdefault(f["cuenta"] or "otra/no vinculada", {}).setdefault(f.get("entrega") or "(sin dato)", {"filas": 0, "con_costo_envio": 0, "suma_costo_envio": 0.0, "con_costo_cero": 0, "en_la_escalera": 0})
        d["filas"] += 1
        if f["costo"] > 0:
            d["con_costo_envio"] += 1
            d["suma_costo_envio"] = round(d["suma_costo_envio"] + f["costo"], 2)
            d["en_la_escalera"] += 1 if any(abs(f["costo"] - e) < 0.01 for e in ESCALERA) else 0
        else:
            d["con_costo_cero"] += 1
    for cu, tipos in por_entrega.items():
        por_entrega[cu] = dict(sorted(tipos.items(), key=lambda x: -x[1]["filas"])[:12])
    for d in por.values():
        d["valores"] = dict(sorted(d["valores"].items(), key=lambda x: -x[1]["filas"])[:15])
    esc = [f for f in filas if f["costo"] > 0 and any(abs(f["costo"] - e) < 0.01 for e in ESCALERA)]
    tot = round(sum(f["costo"] for f in esc), 2)
    return {"por_cuenta": por, "por_entrega_del_sheet": por_entrega, "escalera_4491_6291_8091": {"filas": len(esc), "con_acreditacion": sum(1 for f in esc if f["estado"]), "sin_acreditacion": sum(1 for f in esc if not f["estado"]),
                                                           "suma_costo_envio_con_iva": tot,
                                                           "por_valor": {_valor(e): sum(1 for f in esc if abs(f["costo"] - e) < 0.01) for e in ESCALERA}}}


def elegir_muestra(filas: list[dict], n: int, ceros: int, desde: date) -> tuple[list[dict], list[dict]]:
    """Muestra repartida entre (cuenta, valor): con Costo Envio > 0 y ya acreditadas; y aparte ventas ya acreditadas con Costo Envio 0 (para el «al revés»). Las más recientes primero."""
    base = sorted([f for f in filas if f["cuenta"] and f["ids"] and f["estado"] and f["fecha"] and f["fecha"] >= desde], key=lambda f: f["fecha"], reverse=True)
    grupos: dict = {}
    for f in base:
        if f["costo"] > 0:
            grupos.setdefault((f["cuenta"], _valor(f["costo"])), []).append(f)
    con, claves, i = [], sorted(grupos), 0
    while len(con) < n and any(grupos[k] for k in claves):
        k = claves[i % len(claves)]
        if grupos[k]:
            con.append(grupos[k].pop(0))
        i += 1
    cz = {}
    for f in base:
        if f["costo"] <= 0:
            cz.setdefault(f["cuenta"], []).append(f)
    z, j = [], 0
    cl = sorted(cz)
    while len(z) < ceros and any(cz[k] for k in cl):
        k = cl[j % len(cl)]
        if cz[k]:
            z.append(cz[k].pop(0))
        j += 1
    return con, z


# ───────────────────────── Ecom ─────────────────────────
def _leer_dias_ecom(cliente, dias: set[date], ordenes: set[str], out: dict, fallos: dict, stats: dict) -> None:
    for a, b in MA.tramos_de(dias):
        ini, fin = MA._rango(a, b)
        try:
            for tab in MA.TABS:
                for pagina in range(1, MA.MAX_PAGINAS_ECOM + 1):
                    f = (cliente.graphql(_Q_ENVIO, {"page": pagina, "start": ini, "end": fin, "tab": tab}).get("orders") or {}).get("find") or {}
                    lote = f.get("data") or []
                    if not lote:
                        break
                    stats["leidas"] += len(lote)
                    for o in lote:
                        k = MA.norm_orden(o.get("customOrderId"))
                        if k not in ordenes:
                            continue
                        sh = o.get("shipping") or {}
                        out[k] = {"listCost": MA._num(sh.get("listCost")), "cost": MA._num(sh.get("cost")), "tag": sh.get("shippingTag"), "dia_buscado": f"{a}→{b}",
                                  "pagos": [{"id": str(p["ownerId"]).strip(), "monto": MA._num(p.get("transactionAmount"))} for p in (o.get("payments") or []) if p and p.get("ownerId")]}
                    pc = (f.get("pageInfo") or {}).get("pageCount")
                    if pc and pagina >= int(pc):
                        break
        except Exception as e:  # noqa: BLE001
            fallos[f"{a}→{b}"] = f"{type(e).__name__}: {str(e)[:100]}"


def ecom_envios(cliente, dias: set[date], ordenes: set[str], stats: dict | None = None) -> tuple[dict, dict]:
    """{customOrderId: {listCost, cost, tag, pagos:[{id, monto}]}} de las órdenes pedidas (consulta por día, solo lectura) + tramos que fallaron.
    Primero se busca en los días de `FechaCreacionVenta`; las órdenes que no aparecen se buscan de nuevo en los días VECINOS (±1: el Sheet y Ecom pueden cortar el día distinto).
    `stats` (opcional) recibe {leidas, dias_buscados, dias_vecinos} para explicar un «no hallada»."""
    stats = stats if stats is not None else {}
    stats["leidas"], stats["dias_buscados"], stats["dias_vecinos"] = 0, sorted(d.isoformat() for d in dias), []
    out: dict = {}
    fallos: dict = {}
    _leer_dias_ecom(cliente, set(dias), set(ordenes), out, fallos, stats)
    faltan = set(ordenes) - set(out)
    if faltan and dias:
        vecinos = {d + timedelta(days=k) for d in dias for k in (-1, 1)} - set(dias)
        if vecinos:
            stats["dias_vecinos"] = sorted(d.isoformat() for d in vecinos)
            _leer_dias_ecom(cliente, vecinos, faltan, out, fallos, stats)
    return out, fallos


# ───────────────────────── cruce contra MP (muestra) ─────────────────────────
def _pago_mp(mp: MA.ClienteMP, pid: str, cuenta: str, cache: dict) -> dict | None:
    est, j, _ = MA.consultar_pago(mp, pid, cuenta, cache)
    if est != "ok":
        return None
    envio, senal = MA.es_pago_de_envio(j, j.get("_cuenta") or cuenta)
    om = j.get("order") if isinstance(j.get("order"), dict) else {}
    return {"id": pid, "bruto": MA._num(j.get("transaction_amount")), "neto": MA._num((j.get("transaction_details") or {}).get("net_received_amount")), "description": j.get("description"),
            "operation_type": j.get("operation_type"), "order_id": om.get("id"), "es_envio": envio, "senal": senal, "status": j.get("status")}


def _celda() -> dict:
    return {"examinadas": 0, "con_pago_de_envio": 0, "coincide_monto": 0, "pago_de_envio_de_otro_monto": 0, "sin_pago_de_envio": 0, "sin_dato": 0, "ejemplos": {}}


def etiqueta_logistica(ml: dict) -> str:
    """«logistic_type / mode» del envío según ML (`GET /shipments/{id}`); Flex = self_service."""
    env = ml.get("envio") or {}
    return f"{env.get('logistic_type') or 'sin_dato'} / {env.get('mode') or 'sin_dato'}"


def _acumular_logistica(acc: dict, f: dict, venta: dict, ml: dict) -> None:
    """Suma una venta al cuadro «por cuenta y tipo logístico»: cuántas tienen Costo Envio > 0, cuánto suman, y lo que ML le cobra de verdad al vendedor (`senders[].cost`) y le bonifica."""
    if ml.get("error") or not (ml.get("envio") or ml.get("costs")):
        acc.setdefault("_errores", []).append({"orden": f["orden"], "motivo": ml.get("error") or ml.get("aviso") or "ML no devolvió envío ni costos"})
        return
    c = acc.setdefault(f["cuenta"], {}).setdefault(etiqueta_logistica(ml), {"ventas": 0, "con_costo_envio_sheet": 0, "suma_costo_envio_sheet": 0.0, "con_costo_real_a_cargo_del_vendedor": 0,
                                                                          "suma_costo_real_vendedor_ml": 0.0, "suma_bonificacion_ml": 0.0, "sheet_mayor_que_lo_real": 0, "sheet_cobra_y_ml_no": 0,
                                                                          "bonificaciones_vistas": {}, "ejemplos": []})
    costs = ml.get("costs") or {}
    real, bono = costs.get("vendedor_cost"), costs.get("vendedor_compensation")
    c["ventas"] += 1
    if f["costo"] > 0:
        c["con_costo_envio_sheet"] += 1
        c["suma_costo_envio_sheet"] = round(c["suma_costo_envio_sheet"] + f["costo"], 2)
    if real is not None:
        c["suma_costo_real_vendedor_ml"] = round(c["suma_costo_real_vendedor_ml"] + real, 2)
        if real > 0:
            c["con_costo_real_a_cargo_del_vendedor"] += 1
        if f["costo"] - real > 1.0:
            c["sheet_mayor_que_lo_real"] += 1
        if f["costo"] > 0 and real <= 0:
            c["sheet_cobra_y_ml_no"] += 1
    if bono:
        c["suma_bonificacion_ml"] = round(c["suma_bonificacion_ml"] + bono, 2)
        c["bonificaciones_vistas"][_valor(bono)] = c["bonificaciones_vistas"].get(_valor(bono), 0) + 1
    if len(c["ejemplos"]) < 4:
        c["ejemplos"].append({"orden": f["orden"], "costo_envio_sheet": f["costo"], "entrega": f.get("entrega"), "costo_real_vendedor_ml": real, "bonificacion_ml": bono, "gross_amount_ml": costs.get("gross_amount"),
                              "pago_venta_bruto": venta.get("bruto"), "pago_venta_neto_mp": venta.get("neto"), "estado_envio": (ml.get("envio") or {}).get("status")})


def cruce(hoja_filas: list[dict], ecom, mp: MA.ClienteMP, muestra: int = 60, ceros: int = 20, desde: date | None = None, hoy: date | None = None,
          progreso: Callable[[str], None] = lambda t: None, ml_get=None, tope_ml: int = TOPE_ML_CRUCE) -> dict:
    hoy = hoy or datetime.now(_AR).date()
    desde = desde or (hoy - timedelta(days=DIAS_POR_DEFECTO))
    muestra, ceros = max(1, min(int(muestra), MAX_MUESTRA)), max(0, min(int(ceros), MAX_CEROS))
    con, z = elegir_muestra(hoja_filas, muestra, ceros, desde)
    sel = con + z
    ml_v = [f for f in hoja_filas if f["cuenta"]]
    descartes = {"ventas_ml_de_IT_o_MT": len(ml_v), "sin_FechaCreacionVenta_legible": sum(1 for f in ml_v if not f["fecha"]), "sin_ids_de_pago": sum(1 for f in ml_v if f["fecha"] and not f["ids"]),
                 "sin_estado_de_acreditacion": sum(1 for f in ml_v if f["fecha"] and f["ids"] and not f["estado"]),
                 "anteriores_a_desde": sum(1 for f in ml_v if f["fecha"] and f["ids"] and f["estado"] and f["fecha"] < desde)}
    descartes["candidatas_a_la_muestra"] = len(ml_v) - sum(v for k, v in descartes.items() if k not in ("ventas_ml_de_IT_o_MT", "candidatas_a_la_muestra"))
    res: dict = {"poblacion": poblacion(hoja_filas), "muestra": {"con_costo_envio": len(con), "con_costo_envio_cero": len(z), "desde": desde.isoformat(), "tope_mp": mp.tope,
                 "descartes": descartes, "aviso": "El cruce con MP es sobre esta MUESTRA de ventas ya acreditadas (no sobre toda la hoja); subí `muestra` (máx. 400) o corré de nuevo con otro `desde` para cubrir más."}}
    progreso(f"Ecom: {len({f['fecha'] for f in sel})} día(s) para {len(sel)} ventas")
    stats: dict = {}
    info, fallos = ecom_envios(ecom, {f["fecha"] for f in sel}, {f["orden"] for f in sel}, stats)
    res["ecom_fallos"] = fallos
    res["ecom_busqueda"] = {"ordenes_leidas": stats.get("leidas", 0), "dias_buscados": len(stats.get("dias_buscados", [])), "dias_vecinos_buscados": len(stats.get("dias_vecinos", [])),
                            "ordenes_pedidas": len(sel), "ordenes_halladas": len(info)}
    sin_dato_por: dict = {}

    def sin_dato(motivo: str) -> None:
        sin_dato_por[motivo] = sin_dato_por.get(motivo, 0) + 1

    cache: dict = {}
    celdas: dict = {}
    ceros_res = {"examinadas": 0, "con_pago_de_envio": 0, "sin_pago_de_envio": 0, "sin_dato": 0, "ejemplos": []}
    escala: dict = {}
    descripciones: dict = {}
    chicos: list = []
    corte = None
    logistica: dict = {}
    llamadas_ml, sin_orden_ml = 0, 0
    for k, f in enumerate(sel):
        if mp.agotado():
            corte = f"tope de {mp.tope} consultas a MP: quedaron {len(sel) - k} ventas sin examinar"
            break
        e = info.get(f["orden"])
        if not e or not e["pagos"]:
            sin_dato("orden no hallada en Ecom" if not e else "orden de Ecom sin pagos")
            (ceros_res if f["costo"] <= 0 else celdas.setdefault((f["cuenta"], _valor(f["costo"])), _celda()))["sin_dato"] += 1
            continue
        try:
            pagos = [p for p in (_pago_mp(mp, x["id"], f["cuenta"], cache) for x in e["pagos"]) if p]
        except MA.MPCorte:
            corte = "MP respondió 429 seguido: se cortó la corrida"
            break
        if len(pagos) != len(e["pagos"]):
            sin_dato("pago de MP sin resolver (404 o error de MP)")
            (ceros_res if f["costo"] <= 0 else celdas.setdefault((f["cuenta"], _valor(f["costo"])), _celda()))["sin_dato"] += 1
            continue
        for p in pagos:
            d = (p["description"] or "(sin description)")
            descripciones[d] = descripciones.get(d, 0) + 1
            if not p["es_envio"] and (p["bruto"] or 0) <= 1000 and len(chicos) < 25:
                chicos.append({"orden": f["orden"], "cuenta": f["cuenta"], **{x: p[x] for x in ("id", "bruto", "neto", "description", "operation_type", "order_id", "status")}})
        if ml_get is not None:
            venta = next((p for p in pagos if not p["es_envio"] and p.get("order_id")), None)
            if not venta:
                sin_orden_ml += 1
            elif llamadas_ml < tope_ml:
                _acumular_logistica(logistica, f, venta, _costos_ml(ml_get, f["cuenta"], venta["order_id"]))
                llamadas_ml += 3
        envios = [p for p in pagos if p["es_envio"]]
        if f["costo"] <= 0:
            ceros_res["examinadas"] += 1
            if envios:
                ceros_res["con_pago_de_envio"] += 1
                if len(ceros_res["ejemplos"]) < 3:
                    ceros_res["ejemplos"].append({"orden": f["orden"], "cuenta": f["cuenta"], "pagos_de_envio": [{x: p[x] for x in ("id", "bruto", "senal")} for p in envios]})
            else:
                ceros_res["sin_pago_de_envio"] += 1
            continue
        c = celdas.setdefault((f["cuenta"], _valor(f["costo"])), _celda())
        c["examinadas"] += 1
        par = (e["listCost"], e["cost"])
        escala.setdefault(_valor(f["costo"]), {}).setdefault(f"listCost={par[0]} cost={par[1]}", 0)
        escala[_valor(f["costo"])][f"listCost={par[0]} cost={par[1]}"] += 1
        if not envios:
            c["sin_pago_de_envio"] += 1
            cat = "sin_pago_de_envio"
        else:
            c["con_pago_de_envio"] += 1
            if any(abs((p["bruto"] or 0) - f["costo"]) <= 1.0 for p in envios):
                c["coincide_monto"] += 1
                cat = "coincide_monto"
            else:
                c["pago_de_envio_de_otro_monto"] += 1
                cat = "pago_de_envio_de_otro_monto"
        if len(c["ejemplos"].setdefault(cat, [])) < 3:
            c["ejemplos"][cat].append({"orden": f["orden"], "costo_envio": f["costo"], "listCost_ecom": e["listCost"], "cost_ecom": e["cost"], "pagos_de_envio": [{x: p[x] for x in ("id", "bruto", "senal")} for p in envios]})
        if k % 10 == 0:
            progreso(f"{k}/{len(sel)} ventas examinadas, {mp.llamadas} consultas a MP")
    por_cuenta: dict = {}
    for (cu, val), c in sorted(celdas.items()):
        por_cuenta.setdefault(cu, {})[val] = c
    res["por_cuenta_y_valor"] = por_cuenta
    res["costo_envio_cero"] = ceros_res
    res["listcost_y_cost_de_ecom_por_valor"] = escala
    res["descripciones_de_los_pagos_vistos"] = dict(sorted(descripciones.items(), key=lambda x: -x[1])[:15])
    res["pagos_chicos_que_no_son_envio"] = chicos
    if ml_get is not None:
        errores = logistica.pop("_errores", [])
        res["por_tipo_logistico"] = {"por_cuenta": logistica, "llamadas_ml": llamadas_ml, "tope_ml": tope_ml, "ventas_sin_pago_de_venta_con_orden_de_ml": sin_orden_ml,
                                     "errores_de_ml": {"cantidad": len(errores), "ejemplos": errores[:5]},
                                     "aviso": ("Se llegó al tope de consultas a ML: el resto de la muestra no tiene tipo logístico (subí MP_CENVIO_TOPE_ML)." if llamadas_ml >= tope_ml else None)}
    res["llamadas_mp"] = mp.llamadas
    res["corte"] = corte
    tot = {k: sum(c[k] for d in por_cuenta.values() for c in d.values()) for k in ("examinadas", "con_pago_de_envio", "coincide_monto", "pago_de_envio_de_otro_monto", "sin_pago_de_envio", "sin_dato")}
    res["resumen_muestra"] = {**tot, "sin_dato_por_motivo": sin_dato_por, "descartes": descartes, "ecom": res["ecom_busqueda"]}      # la pantalla imprime este resumen entero
    res["sin_dato_por_motivo"] = sin_dato_por
    if not sel:
        res["aviso_muestra_vacia"] = "No hay ventas para examinar: ver `muestra.descartes` (cuántas se descartan y por qué)."
    res["propuesta"] = propuesta(res)
    return res


REGLA_PROPUESTA = [
    "1. Envío Flex = `logistic_type` = self_service (NO la etiqueta «Prioritario a domicilio» del Sheet, que no equivale a Flex): Costo Envio = 0. ML no cobra el envío (la pantalla de ML muestra cargo 0 y una bonificación de $899) y el flete lo paga la empresa a su cadete por fuera de ML: no es costo de la orden. Para Flex NO se usa `/shipments/{id}/costs`: la API devuelve el listCost (p. ej. 8.091) y bonificación 0, que no refleja lo cobrado.",
    "2. Envío a cargo del vendedor (ML lo descuenta del pago de la venta): Costo Envio = costo real de ML (`senders[].cost` de `/shipments/{id}/costs`) o el cargo `shipping` de MP menos lo que pagó el comprador.",
    "3. Full (fulfillment) sin cargo de envío en MP: 0 (igual que hoy).",
    "4. Solo si no se puede saber el tipo logístico ni el costo real: `listCost − cost` de Ecom, rotulado «estimado» (columna aparte), nunca mezclado con los reales.",
]


def _es_prioritario(entrega: str) -> bool:
    return "prioritario" in (entrega or "").lower()


def cambios_por_cuenta(por_entrega: dict) -> dict:
    """Cuántas filas de la hoja cambiarían con la regla: las «Prioritario a domicilio» (Flex, por etiqueta del Sheet: una APROXIMACIÓN, el tipo exacto sale de ML) con Costo Envio > 0 pasarían a 0;
    el resto con Costo Envio > 0 hay que verificarlo contra el costo real (muestra del cruce o consulta a ML)."""
    out: dict = {}
    for cu, tipos in por_entrega.items():
        fx = [d for t, d in tipos.items() if _es_prioritario(t)]
        otros = [d for t, d in tipos.items() if not _es_prioritario(t)]
        out[cu] = {"flex_por_etiqueta_pasan_a_cero": {"filas": sum(d["con_costo_envio"] for d in fx), "suma_que_se_quita": round(sum(d["suma_costo_envio"] for d in fx), 2),
                                                      "de_las_cuales_en_la_escalera": sum(d["en_la_escalera"] for d in fx)},
                   "prioritario_que_ya_tiene_cero": sum(d["con_costo_cero"] for d in fx),
                   "otros_con_costo_a_verificar_contra_el_costo_real": {"filas": sum(d["con_costo_envio"] for d in otros), "suma": round(sum(d["suma_costo_envio"] for d in otros), 2)},
                   "nota": "Los números por etiqueta salen solo del Sheet (sin consultar nada). Las etiquetas están en `poblacion.por_entrega_del_sheet`."}
    return out


def propuesta(res: dict) -> dict:
    """Qué debería ir en Costo Envio según lo observado y cuántas filas cambiarían. NO cambia nada: es solo el insumo para decidir."""
    p, t = res["poblacion"]["escalera_4491_6291_8091"], res["resumen_muestra"]
    ex = t["examinadas"]
    return {"estado": "solo propuesta, no se cambió nada",
            "filas_en_la_escalera": p["filas"],
            "lectura_de_la_muestra": (f"De {ex} ventas con Costo Envio > 0 examinadas en MP, {t['con_pago_de_envio']} tienen un pago de envío ({t['coincide_monto']} del mismo monto) y {t['sin_pago_de_envio']} NO"
                                      if ex else "sin ventas examinadas"),
            "propuesta": ("Costo Envio = lo que ML le cobra realmente al vendedor (`GET /shipments/{id}/costs`, senders[].cost) o, si MP cobró envío, ese pago (marketplace_shipment); 0 si ML no cobró envío. "
                          "La estimación `listCost − cost` solo como último recurso y rotulada «estimado»."),
            "regla_propuesta": REGLA_PROPUESTA,
            "filas_que_cambiarian_por_cuenta": cambios_por_cuenta(res["poblacion"]["por_entrega_del_sheet"]),
            "filas_que_cambiarian": {"seguro_a_revisar": p["filas"], "sin_acreditacion_todavia": p["sin_acreditacion"],
                                     "nota": "El número exacto sale de aplicar la regla elegida: la muestra (`sin_pago_de_envio`) dice qué proporción de la escalera pasaría a 0."}}


# ───────────────────────── una orden: Costo Envio vs listCost vs ML real ─────────────────────────
def _costos_ml(ml_get, cuenta: str, ml_order_id) -> dict:
    """Costo real del envío para el vendedor según ML. Solo lectura; devuelve números y la forma de la respuesta."""
    out: dict = {"ml_order_id": ml_order_id}
    try:
        od = ml_get(f"https://api.mercadolibre.com/orders/{ml_order_id}", cuenta) or {}
        sid = (od.get("shipping") or {}).get("id")
        out["shipment_id"] = sid
        out["pack_id"] = od.get("pack_id")
    except Exception as e:  # noqa: BLE001
        return {**out, "error": f"GET /orders: {type(e).__name__}"}
    if not sid:
        return {**out, "aviso": "la orden de ML no trae envío"}
    try:
        sh = ml_get(f"https://api.mercadolibre.com/shipments/{sid}", cuenta) or {}
        opt = sh.get("shipping_option") or {}
        out["envio"] = {"logistic_type": sh.get("logistic_type") or (sh.get("logistic") or {}).get("type"), "mode": (sh.get("logistic") or {}).get("mode"), "tipo": sh.get("shipping_type"),
                        "list_cost": MA._num(opt.get("list_cost")), "cost": MA._num(opt.get("cost")), "nombre": opt.get("name"), "status": sh.get("status")}
    except Exception as e:  # noqa: BLE001
        out["envio_error"] = f"GET /shipments: {type(e).__name__}"
    try:
        c = ml_get(f"https://api.mercadolibre.com/shipments/{sid}/costs", cuenta) or {}
        snd = [s for s in (c.get("senders") or []) if isinstance(s, dict)]
        desc = [d for s in snd for d in (s.get("discounts") or []) if isinstance(d, dict)]
        out["costs"] = {"gross_amount": MA._num(c.get("gross_amount")), "receiver_cost": MA._num((c.get("receiver") or {}).get("cost")),
                        "vendedor_cost": round(sum(MA._num(s.get("cost")) or 0 for s in snd), 2) if snd else None,
                        "vendedor_compensation": round(sum(MA._num(s.get("compensation")) or 0 for s in snd), 2) if snd else None,
                        "descuentos": [{"type": d.get("type"), "rate": MA._num(d.get("rate")), "promoted_amount": MA._num(d.get("promoted_amount"))} for d in desc][:8],
                        "claves": sorted(c.keys())[:20]}
    except Exception as e:  # noqa: BLE001
        out["costs_error"] = f"GET /shipments/{{id}}/costs: {type(e).__name__}"
    return out


def detalle_orden(filas_hoja: list[dict], numeros: list[str], ecom, mp: MA.ClienteMP, ml_get, ahora: datetime | None = None) -> dict:
    """Por cada Numero Orden: Costo Envio del Sheet, listCost/cost de Ecom, pagos de MP (envío y chicos) y lo real de ML, con la comparación."""
    por = {f["orden"]: f for f in filas_hoja}
    out: list = []
    ordenes = [MA.norm_orden(n) for n in numeros][:MAX_ORDENES]
    fechas = {por[o]["fecha"] for o in ordenes if o in por and por[o]["fecha"]}
    stats: dict = {}
    buscar = {o for o in ordenes if o in por and por[o]["fecha"]}
    info, fallos = ecom_envios(ecom, fechas, buscar, stats) if fechas else ({}, {})
    cache: dict = {}
    llamadas_ml = 0
    for o in ordenes:
        f = por.get(o)
        if not f:
            out.append({"orden": o, "aviso": "no es una venta de ML de la hoja (se busca EXACTO)"})
            continue
        e = info.get(o) or {}
        motivo_ecom = None
        if not f["fecha"]:
            motivo_ecom = f"la fila {f['fila']} no tiene una FechaCreacionVenta legible (celda: «{f.get('fecha_texto') or ''}»): sin fecha no se puede ubicar la orden en Ecom"
        elif not e:
            motivo_ecom = (f"orden no hallada en Ecom: se buscó en {', '.join(stats.get('dias_buscados', []))} y en los días vecinos ({', '.join(stats.get('dias_vecinos', [])) or 'ninguno'}), {stats.get('leidas', 0)} órdenes leídas"
                           + ("; hubo tramos con error: " + "; ".join(f"{k} {v}" for k, v in fallos.items()) if fallos else ""))
        elif not e.get("pagos"):
            motivo_ecom = "la orden está en Ecom pero no trae pagos"
        r: dict = {"orden": o, "cuenta": f["cuenta"], "fecha": f["fecha"].isoformat() if f["fecha"] else None, "precio_final": f["precio"], "costo_envio_en_el_sheet": f["costo"],
                   "ecom": {"listCost": e.get("listCost"), "cost": e.get("cost"), "shippingTag": e.get("tag"), "listCost_menos_cost": (round(e["listCost"] - (e.get("cost") or 0), 2) if e.get("listCost") is not None else None)}}
        r["motivo_ecom"] = motivo_ecom
        r["ecom"]["motivo"] = motivo_ecom          # la pantalla muestra `ecom` en el Detalle: el motivo tiene que estar ahí
        if not f["cuenta"]:
            r["aviso"] = "cuenta no vinculada o no reconocida: no se consulta ML/MP"
            out.append(r)
            continue
        try:
            pagos = [p for p in (_pago_mp(mp, x["id"], f["cuenta"], cache) for x in e.get("pagos", [])) if p]
        except MA.MPCorte:
            r["aviso"] = "MP respondió 429 seguido"
            out.append(r)
            break
        r["pagos_mp"] = pagos
        ids_pedidos = [x["id"] for x in e.get("pagos", [])]
        if ids_pedidos and len(pagos) < len(ids_pedidos):
            r["pagos_mp_sin_resolver"] = [{"id": x, "motivo": (cache.get(x) or ("sin consultar", None, None))[2] or (cache.get(x) or ("sin consultar",))[0]} for x in ids_pedidos if x not in {p["id"] for p in pagos}]
        r["pagos_de_envio"] = [p for p in pagos if p["es_envio"]]
        r["pagos_chicos"] = [p for p in pagos if not p["es_envio"] and (p["bruto"] or 0) <= 1000]
        venta = next((p for p in pagos if not p["es_envio"] and p.get("order_id")), None)
        if venta and llamadas_ml < TOPE_ML:
            r["ml"] = _costos_ml(ml_get, f["cuenta"], venta["order_id"])
            llamadas_ml += 3
        elif not venta:
            r["ml"] = {"aviso": "no hay un pago de venta con orden de ML para seguir la cadena",
                       "motivo": motivo_ecom or ("MP no devolvió un pago de venta con orden de ML: " + ("; ".join(f"{x['id']}: {x['motivo']}" for x in r.get("pagos_mp_sin_resolver", [])) or "los pagos de la orden son solo de envío o no tienen orden de ML"))}
        costs = (r.get("ml") or {}).get("costs") or {}
        tipo = etiqueta_logistica(r.get("ml") or {}) if (r.get("ml") or {}).get("envio") else None
        flex = bool(tipo and tipo.startswith("self_service"))
        lc, ct = e.get("listCost"), e.get("cost")
        regla_hoy = round(max(lc - (ct or 0), 0), 2) if lc is not None else None
        real = costs.get("vendedor_cost")
        r["regla"] = {"tipo_logistico_ml": tipo, "es_flex": flex if tipo else None, "entrega_en_el_sheet": f.get("entrega") or None,
                      "regla_vigente_listCost_menos_cost_con_datos_de_hoy": regla_hoy,
                      "el_sheet_coincide_con_la_regla_vigente": (abs(f["costo"] - regla_hoy) <= 1.0 if regla_hoy is not None else None),
                      "propuesta_costo_envio": (0.0 if flex else (real if real is not None else None)) if tipo else None,
                      "motivo": (None if tipo else "sin tipo logístico: ML no devolvió el envío (ver ml.aviso/ml.envio_error)")}
        if regla_hoy is not None and (ct or 0) > 0 and abs(f["costo"] - lc) <= 1.0 and abs(f["costo"] - regla_hoy) > 1.0:
            r["regla"]["aviso"] = ("El Sheet tiene el listCost completo pero Ecom HOY trae cost > 0 (listCost − cost daría otro valor): el valor se guardó cuando `Shipping.cost` valía 0 (o la fila viene de otro camino); "
                                   "la fila de la base no se actualiza sola cuando Ecom cambia el cost.")
        r["comparacion"] = {"costo_envio_sheet": f["costo"], "listCost_ecom": e.get("listCost"), "gross_amount_ml": costs.get("gross_amount"), "costo_real_al_vendedor_ml": costs.get("vendedor_cost"),
                            "bonificacion_ml": costs.get("vendedor_compensation"), "pago_de_envio_en_mp": (r["pagos_de_envio"][0]["bruto"] if r["pagos_de_envio"] else None),
                            "el_sheet_coincide_con_el_costo_real_de_ml": (abs(f["costo"] - costs["vendedor_cost"]) <= 1.0 if costs.get("vendedor_cost") is not None else None)}
        out.append(r)
    return {"ordenes": out, "ecom_fallos": fallos, "llamadas_mp": mp.llamadas, "llamadas_ml": llamadas_ml, "tope_mp": mp.tope}


# ───────────────────────── corrida en segundo plano y endpoints ─────────────────────────
def lanzar(muestra: int = 60, ceros: int = 20, desde: date | None = None, hoja_fn=None, ecom_fn=None, mp_get=None, sincrono: bool = False, con_ml: bool = False, ml_fn=None) -> dict:
    with _lock:
        if _estado["corriendo"]:
            return {"status": "ya_corriendo", **estado()}
        _estado.update(corriendo=True, inicio=datetime.now(timezone.utc).isoformat(), log=["Inicio."], resultado=None, error=None)

    def hilo():
        try:
            filas = leer_ventas((hoja_fn or MA._hoja_real)())
            _estado["log"].append(f"{len(filas)} ventas de ML leídas del Sheet (solo lectura).")
            _estado["resultado"] = cruce(filas, (ecom_fn or MA._ecom_real)(), MA.ClienteMP(mp_get or MA.mp_real(), tope=TOPE_MP), muestra, ceros, desde, progreso=lambda t: _estado["log"].append(t),
                                       ml_get=(ml_fn or _ml_real)() if (con_ml or ml_fn) else None)
            _estado["log"].append("Listo.")
        except Exception as e:  # noqa: BLE001 -- el motivo, sin secretos
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _estado["log"].append("Error: " + _estado["error"])
        finally:
            _estado["corriendo"] = False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="ml-costo-envio", daemon=True).start()
    return {"status": "started", **estado()}


def _ml_real():
    from ecom_sonda import _ml_get_real
    return _ml_get_real()


def estado() -> dict:
    return {"corriendo": _estado["corriendo"], "inicio": _estado["inicio"], "log": _estado["log"][-30:], "resultado": _estado["resultado"], "error": _estado["error"]}


@router.post("/cruce")
async def ep_cruce(request: Request, muestra: int = 60, ceros: int = 20, dias: int = DIAS_POR_DEFECTO, con_ml: bool = True):
    """Lanza el cruce Costo Envio ↔ pagos de envío de MP sobre una muestra (segundo plano; el avance está en /estado). Solo lectura, solo administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    if not (1 <= dias <= 120):
        raise HTTPException(status_code=422, detail="dias: entre 1 y 120.")
    return await run_in_threadpool(lambda: lanzar(muestra, ceros, datetime.now(_AR).date() - timedelta(days=dias), con_ml=con_ml))


@router.get("/estado")
async def ep_estado(request: Request):
    import ml_consulta
    ml_consulta._admin(request)
    return estado()


@router.get("/orden")
async def ep_orden(request: Request, numeros: str):
    """Hasta 5 Numero Orden: Costo Envio del Sheet vs listCost de Ecom vs costo real de ML (y los pagos de MP). Solo lectura, solo administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    nums = [n.strip() for n in numeros.split(",") if n.strip()]
    if not nums or len(nums) > MAX_ORDENES or any(not re.fullmatch(r"[A-Za-z0-9-]{3,20}", n) for n in nums):
        raise HTTPException(status_code=422, detail=f"numeros: de 1 a {MAX_ORDENES} Numero Orden separados por coma.")
    from ecom_sonda import _ml_get_real
    return await run_in_threadpool(lambda: detalle_orden(leer_ventas(MA._hoja_real()), nums, MA._ecom_real(), MA.ClienteMP(MA.mp_real(), tope=60), _ml_get_real()))
