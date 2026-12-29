"""«Desglose de neto por orden» — SOLO LECTURA: para cada venta del rango, cómo se llega al Neto y la Rentabilidad, con y sin IVA, y la comparación contra lo que hay en el Sheet.

Criterio (documentado en `docs/business/RENTABILIDAD_FUNCIONAL.md.md`, adenda IVA): precio SIN IVA (el que trae Ecom); comisión y envío que cobra la plataforma SIN IVA (÷ 1,21; por la marca `cargos_sin_iva` o,
sin marca, por la fecha: desde el 18/11/2026); impuesto al cheque 1,2 % sobre el precio CON IVA (decisión de Maxx, pendiente de la confirmación de Leandro sobre la base); IIBB 5 % sobre el precio sin IVA; costo por
operación de Ecom tal cual (pendiente confirmar si lleva IVA); «Impuestos (retenciones)» que informa Ecom se muestra pero NO se descuenta; costo del producto sin IVA (costo 0 marcado).

No escribe en el ERP, el Sheet, Ecom, ML ni MP. El tipo logístico sale del censo ya guardado (`ml_censo_envio`), sin consultar nada.
"""
from __future__ import annotations

import csv
import io
import threading
import time
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .calculators import IVA_CARGOS, cargos_sin_iva_desde, criterio_sin_iva
from .db import sesion
from .export_ventas_ecom import _fila
from .models import ParametroTasa, VentaEcom
from .rechequeo_ecom import norm_orden

router = APIRouter(prefix="/desglose-neto", tags=["desglose-neto"])
MAX_PANTALLA = 500
TOL = 0.01
# Columnas del Sheet que se comparan contra lo que exporta el ERP.
COMPARAR = (("Neto", "neto"), ("Rentabilidad", "rentabilidad"), ("Comision Venta", "comision"), ("Costo Envio", "envio"), ("Precio SIN IVA", "precio_sin_iva"), ("Precio Final", "precio_final"),
            ("Comision Venta SIN IVA", "comision_sin_iva"), ("Costo Envio SIN IVA", "envio_sin_iva"))
CSV_COLUMNAS = ("orden", "fecha", "cuenta", "canal", "estado_pago", "excluida", "precio_sin_iva", "precio_final", "alicuota_pct", "comision_con_iva", "comision_sin_iva", "envio_con_iva", "envio_sin_iva",
                "tipo_logistico", "criterio_cargos", "imp_cheque", "base_cheque", "iibb", "retenciones_informadas", "costo_operacion", "costo_producto_usd", "tc", "costo_producto_ars", "costo_cero", "neto", "neto_recalculado",
                "dif_neto", "rentabilidad", "pct_rentabilidad", "en_sheet", "dif_vs_sheet", "detalle_dif_sheet")
_jobs: dict[str, dict] = {}
_corriendo = {"job": None}


def _f(x) -> float | None:
    return None if x is None else round(float(x), 2)


def _cuenta(v) -> str:
    try:
        import mp_acreditacion as MA
        return MA.cuenta_de(v.usuario_integracion) or "otra"
    except Exception:  # noqa: BLE001
        return "otra"


def tipo_logistico(censo: dict | None, orden: str) -> str:
    if not censo:
        return "sin censo"
    sid = (censo.get("res") or {}).get(orden)
    if sid is None:
        return "sin dato"
    return ((censo.get("envios") or {}).get(sid) or ["sin dato"])[0] or "sin dato"


