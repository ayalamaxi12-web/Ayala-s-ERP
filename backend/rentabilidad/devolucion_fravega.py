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
from datetime import date, datetime, timedelta

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .db import sesion
from .models import DevolucionFravega, LiquidacionFravega, MotivoExclusion, VentaEcom

router = APIRouter(prefix="/devolucion-fravega", tags=["devolucion-fravega"])
RX_ID = re.compile(r"v\d{6,}", re.IGNORECASE)
TEXTO = "Devolución Frávega"
MAX_FILAS = 300
ALCANCE_DESDE = date(2026, 9, 1)               # Maxx (2026-12-30): solo septiembre 2026 en adelante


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


def motivo_de(db: Session, orden_externa: str | None) -> MotivoExclusion | None:
    """Motivo con el que la orden de Frávega (por `orden_externa`) está cargada como excluida (devuelta / cancelada), o None. La usa la ingesta para no reincorporarla."""
    b = base_de(orden_externa)
    if not b:
        return None
    d = db.query(DevolucionFravega).filter(DevolucionFravega.orden_base == b).first()
    return None if d is None else MotivoExclusion(d.motivo or "DEVOLUCION_FRAVEGA")


def es_devolucion(db: Session, orden_externa: str | None) -> bool:
    return motivo_de(db, orden_externa) is not None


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


def aplicar(db: Session, ids: list[str], origen: str = "archivo", motivo: MotivoExclusion = MotivoExclusion.DEVOLUCION_FRAVEGA) -> dict:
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
        v.motivo_exclusion = motivo
    existentes = {d.orden_base: d for d in db.query(DevolucionFravega).all()}
    nuevas = 0
    for b in OrderedDict.fromkeys(i for i in (base_de(x) for x in ids) if i):
        estado = "aplicada" if b in previos else ("ya_excluida" if b in ya_por_id else "pendiente")
        d = existentes.get(b)
        if d is None:
            db.add(DevolucionFravega(orden_base=b, id_original=b, origen=origen, lote=lote, motivo=motivo.value, estado=estado, ventas_afectadas=previos.get(b), creado=ahora))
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


# ── Cruce con la liquidación quincenal: canceladas antes de facturar vs. sin facturar ──
ESTADOS_VALIDOS = ("Cobrado", "Cobro Parcial")


def _estado_cancelado(estado_pago: str | None, estado_venta: str | None) -> bool:
    t = f"{estado_pago or ''} {estado_venta or ''}".lower()
    return any(x in t for x in ("cancel", "reembols", "anulad", "devuel"))


def _conciliar_importes(ventas: list, sheet_fr: list[dict]) -> dict:
    """Por qué el importe del ERP y el del Sheet no coinciden, orden por orden (solo lectura): diferencia = Σ órdenes solo en el ERP − Σ solo en el Sheet + Σ importes distintos − Σ copias repetidas en el Sheet.
    Las filas con `diferencia` lista las órdenes que explican la plata (con su importe en cada lado)."""
    erp: dict[str, float] = {}
    for v in ventas:
        erp[str(v.numero_orden)] = erp.get(str(v.numero_orden), 0.0) + float(v.precio_final or 0)
    sh: dict[str, list[float]] = {}
    for f in sheet_fr:
        sh.setdefault(str(f["orden"]), []).append(float(f.get("precio") or 0))
    solo_erp = [{"numero_orden": o, "importe_erp": round(x, 2)} for o, x in sorted(erp.items()) if o not in sh]
    solo_sheet = [{"numero_orden": o, "importe_sheet": round(sum(x), 2)} for o, x in sorted(sh.items()) if o not in erp]
    distintos = [{"numero_orden": o, "importe_erp": round(erp[o], 2), "importe_sheet": round(x[0], 2), "diferencia": round(erp[o] - x[0], 2)} for o, x in sorted(sh.items()) if o in erp and abs(erp[o] - x[0]) > 0.005]
    repetidas = [{"numero_orden": o, "veces_en_el_sheet": len(x), "importe_de_las_copias": round(sum(x[1:]), 2)} for o, x in sorted(sh.items()) if len(x) > 1]
    t_erp, t_sh = round(sum(erp.values()), 2), round(sum(sum(x) for x in sh.values()), 2)
    explicado = round(sum(x["importe_erp"] for x in solo_erp) - sum(x["importe_sheet"] for x in solo_sheet) + sum(x["diferencia"] for x in distintos) - sum(x["importe_de_las_copias"] for x in repetidas), 2)
    return {"importe_erp": t_erp, "importe_sheet": t_sh, "diferencia": round(t_erp - t_sh, 2), "explicado_por_las_listas": explicado, "sin_explicar": round(t_erp - t_sh - explicado, 2),
            "solo_en_el_erp": solo_erp[:MAX_FILAS], "solo_en_el_sheet": solo_sheet[:MAX_FILAS], "importe_distinto": distintos[:MAX_FILAS], "repetidas_en_el_sheet": repetidas[:MAX_FILAS],
            "nota": "ERP = ventas de Frávega del rango con id de Frávega (orden_externa); una venta del ERP sin ese id no entra en este total."}


