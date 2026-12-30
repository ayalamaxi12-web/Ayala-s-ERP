"""Lo que Ecom sabe del ENVÍO de una orden de Mercado Libre (SOLO LECTURA): el id de envío de ML y si Ecom la tiene como Flex (`logistic_type = self_service`).

- `envios_de_ordenes(cliente, {orden: fecha})`: pagina las órdenes de cada día (pestañas closed y active, ±1 día por el huso horario) y devuelve por orden el envío, la orden y el pack de ML que trae
  `ownerData` (`MlShipping { id mlOrderId packId }` / `MlOrder { id mlShippingId packId }`, los mismos campos que usa `ecom_sonda.ids_de_ml`). Con el envío, el censo le pregunta a ML el tipo logístico
  (`GET /shipments/{id}`) sin pasar por el Sheet ni por Mercado Pago: sirve para las órdenes que solo están en el ERP.
- `flex_de_ordenes(cliente, {orden: fecha})`: para cuentas sin token de ML (MERCADOECOMSA): usa el filtro `logistic_type = self_service` de Ecom (`ingesta_ecom_api.ids_flex`, la misma consulta liviana
  de la ingesta) y dice por orden `flex` True / False. No pregunta a ML.
No escribe nada en Ecom, Mercado Libre ni el Sheet.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Callable

SELECCION = "id customOrderId ownerData { ... on MlShipping { id mlOrderId packId } ... on MlOrder { id mlShippingId packId } }"
SELECCION_ID = "id customOrderId"


def _ids(o: dict) -> dict:
    d = o.get("ownerData") or {}
    if "mlShippingId" in d:                      # MlOrder: `id` es la orden de ML
        envio, orden = d.get("mlShippingId"), d.get("id")
    elif "mlOrderId" in d:                       # MlShipping: `id` es el envío
        envio, orden = d.get("id"), d.get("mlOrderId")
    else:
        envio = orden = None
    return {"envio": str(envio) if envio else None, "orden_ml": str(orden) if orden else None, "pack": str(d["packId"]) if d.get("packId") else None, "ecom_id": o.get("id")}


def _recorrer(cliente, pedidas: dict[str, date], seleccion: str, convertir: Callable[[dict], dict], pagina: Callable | None = None, log: Callable[[str], None] | None = None) -> dict[str, dict]:
    from ecom_sonda import MAX_PAGINAS, TABS, _pagina
    pagina = pagina or _pagina
    faltan = dict(pedidas)
    out: dict[str, dict] = {}
    for delta in (0, 1, -1):
        for dia in sorted({f + timedelta(days=delta) for f in faltan.values()}):
            buscar = {n for n, f in faltan.items() if f + timedelta(days=delta) == dia}
            if not buscar:
                continue
            for tab in TABS:
                for pg in range(1, MAX_PAGINAS + 1):
                    lote = pagina(cliente, tab, dia, pg, seleccion)
                    if not lote:
                        break
                    for o in lote:
                        n = str(o.get("customOrderId") or "")
                        if n in buscar and n not in out:
                            out[n] = convertir(o)
            if log:
                log(f"Ecom {dia}: {len(out)}/{len(pedidas)} órdenes ubicadas")
        faltan = {n: f for n, f in faltan.items() if n not in out}
        if not faltan:
            break
    return out


def envios_de_ordenes(cliente, pedidas: dict[str, date], pagina: Callable | None = None, log: Callable[[str], None] | None = None) -> dict[str, dict]:
    """{orden: {envio, orden_ml, pack, ecom_id}} de las órdenes que Ecom ubicó (las que no aparecen no están en el resultado)."""
    return _recorrer(cliente, pedidas, SELECCION, _ids, pagina, log)


def flex_de_ordenes(cliente, pedidas: dict[str, date], pagina: Callable | None = None, ids_flex_fn: Callable | None = None, log: Callable[[str], None] | None = None) -> dict[str, dict]:
    """{orden: {ecom_id, flex}}: `flex` True si Ecom la tiene como self_service, False si no, None si Ecom no ubicó la orden."""
    if not pedidas:
        return {}
    ubicadas = _recorrer(cliente, pedidas, SELECCION_ID, lambda o: {"ecom_id": o.get("id")}, pagina, log)
    if ids_flex_fn is None:
        from .ingesta_ecom_api import _limite_dias_de_rango, ids_flex
        limite = _limite_dias_de_rango(cliente)
        ids_flex_fn = lambda d, h: ids_flex(cliente, d, h, limite)  # noqa: E731
    desde, hasta = min(pedidas.values()) - timedelta(days=1), max(pedidas.values()) + timedelta(days=1)
    flex = ids_flex_fn(desde, hasta)
    return {n: {"ecom_id": (ubicadas.get(n) or {}).get("ecom_id"), "flex": None if n not in ubicadas else (ubicadas[n]["ecom_id"] in flex)} for n in pedidas}
