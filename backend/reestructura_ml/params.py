"""Cortes editables. Se escriben en la pestaña «Parámetros» y la fórmula de «clase» de la planilla los lee de ahí:
cambiar un valor en la planilla reclasifica al instante. `python -m reestructura_ml analizar --params otro.json` cambia los de arranque."""
from __future__ import annotations

import json

# (clave, valor, formato, descripción)
PARAMS: list[tuple[str, float, str, str]] = [
    ("gracia_dias", 120, "0", "Publicaciones con menos días de vida que esto quedan «Sin clasificar» (período de gracia)."),
    ("estrella_percentil_min", 80, "0", "Percentil mínimo (0-100, dentro de su categoría y cuenta) para ser Estrella."),
    ("estrella_tendencia_min", 0.85, "0%", "Tendencia mínima para Estrella (ventas 90 días vs. referencia). Sin historial = no frena."),
    ("estable_percentil_min", 40, "0", "Percentil mínimo para Estable. Por debajo = Débil (salvo que esté en alza)."),
    ("alza_tendencia", 1.20, "0%", "Tendencia a partir de la cual una publicación de percentil bajo cuenta como «en alza» (queda Estable, no Débil)."),
    ("alza_ventas90_min", 6, "0", "Unidades mínimas en los últimos 90 días para que el «alza» cuente (evita que 3 vs. 4 unidades parezca crecimiento)."),
    ("cayo_tendencia_max", 0.50, "0%", "Cayó: tendencia efectiva igual o menor a esto (ventas 90 días <= 50% de lo esperado)."),
    ("cayo_base90_min", 6, "0", "Cayó: unidades mínimas por 90 días en el período de referencia (para exigir «buen historial»)."),
    ("muerta_visitas_max", 30, "0", "Muerta: visitas máximas en 365 días para considerarlas «casi nulas»."),
    ("muerta_dias_activos_min", 330, "0", "Muerta: días con stock activo mínimos en los últimos 365 (12 meses de stock activo, con tolerancia)."),
    ("tendencia_dias_activos_min", 60, "0", "Días activos mínimos en un período de referencia para calcular tendencia con él."),
    ("percentil_min_publicaciones_categoria", 8, "0", "Si la categoría de esa cuenta tiene menos publicaciones clasificables, el percentil se calcula contra toda la cuenta."),
]


def lista_params() -> list[tuple[str, float, str, str]]:
    """Cortes de clasificación + parámetros de margen (estos salen del motor del ERP, no se copian: ver `params_margen`)."""
    return PARAMS + params_margen()


def cargar_criterios_ml(desde_db: bool = False) -> str:
    """Los criterios de ML que usa el motor son `ml_ofertas.PARAMS_ML`. Por defecto son los valores iniciales del código; con `desde_db` se leen los de la página
    «Criterios de precio» guardados en la base del ERP (RENT_DATABASE_URL), igual que hace `main._tarifas_actuales`. Devuelve de dónde salieron."""
    if not desde_db:
        return "valores iniciales del código (NO se leyó la página «Criterios de precio» del ERP: usar --criterios-db para leerla)"
    import criterios
    import mercados
    from rentabilidad import db as _db
    payload, info = mercados.foto_o_iniciales(_db.sesion)
    mercados.aplicar_criterios_ml(criterios.completar(payload["filas"]))
    return f"página «Criterios de precio» del ERP (origen: {info.get('origen', 'base')})"


def params_margen() -> list[tuple[str, float, str, str]]:
    """Parámetros de la cuenta de margen, leídos de las fuentes del módulo: `ml_ofertas.PARAMS_ML` (criterios de ML), `rentabilidad.seed.PRICING_PARAMETROS`
    (umbral de envío), `ml_ofertas.ENVIO_TRAMOS_DEFAULT` (monto de envío) y `motor_precios.IVA_SERVICIOS`. Nada se escribe a mano acá."""
    from ml_ofertas import ENVIO_TRAMOS_DEFAULT, PARAMS_ML
    from rentabilidad.motor_precios import IVA_SERVICIOS
    from rentabilidad.seed import PRICING_PARAMETROS
    seed = {(c, k): float(v) for c, k, v, _d in PRICING_PARAMETROS}
    f = float
    out = [
        ("iva_servicios", f(IVA_SERVICIOS), "0.00", "Lo que cobra ML (comisión, cuotas, costo fijo, envío) se descuenta SIN IVA: se divide por este factor (CRITERIOS_MARGEN §8)."),
        ("comision_ml", f(PARAMS_ML["comision"] / 100), "0.0%", "Comisión de ML sobre el precio con IVA. El módulo usa una única (15,5 %): no distingue tipo de publicación ni categoría."),
        ("iva_cargos_ml", seed[("ML", "iva_cargos")], "0%", "IVA que se suma a los cargos de ML antes de descontarlos (0: ML ya cobra con IVA incluido)."),
    ]
    for n, v in sorted(PARAMS_ML["cuotas"].items()):
        out.append((f"cuota_{n}", f(v / 100), "0.0%", f"Costo de {n} cuotas sin interés, % del precio (con IVA)."))
    finitos = [(t, m) for t, m in PARAMS_ML["tramos"] if t is not None]
    for i, (techo, monto) in enumerate(finitos, 1):
        out.append((f"costo_fijo_techo_{i}", f(techo), '"$"#,##0', f"Costo fijo por unidad, tramo {i}: rige para precios MENORES a este valor."))
        out.append((f"costo_fijo_monto_{i}", f(monto), '"$"#,##0.00', f"Costo fijo del tramo {i} (con IVA). Desde el último techo ML no cobra costo fijo."))
    out += [
        ("umbral_envio", seed[("ML", "umbral_envio_gratis")], '"$"#,##0', "Desde este precio el envío lo paga el vendedor."),
        ("envio_monto", f(ENVIO_TRAMOS_DEFAULT[-1][1]), '"$"#,##0.00', "Envío a cargo del vendedor (con IVA) cuando se desconoce el real de la publicación (regla de CRITERIOS_MARGEN §6)."),
        ("imp_cheque", f(PARAMS_ML["cheque"] / 100), "0.0%", "Impuesto al cheque, sobre el precio CON IVA."),
        ("iibb", f(PARAMS_ML["iibb"] / 100), "0.0%", "IIBB, sobre el precio SIN IVA."),
        ("costo_orden", f(PARAMS_ML["orden"]), '"$"#,##0.00', "Costo por orden de Ecom: monto fijo que se descuenta en toda venta (0 = apagarlo)."),
    ]
    return out


def cargar_params(ruta: str | None = None) -> dict[str, float]:
    p = {k: v for k, v, _f, _d in lista_params()}
    if ruta:
        with open(ruta, encoding="utf-8") as f:
            ext = json.load(f)
        desconocidos = set(ext) - set(p)
        if desconocidos:
            raise ValueError(f"Parámetros desconocidos: {sorted(desconocidos)}")
        p.update(ext)
    return p
