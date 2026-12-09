"""Margen neto por PUBLICACIÓN — la cuenta oficial del ERP, sin fórmulas propias.

Llama a `rentabilidad.motor_precios.precio_a_margen` (canal ML) con parámetros armados desde las mismas fuentes que usa el ERP (`params.params_margen`):

    margen = venta sin IVA − costo (USD × TC) − comisión − cuotas − costo fijo − envío (todos SIN IVA, ÷ 1,21) − imp. cheque (s/ precio con IVA)
             − IIBB (s/ venta sin IVA) − costo por orden de Ecom           margen % = margen / venta sin IVA        (CRITERIOS_MARGEN §1, §8)

Cuotas: el plan sale de los `tags` de la publicación (`3x_campaign`, `cuota-simple-N`), como en Ofertas ML. Lo que el módulo NO resuelve se informa en «Reportes» (ver `FALTANTES`),
no se inventa. La planilla replica esta misma cuenta con fórmulas (`salida.py`) y un test las compara contra este motor.
"""
from __future__ import annotations

from decimal import Decimal

from ml_ofertas import _CUOTAS_TAG_RE
from rentabilidad.motor_precios import EntradaMotor, ParametrosMotor, Tramo, _sin_iva, precio_a_margen

from .ecom import norm_sku

D = lambda x: Decimal(str(x))  # noqa: E731

# Reglas pedidas que el módulo de rentabilidad NO tiene (o no resuelve por publicación): se listan en «Reportes» y NO se inventan.
FALTANTES = [
    ("Comisión de ML según tipo de publicación y categoría",
     "El motor usa UNA comisión (15,5 %) para toda publicación («comisión ML 15,5 % único por ahora», CRITERIOS_MARGEN §2). La tabla por categoría existe cargada pero sin usar y no hay regla por tipo (clásica / premium)."),
    ("Plan de cuotas «reducida» (5 %)",
     "El plan se detecta solo por tags de cuotas sin interés (3x_campaign, cuota-simple-N). Si una publicación tiene la cuota reducida, no se ve en la publicación: su margen no la descuenta."),
    ("Envío real por publicación",
     "No hay costo de envío por publicación en el módulo (solo el real de una venta puntual: `costo_envio_real`). Se usa la regla vigente: $0 bajo el umbral y el monto de envío desde el umbral."),
    ("Costo fijo real de la publicación",
     "El motor acepta el costo fijo que informa la API de ML, pero esta extracción no lo trae: se usa la tabla de tramos del módulo."),
    ("Aporte de ML en campañas / precio que paga el cliente",
     "El motor lo admite (`precio_cliente`) pero requiere leer las promociones; el margen se calcula al PRECIO PUBLICADO (si hay oferta tachada, el precio ya rebajado)."),
    ("Margen con el precio y el TC de cada venta pasada",
     "Es margen PROYECTADO: precio publicado hoy × costo vigente × TC del día (criterio del motor, CRITERIOS_MARGEN §7). Las unidades vendidas en 365 días se usan solo para ponderar."),
    ("Cantidad de unidades de packs / kits",
     "Solo se multiplica el costo cuando la vinculación de Ecom informa `cantidad`. Un pack vinculado sin cantidad muestra el margen de UNA unidad (inflado)."),
    ("IVA de un SKU distinto de 21 % / 10,5 %",
     "El ERP solo acepta esas dos alícuotas (`costos_ecom._factor_iva_de_tax`); cualquier otra, o sin dato, deja el margen sin calcular."),
]


def parametros_motor(P: dict) -> ParametrosMotor:
    """ParametrosMotor del canal ML sin base de datos: mismas claves que `cargar_parametros` + `aplicar_criterios_ml`."""
    valores = {("ML", "iva_cargos"): D(P["iva_cargos_ml"]), ("ML", "comision_general"): D(P["comision_ml"]), ("ML", "umbral_envio_gratis"): D(P["umbral_envio"]),
               ("ML", "imp_cheque"): D(P["imp_cheque"]), ("ML", "iibb"): D(P["iibb"]), ("ML", "costo_orden"): D(P["costo_orden"])}
    cuotas = {("ML", k.split("_", 1)[1]): D(v) for k, v in P.items() if k.startswith("cuota_")}
    tramos, desde, i = [], Decimal(0), 1
    while f"costo_fijo_techo_{i}" in P:
        techo = D(P[f"costo_fijo_techo_{i}"])
        tramos.append(Tramo(desde, techo, D(P[f"costo_fijo_monto_{i}"]), "precio"))
        desde, i = techo, i + 1
    return ParametrosMotor(valores=valores, cuotas=cuotas, tramos={"ml_costo_fijo": tramos})


def plan_cuotas(tags: list[str] | None) -> int | None:
    """Cuotas sin interés de la publicación (mismo criterio que `ml_ofertas._cuotas_sin_interes`: el N más alto entre los tags)."""
    n = []
    for t in tags or []:
        m = _CUOTAS_TAG_RE.match(t)
        if m:
            n.append(int(m.group(1) or m.group(2)))
    return max(n) if n else None


