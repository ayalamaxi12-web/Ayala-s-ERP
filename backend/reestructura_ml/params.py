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
    ("iva_pct", 21, "0.0", "IVA que se descuenta del precio de ML para el margen bruto estimado (el costo de Ecom es sin IVA)."),
    ("comision_ml_pct", 0, "0.0", "Comisión de ML (% del precio neto) para el margen estimado. 0 = margen ANTES de comisión y envío."),
]


def cargar_params(ruta: str | None = None) -> dict[str, float]:
    p = {k: v for k, v, _f, _d in PARAMS}
    if ruta:
        with open(ruta, encoding="utf-8") as f:
            ext = json.load(f)
        desconocidos = set(ext) - set(p)
        if desconocidos:
            raise ValueError(f"Parámetros desconocidos: {sorted(desconocidos)}")
        p.update(ext)
    return p
