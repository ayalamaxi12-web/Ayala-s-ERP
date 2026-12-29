"""Cantidad de unidades de cada línea de una orden, leída de Ecom (SOLO LECTURA): para las órdenes con costo 0 cuyo ERP no guardó `unidades` (la ingesta solo suma las líneas que traen SKU).

`lineas_de_ordenes(cliente, {numero_orden: fecha})` pagina las órdenes de cada día (pestañas closed y active, ±1 día por el huso horario para las que no aparecen) con la MISMA consulta de la ingesta
(`orderLists { quantity variant { sku product { sku } } listing { ownerId } }`) y devuelve, por orden, sus líneas: `{cantidad, sku, item_ml}`. No escribe nada en Ecom, ML ni el Sheet.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Callable

SELECCION = "id customOrderId orderLists { quantity variant { sku product { sku } } listing { ownerId } }"


def _linea(l: dict) -> dict:
    var = l.get("variant") or {}
    try:
        q = int(float(l.get("quantity") or 0))
    except (TypeError, ValueError):
        q = 0
    return {"cantidad": q, "sku": (var.get("sku") or (var.get("product") or {}).get("sku") or None), "item_ml": str(((l.get("listing") or {}).get("ownerId")) or "") or None}


def lineas_de_ordenes(cliente, pedidas: dict[str, date], pagina: Callable | None = None, log: Callable[[str], None] | None = None) -> dict[str, list[dict]]:
    from ecom_sonda import MAX_PAGINAS, TABS, _pagina
    pagina = pagina or _pagina
    faltan = dict(pedidas)
    out: dict[str, list[dict]] = {}
    for delta in (0, 1, -1):                                  # el día de la orden y, para las que no aparecieron, el siguiente y el anterior (huso horario)
        dias = sorted({f + timedelta(days=delta) for f in faltan.values()})
        for dia in dias:
            buscar = {n for n, f in faltan.items() if f + timedelta(days=delta) == dia}
            if not buscar:
                continue
            for tab in TABS:
                for pg in range(1, MAX_PAGINAS + 1):
                    lote = pagina(cliente, tab, dia, pg, SELECCION)
                    if not lote:
                        break
                    for o in lote:
                        n = str(o.get("customOrderId") or "")
                        if n in buscar and n not in out:
                            out[n] = [_linea(l) for l in (o.get("orderLists") or [])]
            if log:
                log(f"Ecom {dia}: {len(out)}/{len(pedidas)} órdenes con sus líneas")
        faltan = {n: f for n, f in faltan.items() if n not in out}
        if not faltan:
            break
    return out