def fila_desglose(v: VentaEcom, op: Decimal | None, censo: dict | None) -> dict:
    """Una orden (sin la comparación con el Sheet, que la agrega `_comparar_sheet`)."""
    Q, U = v.precio_sin_iva or Decimal(0), v.precio_final or Decimal(0)
    sin = criterio_sin_iva(v.fecha_creacion_venta, v.cargos_sin_iva, v.canal_de_venta, v.usuario_integracion)
    com, env = v.comision_venta or Decimal(0), v.costo_envio or Decimal(0)
    com_n, env_n = (com / IVA_CARGOS, env / IVA_CARGOS) if sin else (com, env)
    neto_rec = (Q - com_n - env_n - (v.imp_cheque or Decimal(0)) - (v.iibb or Decimal(0)) - (op or Decimal(0))) if v.neto is not None else None
    d = {"orden": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "cuenta": _cuenta(v), "canal": v.canal_de_venta, "estado_pago": v.estado_pago,
         "excluida": bool(v.excluido), "precio_sin_iva": _f(Q), "precio_final": _f(U), "alicuota_pct": round(float((U - Q) / Q * 100), 2) if Q else None, "comision_con_iva": _f(com), "comision_sin_iva": _f(com_n),
         "envio_con_iva": _f(env), "envio_sin_iva": _f(env_n), "tipo_logistico": tipo_logistico(censo, norm_orden(v.numero_orden)),
         "criterio_cargos": ("sin IVA (÷ 1,21)" + (", reexpresada" if v.cargos_sin_iva else "")) if sin else ("como trae Ecom (con IVA)" if not cargos_sin_iva_desde(v.fecha_creacion_venta) else "como trae Ecom (sin dividir: ÷ 1,21 solo en Mercado Libre IT y MT)"), "imp_cheque": _f(v.imp_cheque), "base_cheque": "precio final (con IVA)",
         "iibb": _f(v.iibb), "retenciones_informadas": _f(v.impuestos_informados), "costo_operacion": _f(op) if v.neto is not None else None, "costo_producto_usd": _f(v.costo_sin_iva), "tc": _f(v.tc),
         "costo_producto_ars": _f(v.costo_total), "costo_cero": (v.costo_sin_iva or 0) == 0, "neto": _f(v.neto), "neto_recalculado": _f(neto_rec), "dif_neto": (_f(v.neto - neto_rec) if neto_rec is not None else None),
         "rentabilidad": _f(v.rentabilidad), "pct_rentabilidad": _f(v.pct_rentabilidad), "en_sheet": None, "dif_vs_sheet": False, "detalle_dif_sheet": ""}
    return d


def _comparar_sheet(d: dict, v: VentaEcom, op, sheet: dict) -> None:
    ref = _fila(v, op)
    mapa = {"neto": ref.get("Neto"), "rentabilidad": ref.get("Rentabilidad"), "comision": ref.get("Comision Venta"), "envio": ref.get("Costo Envio"), "precio_sin_iva": ref.get("Precio SIN IVA"),
            "precio_final": ref.get("Precio Final"), "comision_sin_iva": ref.get("Comision Venta SIN IVA"), "envio_sin_iva": ref.get("Costo Envio SIN IVA")}
    difs = []
    for col, clave in COMPARAR:
        if col not in sheet:
            continue
        a, b = sheet[col], mapa.get(clave)
        try:
            a, b = (None if a in ("", None) else float(a)), (None if b is None else float(b))
        except (TypeError, ValueError):
            continue
        if a is None and b is None:
            continue
        if a is None or b is None or abs(a - b) > TOL:
            difs.append(f"{col}: Sheet {a if a is not None else '—'} · ERP {b if b is not None else '—'}")
    d["dif_vs_sheet"], d["detalle_dif_sheet"] = bool(difs), " | ".join(difs)


def desglosar(db: Session, desde: date, hasta: date, censo: dict | None = None, sheet_por_orden: dict | None = None, canal: str | None = None, cuenta: str | None = None,
              solo_diferencias: bool = False) -> dict:
    """Todas las ventas del rango (incluidas las excluidas, marcadas). `sheet_por_orden`: {orden normalizada: {columna: valor}} o None (no se comparó)."""
    t = db.get(ParametroTasa, "costo_operacion_ecom")
    op = t.valor if t else None
    filas = []
    for v in sorted(db.query(VentaEcom).filter(VentaEcom.fecha_creacion_venta >= desde, VentaEcom.fecha_creacion_venta <= hasta).all(), key=lambda x: (x.fecha_creacion_venta, x.numero_orden)):
        if canal and (v.canal_de_venta or "") != canal:
            continue
        d = fila_desglose(v, op, censo)
        if cuenta and d["cuenta"] != cuenta:
            continue
        if sheet_por_orden is not None:
            s = sheet_por_orden.get(norm_orden(v.numero_orden))
            d["en_sheet"] = s is not None
            if s is not None:
                _comparar_sheet(d, v, op, s)
        else:
            d["en_sheet"] = None
        if solo_diferencias and not (d["dif_vs_sheet"] or (d["dif_neto"] is not None and abs(d["dif_neto"]) > TOL) or d["costo_cero"] or d["en_sheet"] is False):
            continue
        filas.append(d)
    cuentan = [d for d in filas if not d["excluida"] and d["neto"] is not None]
    res = {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "sheet_comparado": sheet_por_orden is not None,
           "resumen": {"ordenes": len(filas), "cuentan": len(cuentan), "excluidas": sum(1 for d in filas if d["excluida"]), "costo_cero": sum(1 for d in filas if d["costo_cero"]),
                       "neto_no_cierra": sum(1 for d in filas if d["dif_neto"] is not None and abs(d["dif_neto"]) > TOL), "con_criterio_viejo": sum(1 for d in cuentan if d["criterio_cargos"].startswith("como trae")),
                       "difieren_del_sheet": sum(1 for d in filas if d["dif_vs_sheet"]), "no_estan_en_el_sheet": sum(1 for d in filas if d["en_sheet"] is False),
                       "facturacion_con_iva": round(sum(d["precio_final"] or 0 for d in cuentan), 2), "precio_sin_iva": round(sum(d["precio_sin_iva"] or 0 for d in cuentan), 2),
                       "neto": round(sum(d["neto"] or 0 for d in cuentan), 2), "rentabilidad": round(sum(d["rentabilidad"] or 0 for d in cuentan), 2)},
           "filas": filas[:MAX_PANTALLA], "total_filas": len(filas), "_todas": filas}
    return res


