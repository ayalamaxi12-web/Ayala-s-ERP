"""«Comparar ERP vs Sheet por período» — SOLO LECTURA: no escribe en el ERP, ni en el Sheet, ni en Ecom/ML/MP.

Cuenta lo mismo que cuenta Ventas & Rentabilidad con «Todos» y sin filtros (`GET /rentabilidad/historico/ecom`): las filas de `venta_ecom` con `excluido = falso`, agrupadas por
`fecha_creacion_venta`. Del lado del Sheet «Historial Automatizaciones» (pestaña de ventas) toma las filas cuya «FechaCreacionVenta» cae en el período, con el número de orden sin repetir
(la primera fila), y suma «Precio Final». Para cada orden del Sheet que el ERP NO cuenta en esa vista dice por qué:

  no_esta_en_erp · excluida_regla (con el motivo: NOTA_DEBITO/FIXTURE/ENVIO/SKU_AUXILIAR/MANUAL) · excluida_estado_pago (sin cobrar/reembolsada/mediación) · fecha_distinta (el ERP la guarda con otra fecha:
  se muestran las dos)

y marca aparte (etiquetas, no son motivos) costo 0, canal y estados. Además cierra la cuenta: órdenes solo en el ERP, repetidas en el ERP e importes distintos, de modo que
«Sheet − ERP = faltantes − solo ERP − repetidas + diferencias de importe».
"""
from __future__ import annotations

import threading
import time
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from .db import sesion
from .models import VentaEcom
from .rechequeo_ecom import norm_orden

router = APIRouter(prefix="/comparar-erp-sheet", tags=["comparar-erp-sheet"])
MOTIVOS = {"no_esta_en_erp": "No está en el ERP", "excluida_regla": "Excluida por regla", "excluida_estado_pago": "Excluida: estado de pago (sin cobrar / reembolsada / mediación)",
           "fecha_distinta": "El ERP la guarda con otra fecha"}
MAX_DETALLE = 5000
_jobs: dict[str, dict] = {}
_corriendo = {"job": None}


def _f(x) -> float:
    return float(x or 0)


def leer_sheet(hoja) -> list[dict]:
    """Todas las filas del Sheet con orden (solo lectura): fila, orden, fecha, precio final (sin formato), canal, estados, costo, SKU, usuario."""
    import ml_costo_envio as MC
    cab = hoja.encabezados
    nombres = {"orden": "Numero Orden", "fecha": "FechaCreacionVenta", "precio": "Precio Final", "canal": "Canal De Venta", "estado_venta": "EstadoVenta", "estado_pago": "EstadoPago",
               "costo": "Costo Sin Iva", "precio_sin_iva": "Precio SIN IVA", "sku": "Sku's Vendidos", "usuario": "Usuario Integracion"}
    for req in ("Numero Orden", "FechaCreacionVenta", "Precio Final"):
        if req not in cab:
            raise ValueError(f"La hoja no tiene la columna «{req}».")
    cols = {k: (MC._col(hoja.ws, cab.index(n) + 1, crudo=k in ("precio", "costo", "precio_sin_iva")) if n in cab else []) for k, n in nombres.items()}
    n = max(len(c) for c in cols.values())
    g = lambda k, i: cols[k][i] if i < len(cols[k]) else ""  # noqa: E731
    out = []
    for i in range(1, n):
        o = norm_orden(g("orden", i))
        if not o:
            continue
        out.append({"fila": i + 1, "orden": o, "fecha": MC.fecha_de_celda(g("fecha", i)), "precio": MC.num_es(g("precio", i)) or 0.0, "canal": str(g("canal", i)).strip(),
                    "estado_venta": str(g("estado_venta", i)).strip(), "estado_pago": str(g("estado_pago", i)).strip(), "costo": MC.num_es(g("costo", i)), "precio_sin_iva": MC.num_es(g("precio_sin_iva", i)), "sku": str(g("sku", i)).strip(),
                    "usuario": str(g("usuario", i)).strip()})
    return out


