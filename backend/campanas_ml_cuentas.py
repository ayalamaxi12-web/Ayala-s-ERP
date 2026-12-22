"""Detección de la cuenta (IT/MT) de las publicaciones de un Excel de campaña, por ITEM_ID.

`GET /items?ids=…` es público: devuelve `seller_id` de cualquier ítem, así que alcanza con el
token de una cuenta. Se mapea con `ml_auth.SELLERS`. De paso trae el SKU del ítem
(`seller_custom_field` / atributo `SELLER_SKU`) para las filas del Excel que vienen sin SKU."""
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from ml_auth import SELLERS, token_de
import requests

from ml_full import _get_real, _sku_de_item, items_multiget

_CAMPOS = "id,seller_id,seller_custom_field,attributes,category_id,listing_type_id"
_POR_SELLER = {v: k for k, v in SELLERS.items()}


def _parsear(d) -> dict[str, dict]:
    out = {}
    for entrada in d or []:
        cuerpo = entrada.get("body") if isinstance(entrada, dict) and "body" in entrada else entrada
        if not cuerpo or not cuerpo.get("id"):
            continue
        sid = str(cuerpo["seller_id"]) if cuerpo.get("seller_id") is not None else None
        out[cuerpo["id"]] = {"seller_id": sid, "cuenta": _POR_SELLER.get(sid), "sku_ml": _sku_de_item(cuerpo),
                             "category_id": cuerpo.get("category_id"), "listing_type_id": cuerpo.get("listing_type_id")}
    return out


class _Cliente:
    """Lo mínimo que pide `ml_full.items_multiget` (`_get` y `_token`): así esta pantalla usa LA MISMA puerta de lectura por lote que Full, Ofertas y Competencia
    (aísla 403 y 410, prueba la otra cuenta, freno si ML retiró el endpoint) en vez de tener su propia copia."""

    def __init__(self, get_fn, token_fn):
        self._get, self._token = get_fn, token_fn
        self.items_sin_acceso: list[dict] = []


# Lo que ML devuelve de cada publicación (cuenta, SKU, categoría, tipo) casi no cambia: se guarda 30 min para que volver a subir el
# mismo Excel (o uno parecido) no repita las ~100 llamadas.
_CACHE: dict[str, tuple[float, dict]] = {}
_TTL = 1800.0


def limpiar_cache() -> None:
    _CACHE.clear()


def detectar(item_ids: list[str], get_fn: Callable | None = None, token_fn: Callable[[str], str] | None = None,
             workers: int = 6, detalle: list[str] | None = None) -> tuple[dict[str, dict], list[str]]:
    """Devuelve ({item_id: {seller_id, cuenta, sku_ml}}, avisos). Un lote que falla no tira el resto. Los avisos son UN renglón por tipo de problema con la cuenta
    («23 lotes sin consultar»); el detalle (motivos, ids) va aparte en `detalle` si se pasa la lista."""
    get_fn, token_fn = get_fn or _get_real, token_fn or token_de
    ids = list(dict.fromkeys(i for i in item_ids if i))
    headers = {"Authorization": f"Bearer {token_fn(next(iter(SELLERS)))}"}
    cliente = _Cliente(get_fn, token_fn)
    ahora = time.time()
    res, avisos = {}, []
    for i in ids:
        hit = _CACHE.get(i)
        if hit and ahora - hit[0] < _TTL:
            res[i] = hit[1]
    pendientes = [i for i in ids if i not in res]
    lotes = [pendientes[i:i + 20] for i in range(0, len(pendientes), 20)]

    errores: Counter = Counter()
    primera = next(iter(SELLERS))

    def uno(lote):
        try:
            return _parsear(items_multiget(cliente, lote, primera, _CAMPOS, headers)), None
        except Exception as e:  # noqa: BLE001 -- un lote caído no debe tirar el análisis
            return {}, f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for parcial, error in ex.map(uno, lotes):
            res.update(parcial)
            if error:
                errores[error] += 1
    if errores:
        n = sum(errores.values())
        avisos.append(f"{n} lote{'s' if n != 1 else ''} sin consultar a ML (el resto sí se leyó)")
        if detalle is not None:
            detalle.extend(f"{v} × {k}" for k, v in errores.most_common())
    sin_acceso = sorted({x["item_id"] for x in cliente.items_sin_acceso if x.get("codigo", 403) == 403})
    eliminadas = sorted({x["item_id"] for x in cliente.items_sin_acceso if x.get("codigo") == 410})
    if eliminadas:
        avisos.append(f"{len(eliminadas)} publicaci{'ones' if len(eliminadas) != 1 else 'ón'} que ML da por eliminada o retirada (410): quedan sin cuenta ni SKU de ML")
        if detalle is not None:
            detalle.append("Eliminadas (410): " + ", ".join(eliminadas[:60]) + (" …" if len(eliminadas) > 60 else ""))
    if sin_acceso:
        avisos.append(f"{len(sin_acceso)} publicaci{'ones' if len(sin_acceso) != 1 else 'ón'} que ML no deja leer (403, sin permiso): quedan sin cuenta ni SKU de ML")
        if detalle is not None:
            detalle.append("Sin permiso: " + ", ".join(sorted(sin_acceso)[:60]) + (" …" if len(sin_acceso) > 60 else ""))
    for i, info in res.items():
        _CACHE.setdefault(i, (ahora, info))
    faltan = [i for i in ids if i not in res]
    if faltan and not avisos:
        avisos.append(f"{len(faltan)} publicaciones no respondió ML (borradas o sin acceso): sin cuenta.")
    return res, avisos


def resumen_cuentas(detectado: dict[str, dict], item_ids: list[str]) -> dict:
    """Cuenta de la campaña = la de la mayoría de sus ítems (un Excel sale de UNA cuenta)."""
    c = Counter((detectado.get(i) or {}).get("cuenta") or "?" for i in item_ids)
    reales = {k: v for k, v in c.items() if k != "?"}
    sugerida = max(reales, key=reales.get) if reales else None
    return {"conteo": dict(c), "sugerida": sugerida,
            "mixta": len(reales) > 1, "cuentas": list(SELLERS)}
