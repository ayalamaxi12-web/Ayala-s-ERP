"""Plan de cuotas por SKU de Frávega (tabla editable con vigencia), lectura automática desde el Seller Center, reporte de estimación contra real por SKU y alerta de cambio de plan.

Por qué: Frávega cobra una comisión base + una financiera que depende del plan de cuotas de la publicación (15 % + 10,6 % en 6 cuotas, + 16,6 % en 12, etc.) y cambia por bloques de fechas. Para que el costo salga bien desde que entra la
orden (sin esperar la liquidación quincenal) se estima, en este orden: 1) la tabla `fravega_plan_sku` (editable por Maxx; vigencia desde una fecha), 2) la ÚLTIMA orden liquidada del mismo SKU por fecha de compra
(`persistencia._historico_fravega`; con 979 operaciones del 1/11 al 15/12 acierta 99 % y el costo total erra +0,05 %), 3) el promedio de las liquidadas, 4) el 25,6 % por defecto. La liquidación real (quincenal o «próxima liquidación»
del Seller Center) siempre manda. Todo SOLO LECTURA del lado de Frávega.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from .db import sesion
from .models import FravegaPlanSku, LiquidacionFravega, VentaEcom
from .pricing_pm import norm_sku

router = APIRouter(prefix="/fravega-planes", tags=["fravega-planes"])
UMBRAL_CAMBIO_PLAN = Decimal("0.005")        # 0,5 puntos de comisión: por debajo es redondeo, por encima es otro plan
UMBRAL_ACIERTO = Decimal("0.005")


def _ahora() -> datetime:
    return datetime.utcnow()


def plan_vigente(db: Session, sku_norm: str, fecha: date | None = None) -> FravegaPlanSku | None:
    """La fila de la tabla vigente para el SKU en esa fecha de compra (None = hoy): la de `vigente_desde` más reciente que no sea posterior."""
    f = fecha or date.today()
    return (db.query(FravegaPlanSku).filter(FravegaPlanSku.sku == sku_norm, FravegaPlanSku.vigente_desde <= f)
            .order_by(FravegaPlanSku.vigente_desde.desc()).first())


def _fila(p: FravegaPlanSku) -> dict:
    return {"id": p.id, "sku": p.sku, "vigente_desde": p.vigente_desde.isoformat(), "comision_base": float(p.comision_base) if p.comision_base is not None else None, "financiera": float(p.financiera or 0),
            "fee_logistico": float(p.fee_logistico) if p.fee_logistico is not None else None, "origen": p.origen, "plan_nombre": p.plan_nombre, "nota": p.nota}


def _pct(x) -> Decimal:
    """Acepta 0,106 o 10,6 (porcentaje) y devuelve la fracción."""
    d = Decimal(str(x).replace(",", ".")) if x not in (None, "") else Decimal(0)
    return d / 100 if d > 1 else d


def guardar_plan(db: Session, sku: str, vigente_desde: date, financiera, comision_base=None, fee_logistico=None, nota: str | None = None, origen: str = "manual", plan_nombre: str | None = None) -> FravegaPlanSku:
    s = norm_sku(sku)
    if not s:
        raise ValueError("Falta el SKU.")
    fin = _pct(financiera)
    if not (0 <= fin <= Decimal("0.6")):
        raise ValueError("La financiera tiene que estar entre 0 y 60 %.")
    base = _pct(comision_base) if comision_base not in (None, "") else None
    fee = Decimal(str(fee_logistico).replace(",", ".")) if fee_logistico not in (None, "") else None
    p = db.query(FravegaPlanSku).filter_by(sku=s, vigente_desde=vigente_desde).first()
    if p is None:
        p = FravegaPlanSku(sku=s, vigente_desde=vigente_desde, creado=_ahora())
        db.add(p)
    p.comision_base, p.financiera, p.fee_logistico, p.nota, p.origen, p.plan_nombre, p.actualizado = base, fin, fee, (nota or None), origen, plan_nombre, _ahora()
    db.flush()
    return p


# ───────────────────────── estimación contra real, alerta de cambio de plan, fee ─────────────────────────
def _liquidadas(db: Session) -> list[dict]:
    """Una fila por orden liquidada (suma de sus liquidaciones) cruzada con su venta del ERP: SKU, fecha de compra, precio, unidades, comisión y fee reales."""
    por_orden: dict[str, dict] = {}
    for f in db.query(LiquidacionFravega).all():
        d = por_orden.setdefault(f.orden, {"comision": Decimal(0), "fee": Decimal(0), "desde": f.liquidacion_desde, "hasta": f.liquidacion_hasta})
        d["comision"] += f.comision
        d["fee"] += f.fee_logistico
        d["desde"], d["hasta"] = min(d["desde"], f.liquidacion_desde), max(d["hasta"], f.liquidacion_hasta)
    out = []
    for v in db.query(VentaEcom).filter(VentaEcom.orden_externa.isnot(None)).all():
        d = por_orden.get(v.orden_externa)
        if not d or not v.skus_vendidos or "," in v.skus_vendidos or not v.precio_final or v.precio_final <= 0 or d["comision"] <= 0:
            continue
        out.append({"orden": v.orden_externa, "numero_orden": v.numero_orden, "sku": norm_sku(v.skus_vendidos), "fecha": v.fecha_creacion_venta or date.min, "precio": v.precio_final,
                    "unidades": v.unidades, "usuario": v.usuario_integracion, "comision": d["comision"], "fee": d["fee"], "tasa": d["comision"] / v.precio_final, "liq_desde": d["desde"], "liq_hasta": d["hasta"]})
    return sorted(out, key=lambda x: (x["fecha"], x["numero_orden"]))


def reporte_estimacion(db: Session, desde: date | None = None, hasta: date | None = None) -> dict:
    """Estimación contra real por SKU de las órdenes cuya liquidación cae en [desde, hasta] (todas si no se pasan): para cada orden, lo que se habría estimado ANTES de liquidarla (tabla de planes del SKU en esa fecha, si no
    la última liquidada anterior del SKU, si no el promedio de lo anterior) contra su comisión y fee reales. `alertas_cambio_de_plan`: SKUs cuyo % real cambió respecto de la orden liquidada anterior del mismo SKU en más de
    0,5 puntos (señal de cambio de plan de cuotas), con el % anterior y el nuevo y la fecha."""
    filas = _liquidadas(db)
    ultima: dict[str, dict] = {}
    acum_com, acum_pre = Decimal(0), Decimal(0)
    por_sku: dict[str, dict] = {}
    alertas: dict[str, dict] = {}
    tot = {"ordenes": 0, "aciertos": 0, "comision_real": Decimal(0), "comision_estimada": Decimal(0), "fee_real": Decimal(0), "fee_estimado": Decimal(0)}
    for o in filas:
        sku, pf = o["sku"], o["precio"]
        plan = plan_vigente(db, sku, o["fecha"])
        previa = ultima.get(sku)
        if plan is not None:
            base = plan.comision_base if plan.comision_base is not None else Decimal("0.15")
            t_est, fuente = base + plan.financiera, "tabla"
            f_est = plan.fee_logistico if plan.fee_logistico is not None else (previa["fee"] if previa else None)
        elif previa is not None:
            t_est, f_est, fuente = previa["tasa"], previa["fee"], "última liquidada del SKU"
        elif acum_pre > 0:
            t_est, f_est, fuente = acum_com / acum_pre, None, "promedio"
        else:
            t_est, f_est, fuente = Decimal("0.256"), None, "25,6 % por defecto"
        en_ventana = (desde is None or o["liq_hasta"] >= desde) and (hasta is None or o["liq_desde"] <= hasta)
        if en_ventana:
            d = por_sku.setdefault(sku, {"sku": sku, "ordenes": 0, "aciertos": 0, "comision_real": Decimal(0), "comision_estimada": Decimal(0), "fee_real": Decimal(0), "fee_estimado": Decimal(0), "fuentes": defaultdict(int)})
            ok = abs(t_est - o["tasa"]) <= UMBRAL_ACIERTO
            d["ordenes"] += 1
            d["aciertos"] += ok
            d["comision_real"] += o["comision"]
            d["comision_estimada"] += pf * t_est
            d["fee_real"] += o["fee"]
            d["fee_estimado"] += f_est if f_est is not None else o["fee"]
            d["fuentes"][fuente] += 1
            for k, v in (("ordenes", 1), ("aciertos", ok)):
                tot[k] += v
            tot["comision_real"] += o["comision"]
            tot["comision_estimada"] += pf * t_est
            tot["fee_real"] += o["fee"]
            tot["fee_estimado"] += f_est if f_est is not None else o["fee"]
            if previa is not None and abs(previa["tasa"] - o["tasa"]) > UMBRAL_CAMBIO_PLAN:
                a = alertas.setdefault(sku, {"sku": sku, "cambios": []})
                a["cambios"].append({"fecha": o["fecha"].isoformat(), "orden": o["numero_orden"], "porcentaje_anterior": round(float(previa["tasa"]) * 100, 2), "porcentaje_nuevo": round(float(o["tasa"]) * 100, 2),
                                     "en_tabla_de_planes": float(plan.comision_base if plan and plan.comision_base is not None else Decimal("0.15")) * 100 + float(plan.financiera) * 100 if plan else None})
        ultima[sku] = {"tasa": o["tasa"], "fee": o["fee"]}
        acum_com += o["comision"]
        acum_pre += pf
    skus = []
    for d in por_sku.values():
        e_com = d["comision_estimada"] - d["comision_real"]
        skus.append({"sku": d["sku"], "ordenes": d["ordenes"], "aciertos": d["aciertos"], "comision_real": round(float(d["comision_real"]), 2), "comision_estimada": round(float(d["comision_estimada"]), 2),
                     "error_comision": round(float(e_com), 2), "fee_real": round(float(d["fee_real"]), 2), "fee_estimado": round(float(d["fee_estimado"]), 2), "fuentes": dict(d["fuentes"])})
    skus.sort(key=lambda x: -abs(x["error_comision"]))
    costo_real, costo_est = tot["comision_real"] + tot["fee_real"], tot["comision_estimada"] + tot["fee_estimado"]
    return {"rango": [desde.isoformat() if desde else None, hasta.isoformat() if hasta else None],
            "resumen": {"ordenes": tot["ordenes"], "acierto_pct": round(100 * tot["aciertos"] / tot["ordenes"], 1) if tot["ordenes"] else None, "comision_real": round(float(tot["comision_real"]), 2),
                        "comision_estimada": round(float(tot["comision_estimada"]), 2), "fee_real": round(float(tot["fee_real"]), 2), "fee_estimado": round(float(tot["fee_estimado"]), 2),
                        "error_costo_total_pct": round(float((costo_est - costo_real) / costo_real * 100), 2) if costo_real else None, "skus_con_cambio_de_plan": len(alertas)},
            "por_sku": skus, "alertas_cambio_de_plan": sorted(alertas.values(), key=lambda a: a["sku"])}


def fee_por_sku(db: Session) -> dict:
    """Qué hace que órdenes del mismo SKU paguen fee distinto: por SKU, los valores de fee y cuántas órdenes de cada uno, con las unidades, el precio y el mes de las que se apartan del fee más frecuente; más promedios globales
    por unidades y por franja de precio. El ERP NO tiene peso ni zona de entrega: si el fee cambia sin que cambien unidades ni precio, falta ese dato (Seller Center)."""
    filas = [o for o in _liquidadas(db) if o["fee"] > 0]
    por_sku: dict[str, list] = defaultdict(list)
    for o in filas:
        por_sku[o["sku"]].append(o)
    skus, variables = [], 0
    for sku, os_ in por_sku.items():
        cuenta: dict[Decimal, int] = defaultdict(int)
        for o in os_:
            cuenta[o["fee"].quantize(Decimal("0.01"))] += 1
        if len(cuenta) < 2:
            continue
        variables += 1
        moda = max(cuenta.items(), key=lambda x: x[1])[0]
        otras = [{"orden": o["numero_orden"], "fecha": o["fecha"].isoformat(), "fee": float(o["fee"]), "unidades": o["unidades"], "precio_final": float(o["precio"]), "mes": o["fecha"].isoformat()[:7], "cuenta": o["usuario"]}
                 for o in os_ if o["fee"].quantize(Decimal("0.01")) != moda]
        skus.append({"sku": sku, "ordenes": len(os_), "fee_mas_frecuente": float(moda), "valores": {str(k): v for k, v in sorted(cuenta.items())}, "ordenes_con_otro_fee": otras[:30]})
    skus.sort(key=lambda x: -len(x["ordenes_con_otro_fee"]))
    por_unid: dict = defaultdict(lambda: [0, Decimal(0)])
    for o in filas:
        k = str(o["unidades"] or "s/d")
        por_unid[k][0] += 1
        por_unid[k][1] += o["fee"]
    precios = sorted(o["precio"] for o in filas)
    cortes = [precios[int(len(precios) * q)] for q in (0.25, 0.5, 0.75)] if precios else []
    franja = lambda p: sum(p > c for c in cortes)
    por_franja: dict = defaultdict(lambda: [0, Decimal(0)])
    for o in filas:
        k = franja(o["precio"])
        por_franja[k][0] += 1
        por_franja[k][1] += o["fee"]
    return {"ordenes_con_fee": len(filas), "skus_con_fee_variable": variables, "skus": skus[:60],
            "fee_promedio_por_unidades": {k: {"ordenes": n, "fee_promedio": round(float(t / n), 2)} for k, (n, t) in sorted(por_unid.items())},
            "fee_promedio_por_franja_de_precio": {f"Q{k + 1}": {"ordenes": n, "fee_promedio": round(float(t / n), 2)} for k, (n, t) in sorted(por_franja.items())},
            "cortes_de_precio": [float(c) for c in cortes],
            "nota": "El ERP no guarda peso ni zona de entrega; si el fee cambia sin que cambien unidades ni precio, esos datos hay que traerlos del Seller Center."}


# ───────────────────────── Seller Center (solo lectura) ─────────────────────────
def leer_planes_seller_center(items: list[dict], db: Session) -> dict:
    """Arma, SIN escribir, las filas de la tabla a partir del plan que cada publicación tiene hoy en el Seller Center (`associatedPlan`: nombre, `commission`, desde, hasta). Interpreta `commission` como el costo FINANCIERO del plan
    (en % o fracción) —SUPUESTO— y lo compara con el % de la última orden liquidada del SKU (comisión base 15 % + financiera): `coincide` dice si esa lectura es razonable."""
    h = {o["sku"]: o for o in _liquidadas(db)}                       # última por fecha (la lista viene ordenada: queda la última)
    filas, sin_plan = [], 0
    for it in items:
        plan = it.get("plan")
        if not plan or not plan.get("comision") and plan.get("comision") != 0:
            sin_plan += 1
            continue
        sku = norm_sku(it.get("ref_id"))
        if not sku:
            continue
        fin = _pct(plan["comision"])
        desde = None
        try:
            desde = datetime.fromisoformat(str(plan.get("desde")).replace("Z", "+00:00")).date() if plan.get("desde") else None
        except ValueError:
            desde = None
        ultima = h.get(sku)
        estimada = Decimal("0.15") + fin
        filas.append({"sku": sku, "plan": plan.get("nombre"), "cuotas": plan.get("cuotas"), "financiera": float(fin), "vigente_desde": (desde or date.today()).isoformat(), "hasta": plan.get("hasta"),
                      "porcentaje_ultima_liquidada": round(float(ultima["tasa"]) * 100, 2) if ultima else None, "porcentaje_segun_plan": round(float(estimada) * 100, 2),
                      "coincide": (abs(ultima["tasa"] - estimada) <= UMBRAL_ACIERTO) if ultima else None})
    con = [f for f in filas if f["coincide"] is not None]
    return {"publicaciones": len(items), "sin_plan": sin_plan, "filas": filas, "con_comparacion": len(con), "coinciden": sum(1 for f in con if f["coincide"]),
            "nota": "Solo lectura de Frávega. Si «coinciden» es bajo, `commission` no es el costo financiero y no se debe aplicar."}


def aplicar_planes_seller_center(db: Session, filas: list[dict]) -> dict:
    nuevos = actualizados = saltados = 0
    for f in filas:
        d = date.fromisoformat(f["vigente_desde"])
        previa = db.query(FravegaPlanSku).filter_by(sku=f["sku"], vigente_desde=d).first()
        if previa is not None and previa.origen == "manual":
            saltados += 1                                             # lo que cargó Maxx a mano no se pisa
            continue
        guardar_plan(db, f["sku"], d, f["financiera"], None, None, None, "seller_center", f.get("plan"))
        nuevos, actualizados = nuevos + (previa is None), actualizados + (previa is not None)
    return {"nuevos": nuevos, "actualizados": actualizados, "saltados_manuales": saltados}


# ───────────────────────── endpoints ─────────────────────────
@router.get("")
def ep_listar(sku: str | None = None) -> dict:
    with sesion() as db:
        q = db.query(FravegaPlanSku)
        if sku:
            q = q.filter(FravegaPlanSku.sku == norm_sku(sku))
        return {"filas": [_fila(p) for p in q.order_by(FravegaPlanSku.sku, FravegaPlanSku.vigente_desde.desc()).limit(2000).all()]}


@router.post("")
def ep_guardar(payload: dict) -> dict:
    """Alta o cambio de un plan: `{"sku", "vigente_desde": "2026-12-01", "financiera": 10.6, "comision_base": 15 (opcional), "fee_logistico": 6159 (opcional), "nota"}`."""
    try:
        d = date.fromisoformat(str(payload.get("vigente_desde")))
        with sesion() as db:
            return _fila(guardar_plan(db, str(payload.get("sku") or ""), d, payload.get("financiera"), payload.get("comision_base"), payload.get("fee_logistico"), payload.get("nota")))
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.delete("/{plan_id}")
def ep_borrar(plan_id: str) -> dict:
    with sesion() as db:
        p = db.get(FravegaPlanSku, plan_id)
        if p is None:
            raise HTTPException(status_code=404, detail="No existe ese plan.")
        db.delete(p)
    return {"borrado": plan_id}


def no_recalculadas(estimadas: list, r) -> list[dict]:
    """Las ventas estimadas que «Recalcular estimadas» NO recalculó, cada una con su motivo (antes solo se informaba el total: «199 ventas de 239 órdenes»)."""
    actualizadas = set(r.ventas_actualizadas)
    canceladas = set(r.canceladas_observadas)
    out = []
    for v in sorted(estimadas, key=lambda x: (x.fecha_creacion_venta or date.min, x.numero_orden)):
        if v.numero_orden in actualizadas:
            continue
        if v.numero_orden in canceladas:
            motivo = "la liquidación de Frávega la deja en venta neta 0 (devuelta o cancelada): se deja con la estimación y la observación «posible desync»; decidí en «Devoluciones de Frávega» (candidatas)"
        elif not v.orden_externa:
            motivo = "la venta no tiene id de Frávega (orden_externa vacío): no se puede cruzar con la liquidación ni recalcular por orden"
        else:
            motivo = "no se recalculó (motivo no identificado)"
        out.append({"numero_orden": v.numero_orden, "orden_externa": v.orden_externa, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "motivo": motivo,
                    "en_alcance_desde_septiembre": bool(v.fecha_creacion_venta and v.fecha_creacion_venta >= date(2026, 9, 1)), "precio_final": float(v.precio_final or 0), "excluida": bool(v.excluido)})
    return out


@router.post("/recalcular-estimadas")
def ep_recalcular() -> dict:
    """Vuelve a estimar (solo en el ERP) las ventas de Frávega que siguen sin liquidar, con la tabla de planes y la última liquidada del SKU. No toca el Sheet (eso lo lleva «Sincronizar Frávega con el Sheet»)."""
    from .persistencia import ventas_fravega_estimadas, _reaplicar_ventas, ResultadoLiquidacionFravega
    with sesion() as db:
        estimadas = ventas_fravega_estimadas(db)
        ordenes = sorted({v.orden_externa for v in estimadas if v.orden_externa})
        r = ResultadoLiquidacionFravega()
        _reaplicar_ventas(db, ordenes, r)
        return {"ordenes": len(ordenes), "ventas_recalculadas": len(r.ventas_actualizadas), "ventas_estimadas": len(estimadas), "no_recalculadas": no_recalculadas(estimadas, r)}


@router.get("/reporte-estimacion")
def ep_reporte(desde: str | None = None, hasta: str | None = None) -> dict:
    """Estimación contra real por SKU + alerta de cambio de plan (solo lectura)."""
    try:
        d = date.fromisoformat(desde) if desde else None
        h = date.fromisoformat(hasta) if hasta else None
    except ValueError:
        raise HTTPException(status_code=422, detail="desde / hasta: YYYY-MM-DD.")
    with sesion() as db:
        return reporte_estimacion(db, d, h)


@router.get("/fee-por-sku")
def ep_fee() -> dict:
    with sesion() as db:
        return fee_por_sku(db)


@router.post("/seller-center")
def ep_seller_center(payload: dict) -> dict:
    """Lee los planes del Seller Center (solo lectura en Frávega). Sin `aplicar` solo muestra; con `{"aplicar": true, "confirmar": true}` guarda en la tabla las filas (sin pisar las manuales)."""
    from fravega_catalogo import traer_items
    from .fravega_seller import FravegaNoConfigurado, SesionFravegaVencida
    try:
        items = traer_items()
    except (FravegaNoConfigurado, SesionFravegaVencida) as e:
        raise HTTPException(status_code=409, detail=str(e))
    with sesion() as db:
        res = leer_planes_seller_center(items, db)
        if payload.get("aplicar"):
            if payload.get("confirmar") is not True:
                raise HTTPException(status_code=422, detail="Falta confirmar: true.")
            res["aplicado"] = aplicar_planes_seller_center(db, res["filas"])
        else:
            db.rollback()
    res["filas"] = res["filas"][:500]
    return res