def _si(f: dict) -> float:
    """Precio SIN IVA de una fila del Sheet (columna «Precio SIN IVA»; 0 si está vacía: no se inventa dividiendo por 1,21)."""
    return f.get("precio_sin_iva") or 0.0


ESTADOS_VALIDOS = ("Cobrado", "Cobro Parcial")


def motivo_solo_erp(v, filas_sheet_de_la_orden: list[dict] | None) -> dict:
    """Por qué una orden que el ERP cuenta en el período no aparece en el Sheet del período."""
    if filas_sheet_de_la_orden:
        f = filas_sheet_de_la_orden[0]
        motivo, det = "en_el_sheet_con_otra_fecha", f"el Sheet la tiene con fecha {f['fecha'].isoformat() if f['fecha'] else 'sin fecha legible'} (fila {f['fila']}); el ERP con {v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else 'sin fecha'}"
    elif (v.estado_pago or "") in ESTADOS_VALIDOS:
        motivo, det = "no_esta_en_el_sheet", "cobrada en el ERP y sin fila en el Sheet: falta agregarla (Rechequeo → Agregar)"
    else:
        motivo, det = "no_esta_en_el_sheet", f"sin fila en el Sheet (estado de pago en el ERP: {v.estado_pago or 'sin estado'})"
    return {"orden": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else "", "canal": v.canal_de_venta or "", "estado_pago": v.estado_pago or "", "periodo": v.periodo or "",
            "precio_final": round(_f(v.precio_final), 2), "costo_cero": (v.costo_sin_iva or 0) == 0, "motivo": motivo, "detalle": det}


def motivo_importe_distinto(d: dict) -> dict:
    """Pista de por qué el importe del Sheet y el del ERP no coinciden (no es un diagnóstico cerrado: dice qué se observa)."""
    a, b = d["precio_sheet"], d["precio_erp"]
    if a and b and abs(b / a - 1.21) < 0.005:
        m = "el ERP tiene el importe con IVA y el Sheet sin IVA (relación 1,21)"
    elif a and b and abs(a / b - 1.21) < 0.005:
        m = "el Sheet tiene el importe con IVA y el ERP sin IVA (relación 1,21)"
    elif d["fecha_sheet"] != d["fecha_erp"]:
        m = "la fecha también difiere: puede ser otra versión de la orden"
    else:
        m = "importe distinto en Ecom al guardar el ERP que al escribir el Sheet (precio, descuento o cuotas cambiados después)"
    return {"motivo": m}


def _contar(detalle: list[dict]) -> dict:
    out: dict = {}
    for d in detalle:
        r = out.setdefault(d["motivo"], {"ordenes": 0, "importe": 0.0})
        r["ordenes"] += 1
        r["importe"] = round(r["importe"] + d["precio_final"], 2)
    return out


