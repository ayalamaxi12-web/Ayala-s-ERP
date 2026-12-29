"""Fechas en el Sheet «Historial Automatizaciones» (pestaña Rentabilidad): texto ISO («2026-12-28») → fecha real.

Desde el 28/12 las filas nuevas quedaron con FechaCreacionVenta y FechaPago como TEXTO (los filtros y reportes por fecha no las ven). Dos pasos, como el resto de las herramientas del Sheet: `simular` (solo lectura: cuenta por columna
cuántas son fecha real, cuántas texto ISO convertible y cuántas otro texto, y por día) y `aplicar` (escribe SOLO esas celdas como número de serie con formato de fecha d/m/yyyy; valor anterior en la auditoría `cierre_erp_sheet`,
acción `fecha_a_fecha_real`; mismo lote, tandas, Reanudar y Frenar que el cierre). Las columnas de fecha por defecto son FechaCreacionVenta y FechaPago; «Fecha de acreditacion» se puede sumar (`columnas`); «Ultima verificacion» solo
se informa (es una marca con hora que `mp_acreditacion` lee como texto). No toca el ERP.
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter

from fastapi import APIRouter, HTTPException

from . import cierre_erp_sheet as CE
from . import correccion_costo_cero as CC
from .db import sesion
from .rechequeo_ecom import norm_orden

router = APIRouter(prefix="/fechas-sheet", tags=["fechas-sheet"])
POR_DEFECTO = ("FechaCreacionVenta", "FechaPago")
OPCIONALES = ("Fecha de acreditacion",)
SOLO_INFORME = ("Ultima verificacion",)
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$")
_DMY = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$")
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}


def _clase(x) -> str:
    if x in (None, ""):
        return "vacia"
    if isinstance(x, bool):
        return "otro"
    if isinstance(x, (int, float)):
        return "fecha_real"
    t = str(x).strip()
    return "texto_iso" if _ISO.match(t) else "texto_dmy" if _DMY.match(t) else "otro_texto"


def _iso_de(x) -> str | None:
    """Texto de fecha → ISO (para guardarlo en el plan): ISO tal cual; d/m/aaaa → aaaa-mm-dd."""
    t = str(x).strip()
    if _ISO.match(t):
        return t.replace("T", " ")
    if _DMY.match(t):
        d, m, a = t.split("/")
        return f"{a}-{int(m):02d}-{int(d):02d}"
    return None


def simular(hoja, columnas: tuple = POR_DEFECTO) -> dict:
    """SOLO LECTURA. `hoja`: HojaSheet. Una fila del plan por fila del Sheet con al menos una celda de texto convertible."""
    import ml_costo_envio as MC
    cab = hoja.encabezados
    k = cab.index("Numero Orden")
    pedidas = [t for t in dict.fromkeys(list(columnas) + list(SOLO_INFORME)) if t in cab]
    cols = {t: MC._col(hoja.ws, cab.index(t) + 1, crudo=True) for t in pedidas + (["FechaCreacionVenta"] if "FechaCreacionVenta" in cab else [])}
    orden_col = MC._col(hoja.ws, k + 1, crudo=False)
    n = max((len(c) for c in cols.values()), default=0)
    por_col = {t: Counter() for t in pedidas}
    por_dia: dict = {}
    plan, otros = [], []
    for i in range(1, n):                                  # índice 0 = encabezado
        orden = norm_orden(orden_col[i]) if i < len(orden_col) else ""
        if not orden:
            continue
        vals = {}
        for t in pedidas:
            x = cols[t][i] if i < len(cols[t]) else ""
            c = _clase(x)
            por_col[t][c] += 1
            if t in columnas and c in ("texto_iso", "texto_dmy"):
                vals[t] = _iso_de(x)
            elif t in columnas and c == "otro_texto" and len(otros) < 200:
                otros.append({"fila": i + 1, "numero_orden": orden, "columna": t, "valor": str(x)[:30]})
        if vals:
            dia = str(vals.get("FechaCreacionVenta") or (cols.get("FechaCreacionVenta") or [""] * (i + 1))[i] or "")[:10]
            por_dia[dia] = por_dia.get(dia, 0) + 1
            plan.append({"numero_orden": orden, "fila_sheet": i + 1, "accion": CE.ACCION_FECHA, "motivo": "fecha de texto a fecha real: " + ", ".join(vals), "valores": vals, "facturacion": 0.0, "rentabilidad": 0.0})
    res = {"columnas": list(columnas), "resumen": {"filas_que_cambian": len(plan), "por_columna": {t: dict(c) for t, c in por_col.items()}, "por_dia_de_las_que_cambian": dict(sorted(por_dia.items()))},
           "plan": plan[:20000], "otro_texto": otros}
    res["informe"] = "\n".join([f"Fechas de texto en el Sheet: {len(plan)} filas con alguna celda para convertir a fecha real."] + [
        f"  {t}: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())) + ("  (solo informe)" if t in SOLO_INFORME and t not in columnas else "") for t, c in por_col.items()] + [
        "Por día (de las que cambian): " + ", ".join(f"{d} × {v}" for d, v in sorted(por_dia.items()))])
    return res


def _job(job_id: str, columnas: tuple) -> None:
    j = _simulaciones[job_id]
    try:
        j["log"].append("Leyendo el Sheet (solo lectura)...")
        res = simular(CC._hoja(), columnas)
        j.update(status="done", result=res, en=time.time(), tipo="fechas")
        j["log"].append(f"Listo: {res['resumen']['filas_que_cambian']} filas.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular(payload: dict | None = None) -> dict:
    """Simulación (no escribe nada). `{"columnas": ["FechaCreacionVenta","FechaPago","Fecha de acreditacion"]}` opcional."""
    cols = tuple(c for c in ((payload or {}).get("columnas") or POR_DEFECTO) if c in POR_DEFECTO + OPCIONALES) or POR_DEFECTO
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"fesh_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time(), "tipo": "fechas"}
    _simulando["job"] = job_id
    threading.Thread(target=_job, args=(job_id, cols), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    """Aplica la simulación de `/fechas-sheet/simular` (`{"revision_id"}`): tandas, auditoría por celda; Reanudar y Frenar del cierre (`/cierre-erp-sheet/reanudar|frenar|progreso`)."""
    rid = str(payload.get("revision_id") or "")
    j = _simulaciones.get(rid)
    if j is None or j.get("status") != "done" or j.get("tipo") != "fechas" or time.time() - j.get("en", 0) > CE.VIGENCIA_SIMULACION_SEG:
        raise HTTPException(409, "Primero hay que simular las fechas (esa simulación no existe, no es de este paso, ya se usó o pasó más de una hora).")
    b = CE.bloqueos(CC._agregar_corriendo)
    if b or CE._estado["corriendo"]:
        raise HTTPException(409, "No se puede aplicar ahora: " + ("; ".join(b) if b else "ya hay una aplicación corriendo") + ".")
    with sesion() as db:
        lote = CE.preparar_lote(db, j["result"]["plan"])
        total = CE.conteo_lote(db, lote)["total"]
    _simulaciones.pop(rid, None)
    if not total:
        raise HTTPException(409, "No hay fechas de texto para convertir.")
    r = CE.correr_lote(lote, CC._hoja, agregar_corriendo=CC._agregar_corriendo)
    if r.get("status") == "bloqueada":
        raise HTTPException(409, r["motivo"])
    return r
