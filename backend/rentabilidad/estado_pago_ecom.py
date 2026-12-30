"""Órdenes que el ERP tiene COBRADAS y que Ecom pasó después a Reembolsado / Cancelado / otro estado de pago (el ERP no actualiza `estado_pago` después de ingresar la orden). Pedido de Maxx, 2026-12-30
(caso 1438200, reembolsada en Ecom y cobrada en el ERP).

Tres pasos, como el resto de las herramientas (mismo esquema que `eliminadas_ecom`):

- `simular` (SOLO LECTURA en Ecom, ERP y Sheet; no escribe nada): pide a Ecom las órdenes activas y cerradas (`active` + `closed`) del rango de fechas de creación y compara su estado de pago con el del ERP.
  Salen las que el ERP cuenta (no excluidas) y cuyo estado de pago en Ecom ya no es Cobrado / Cobro Parcial. Además consulta puntualmente las órdenes que se le pidan (`ordenes`, por defecto 1438200).
  Las eliminadas (tab `trash`) las trata la herramienta de «Eliminadas en Ecom», no esta.
- `aplicar` (solo el ERP): guarda el estado de pago nuevo de Ecom en `venta_ecom.estado_pago` y excluye la venta con motivo `ESTADO_PAGO` (nada se borra). El valor anterior queda en `orden_estado_pago_ecom`.
  El motivo se ve en el ERP y en el «Cierre ERP vs Sheet» (que ya muestra el estado de pago como motivo de la exclusión): dejan de contar en facturación y rentabilidad.
- `revertir` (por orden): devuelve estado de pago, exclusión y motivo anteriores.

No escribe en Ecom, Mercado Libre, Mercado Pago ni el Sheet (el Sheet se refleja con el Cierre ERP vs Sheet).
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import date, datetime, timedelta

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from .db import sesion
from .eliminadas_ecom import DIAS_POR_DEFECTO, ESTADOS_VALIDOS, TAB_ELIMINADAS, VIGENCIA_SEG, LectorEcom, _cuenta, _nombre_estado
from .models import MotivoExclusion, OrdenEstadoPagoEcom, VentaEcom
from .rechequeo_ecom import norm_orden

router = APIRouter(prefix="/estado-pago-ecom", tags=["estado-pago-ecom"])
TABS_VIGENTES = ("active", "closed")
ORDENES_POR_DEFECTO = ("1438200",)
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}


def _prev(v: VentaEcom) -> dict:
    return {"id": v.id, "estado_pago": v.estado_pago, "excluido": v.excluido, "motivo_exclusion": getattr(v.motivo_exclusion, "value", v.motivo_exclusion)}


def simular(db: Session, lector, desde: date, hasta: date, ordenes: tuple | list = ORDENES_POR_DEFECTO, log=lambda t: None) -> dict:
    por_orden: dict[str, list[VentaEcom]] = {}
    for v in db.query(VentaEcom).all():
        por_orden.setdefault(norm_orden(v.numero_orden), []).append(v)
    ecom: dict[str, dict] = {}
    for tab in TABS_VIGENTES:
        log(f"Pidiendo a Ecom las órdenes del tab «{tab}» del {desde} al {hasta}…")
        for o in lector.tab(tab, desde, hasta, log):
            n = norm_orden(o.get("customOrderId") or o.get("id"))
            if n:
                ecom.setdefault(n, {"tab": tab, "paymentStatus": o.get("paymentStatus")})
    consultadas: list[dict] = []
    for n in dict.fromkeys(norm_orden(x) for x in ordenes if norm_orden(x)):
        vs = por_orden.get(n, [])
        fecha = next((v.fecha_creacion_venta for v in vs if v.fecha_creacion_venta), None)
        if fecha is None:
            consultadas.append({"numero_orden": n, "en_erp": False, "detalle": "no está en el ERP: no se sabe de qué día es para buscarla en Ecom"})
            continue
        log(f"Consultando la orden {n} en Ecom…")
        u = lector.ubicar(n, fecha)
        if u and u["tab"] in TABS_VIGENTES:
            ecom[n] = {"tab": u["tab"], "paymentStatus": u["paymentStatus"]}
        estado = _nombre_estado(lector, u["paymentStatus"]) if u else None
        consultadas.append({"numero_orden": n, "en_erp": True, "fecha": fecha.isoformat(), "estado_pago_erp": vs[0].estado_pago, "excluida_en_erp": all(v.excluido for v in vs),
                            "tab_ecom": u["tab"] if u else None, "estado_pago_ecom": estado,
                            "detalle": "no se encontró en ningún tab de Ecom ese día" if not u else ("ELIMINADA en Ecom: la trata «Eliminadas en Ecom»" if u["tab"] == TAB_ELIMINADAS else f"en Ecom: tab {u['tab']}, estado de pago «{estado}»")})
    a_actualizar, sin_cambio = [], 0
    for n, o in sorted(ecom.items()):
        vivas = [v for v in por_orden.get(n, []) if not v.excluido]
        if not vivas:
            continue
        nuevo = _nombre_estado(lector, o.get("paymentStatus"))
        if not nuevo or nuevo in ESTADOS_VALIDOS:
            sin_cambio += 1
            continue
        v0 = vivas[0]
        a_actualizar.append({"numero_orden": n, "fecha": v0.fecha_creacion_venta.isoformat() if v0.fecha_creacion_venta else None, "cuenta": _cuenta(v0), "canal": v0.canal_de_venta, "tab_ecom": o["tab"],
                             "estado_pago_erp": v0.estado_pago, "estado_pago_ecom": nuevo, "ventas": len(vivas),
                             "facturacion": float(sum((v.precio_final or 0) for v in vivas)), "rentabilidad": float(sum((v.rentabilidad or 0) for v in vivas))})
    por_cuenta: dict = {}
    por_mes: dict = {}
    por_estado: dict = {}
    for p in a_actualizar:
        for dic, k in ((por_cuenta, p["cuenta"]), (por_mes, (p["fecha"] or "sin fecha")[:7]), (por_estado, p["estado_pago_ecom"])):
            d = dic.setdefault(k, {"ordenes": 0, "facturacion": 0.0, "rentabilidad": 0.0})
            d["ordenes"] += 1
            d["facturacion"] = round(d["facturacion"] + p["facturacion"], 2)
            d["rentabilidad"] = round(d["rentabilidad"] + p["rentabilidad"], 2)
    res = {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "a_actualizar": a_actualizar, "consultadas": consultadas,
           "resumen": {"ordenes_de_ecom_leidas": len(ecom), "a_actualizar": len(a_actualizar), "sin_cambio": sin_cambio,
                       "facturacion_que_sale": round(sum(p["facturacion"] for p in a_actualizar), 2), "rentabilidad_que_sale": round(sum(p["rentabilidad"] for p in a_actualizar), 2),
                       "por_cuenta": dict(sorted(por_cuenta.items())), "por_mes": dict(sorted(por_mes.items())), "por_estado": dict(sorted(por_estado.items()))}}
    res["informe"] = informe(res)
    return res


def informe(r: dict) -> str:
    m = r["resumen"]
    L = [f"ESTADO DE PAGO CAMBIADO EN ECOM — SIMULACIÓN, no se escribió nada. Órdenes de Ecom (active + closed) del {r['desde']} al {r['hasta']}: {m['ordenes_de_ecom_leidas']}.",
         f"El ERP las tiene cobradas y Ecom ya no: {m['a_actualizar']} (facturación $ {m['facturacion_que_sale']:,.2f} · rentabilidad $ {m['rentabilidad_que_sale']:,.2f}). Sin cambio: {m['sin_cambio']}.", "", "Por estado en Ecom:"]
    L += [f"  {k}: {v['ordenes']} órdenes · facturación {v['facturacion']:,.2f} · rentabilidad {v['rentabilidad']:,.2f}" for k, v in m["por_estado"].items()]
    L += ["", "Por cuenta:"] + [f"  {k}: {v['ordenes']} órdenes · facturación {v['facturacion']:,.2f} · rentabilidad {v['rentabilidad']:,.2f}" for k, v in m["por_cuenta"].items()]
    L += ["", "Por mes:"] + [f"  {k}: {v['ordenes']} órdenes · facturación {v['facturacion']:,.2f} · rentabilidad {v['rentabilidad']:,.2f}" for k, v in m["por_mes"].items()]
    L += ["", "Órdenes consultadas una por una:"] + [f"  {c['numero_orden']}: {c['detalle']}" for c in r["consultadas"]]
    L += ["", "A actualizar:"] + [f"  {p['numero_orden']} · {p['fecha']} · {p['cuenta']} · ERP «{p['estado_pago_erp']}» → Ecom «{p['estado_pago_ecom']}» · $ {p['facturacion']:,.2f}" for p in r["a_actualizar"]]
    return "\n".join(L)


def aplicar(db: Session, plan: list[dict]) -> dict:
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    ahora = datetime.utcnow()
    hechas, salteadas = [], []
    for p in plan:
        n = p["numero_orden"]
        vs = [v for v in db.query(VentaEcom).filter(VentaEcom.numero_orden == n).all() if not v.excluido]
        if not vs:
            salteadas.append(n)
            continue
        previo = [_prev(v) for v in vs]
        for v in vs:
            v.estado_pago = p["estado_pago_ecom"]
            v.excluido = True
            v.motivo_exclusion = MotivoExclusion.ESTADO_PAGO
        a = db.query(OrdenEstadoPagoEcom).filter_by(numero_orden=n).first()
        if a is None:
            db.add(OrdenEstadoPagoEcom(numero_orden=n, lote=lote, estado="aplicada", estado_pago_anterior=previo[0]["estado_pago"], estado_pago_nuevo=p["estado_pago_ecom"], ventas_afectadas={"ventas": previo}, creado=ahora))
        else:
            a.lote, a.estado, a.estado_pago_anterior, a.estado_pago_nuevo, a.ventas_afectadas, a.creado = lote, "aplicada", previo[0]["estado_pago"], p["estado_pago_ecom"], {"ventas": previo}, ahora
        hechas.append(n)
    db.flush()
    return {"lote": lote, "actualizadas": hechas, "sin_ventas_vivas": salteadas}


def revertir(db: Session, numero_orden: str) -> dict:
    a = db.query(OrdenEstadoPagoEcom).filter_by(numero_orden=norm_orden(numero_orden), estado="aplicada").first()
    if a is None:
        raise HTTPException(404, "Esa orden no figura como actualizada por «estado de pago de Ecom».")
    previos = {x["id"]: x for x in (a.ventas_afectadas or {}).get("ventas", [])}
    for v in db.query(VentaEcom).filter(VentaEcom.id.in_(list(previos) or [""])).all():
        x = previos[v.id]
        v.estado_pago = x["estado_pago"]
        v.excluido = bool(x["excluido"])
        v.motivo_exclusion = MotivoExclusion(x["motivo_exclusion"]) if x["motivo_exclusion"] else None
    a.estado = "revertida"
    db.flush()
    return {"numero_orden": a.numero_orden, "ventas_restauradas": len(previos)}


def _job(job_id: str, desde: date, hasta: date, ordenes: list[str]) -> None:
    j = _simulaciones[job_id]
    try:
        with sesion() as db:
            res = simular(db, LectorEcom(), desde, hasta, ordenes, log=j["log"].append)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['a_actualizar']} órdenes con el estado de pago cambiado en Ecom.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular(payload: dict | None = None) -> dict:
    """Simulación (no escribe nada). `{"desde","hasta","ordenes"}` opcionales (por defecto los últimos 120 días y la 1438200)."""
    p = payload or {}
    try:
        hasta = date.fromisoformat(p["hasta"]) if p.get("hasta") else date.today()
        desde = date.fromisoformat(p["desde"]) if p.get("desde") else hasta - timedelta(days=DIAS_POR_DEFECTO)
    except ValueError:
        raise HTTPException(422, "Fechas: AAAA-MM-DD.")
    if desde > hasta:
        raise HTTPException(422, "«desde» no puede ser posterior a «hasta».")
    ordenes = [norm_orden(x) for x in (p.get("ordenes") or ORDENES_POR_DEFECTO)][:20]
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"epe_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job, args=(job_id, desde, hasta, ordenes), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    """Actualiza el estado de pago y excluye (motivo ESTADO_PAGO) lo que mostró UNA simulación (`revision_id`; vale 60 min, un solo uso). Solo ERP."""
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or time.time() - j.get("en", 0) > VIGENCIA_SEG:
        raise HTTPException(409, "Primero hay que simular (esa simulación no existe, ya se usó o pasó más de una hora): apretá «Simular».")
    plan = j["result"]["a_actualizar"]
    if not plan:
        raise HTTPException(409, "No hay nada para actualizar.")
    with sesion() as db:
        r = aplicar(db, plan)
        db.commit()
    _simulaciones.pop(str(payload["revision_id"]), None)
    return r


@router.post("/revertir")
def ep_revertir(payload: dict) -> dict:
    with sesion() as db:
        r = revertir(db, str(payload.get("numero_orden") or ""))
        db.commit()
    return r


@router.get("/aplicadas")
def ep_aplicadas() -> dict:
    with sesion() as db:
        filas = db.query(OrdenEstadoPagoEcom).order_by(OrdenEstadoPagoEcom.creado.desc()).limit(500).all()
        return {"filas": [{"numero_orden": a.numero_orden, "estado": a.estado, "lote": a.lote, "estado_pago_anterior": a.estado_pago_anterior, "estado_pago_nuevo": a.estado_pago_nuevo,
                           "creado": a.creado.isoformat() if a.creado else None} for a in filas]}