def cruce_liquidacion(db: Session, desde, hasta, filas_sheet: list[dict] | None = None) -> dict:
    """SOLO LECTURA. Compara, para las ventas de Frávega del rango [desde, hasta] (fecha de la venta), el ERP y el Sheet contra la liquidación quincenal cargada (`liquidacion_fravega`, filas cuyo rango
    se superpone con el pedido). Una orden que la liquidación no trae NI como Facturación NI como Devolución es una de dos: cancelada antes de facturar o sin facturar todavía. Se separan por evidencia:
    - `canceladas_a_excluir`: el ERP o el Sheet ya la muestran con estado cancelado / reembolsado / anulado (lo que Ecom sabe de la orden) → candidatas a excluir con motivo CANCELADA_FRAVEGA.
    - `sin_facturar_no_se_toca`: cobrada y entregada/abierta en Ecom pero sin liquidar: puede ser solo que aún no se facturó. NO se excluye nunca desde acá.
    Si la plata de una de las listas no coincide con tu información de Seller Central, `aplicar_canceladas` recibe SOLO los ids que confirmes."""
    liq = db.query(LiquidacionFravega).filter(LiquidacionFravega.liquidacion_hasta >= desde, LiquidacionFravega.liquidacion_desde <= hasta).all()
    en_liq: dict[str, float] = {}
    for f in liq:
        b = base_de(f.orden)
        if b:
            en_liq[b] = en_liq.get(b, 0.0) + float(f.valor_sku or 0)
    ventas = [v for v in db.query(VentaEcom).filter(VentaEcom.orden_externa.isnot(None)).all()
              if v.fecha_creacion_venta and desde <= v.fecha_creacion_venta <= hasta and "fravega" in (v.canal_de_venta or "").lower().replace("á", "a")]
    por_orden_sheet = {str(f["orden"]): f for f in (filas_sheet or [])}
    canceladas, sin_facturar, liquidadas = [], [], []
    for v in sorted(ventas, key=lambda x: (x.fecha_creacion_venta, x.numero_orden)):
        b = base_de(v.orden_externa)
        sh = por_orden_sheet.get(str(v.numero_orden))
        fila = {"id": b, "numero_orden": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat(), "precio_final": float(v.precio_final or 0), "estado_pago": v.estado_pago, "estado_venta": v.estado_venta,
                "en_sheet": sh is not None, "estado_pago_sheet": sh["estado_pago"] if sh else None, "estado_venta_sheet": sh["estado_venta"] if sh else None,
                "excluida_en_erp": v.excluido, "motivo_actual": getattr(v.motivo_exclusion, "value", v.motivo_exclusion)}
        if b in en_liq:
            liquidadas.append({**fila, "liquidacion_neta": round(en_liq[b], 2)})
            continue
        if v.excluido:
            continue                                                            # ya no cuenta (reembolsada, devolución cargada…): nada que hacer
        cancelada = _estado_cancelado(v.estado_pago, v.estado_venta) or (sh is not None and _estado_cancelado(sh["estado_pago"], sh["estado_venta"]))
        (canceladas if cancelada else sin_facturar).append(fila)
    erp_ids = {base_de(v.orden_externa) for v in ventas}
    solo_liq = [{"id": b, "liquidacion_neta": round(n, 2)} for b, n in sorted(en_liq.items()) if b not in erp_ids]
    sheet_fr = [f for f in (filas_sheet or []) if "fravega" in str(f.get("canal") or "").lower().replace("á", "a") and f.get("fecha") and desde <= f["fecha"] <= hasta]
    erp_ordenes = {str(v.numero_orden) for v in ventas}
    suma = lambda xs, k: round(sum(x[k] for x in xs), 2)
    concil = _conciliar_importes(ventas, sheet_fr)
    return {"rango": [desde.isoformat(), hasta.isoformat()], "sheet_leido": filas_sheet is not None,
            "totales": {"erp_ordenes": len(ventas), "erp_importe": round(sum(float(v.precio_final or 0) for v in ventas), 2), "sheet_ordenes": len(sheet_fr), "sheet_importe": round(sum(float(f.get("precio") or 0) for f in sheet_fr), 2),
                        "liquidacion_operaciones": len(en_liq), "liquidacion_valor_neto": round(sum(en_liq.values()), 2), "liquidadas_en_erp": len(liquidadas),
                        "en_sheet_y_no_en_erp": [str(f["orden"]) for f in sheet_fr if str(f["orden"]) not in erp_ordenes][:200],
                        "canceladas_a_excluir": len(canceladas), "canceladas_importe": suma(canceladas, "precio_final"), "sin_facturar": len(sin_facturar), "sin_facturar_importe": suma(sin_facturar, "precio_final"),
                        "en_liquidacion_y_no_en_erp": len(solo_liq)},
            "canceladas_a_excluir": canceladas, "sin_facturar_no_se_toca": sin_facturar, "en_liquidacion_y_no_en_erp": solo_liq[:300], "conciliacion_erp_vs_sheet": concil}


