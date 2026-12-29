"""Devoluciones de Frávega: Simular / Aplicar que excluye del ERP las órdenes devueltas (motivo «Devolución Frávega»), igual que las reembolsadas de ML.

Cruce: el id de Frávega que trae el detalle de la orden de Ecom (`ownerData.ownerId` = `FVG-v90781066frvg-01`) se guarda sin prefijo en `venta_ecom.orden_externa`. Maxx pasa los ids de las devoluciones
(liquidaciones de noviembre + Seller Central) con formas distintas («v94192919frvg-01», «v94192919», «FVG-v94192919frvg-02»): se normalizan al id base `v94192919` y se cruzan con el id base de `orden_externa`.
- Simular (solo lectura): por id dice si cruza con una venta del ERP (a excluir / ya excluida) o NO cruza (queda en un reporte aparte, con CSV), cuánta facturación y rentabilidad dejan de contar (por mes y cuenta)
  y, como dato, qué órdenes la liquidación de Frávega ya deja con venta neta ≤ 0 sin estar en el archivo.
- Aplicar: guarda cada id en `devolucion_fravega` (también los que aún no cruzan: si la orden entra después, la ingesta la excluye sola) y excluye las ventas que cruzan (excluido = true, motivo DEVOLUCION_FRAVEGA),
  guardando el valor anterior. No borra nada, no toca importes ni estado de pago, no escribe en Ecom / ML / MP. La columna «Excluida en ERP» del Sheet la completa el cierre ERP vs Sheet con el texto «Devolución Frávega».
"""
from __future__ import annotations

import csv
import io
import re
import time
import uuid
from collections import OrderedDict
from datetime import datetime

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .db import sesion
from .models import DevolucionFravega, LiquidacionFravega, MotivoExclusion, VentaEcom

router = APIRouter(prefix="/devolucion-fravega", tags=["devolucion-fravega"])
RX_ID = re.compile(r"v\d{6,}", re.IGNORECASE)
TEXTO = "Devolución Frávega"
MAX_FILAS = 300


def base_de(x: str | None) -> str | None:
    """Id base de Frávega: `FVG-V94192919frvg-02` → `v94192919`. None si no hay ninguno."""
    m = RX_ID.search(str(x or ""))
    return m.group(0).lower() if m else None


def extraer_ids(texto: str) -> list[str]:
    """Ids base únicos, en orden de aparición, de un texto libre (pegado o CSV)."""
    return list(OrderedDict.fromkeys(b for b in (m.group(0).lower() for m in RX_ID.finditer(texto or ""))))


def extraer_ids_xlsx(contenido: bytes) -> list[str]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(contenido), read_only=True, data_only=True)
    partes = []
    for ws in wb.worksheets:
        for fila in ws.iter_rows(values_only=True):
            partes.extend(str(c) for c in fila if c is not None)
    return extraer_ids("\n".join(partes))


def es_devolucion(db: Session, orden_externa: str | None) -> bool:
    """¿La orden de Frávega (por `orden_externa`) está cargada como devuelta? La usa la ingesta para no reincorporarla."""
    b = base_de(orden_externa)
    return bool(b) and db.query(DevolucionFravega.id).filter(DevolucionFravega.orden_base == b).first() is not None


def _cuenta(v) -> str:
    try:
        import mp_acreditacion as MA
        return MA.cuenta_de(v.usuario_integracion) or "otra"
    except Exception:  # noqa: BLE001
        return "otra"


def _liq_neta(db: Session) -> dict[str, float]:
    out: dict[str, float] = {}
    for f in db.query(LiquidacionFravega).all():
        b = base_de(f.orden)
        if b:
            out[b] = out.get(b, 0.0) + float(f.valor_sku or 0)
    return out