def a_csv(filas: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(CSV_COLUMNAS)
    for d in filas:
        w.writerow(["" if d.get(c) is None else (str(d[c]).replace(".", ",") if isinstance(d[c], float) else d[c]) for c in CSV_COLUMNAS])
    return "\ufeff" + buf.getvalue()


def leer_sheet_por_orden(hoja) -> dict:
    """{orden: {columna: valor crudo}} de la PRIMERA fila de cada orden, solo las columnas que se comparan. Solo lectura."""
    import ml_costo_envio as MC
    cab = hoja.encabezados
    cols = {c: MC._col(hoja.ws, cab.index(c) + 1, crudo=True) for c in [x for x, _ in COMPARAR] if c in cab}
    ordenes = MC._col(hoja.ws, cab.index("Numero Orden") + 1, crudo=False)
    out: dict = {}
    for i in range(1, len(ordenes)):
        o = norm_orden(ordenes[i])
        if o and o not in out:
            out[o] = {c: (v[i] if i < len(v) else "") for c, v in cols.items()}
    return out


def _job(job_id: str, desde: date, hasta: date, canal, cuenta, solo_dif: bool, comparar: bool) -> None:
    j = _jobs[job_id]
    try:
        censo = None
        try:
            import ml_censo_envio
            censo = ml_censo_envio.cargar()
        except Exception:  # noqa: BLE001
            j["log"].append("No se pudo leer el censo de tipo logístico: la columna queda «sin censo».")
        sheet = None
        if comparar:
            try:
                from . import correccion_costo_cero as CC
                j["log"].append("Leyendo el Sheet (solo lectura)...")
                sheet = leer_sheet_por_orden(CC._hoja())
            except Exception as e:  # noqa: BLE001
                j["log"].append(f"No se pudo leer el Sheet ({type(e).__name__}): el desglose es solo del ERP.")
        with sesion() as db:
            res = desglosar(db, desde, hasta, censo, sheet, canal, cuenta, solo_dif)
            db.rollback()
        j["todas"] = res.pop("_todas")
        j.update(status="done", result=res)
        j["log"].append(f"Listo: {res['total_filas']} órdenes.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _corriendo["job"] = None


@router.post("/ejecutar")
def ep_ejecutar(payload: dict) -> dict:
    try:
        desde, hasta = date.fromisoformat(str(payload.get("desde"))), date.fromisoformat(str(payload.get("hasta")))
    except ValueError:
        raise HTTPException(422, "desde y hasta: AAAA-MM-DD.")
    if desde > hasta or (hasta - desde).days > 400:
        raise HTTPException(422, "Rango inválido (máximo 400 días).")
    if _corriendo["job"]:
        return {"job_id": _corriendo["job"]}
    job_id = f"dn_{int(time.time() * 1000)}"
    _jobs[job_id] = {"status": "running", "log": [], "result": None, "todas": []}
    _corriendo["job"] = job_id
    threading.Thread(target=_job, args=(job_id, desde, hasta, payload.get("canal") or None, payload.get("cuenta") or None, bool(payload.get("solo_diferencias")), bool(payload.get("comparar_sheet", True))), daemon=True).start()
    return {"job_id": job_id}


@router.get("/estado/{job_id}")
def ep_estado(job_id: str) -> dict:
    j = _jobs.get(job_id)
    return {k: v for k, v in j.items() if k != "todas"} if j else {"status": "not_found"}


@router.get("/csv/{job_id}")
def ep_csv(job_id: str) -> Response:
    j = _jobs.get(job_id)
    if not j or j.get("status") != "done":
        raise HTTPException(404, "No hay un desglose terminado con ese id: ejecutalo de nuevo.")
    return Response(a_csv(j["todas"]), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="desglose_neto_por_orden.csv"'})