def aplicar_canceladas(db: Session, ids: list[str], desde, hasta) -> dict:
    """Excluye (motivo CANCELADA_FRAVEGA) SOLO los ids confirmados que el cruce clasifica como cancelados; los «sin facturar» se rechazan y se informan."""
    plan = cruce_liquidacion(db, desde, hasta)
    ok = {p["id"] for p in plan["canceladas_a_excluir"]}
    pedidas = [i for i in (base_de(x) for x in ids) if i]
    rechazadas = [{"id": i, "motivo": "sin facturar (no se toca)" if i in {p["id"] for p in plan["sin_facturar_no_se_toca"]} else "no figura como cancelada en el cruce"} for i in pedidas if i not in ok]
    r = aplicar(db, [i for i in pedidas if i in ok], origen="cruce liquidación", motivo=MotivoExclusion.CANCELADA_FRAVEGA) if any(i in ok for i in pedidas) else {"ordenes_excluidas": 0}
    return {"excluidas": r.get("ordenes_excluidas", 0), "rechazadas": rechazadas}


def _resolver_ordenes(db: Session, tokens: list[str]) -> list[dict]:
    """Cada token puede ser el número de orden de Ecom (1430014) o un id de Frávega (v95510549…): devuelve {token, numero_orden, orden_externa, venta} (venta None si no se encontró)."""
    out = []
    for t in tokens:
        t = str(t).strip()
        if not t:
            continue
        vs = db.query(VentaEcom).filter(VentaEcom.numero_orden == t).all()
        if not vs and base_de(t):
            vs = [v for v in db.query(VentaEcom).filter(VentaEcom.orden_externa.isnot(None)).all() if base_de(v.orden_externa) == base_de(t)]
        if not vs:
            out.append({"token": t, "numero_orden": None, "orden_externa": base_de(t) if base_de(t) else None, "venta": None})
        for v in vs:
            out.append({"token": t, "numero_orden": v.numero_orden, "orden_externa": v.orden_externa, "venta": v})
    return out


def lineas_guardadas(db: Session, tokens: list[str]) -> dict:
    """SOLO LECTURA. Para cada orden: las filas de `liquidacion_fravega` que el ERP suma para su neto (una por quincena / «próxima liquidación»). Ojo: al cargar una liquidación el ERP YA netea dentro de cada
    quincena las líneas «Facturación» (+) y «Devolución» (−) de la orden y guarda UNA fila con el resultado; el concepto de cada línea original no se guarda (para verlo: `/lineas-liquidacion-archivo` con el Excel)."""
    filas = []
    for r in _resolver_ordenes(db, tokens):
        v = r["venta"]
        liq = []
        if r["orden_externa"]:
            b = base_de(r["orden_externa"])
            liq = sorted((f for f in db.query(LiquidacionFravega).all() if base_de(f.orden) == b), key=lambda f: (f.liquidacion_desde, f.liquidacion_hasta))
        neta = round(sum(float(f.valor_sku or 0) for f in liq), 2)
        filas.append({"token": r["token"], "numero_orden": r["numero_orden"], "orden_externa": r["orden_externa"], "fecha": v.fecha_creacion_venta.isoformat() if v and v.fecha_creacion_venta else None,
                      "estado_pago": v.estado_pago if v else None, "estado_venta": v.estado_venta if v else None, "excluida": bool(v.excluido) if v else None, "precio_final_ecom": float(v.precio_final or 0) if v else None,
                      "lineas": [{"orden_en_liquidacion": f.orden, "quincena": f"{f.liquidacion_desde:%d/%m/%Y}–{f.liquidacion_hasta:%d/%m/%Y}", "origen": f.archivo, "valor_sku_neto_de_devoluciones": float(f.valor_sku or 0),
                                  "comision": float(f.comision or 0), "fee_logistico": float(f.fee_logistico or 0)} for f in liq],
                      "valor_sku_neto_total": neta, "lo_que_la_deja_en_cero": (
                          "no hay filas de liquidación para esta orden" if not liq else
                          ("una sola quincena: dentro de ella Facturación y Devolución se anulan" if len(liq) == 1 else "la suma de las quincenas (venta en una, devolución en otra) da 0") if abs(neta) <= 0.005 else "el neto NO es 0")})
    return {"ordenes": filas, "nota": "Solo lectura; no se excluye ni se cambia nada."}