def simular(db: Session, ids: list[str]) -> dict:
    """Plan SIN escribir nada."""
    ids = list(OrderedDict.fromkeys(i for i in (base_de(x) for x in ids) if i))
    por_base: dict[str, list[VentaEcom]] = {}
    for v in db.query(VentaEcom).filter(VentaEcom.orden_externa.isnot(None)).all():
        b = base_de(v.orden_externa)
        if b:
            por_base.setdefault(b, []).append(v)
    liq = _liq_neta(db)
    cargadas = {d.orden_base: d for d in db.query(DevolucionFravega).all()}
    a_excluir, ya, no_cruzan = [], [], []
    por_mes: dict = {}
    por_cuenta: dict = {}
    for b in ids:
        vs = por_base.get(b) or []
        if not vs:
            no_cruzan.append({"id": b, "ya_cargada": b in cargadas, "liquidacion_neta": liq.get(b),
                              "motivo": "ninguna venta del ERP tiene ese id en «orden_externa» (la orden no entró al ERP, entró sin el id de Frávega o el id difiere)"})
            continue
        for v in vs:
            fila = {"id": b, "numero_orden": v.numero_orden, "orden_externa": v.orden_externa, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "cuenta": _cuenta(v),
                    "canal": v.canal_de_venta, "precio_final": float(v.precio_final or 0), "rentabilidad": float(v.rentabilidad) if v.rentabilidad is not None else None,
                    "estado_pago": v.estado_pago, "liquidacion_neta": liq.get(b), "excluida_actual": v.excluido,
                    "aviso": ("la liquidación de Frávega deja venta neta POSITIVA (devolución parcial o aún sin reflejar): revisar antes de aplicar" if (liq.get(b) or 0) > 0 else None)}
            if v.excluido:
                ya.append({**fila, "motivo_actual": getattr(v.motivo_exclusion, "value", v.motivo_exclusion)})
                continue
            a_excluir.append(fila)
            mes = (fila["fecha"] or "sin fecha")[:7]
            for dic, k in ((por_mes, mes), (por_cuenta, fila["cuenta"])):
                d = dic.setdefault(k, {"ordenes": 0, "facturacion": 0.0, "rentabilidad": 0.0})
                d["ordenes"] += 1
                d["facturacion"] = round(d["facturacion"] + fila["precio_final"], 2)
                d["rentabilidad"] = round(d["rentabilidad"] + (fila["rentabilidad"] or 0), 2)
    en_archivo = set(ids)
    liquidadas_no_listadas = [{"id": b, "numero_orden": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "liquidacion_neta": round(liq[b], 2)}
                              for b, vs in por_base.items() if b not in en_archivo and b in liq and liq[b] <= 0 for v in vs if not v.excluido]
    return {"ids": len(ids), "a_excluir": a_excluir, "ya_excluidas": ya, "no_cruzan": no_cruzan, "liquidadas_netas_cero_no_listadas": liquidadas_no_listadas,
            "resumen": {"ids": len(ids), "ordenes_a_excluir": len(a_excluir), "ya_excluidas": len(ya), "no_cruzan": len(no_cruzan), "facturacion_que_deja_de_contar": round(sum(p["precio_final"] for p in a_excluir), 2),
                        "rentabilidad_que_deja_de_contar": round(sum(p["rentabilidad"] or 0 for p in a_excluir), 2), "por_mes": dict(sorted(por_mes.items())), "por_cuenta": dict(sorted(por_cuenta.items())),
                        "avisos_parciales": sum(1 for p in a_excluir if p["aviso"])}}


def aplicar(db: Session, ids: list[str], origen: str = "archivo") -> dict:
    """Guarda los ids y excluye las ventas que cruzan. Vuelve a calcular el plan en el momento (no confía en una simulación vieja)."""
    plan = simular(db, ids)
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    ahora = datetime.utcnow()
    por_id: dict[str, list] = {}
    for p in plan["a_excluir"]:
        por_id.setdefault(p["id"], []).append(p["numero_orden"])
    ya_por_id: dict[str, list] = {}
    for p in plan["ya_excluidas"]:
        ya_por_id.setdefault(p["id"], []).append(p["numero_orden"])
    ventas = {(v.numero_orden): v for v in db.query(VentaEcom).filter(VentaEcom.numero_orden.in_([p["numero_orden"] for p in plan["a_excluir"]] or [""])).all()}
    previos: dict[str, list] = {}
    for p in plan["a_excluir"]:
        v = ventas.get(p["numero_orden"])
        if v is None or v.excluido:
            continue
        previos.setdefault(p["id"], []).append({"numero_orden": v.numero_orden, "excluido": v.excluido, "motivo_exclusion": getattr(v.motivo_exclusion, "value", v.motivo_exclusion)})
        v.excluido = True
        v.motivo_exclusion = MotivoExclusion.DEVOLUCION_FRAVEGA
    existentes = {d.orden_base: d for d in db.query(DevolucionFravega).all()}
    nuevas = 0
    for b in OrderedDict.fromkeys(i for i in (base_de(x) for x in ids) if i):
        estado = "aplicada" if b in previos else ("ya_excluida" if b in ya_por_id else "pendiente")
        d = existentes.get(b)
        if d is None:
            db.add(DevolucionFravega(orden_base=b, id_original=b, origen=origen, lote=lote, estado=estado, ventas_afectadas=previos.get(b), creado=ahora))
            nuevas += 1
        else:
            d.estado = estado if estado != "pendiente" or d.estado == "pendiente" else d.estado
            if previos.get(b):
                d.ventas_afectadas = (d.ventas_afectadas or []) + previos[b]
    db.flush()
    return {"lote": lote, "ids_nuevos": nuevas, "ordenes_excluidas": sum(len(x) for x in previos.values()), "ya_excluidas": plan["resumen"]["ya_excluidas"], "pendientes_sin_venta": plan["resumen"]["no_cruzan"],
            "resumen": plan["resumen"]}