def comparar(filas_sheet: list[dict], ventas: list, desde: date, hasta: date, tolerancia: float = 1.0) -> dict:
    """Pura (sin red ni base): `filas_sheet` de `leer_sheet`, `ventas` = todas las `VentaEcom` (o cualquier objeto con los mismos campos)."""
    en_rango = lambda d: d is not None and desde <= d <= hasta  # noqa: E731
    por_orden: dict[str, list] = {}
    for v in ventas:
        por_orden.setdefault(norm_orden(v.numero_orden), []).append(v)
    # Sheet: primera fila de cada orden con fecha en el período
    sheet: dict[str, dict] = {}
    sin_fecha = repetidas_sheet = 0
    for f in filas_sheet:
        if f["fecha"] is None:
            sin_fecha += 1
        if not en_rango(f["fecha"]):
            continue
        if f["orden"] in sheet:
            repetidas_sheet += 1
            continue
        sheet[f["orden"]] = f
    # ERP: lo que cuenta la vista
    erp_filas = [v for v in ventas if not v.excluido and en_rango(v.fecha_creacion_venta)]
    erp_total = sum((_f(v.precio_final) for v in erp_filas), 0.0)
    erp_total_si = sum((_f(v.precio_sin_iva) for v in erp_filas), 0.0)
    vistas: dict[str, list] = {}
    for v in erp_filas:
        vistas.setdefault(norm_orden(v.numero_orden), []).append(v)
    detalle, no_contadas, dif_importes = [], [], []
    for o, f in sheet.items():
        cuentan = vistas.get(o)
        if cuentan:
            e = cuentan[0]
            if abs(_f(e.precio_final) - f["precio"]) > tolerancia:
                dif_importes.append({"orden": o, "fecha_sheet": f["fecha"].isoformat(), "fecha_erp": e.fecha_creacion_venta.isoformat(), "canal": f["canal"] or e.canal_de_venta or "", "precio_sheet": round(f["precio"], 2),
                                     "precio_erp": round(_f(e.precio_final), 2), "diferencia": round(_f(e.precio_final) - f["precio"], 2)})
            continue
        todas = por_orden.get(o, [])
        activas = [v for v in todas if not v.excluido]
        excl = [v for v in todas if v.excluido]
        if activas:
            e = activas[0]
            motivo, det = "fecha_distinta", f"Sheet {f['fecha'].isoformat()} · ERP {e.fecha_creacion_venta.isoformat() if e.fecha_creacion_venta else 'sin fecha'}"
        elif excl:
            e = excl[0]
            mv = getattr(e.motivo_exclusion, "value", str(e.motivo_exclusion)) if e.motivo_exclusion is not None else None
            if mv is not None and mv != "ESTADO_PAGO":
                motivo, det = "excluida_regla", mv
            else:
                motivo, det = "excluida_estado_pago", e.estado_pago or "(sin estado)"
        else:
            e, motivo, det = None, "no_esta_en_erp", ""
        costo_cero = (e is not None and (e.costo_sin_iva or 0) == 0) or (e is None and (f["costo"] or 0) == 0)
        etiquetas = (["costo 0"] if costo_cero else []) + ([f"estado pago: {f['estado_pago']}"] if f["estado_pago"] else [])
        detalle.append({"orden": o, "fila_sheet": f["fila"], "motivo": motivo, "motivo_texto": MOTIVOS[motivo], "detalle": det, "fecha_sheet": f["fecha"].isoformat(),
                        "fecha_erp": e.fecha_creacion_venta.isoformat() if e is not None and e.fecha_creacion_venta else "", "canal": f["canal"] or (e.canal_de_venta if e is not None else "") or "(sin canal)",
                        "usuario": f["usuario"], "estado_venta": f["estado_venta"], "estado_pago_sheet": f["estado_pago"], "estado_pago_erp": (e.estado_pago or "") if e is not None else "",
                        "sku": f["sku"], "costo_cero": costo_cero, "precio_final": round(f["precio"], 2), "precio_sin_iva": round(_si(f), 2), "periodo_erp": (e.periodo or "") if e is not None else "", "etiquetas": etiquetas})
    resumen: dict = {}
    for d in detalle:
        clave = d["motivo"] + (":" + d["detalle"] if d["motivo"] == "excluida_regla" else "")
        r = resumen.setdefault(clave, {"motivo": d["motivo"], "texto": d["motivo_texto"] + (f" ({d['detalle']})" if d["motivo"] == "excluida_regla" else ""), "ordenes": 0, "importe": 0.0, "importe_sin_iva": 0.0, "costo_cero": 0})
        r["ordenes"] += 1
        r["importe"] = round(r["importe"] + d["precio_final"], 2)
        r["importe_sin_iva"] = round(r["importe_sin_iva"] + d["precio_sin_iva"], 2)
        r["costo_cero"] += 1 if d["costo_cero"] else 0
    por_canal: dict = {}
    for d in detalle:
        c = por_canal.setdefault(d["canal"], {"ordenes": 0, "importe": 0.0, "importe_sin_iva": 0.0})
        c["ordenes"] += 1
        c["importe"] = round(c["importe"] + d["precio_final"], 2)
        c["importe_sin_iva"] = round(c["importe_sin_iva"] + d["precio_sin_iva"], 2)
    por_motivo_canal: dict = {}
    for d in detalle:
        k = f"{d['canal']} · {d['motivo_texto']}"
        x = por_motivo_canal.setdefault(k, {"ordenes": 0, "importe": 0.0})
        x["ordenes"] += 1
        x["importe"] = round(x["importe"] + d["precio_final"], 2)
    # canales del Sheet y del ERP (para ver dónde se abre la brecha)
    canal_sheet: dict = {}
    for f in sheet.values():
        c = canal_sheet.setdefault(f["canal"] or "(sin canal)", {"sheet_ordenes": 0, "sheet_importe": 0.0, "sheet_importe_sin_iva": 0.0, "erp_ordenes": 0, "erp_importe": 0.0, "erp_importe_sin_iva": 0.0})
        c["sheet_ordenes"] += 1
        c["sheet_importe"] += f["precio"]
        c["sheet_importe_sin_iva"] += _si(f)
    for v in erp_filas:
        c = canal_sheet.setdefault(v.canal_de_venta or "(sin canal)", {"sheet_ordenes": 0, "sheet_importe": 0.0, "sheet_importe_sin_iva": 0.0, "erp_ordenes": 0, "erp_importe": 0.0, "erp_importe_sin_iva": 0.0})
        c["erp_ordenes"] += 1
        c["erp_importe"] += _f(v.precio_final)
        c["erp_importe_sin_iva"] += _f(v.precio_sin_iva)
    canales = [{"canal": k, **{a: (round(b, 2) if isinstance(b, float) else b) for a, b in v.items()}, "diferencia_importe": round(v["sheet_importe"] - v["erp_importe"], 2), "diferencia_importe_sin_iva": round(v["sheet_importe_sin_iva"] - v["erp_importe_sin_iva"], 2),
                "diferencia_ordenes": v["sheet_ordenes"] - v["erp_ordenes"]} for k, v in sorted(canal_sheet.items(), key=lambda x: -(x[1]["sheet_importe"] - x[1]["erp_importe"]))]
    # solo en el ERP / repetidas en el ERP
    solo_erp = [v for o, vs in vistas.items() if o not in sheet for v in vs]
    sheet_por_orden_todas: dict[str, list] = {}
    for f in filas_sheet:
        sheet_por_orden_todas.setdefault(f["orden"], []).append(f)
    solo_erp_detalle = [motivo_solo_erp(v, sheet_por_orden_todas.get(norm_orden(v.numero_orden))) for v in solo_erp]
    for d in dif_importes:
        d.update(motivo_importe_distinto(d))
    rep_erp = [v for vs in vistas.values() for v in vs[1:] if norm_orden(v.numero_orden) in sheet]
    sheet_total = sum((f["precio"] for f in sheet.values()), 0.0)
    sheet_total_si = sum((_si(f) for f in sheet.values()), 0.0)
    sin_precio_si = sum(1 for f in sheet.values() if not f.get("precio_sin_iva"))
    falt_imp = sum(d["precio_final"] for d in detalle)
    solo_imp, rep_imp, dif_imp = sum(_f(v.precio_final) for v in solo_erp), sum(_f(v.precio_final) for v in rep_erp), sum(d["diferencia"] for d in dif_importes)
    cierre = {"sheet_menos_erp": round(sheet_total - erp_total, 2), "mas_faltantes_en_erp": round(falt_imp, 2), "menos_solo_en_erp": round(solo_imp, 2), "menos_repetidas_en_erp": round(rep_imp, 2),
              "menos_diferencias_de_importe": round(dif_imp, 2)}
    cierre["resta_sin_explicar"] = round(cierre["sheet_menos_erp"] - (falt_imp - solo_imp - rep_imp - dif_imp), 2)
    res = {"desde": desde.isoformat(), "hasta": hasta.isoformat(),
           "totales": {"sheet_ordenes": len(sheet), "sheet_importe": round(sheet_total, 2), "erp_filas": len(erp_filas), "erp_importe": round(erp_total, 2), "diferencia_ordenes": len(sheet) - len(erp_filas),
                       "diferencia_importe": round(sheet_total - erp_total, 2), "sheet_importe_sin_iva": round(sheet_total_si, 2), "erp_importe_sin_iva": round(erp_total_si, 2), "diferencia_importe_sin_iva": round(sheet_total_si - erp_total_si, 2),
                       "sheet_filas_sin_precio_sin_iva": sin_precio_si, "sheet_filas_repetidas_ignoradas": repetidas_sheet, "sheet_filas_sin_fecha_legible": sin_fecha},
           "no_contadas": {"ordenes": len(detalle), "importe": round(falt_imp, 2), "importe_sin_iva": round(sum(d["precio_sin_iva"] for d in detalle), 2)},
           "resumen_por_motivo": sorted(resumen.values(), key=lambda r: -r["importe"]), "por_canal": dict(sorted(por_canal.items(), key=lambda x: -x[1]["importe"])),
           "por_canal_y_motivo": dict(sorted(por_motivo_canal.items(), key=lambda x: -x[1]["importe"])), "canales": canales,
           "solo_en_erp": {"detalle": solo_erp_detalle, "por_motivo": _contar(solo_erp_detalle), "ordenes": len(solo_erp), "importe": round(solo_imp, 2), "importe_sin_iva": round(sum(_f(v.precio_sin_iva) for v in solo_erp), 2), "muestra": [{"orden": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat(), "canal": v.canal_de_venta or "", "precio_final": round(_f(v.precio_final), 2)} for v in solo_erp[:200]]},
           "repetidas_en_erp": {"ordenes": len(rep_erp), "importe": round(rep_imp, 2), "importe_sin_iva": round(sum(_f(v.precio_sin_iva) for v in rep_erp), 2)},
           "importes_distintos": {"todas": dif_importes, "ordenes": len(dif_importes), "diferencia": round(dif_imp, 2), "muestra": dif_importes[:200]},
           "cierre": cierre, "detalle": sorted(detalle, key=lambda d: (d["motivo"], d["canal"], d["fecha_sheet"], d["orden"]))[:MAX_DETALLE], "detalle_total": len(detalle)}
    return res