def lineas_de_excel(archivos: list[tuple[str, bytes]], tokens_orden_externa: set[str]) -> dict:
    """SOLO LECTURA. Las líneas ORIGINALES del «Detalle de Operaciones» de uno o más Excel de liquidación para esas órdenes (todas las columnas: tipo de operación, valor del sku, comisiones, fee…)."""
    import os
    import tempfile
    from .liquidacion_fravega import _COL_ORDEN, _etiqueta, leer_hojas_excel
    out: dict[str, list] = {}
    for nombre, datos in archivos:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as t:
            t.write(datos)
            ruta = t.name
        try:
            totales, detalle = leer_hojas_excel(ruta)
        finally:
            os.unlink(ruta)
        desde, hasta = totales.get("Liquidación desde:"), totales.get("Liquidación hasta:")
        actual = None
        for fila in detalle:
            if fila.get(_COL_ORDEN):
                actual = _etiqueta(fila[_COL_ORDEN])
            b = base_de(actual)
            if b and b in tokens_orden_externa:
                out.setdefault(b, []).append({"archivo": nombre, "quincena": f"{desde} – {hasta}", **{str(k): (v if isinstance(v, (int, float, str)) or v is None else str(v)) for k, v in fila.items()}})
    return out


@router.post("/lineas-liquidacion")
def ep_lineas(payload: dict) -> dict:
    """Solo lectura. Body `{"texto": "1424849 1425230 …"}` (números de orden de Ecom o ids v…): las filas de liquidación guardadas que forman el neto de cada orden."""
    tokens = re.findall(r"v\d{6,}|\d{5,}", str(payload.get("texto") or " ".join(str(x) for x in (payload.get("ids") or []))), re.IGNORECASE)
    with sesion() as db:
        return lineas_guardadas(db, tokens)


@router.post("/lineas-liquidacion-archivo")
async def ep_lineas_archivo(texto: str = Form(...), archivos: list[UploadFile] = File(...)) -> dict:
    """Solo lectura. Sube el/los Excel de liquidación y las órdenes: devuelve las líneas originales (Facturación / Devolución con sus importes) de cada una, para ver qué la deja en 0."""
    tokens = re.findall(r"v\d{6,}|\d{5,}", texto, re.IGNORECASE)
    with sesion() as db:
        res = lineas_guardadas(db, tokens)
    bases = {base_de(o["orden_externa"]) for o in res["ordenes"] if o["orden_externa"]}
    datos = [(a.filename or "liquidacion.xlsx", await a.read()) for a in archivos]
    originales = lineas_de_excel(datos, bases)
    for o in res["ordenes"]:
        o["lineas_originales_del_excel"] = originales.get(base_de(o["orden_externa"]) if o["orden_externa"] else "", [])
    return res