def csv_no_cruzan(plan: dict) -> str:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["id_frávega", "ya_cargada", "liquidacion_neta", "motivo"])
    for p in plan["no_cruzan"]:
        w.writerow([p["id"], "sí" if p["ya_cargada"] else "no", "" if p["liquidacion_neta"] is None else round(p["liquidacion_neta"], 2), p["motivo"]])
    return out.getvalue()


def _bloqueo() -> None:
    from . import correccion_costo_cero as CC
    b = CC.bloqueos()
    if b:
        raise HTTPException(status_code=409, detail="Hay otra corrección masiva en curso (" + ", ".join(b) + "): esperá a que termine.")


def _ids_de(payload: dict) -> list[str]:
    ids = payload.get("ids")
    if isinstance(ids, str):
        return extraer_ids(ids)
    if isinstance(ids, list):
        return extraer_ids("\n".join(str(x) for x in ids))
    return extraer_ids(str(payload.get("texto") or ""))


@router.post("/simular")
def ep_simular(payload: dict) -> dict:
    """Simulación: no escribe nada. Body: `{"ids": [...]}` o `{"texto": "ids pegados"}`."""
    ids = _ids_de(payload)
    if not ids:
        raise HTTPException(status_code=422, detail="No encontré ningún id de Frávega (formato v94192919 o v94192919frvg-01).")
    with sesion() as db:
        res = simular(db, ids)
        db.rollback()
    for k in ("a_excluir", "ya_excluidas"):
        res[k + "_total"] = len(res[k])
        res[k] = res[k][:MAX_FILAS]
    return res


@router.post("/simular-archivo")
async def ep_simular_archivo(archivo: UploadFile = File(...)) -> dict:
    """Igual que /simular pero con el archivo (CSV, TXT o Excel) con los ids."""
    datos = await archivo.read()
    nombre = (archivo.filename or "").lower()
    ids = extraer_ids_xlsx(datos) if nombre.endswith((".xlsx", ".xlsm")) else extraer_ids(datos.decode("utf-8", errors="ignore"))
    return ep_simular({"ids": ids})


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    """Aplica: guarda los ids y excluye las ventas que cruzan (con el valor anterior guardado). Pide `{"ids": [...], "confirmar": true}`."""
    if payload.get("confirmar") is not True:
        raise HTTPException(status_code=422, detail="Falta confirmar: true (simulá primero).")
    ids = _ids_de(payload)
    if not ids:
        raise HTTPException(status_code=422, detail="Sin ids.")
    _bloqueo()
    with sesion() as db:
        return aplicar(db, ids, origen=str(payload.get("origen") or "archivo")[:40])


@router.post("/reporte-no-cruzan.csv")
def ep_reporte(payload: dict) -> Response:
    """CSV de los ids que no cruzan por id con ninguna venta del ERP."""
    ids = _ids_de(payload)
    with sesion() as db:
        plan = simular(db, ids)
        db.rollback()
    return Response(content="\ufeff" + csv_no_cruzan(plan), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="devoluciones_fravega_no_cruzan.csv"'})