def _job(job_id: str, desde: date, hasta: date, pestana: str | None) -> None:
    from . import gsheets
    from .rechequeo_ecom import HojaSheet
    j = _jobs[job_id]
    try:
        j["log"].append("Leyendo el Sheet «Historial Automatizaciones» (solo lectura)...")
        hoja = HojaSheet.detectar(gsheets.get_client(), pestana=pestana)
        filas = leer_sheet(hoja)
        j["log"].append(f"Sheet: {len(filas)} filas con orden. Leyendo el ERP...")
        with sesion() as db:
            ventas = db.query(VentaEcom).all()
            res = comparar(filas, ventas, desde, hasta)
            db.rollback()
        res["pestana"] = hoja.titulo
        j.update(status="done", result=res)
        j["log"].append(f"Listo: el ERP no cuenta {res['no_contadas']['ordenes']} órdenes del Sheet.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _corriendo["job"] = None


@router.post("/ejecutar")
def ejecutar(payload: dict) -> dict:
    try:
        desde, hasta = date.fromisoformat(str(payload.get("desde"))), date.fromisoformat(str(payload.get("hasta")))
    except ValueError:
        raise HTTPException(422, "Indicá «desde» y «hasta» (AAAA-MM-DD).")
    if hasta < desde or (hasta - desde).days > 400:
        raise HTTPException(422, "El rango es inválido (máximo ~13 meses).")
    if _corriendo["job"]:
        return {"job_id": _corriendo["job"]}
    job_id = f"ces_{int(time.time() * 1000)}"
    _jobs[job_id] = {"status": "running", "log": [], "result": None}
    _corriendo["job"] = job_id
    threading.Thread(target=_job, args=(job_id, desde, hasta, payload.get("pestana") or None), daemon=True).start()
    return {"job_id": job_id}


@router.get("/estado/{job_id}")
def estado(job_id: str) -> dict:
    return _jobs.get(job_id) or {"status": "not_found"}
