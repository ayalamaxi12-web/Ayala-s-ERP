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

from ml_full import _get_real, _sku_de_item

_CAMPOS = "id,seller_id,seller_custom_field,attributes,category_id,listing_type_id"
_POR_SELLER = {v: k for k, v in SELLERS.items()}


def _lote(ids: list[str], get_fn, headers: dict) -> dict[str, dict]:
    d = get_fn("https://api.mercadolibre.com/items", {"ids": ",".join(ids), "attributes": _CAMPOS}, headers)
    out = {}
    for entrada in d or []:
        cuerpo = entrada.get("body") if isinstance(entrada, dict) and "body" in entrada else entrada
        if not cuerpo or not cuerpo.get("id"):
            continue
        sid = str(cuerpo["seller_id"]) if cuerpo.get("seller_id") is not None else None
        out[cuerpo["id"]] = {"seller_id": sid, "cuenta": _POR_SELLER.get(sid), "sku_ml": _sku_de_item(cuerpo),
                             "category_id": cuerpo.get("category_id"), "listing_type_id": cuerpo.get("listing_type_id")}
    return out


def _es_403(e: Exception) -> bool:
    return isinstance(e, requests.HTTPError) and getattr(getattr(e, "response", None), "status_code", None) == 403


def _lote_aislando(ids: list[str], get_fn, headers_lista: list[dict], sin_acceso: list[str], presupuesto: list[int]) -> dict[str, dict]:
    """Lee un lote. Si ML responde 403 al lote (basta UNA publicación que la cuenta no pueda leer) se parte a la mitad hasta aislarla: esa publicación se prueba con
    el token de la otra cuenta y, si tampoco, se anota en `sin_acceso` y el resto del lote se lee igual. `presupuesto[0]` limita las consultas extra (si se agota, el
    error 403 sube como antes). Otros errores (401, 5xx, cuota) suben sin tocar. Solo lectura."""
    try:
        return _lote(ids, get_fn, headers_lista[0])
    except Exception as e:  # noqa: BLE001
        if not _es_403(e):
            raise
        if len(ids) == 1:
            for h in headers_lista[1:]:
                if presupuesto[0] <= 0:
                    break
                presupuesto[0] -= 1
                try:
                    return _lote(ids, get_fn, h)
                except Exception as e2:  # noqa: BLE001
                    if not _es_403(e2):
                        raise
            sin_acceso.append(ids[0])
            return {}
        if presupuesto[0] <= 0:
            raise
        presupuesto[0] -= 1
        m = len(ids) // 2
        return {**_lote_aislando(ids[:m], get_fn, headers_lista, sin_acceso, presupuesto), **_lote_aislando(ids[m:], get_fn, headers_lista, sin_acceso, presupuesto)}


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
    headers_lista = [headers]
    for c in list(SELLERS)[1:]:
        try:
            headers_lista.append({"Authorization": f"Bearer {token_fn(c)}"})
        except Exception:  # noqa: BLE001 -- sin token de la otra cuenta: se sigue con la primera
            pass
    presupuesto = [200]                      # consultas extra para aislar publicaciones con 403 (entre todos los lotes)
    ahora = time.time()
    res, avisos = {}, []
    for i in ids:
        hit = _CACHE.get(i)
        if hit and ahora - hit[0] < _TTL:
            res[i] = hit[1]
    pendientes = [i for i in ids if i not in res]
    lotes = [pendientes[i:i + 20] for i in range(0, len(pendientes), 20)]

    sin_acceso: list[str] = []
    errores: Counter = Counter()

    def uno(lote):
        try:
            return _lote_aislando(lote, get_fn, headers_lista, sin_acceso, presupuesto), None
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