def costo_de_publicacion(skus: list[str], costos: dict, cantidad: float | None, kit: dict | None = None) -> tuple[float | None, float | None, str | None]:
    """(costo USD total, factor IVA, motivo si no se puede). Variantes con costos distintos = ambiguo: no se elige uno al azar (misma regla que `costos_ecom`)."""
    if not skus:
        return None, None, "sin SKU"
    cs, ivas = set(), set()
    for s in skus:
        c = costos.get(norm_sku(s))
        if c is None:
            return None, None, f"{s}: no figura en el catálogo de costos de Ecom"
        if c["estado"] != "ok" or not c["costo_usd"]:
            return None, None, {"ambiguo": f"{s}: variantes con costos distintos en Ecom", "sin_costo": f"{s}: sin costo cargado en Ecom (costo 0)"}.get(c["estado"], f"{s}: sin costo en Ecom")
        if c["iva_factor"] is None:
            return None, None, f"{s}: sin IVA (21 % / 10,5 %) en Ecom"
        cs.add(c["costo_usd"])
        ivas.add(c["iva_factor"])
    if kit:                                         # kit de productos distintos vinculados en Ecom: la suma de cantidad × costo de cada uno
        if len(ivas) > 1:
            return None, None, "kit con IVA distinto entre sus productos"
        return sum((kit.get(norm_sku(s)) or 1) * costos[norm_sku(s)]["costo_usd"] for s in skus), ivas.pop(), None
    if len(cs) > 1:
        return None, None, "variantes con costos distintos: el costo de la publicación es ambiguo"
    if len(ivas) > 1:
        return None, None, "variantes con IVA distinto"
    return cs.pop() * (cantidad or 1), ivas.pop(), None


def calcular(precio, costo_usd: float, iva_factor: float, plan: int | None, tc: float, P: dict, par: ParametrosMotor) -> dict:
    """Una publicación -> la cuenta completa del motor. Montos SIN IVA de lo que cobra ML (lo que entra en la cuenta), como el desglose del ERP."""
    e = EntradaMotor(canal="ML", costo=D(costo_usd) * D(tc), iva_factor=D(iva_factor), plan=str(plan) if plan else None, envio=D(P["envio_monto"]))
    d = precio_a_margen(D(precio), e, par)
    c = {k: float(_sin_iva(k, v)) for k, v in d.cargos.items()}
    return {"precio_sin_iva": float(d.venta_sin_iva), "costo_producto": c["costo"], "c_comision": c["comision"], "c_cuotas": c["cuotas"], "c_costo_fijo": c["costo_fijo"],
            "c_envio": c["envio"], "c_cheque": c["imp_cheque"], "c_iibb": c["iibb"], "c_orden": c.get("costo_orden", 0.0),
            "margen_monto": float(d.rentabilidad), "margen_pct": float(d.rentabilidad / d.venta_sin_iva) if d.venta_sin_iva else None}


def cantidad_pack(f: dict, cantidades: dict) -> tuple[float | None, float | None]:
    """Unidades del SKU en la publicación (pack), de la vinculación de Ecom (la misma fuente del módulo Full): se usa solo si el SKU de Ecom coincide con el que se está costeando.
    Si Ecom trae cantidades distintas para las variantes, no se elige una: queda sin cantidad (se costea 1) y se avisa en `vinculo_ecom`. Respaldo: el CSV de vínculos (`cantidades`)."""
    qs = {q for k, q in (f.get("ecom_pares") or {}).items() if k in f["skus_norm"]}
    if f.get("vinculo_ecom") == "coincide" and not f.get("kit") and len(qs) == 1:
        q = qs.pop()
        return q, q
    if f.get("vinculo_ecom") == "coincide" and len(qs) > 1:
        f["vinculo_ecom"] = "cantidades distintas entre variantes"
        return None, None
    c = cantidades.get(f["id"].upper()) if "ecom" in f["fuente_sku"] else None
    return c, c


def margen_de_fila(f: dict, costos: dict, cantidades: dict, P: dict, par: ParametrosMotor) -> None:
    """Completa en `f` (una publicación): costo_usd, iva_factor, plan_cuotas, margen_motivo y la cuenta (o None si no se puede)."""
    vacio = {k: None for k in ("precio_sin_iva", "costo_producto", "c_comision", "c_cuotas", "c_costo_fijo", "c_envio", "c_cheque", "c_iibb", "c_orden", "margen_monto", "margen_pct")}
    f.update(vacio, costo_usd=None, iva_factor=None, margen_motivo=None, pack_qty=None)
    f["plan_cuotas"] = plan_cuotas(f["tags"])
    if f["estado_match"] == "sin match":
        f["margen_motivo"] = "sin SKU"
    elif f["estado_match"] != "ok":
        f["margen_motivo"] = "variante sin resolver"
    elif not f["precio"] or f["precio"] <= 0:
        f["margen_motivo"] = "sin precio"
    else:
        cant, f["pack_qty"] = cantidad_pack(f, cantidades)
        costo, iva, motivo = costo_de_publicacion(f["skus"], costos, cant, f.get("kit"))
        f["costo_usd"], f["iva_factor"], f["margen_motivo"] = costo, iva, motivo
        if motivo is None:
            if f["plan_cuotas"] is not None and f"cuota_{f['plan_cuotas']}" not in P:
                f["margen_motivo"] = f"plan de {f['plan_cuotas']} cuotas sin costo cargado"
            else:
                f.update(calcular(f["precio"], costo, iva, f["plan_cuotas"], P["tc"], P, par))
    f["margen_total_365"] = f["margen_monto"] * f["ventas_365"] if f["margen_monto"] is not None else None
    f["venta_neta_365"] = f["precio_sin_iva"] * f["ventas_365"] if f["margen_monto"] is not None else None