def buscar_ids_liquidacion(db: Session, ids: list[str]) -> dict:
    """Para ids de la liquidación que no cruzan con ninguna venta del ERP: qué dice la liquidación y si el ERP tiene la orden por otro camino (solo lectura). Evidencia, en este orden:
    1. el id aparece dentro de `orden_externa` / `numero_orden` / `observacion` de alguna venta (el id base puede venir con otro sufijo o prefijo);
    2. una venta de Frávega del ERP SIN id de Frávega (Ecom no trajo `ownerData.ownerId`, así que no cruza nunca) con el mismo importe que la liquidación (±$1) y de fecha cercana;
    3. si no, no entró al ERP: la ingesta solo trae las órdenes que Ecom devuelve cobradas (abiertas / cerradas) del día; el motivo exacto hay que mirarlo en Ecom (esta herramienta no consulta Ecom ni Frávega)."""
    ids = list(OrderedDict.fromkeys(i for i in (base_de(x) for x in ids) if i))
    liqs: dict[str, list] = {}
    for f in db.query(LiquidacionFravega).all():
        b = base_de(f.orden)
        if b in ids:
            liqs.setdefault(b, []).append(f)
    ventas = db.query(VentaEcom).filter(VentaEcom.fecha_creacion_venta >= ALCANCE_DESDE - timedelta(days=45)).all()
    fr = [v for v in ventas if "fravega" in (v.canal_de_venta or "").lower().replace("á", "a")]
    con_liq = {base_de(f.orden) for f in db.query(LiquidacionFravega).all()}
    out = []
    for b in ids:
        fl = liqs.get(b, [])
        neto = round(sum(float(f.valor_sku or 0) for f in fl), 2)
        desde_l = min((f.liquidacion_desde for f in fl), default=None)
        hasta_l = max((f.liquidacion_hasta for f in fl), default=None)
        num = b.lstrip("vV")
        textual = [v for v in ventas if any(num in (x or "") for x in (v.orden_externa, v.numero_orden, v.observacion))]
        por_importe = []
        if neto > 0 and desde_l:
            for v in fr:
                if v.excluido or (v.orden_externa and base_de(v.orden_externa) in con_liq) or abs(float(v.precio_final or 0) - neto) > 1.0 or not v.fecha_creacion_venta:
                    continue
                if desde_l - timedelta(days=45) <= v.fecha_creacion_venta <= hasta_l:
                    por_importe.append(v)
        fila = lambda v: {"numero_orden": v.numero_orden, "orden_externa": v.orden_externa, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "precio_final": float(v.precio_final or 0), "excluida": v.excluido}
        out.append({"id": b, "liquidacion_neta": neto, "filas_de_liquidacion": len(fl), "liquidacion": [f"{f.liquidacion_desde:%d/%m}–{f.liquidacion_hasta:%d/%m/%Y}" for f in fl],
                    "coincidencias_por_texto": [fila(v) for v in textual], "candidatas_por_importe_sin_id": [fila(v) for v in por_importe],
                    "conclusion": ("el ERP tiene la orden con otro id" if textual else ("posible venta del ERP SIN id de Frávega (mismo importe y fecha cercana): confirmar la orden y completar su orden_externa" if por_importe
                                   else "no está en el ERP: no entró por Ecom (ver motivo en Ecom)"))})
    return {"ids": len(ids), "resultado": out, "resumen": {"con_otro_id": sum(1 for x in out if x["coincidencias_por_texto"]), "posible_sin_id": sum(1 for x in out if not x["coincidencias_por_texto"] and x["candidatas_por_importe_sin_id"]),
                                                          "no_estan_en_el_erp": sum(1 for x in out if not x["coincidencias_por_texto"] and not x["candidatas_por_importe_sin_id"]), "neto_total": round(sum(x["liquidacion_neta"] for x in out), 2)}}


@router.post("/buscar-ids-liquidacion")
def ep_buscar_ids(payload: dict) -> dict:
    """Solo lectura. Body: `{"texto": "v95510549 v95511280 …"}` o `{"ids": [...]}`."""
    with sesion() as db:
        return buscar_ids_liquidacion(db, _ids_de(payload))


@router.post("/cruce-liquidacion")
def ep_cruce(payload: dict) -> dict:
    """Solo lectura. Body: `{"desde": "2026-12-01", "hasta": "2026-12-15"}`. Lee el Sheet si se puede."""
    from datetime import date as _d
    try:
        desde, hasta = _d.fromisoformat(payload["desde"]), _d.fromisoformat(payload["hasta"])
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=422, detail="desde y hasta: fechas YYYY-MM-DD.")
    filas = None
    try:
        from . import cierre_erp_sheet as C, correccion_costo_cero as CC
        filas = C.leer_sheet(CC._hoja())
    except Exception:  # noqa: BLE001
        filas = None
    with sesion() as db:
        res = cruce_liquidacion(db, desde, hasta, filas)
        db.rollback()
    return res


@router.post("/aplicar-canceladas")
def ep_aplicar_canceladas(payload: dict) -> dict:
    """Excluye las canceladas CONFIRMADAS: `{"ids": [...], "desde": ..., "hasta": ..., "confirmar": true}`. Las «sin facturar» se rechazan siempre."""
    from datetime import date as _d
    if payload.get("confirmar") is not True:
        raise HTTPException(status_code=422, detail="Falta confirmar: true (simulá primero con /cruce-liquidacion).")
    try:
        desde, hasta = _d.fromisoformat(payload["desde"]), _d.fromisoformat(payload["hasta"])
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=422, detail="desde y hasta: fechas YYYY-MM-DD.")
    _bloqueo()
    with sesion() as db:
        return aplicar_canceladas(db, _ids_de(payload), desde, hasta)
