"""
Conciliación de stock Full — Mercado Libre vs depósito Full de Ecom.

Fase 6 de `docs/00_LEEME_PRIMERO.md`, detallada en
`docs/business/COMERCIAL/canales/mercadolibre/03_MODULO_FULL.md`. Reemplaza
la planilla `FULL_TABLA_OPERATIVA.xlsx` (ya no está en el repo; bajada de reportes a mano) por una
consulta en vivo. **Solo lectura** — no escribe a ningún canal ni a Ecom
(la puerta de escritura del dominio Comercial sigue cerrada, ver
`docs/business/COMERCIAL/00_LEEME.md` §5; esto no la necesita).

Endpoints de Mercado Libre usados (confirmados contra la documentación real
del portal, ver `01_MAPA_API.md` §2.1 y §2.3 — no de memoria):
- `/users/{seller_id}/items/search?status=active` — reproduce la paginación
  de tres pasadas de `/ml-proxy/all-ids` en `main.py` (el límite de ~1000
  resultados de este buscador es el motivo del truco de 3 sorts).
- `/items?ids=ID1,ID2,...` (máx. 20 por request) — trae `inventory_id`,
  `variations`, `seller_custom_field`, `shipping.logistic_type`.
- `/inventories/{inventory_id}/stock/fulfillment` — `total`,
  `available_quantity`, `not_available_quantity`, `not_available_detail`.

Lado Ecom, descubierto por introspección GraphQL contra la cuenta real
(2026-08-20, no estaba en ningún lado de este repo todavía):
- Depósito Full: existe un warehouse real llamado "ML Full"
  (`ProductWarehouse.typeFull == true`) — nunca hardcodear su `id`, se
  resuelve en cada corrida por si cambia.
- Stock por SKU en ese depósito: `Product.variants[].variantWarehouses[]`
  (`warehouse_title`, `warehouse_qty`), vía `products.readBySku(sku)`.
- Factor de pack: **confirmado contra un ítem real** (Maxx dio
  `MLA2693713220`, la publicación "X2 CB435A-436A-CE285AUNIVCOMP", cuenta
  MT/group). El primer intento fue `mlListings.getKitComponents(itemId)`
  ("kits virtuales" de `01_MAPA_API.md` §2.1) — **descartado**: para este
  mismo ítem devuelve el error real `"La publicación no es un kit."` ("kit"
  es otra función de ML, combina productos DISTINTOS en una publicación,
  no packs de un mismo SKU). El dato correcto es
  `mlListings.read(id).productListings[].{qty, product.sku}` — devuelve
  exacto `qty=2`, `sku="CB435A-436A-CE285AUNIVCOMP"` contra el ítem real.
  Sigue cumpliendo la regla del doc (el factor sale del sistema que
  gestiona el vínculo, nunca del sufijo `X2`/`X5`) — el campo vive en
  Ecom aunque describe una relación nativa de Mercado Libre. Una
  publicación sin vincular da `linked: false` y `productListings: []`
  (visto en dos ítems reales sin pack) — se trata como incidencia, nunca
  como factor 1 asumido.
"""
from __future__ import annotations

import threading
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

import requests

from ml_auth import SELLERS, token_de
from rentabilidad import gsheets
from rentabilidad.ingesta_ecom_api import EcomApiClient, EcomApiError

# ── Transporte ML — inyectable para tests, sin red real ──

GetFn = Callable[[str, dict, dict], object]


class MLCuotaAgotada(RuntimeError):
    """ML siguió respondiendo 429/503 después de todos los reintentos. El mensaje nunca lleva la URL (ver `mensaje_para_usuario`)."""

    def __init__(self, status: int):
        super().__init__(f"Mercado Libre respondió {status} (demasiadas consultas seguidas)" if status == 429 else f"Mercado Libre respondió {status} (no disponible por ahora)")
        self.status = status


class _Respuesta403:
    status_code = 403
    headers: dict = {}


class MLSinAcceso(requests.HTTPError):
    """ML respondió 403 (la cuenta no tiene permiso sobre ese recurso, p. ej. un `inventory_id` que no es de la cuenta consultada). Lleva SOLO el endpoint, sin ids ni
    vendedor, para poder mostrarlo. Es un `requests.HTTPError` con `response.status_code == 403`, como antes: el resto del código que atrapa el 403 (p. ej. las ofertas
    de ML que saltean la publicación sin acceso) sigue funcionando."""

    def __init__(self, url: str, response=None):
        ruta = re.sub(r"^https?://[^/]+", "", url.split("?")[0])
        ruta = re.sub(r"/[A-Z]{2,}\d{6,}|/\d{5,}", "/{id}", ruta)
        super().__init__(f"Mercado Libre respondió 403 (sin permiso) en {ruta}", response=response if response is not None else _Respuesta403())
        self.ruta = ruta


def motivo_ml(r_o_e) -> str:
    """El mensaje que da ML en la respuesta (campo `message`/`error`), SIN ids de publicación ni tokens, para mostrarlo. Acepta una respuesta o un `HTTPError`."""
    r = getattr(r_o_e, "response", r_o_e)
    try:
        j = r.json() or {}
        t = str(j.get("message") or j.get("error") or "")
    except Exception:  # noqa: BLE001
        t = ""
    t = re.sub(r"\b(?:APP_USR|TG)-[A-Za-z0-9_\-]{8,}|Bearer\s+\S+", "***", t)
    t = re.sub(r"\b[A-Z]{2,4}\d{6,}\b", "{id}", t)
    t = re.sub(r"\d{6,}", "{n}", t)
    return t[:200]


def es_respuesta_html(r_o_e) -> bool:
    """True si la respuesta no es JSON (p. ej. la página HTML «410 Gone» de nginx que devuelve ML cuando retira un endpoint)."""
    r = getattr(r_o_e, "response", r_o_e)
    if r is None:
        return False
    try:
        r.json()
        return False
    except Exception:  # noqa: BLE001
        return True


class MLGone(requests.HTTPError):
    """ML respondió 410 (Gone): el recurso o el parámetro está retirado, o la publicación fue eliminada. Es un `requests.HTTPError` con `response.status_code == 410`.
    Lleva SOLO el endpoint (sin ids) y el mensaje de ML (sin ids ni tokens)."""

    def __init__(self, url: str, response=None):
        ruta = re.sub(r"^https?://[^/]+", "", url.split("?")[0])
        ruta = re.sub(r"/[A-Z]{2,}\d{6,}|/\d{5,}", "/{id}", ruta)
        self.motivo = (motivo_ml(response) or ("nginx devolvió una página HTML «410 Gone» (endpoint retirado)" if es_respuesta_html(response) else "")) if response is not None else ""
        super().__init__(f"Mercado Libre respondió 410 (Gone: retirado o eliminado) en {ruta}" + (f": {self.motivo}" if self.motivo else ""), response=response)
        self.ruta = ruta


class MLEndpointRetirado(RuntimeError):
    """Muchas publicaciones seguidas dieron 410 también una por una: probablemente ML retiró el endpoint (no son publicaciones eliminadas). Corta la lectura con un mensaje claro."""


# Ritmo de lectura. Una sola puerta para TODA lectura de ML de este módulo (conciliación y simulador comparten proceso): como mucho una consulta a la vez
# y una pausa mínima entre consultas. `stock/fulfillment/operations/search` tiene una cuota más ajustada (ver `_get_real`), por eso su pausa es mayor.
# Son valores de ritmo nuestros, NO límites publicados por Mercado Libre: ML no documenta la cuota exacta de ese endpoint.
PAUSA_OPS_SEG = 1.0
PAUSA_GENERAL_SEG = 0.15
REINTENTOS = 6            # 1 intento + 5 reintentos con espera creciente (2, 4, 8, 16, 32 s) o el Retry-After que mande ML
ESPERA_MAX_SEG = 60.0
_puerta = threading.Lock()
_ultimo_pedido = {"general": 0.0, "ops": 0.0}
_frio_hasta = [0.0]      # time.monotonic() hasta el que TODOS los hilos esperan después de un 429/503 (si uno recibe «frená», los demás no siguen pidiendo)


def _esperar_turno(url: str) -> None:
    clase = "ops" if "operations/search" in url else "general"
    pausa = PAUSA_OPS_SEG if clase == "ops" else PAUSA_GENERAL_SEG
    with _puerta:
        falta = max(_ultimo_pedido[clase] + pausa, _frio_hasta[0]) - time.monotonic()
        if falta > 0:
            time.sleep(falta)
        _ultimo_pedido[clase] = time.monotonic()


def _espera_reintento(r, intento: int) -> float:
    try:
        pedida = float(r.headers.get("Retry-After"))
    except (TypeError, ValueError):
        pedida = 2.0 ** (intento + 1)
    return min(max(pedida, 0.0), ESPERA_MAX_SEG)


from ml_items_compat import recortar as _items_recortar, sin_attributes as _items_sin_attributes  # noqa: E402


def _get_real(url: str, params: dict, headers: dict):
    """Lectura GET a ML con ritmo (`_esperar_turno`) y reintentos ante `429`/`503`. Visto en producción (2026-08-26): `stock/fulfillment/operations/search`
    tiene una cuota bastante más ajustada que el resto de la API (mensaje real `"operation_kvs_ds_v2__fbm_seller_stock_operations is over quota"`) y
    ML devuelve `503` transitorios en otros endpoints (`/items`). Respeta `Retry-After` si ML lo manda (tope `ESPERA_MAX_SEG`); si no, espera creciente.
    Si igual no pasa, levanta `MLCuotaAgotada` (sin la URL en el mensaje): el llamador decide si sigue con el resto (resultado parcial)."""
    ultimo = None
    params, campos = _items_sin_attributes(url, params)            # `/items?ids=&attributes=` → 403 ResourceDeprecated: se pide sin `attributes` y se recorta acá
    for intento in range(REINTENTOS):
        _esperar_turno(url)
        r = requests.get(url, params=params, headers=headers, timeout=20)
        if r.status_code == 403 and campos is None and "attributes" in (params or {}) and "deprecated" in (r.text or "").lower():
            # `/items/{id}?attributes=` (suelto): si ML también lo da de baja, se repite una vez sin `attributes` y se recorta acá (no se asume: solo ante `ResourceDeprecated`).
            campos = [c.strip() for c in str(params["attributes"]).split(",") if c.strip()]
            params = {k: v for k, v in params.items() if k != "attributes"}
            continue
        if r.status_code == 403:
            raise MLSinAcceso(url, r)
        if r.status_code == 410:
            raise MLGone(url, r)             # antes caía en raise_for_status: «410 Client Error: Gone for url: …/items?ids=<20 ids>» sin el motivo de ML
        if r.status_code in (429, 503):
            ultimo = r.status_code
            if intento < REINTENTOS - 1:
                espera = _espera_reintento(r, intento)
                mio = time.monotonic() + espera
                _frio_hasta[0] = max(_frio_hasta[0], mio)                            # los demás hilos también esperan (se aplica en `_esperar_turno`)
                time.sleep(espera)
                if _frio_hasta[0] == mio:                                           # nadie lo extendió: ya pasó, este hilo no espera dos veces
                    _frio_hasta[0] = 0.0
                continue
            raise MLCuotaAgotada(ultimo)
        if r.status_code == 400:
            # Con el motivo que da ML (sin URL con ids): sin esto un «400 Bad Request» no dice qué parámetro rechazó.
            try:
                motivo = str((r.json() or {}).get("message") or (r.json() or {}).get("error") or "")[:200]
            except ValueError:
                motivo = ""
            ruta = re.sub(r"/[A-Z]{2,}\d{6,}|/\d{5,}", "/{id}", url.split("?")[0].replace("https://api.mercadolibre.com", ""))
            raise requests.HTTPError(f"Mercado Libre respondió 400 en {ruta}: {motivo or 'pedido rechazado'}", response=r)
        r.raise_for_status()
        return _items_recortar(r.json(), campos)
    raise MLCuotaAgotada(ultimo or 429)


# ── Lectura de `GET /items?ids=` aislando las publicaciones que ML no deja leer (403) ──
# Basta UNA publicación bloqueada (ajena, en revisión, moderada…) para que ML rechace con 403 el lote entero de 20. Esta es la ÚNICA puerta para esa lectura: la usan todas las pantallas
# (Full, Mis publicaciones, ofertas, competencia, candidatos, Cyber). El lote se parte a la mitad hasta aislar la publicación; esa se prueba con el token de la otra cuenta y, si tampoco,
# queda anotada en `ml.items_sin_acceso` («sin permiso») y el resto se lee igual. Nunca levanta por un 403 (si se agota el tope de consultas extra, el sub-lote queda anotado «no aislada»).
# Solo lectura. Los tokens los maneja `ml._token` (rotan: no se copian).
PRESUPUESTO_ITEMS_403 = 1500
TTL_SIN_PERMISO_SEG = 1800
_SIN_PERMISO: dict[str, float] = {}      # item_id -> cuándo dio 403 aislado (de este proceso): en la próxima lectura no se vuelve a probar durante TTL_SIN_PERMISO_SEG
MOTIVO_403 = "ML respondió 403 (sin acceso a esta publicación)"
MOTIVO_410 = "ML respondió 410 (publicación eliminada o retirada)"
LIMITE_410_SEGUIDOS = 10                   # publicaciones seguidas con 410 también por ítem, sin ninguna lectura buena en el medio → se corta con MLEndpointRetirado
_ELIMINADAS: dict[str, float] = {}
# ML RETIRÓ el multiget `GET /items?ids=` (410 Gone de nginx, confirmado con «Probar conexión»; `GET /items/{id}` suelto sigue en 200). Al primer 410 de nginx se marca en memoria (de este proceso)
# y se lee ítem por ítem con pocos hilos; pasada la hora se reprueba con UN solo lote (mientras prueba, los demás siguen por ítem): si responde, vuelve el multiget; si da 410, otra hora.
MULTIGET_TTL_SEG = 3600
HILOS_ITEM = max(1, min(8, int(os.getenv("ML_ITEM_HILOS", "6"))))     # hilos para leer ítem por ítem (5 a 8); el ritmo real lo marca `PAUSA_GENERAL_SEG` de `_esperar_turno`
_MULTIGET = {"hasta": 0.0, "motivo": "", "marcado": False, "prueba_desde": None}
_mg_lock = threading.Lock()
REPRUEBA_MAX_SEG = 120      # si el hilo que reprueba no informa en este tiempo, otro puede reprobar


def multiget_retirado(reloj=time.time) -> bool:
    """True mientras la marca «multiget retirado» esté vigente."""
    return reloj() < _MULTIGET["hasta"]


def marcar_multiget_retirado(motivo: str = "", reloj=time.time) -> None:
    with _mg_lock:
        _MULTIGET.update(hasta=reloj() + MULTIGET_TTL_SEG, motivo=motivo or _MULTIGET["motivo"], marcado=True, prueba_desde=None)


def _usar_multiget(reloj=time.time) -> bool:
    """¿Se puede intentar el multiget? No mientras la marca esté vigente. Vencida la hora, UN solo hilo hace la reprueba (los demás siguen por ítem hasta que informe)."""
    with _mg_lock:
        ahora = reloj()
        if ahora < _MULTIGET["hasta"]:
            return False
        if not _MULTIGET["marcado"]:
            return True
        desde = _MULTIGET["prueba_desde"]
        if desde is not None and ahora - desde < REPRUEBA_MAX_SEG:
            return False
        _MULTIGET["prueba_desde"] = ahora
        return True


def _multiget_respondio() -> None:
    """El multiget respondió bien (p. ej. en la reprueba): se borra la marca."""
    with _mg_lock:
        if _MULTIGET["marcado"]:
            _MULTIGET.update(hasta=0.0, marcado=False, prueba_desde=None)


def _es_403(e: BaseException) -> bool:
    return isinstance(e, requests.HTTPError) and getattr(getattr(e, "response", None), "status_code", None) == 403


def _es_410(e: BaseException) -> bool:
    return isinstance(e, requests.HTTPError) and getattr(getattr(e, "response", None), "status_code", None) == 410


def items_multiget(ml, lote: list[str], cuenta: str, campos: str, headers: dict | None = None, *, reloj=time.time) -> list:
    """Lectura de publicaciones por lote (hasta 20) con los campos `campos`. Devuelve la lista de entradas como el multiget de ML ({code, body}), recortadas a `campos`.
    ÚNICA puerta para todos los módulos (Motor, Operador, Full, Candidatos, Cyber, Competencia, Campañas…).
    ML RETIRÓ `GET /items?ids=` (410 Gone de nginx): al primer 410 de nginx se marca «multiget retirado» (en memoria, una hora, ver `MULTIGET_TTL_SEG`) y se lee `GET /items/{id}`
    por ítem con `HILOS_ITEM` hilos; vencida la hora se reprueba con un solo lote. Los 429 los maneja `_get_real` (espera y enfría a todos los hilos).
    `ml` es cualquier cliente con `_get` y `_token`. Las publicaciones que ML no deja leer quedan en `ml.items_sin_acceso` ([{item_id, cuenta, motivo, codigo}]), sin repetirse:
    403 (sin permiso; se prueba con el token de la otra cuenta) y 410/404 (eliminada o retirada). Un 410 con JSON (no nginx) en el multiget se aísla partiendo el lote.
    Freno: `LIMITE_410_SEGUIDOS` ítems seguidos con 410 sin ninguna lectura buena → `MLEndpointRetirado` con el mensaje de ML."""
    anotadas = ml.__dict__.setdefault("items_sin_acceso", [])
    if "_presupuesto_items_403" not in ml.__dict__:
        ml.__dict__["_presupuesto_items_403"] = PRESUPUESTO_ITEMS_403
    ml.__dict__.setdefault("_presupuesto_items_410", PRESUPUESTO_ITEMS_403)
    ml.__dict__.setdefault("_gone_seguidos", 0)
    trabado = ml.__dict__.setdefault("_lock_items", threading.Lock())
    headers = headers or {"Authorization": f"Bearer {ml._token(cuenta)}"}
    ya = {x["item_id"] for x in anotadas}
    campos_lista = [c.strip() for c in str(campos).split(",") if c.strip()]

    def anotar(iid: str, motivo: str, codigo: int = 403) -> None:
        with trabado:
            if iid not in ya:
                ya.add(iid)
                anotadas.append({"item_id": iid, "cuenta": cuenta, "motivo": motivo, **({"codigo": codigo} if codigo != 403 else {})})   # los 403 conservan su forma de siempre

    def bien() -> None:
        with trabado:
            ml.__dict__["_gone_seguidos"] = 0

    ahora = reloj()
    sanos = []
    for iid in lote:
        t, g = _SIN_PERMISO.get(iid), _ELIMINADAS.get(iid)
        if t is not None and ahora - t < TTL_SIN_PERMISO_SEG:
            anotar(iid, MOTIVO_403 + " · recordada de una lectura reciente")
        elif g is not None and ahora - g < TTL_SIN_PERMISO_SEG:
            anotar(iid, MOTIVO_410 + " · recordada de una lectura reciente", 410)
        else:
            sanos.append(iid)
    otras = [c for c in SELLERS if c != cuenta]

    def pedir(ids: list[str], hdrs: dict) -> list:
        return ml._get("https://api.mercadolibre.com/items", {"ids": ",".join(ids), "attributes": campos}, hdrs) or []

    def suelto(iid: str) -> list:
        """Una publicación con `GET /items/{id}` (no depende del multiget). 410/404 → eliminada; 403 → se prueba con el token de la otra cuenta."""
        hdrs_lista = [headers]
        for otra in otras:
            try:
                hdrs_lista.append({"Authorization": f"Bearer {ml._token(otra)}"})
            except Exception:  # noqa: BLE001 -- sin token de la otra cuenta: se sigue sin él
                pass
        for k, hdrs in enumerate(hdrs_lista):
            try:
                d = ml._get(f"https://api.mercadolibre.com/items/{iid}", {}, hdrs)
            except requests.HTTPError as e:
                st = getattr(getattr(e, "response", None), "status_code", None)
                if _es_410(e) or st == 404:
                    motivo = getattr(e, "motivo", "") or motivo_ml(e)
                    _ELIMINADAS[iid] = reloj()
                    anotar(iid, MOTIVO_410 + (f": {motivo}" if motivo else ""), 410)
                    with trabado:
                        ml.__dict__["_gone_seguidos"] += 1
                        n = ml.__dict__["_gone_seguidos"]
                    if n >= LIMITE_410_SEGUIDOS:
                        raise MLEndpointRetirado(f"ML respondió 410 en {LIMITE_410_SEGUIDOS} publicaciones seguidas, también pidiéndolas una por una, sin ninguna lectura buena en el medio: "
                                                 f"es probable que haya retirado el endpoint y no que estén eliminadas. Mensaje de ML: {motivo or 'sin mensaje'}") from e
                    return []
                if not _es_403(e):
                    raise
                continue
            bien()
            if isinstance(d, dict) and campos_lista:
                d = {k2: d[k2] for k2 in campos_lista if k2 in d}
            return [{"code": 200, "body": d}]
        _SIN_PERMISO[iid] = reloj()
        anotar(iid, MOTIVO_403)
        return []

    def por_item(ids: list[str]) -> list:
        """Ítem por ítem con pocos hilos (el ritmo lo ordena `_esperar_turno`; un 429 enfría a todos). El orden de la respuesta es el de `ids`."""
        if len(ids) <= 1 or HILOS_ITEM <= 1:
            return [x for iid in ids for x in suelto(iid)]
        from concurrent.futures import ThreadPoolExecutor
        ex = ThreadPoolExecutor(max_workers=min(HILOS_ITEM, len(ids)), thread_name_prefix="ml-item")
        try:
            futs = [ex.submit(suelto, iid) for iid in ids]
            out: list = []
            for f in futs:
                out += f.result()
            return out
        finally:
            ex.shutdown(wait=True, cancel_futures=True)         # ante un error (freno, cuota) no se siguen lanzando los pendientes

    def en_410_json(ids: list[str]) -> list:
        """410 del multiget con cuerpo JSON de ML (no el nginx de «retirado»): se parte a la mitad hasta aislar el id eliminado."""
        if len(ids) == 1:
            return suelto(ids[0])
        if ml.__dict__["_presupuesto_items_410"] <= 0:
            for iid in ids:
                anotar(iid, "ML respondió 410 y no se pudo aislar cuál (tope de consultas)", 410)
            return []
        ml.__dict__["_presupuesto_items_410"] -= 2
        m = len(ids) // 2
        res, fallan, ultimo_410 = [], [], None
        for mitad in (ids[:m], ids[m:]):
            try:
                res += pedir(mitad, headers)
                bien()
            except requests.HTTPError as e2:
                if _es_410(e2):
                    fallan.append(mitad)
                    ultimo_410 = e2
                elif _es_403(e2):
                    res += leer(mitad)
                else:
                    raise
        if len(fallan) == 2 and len(ids) >= 4:                 # las dos mitades dan 410: no es un id suelto, es el multiget
            marcar_multiget_retirado(motivo_ml(ultimo_410), reloj)
            return res + por_item([i for mitad in fallan for i in mitad])
        for mitad in fallan:
            res += en_410_json(mitad)
        return res

    def leer(ids: list[str]) -> list:
        if len(ids) > 1 and not _usar_multiget(reloj):
            return por_item(ids)                                 # multiget retirado (o reprobando en otro hilo): directo ítem por ítem
        try:
            r = pedir(ids, headers)
            bien()
            _multiget_respondio()
            return r
        except requests.HTTPError as e:
            if _es_410(e):
                if es_respuesta_html(e) or len(ids) == 1:
                    marcar_multiget_retirado(getattr(e, "motivo", "") or motivo_ml(e), reloj)
                    return por_item(ids)
                return en_410_json(ids)
            if not _es_403(e):
                raise
        if len(ids) == 1:
            for otra in otras:                                    # puede ser una publicación de la otra cuenta: se prueba con su token
                try:
                    return pedir(ids, {"Authorization": f"Bearer {ml._token(otra)}"})
                except requests.HTTPError as e2:
                    if not _es_403(e2):
                        raise
                except Exception:  # noqa: BLE001 -- sin token de la otra cuenta: se sigue sin él
                    pass
            _SIN_PERMISO[ids[0]] = reloj()
            anotar(ids[0], MOTIVO_403)
            return []
        if ml.__dict__["_presupuesto_items_403"] <= 0:
            for iid in ids:
                anotar(iid, "ML respondió 403 y no se pudo aislar cuál (tope de consultas)")
            return []
        ml.__dict__["_presupuesto_items_403"] -= 2
        m = len(ids) // 2
        return leer(ids[:m]) + leer(ids[m:])

    return leer(sanos) if sanos else []


def resumen_sin_permiso(ml, limite: int = 60) -> dict:
    """Para mostrar en pantalla: {total, items: [{item_id, cuenta, motivo}] (hasta `limite`)}."""
    xs = list(getattr(ml, "items_sin_acceso", None) or [])
    return {"total": len(xs), "items": xs[:limite]}


@dataclass
class ItemFullML:
    """Una fila = una variación (o el ítem entero si no tiene variaciones)
    de una publicación con `logistic_type == 'fulfillment'`."""
    item_id: str
    cuenta: str
    sku: str | None
    inventory_id: str | None
    titulo: str
    variacion_attrs: dict[str, str] | None = None  # {"Color": "Negro"} -- None si no es una variación


class MLFullClient:
    """Solo lectura del lado Mercado Libre. `get_fn` inyectable — mismo
    patrón que `PostFn` en `rentabilidad/ingesta_ecom_api.py`."""

    def __init__(self, get_fn: GetFn | None = None, token_fn: Callable[[str], str] | None = None, cache=None):
        self._get = get_fn or _get_real
        self._token = token_fn or token_de
        # `cache` opcional (get(clave) -> list | None, put(clave, list)): lotes de `operations/search` ya leídos -- no se vuelven a pedir.
        self._cache = cache
        # Lotes que no se pudieron leer ni con reintentos: [{"cuenta", "tipo", "inventory_ids"}]. El llamador los usa para marcar datos incompletos.
        self.lotes_fallidos: list[dict] = []
        # `inventory_id` a los que ML respondió 403: se omiten (no tiran toda la lectura) y se informan. `_presupuesto_403` limita las consultas extra para aislarlos.
        self.sin_acceso: list[dict] = []
        self._presupuesto_403 = 150
        self.items_sin_acceso: list[dict] = []      # publicaciones (`/items`) que ML no dejó leer (403): se saltean y se informan
        self._presupuesto_items_403 = PRESUPUESTO_ITEMS_403

    def _operaciones_lote(self, cuenta: str, headers: dict, lote: list[str], desde: str, hasta: str, tipo: str) -> list[dict] | None:
        """Todas las operaciones de UN lote de `inventory_id` (con paginado `scroll`), reducidas a los campos que se usan. `None` = el lote falló
        (queda en `lotes_fallidos`) y el llamador sigue con el siguiente. Sirve de la caché si ya se leyó el mismo lote/rango/tipo."""
        clave = f"{cuenta}|{tipo}|{desde}|{hasta}|{','.join(lote)}"
        if self._cache is not None:
            guardado = self._cache.get(clave)
            if guardado is not None:
                return guardado
        seller_id = SELLERS[cuenta]
        params = {"seller_id": seller_id, "inventory_id": ",".join(lote), "date_from": desde, "date_to": hasta, "type": tipo}
        ops: list[dict] = []
        try:
            for _ in range(50):  # tope de seguridad -- nunca debería hacer falta en un lote de 20
                d = self._get("https://api.mercadolibre.com/stock/fulfillment/operations/search", params, headers)
                resultados = d.get("results", [])
                for op in resultados:
                    ops.append({"inventory_id": op.get("inventory_id"), "date_created": op.get("date_created"), "detail": op.get("detail"),
                                "result": op.get("result"), "external_references": op.get("external_references")})
                scroll = (d.get("paging") or {}).get("scroll")
                if not scroll or not resultados:
                    break
                params = {**params, "scroll": scroll}
        except MLCuotaAgotada:
            self.lotes_fallidos.append({"cuenta": cuenta, "tipo": tipo, "inventory_ids": list(lote)})
            return None
        except MLSinAcceso:
            # Un `inventory_id` ajeno a la cuenta (o sin permiso) hace que ML rechace el lote entero: se parte el lote hasta aislar el que falla y se sigue con el resto.
            if len(lote) == 1:
                self.sin_acceso.append({"cuenta": cuenta, "tipo": tipo, "inventory_id": lote[0]})
                return []
            if self._presupuesto_403 <= 0:
                raise
            self._presupuesto_403 -= 2
            medio = len(lote) // 2
            a = self._operaciones_lote(cuenta, headers, lote[:medio], desde, hasta, tipo)
            b = self._operaciones_lote(cuenta, headers, lote[medio:], desde, hasta, tipo)
            if a is None or b is None:
                return None
            return a + b
        if self._cache is not None:
            self._cache.put(clave, ops)
        return ops

    def items_activos(self, cuenta: str) -> list[str]:
        """Pagina con `search_type=scan` + `scroll_id` -- confirmado
        contra `01_MAPA_API.md` §2.1 ("Para más de 1000 resultados usar
        `search_type=scan` con `scroll_id`") y contra la cuenta real
        (2026-08-20).

        **Reemplaza un bug real, no una limpieza cosmética**: la versión
        anterior pedía tres pasadas con distintos `sort` (offset 0-1000
        cada una) asumiendo que entre las tres se cubría todo. Se probó
        en producción contra la cuenta IT (2043 ítems activos) y **perdió
        un ítem real** -- `MLA1980317090` (SKU `KG002BKMINIPADWLS`,
        inventory_id `KZLL71843`, 76 unidades) no apareció en ninguna de
        las tres pasadas, y la conciliación reportó una diferencia falsa
        de -75 contra Ecom que en realidad era ~1. `scan` es el mecanismo
        que ML documenta para este caso exacto -- no una aproximación con
        más pasadas."""
        seller_id = SELLERS[cuenta]
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        ids: list[str] = []
        params = {"search_type": "scan", "status": "active", "limit": 100}
        while True:
            d = self._get(
                f"https://api.mercadolibre.com/users/{seller_id}/items/search", params, headers
            )
            resultados = d.get("results", [])
            if not resultados:
                break
            ids.extend(resultados)
            scroll_id = d.get("scroll_id")
            if not scroll_id:
                break
            params = {"search_type": "scan", "limit": 100, "scroll_id": scroll_id}
        return ids

    def detalle_items(self, item_ids: list[str], cuenta: str) -> list[dict]:
        """Máximo 20 ids por request — límite documentado
        (`01_MAPA_API.md` §2.1, "Traer varios ítems de una vez").

        **Bug real corregido (2026-08-26)**: el filtro de campos no pedía
        `attributes`, así que `item.attributes` volvía SIEMPRE vacío en este
        endpoint batch -- `_sku_de_item()` ya tenía el fallback al atributo
        `SELLER_SKU` escrito, pero nunca podía encontrarlo porque el dato ni
        siquiera llegaba. Caso real que lo expuso: `MLA1607512661`
        (inventory_id `COCF22823`) reportaba "sin SKU en ML" cuando en
        realidad tiene `SELLER_SKU = "X2 EMERLIGHT-30LED"` -- confirmado
        pidiendo el ítem sin ese filtro de campos."""
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        salida = []
        for i in range(0, len(item_ids), 20):
            lote = item_ids[i:i + 20]
            d = self._lote_items_full(lote, cuenta, headers)
            for entrada in d:
                cuerpo = entrada.get("body") if isinstance(entrada, dict) and "body" in entrada else entrada
                if cuerpo:
                    salida.append(cuerpo)
        return salida

    def _lote_items_full(self, lote: list[str], cuenta: str, headers: dict) -> list:
        """`GET /items?ids=` de un lote con los campos de Full. Un 403 no tira el lote: ver `items_multiget` (parte el lote, prueba la otra cuenta y anota la publicación en `items_sin_acceso`)."""
        return items_multiget(self, lote, cuenta, "id,title,inventory_id,seller_custom_field,variations,shipping,attributes", headers)

    def stock_fulfillment(self, inventory_id: str, cuenta: str) -> dict:
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        return self._get(
            f"https://api.mercadolibre.com/inventories/{inventory_id}/stock/fulfillment", {}, headers
        )

    def ventas_full_por_inventory(
        self, cuenta: str, inventory_ids: list[str], desde: str, hasta: str,
    ) -> dict[str, dict]:
        """Ventas realmente despachadas DESDE FULL, agregadas por
        `inventory_id` -- en UNIDADES DE PAQUETE (mismo criterio que el
        stock: el llamador aplica el factor de pack, acá no).

        **Reemplaza un bug real de sobreconteo, no `/orders/search`+filtro
        de estado** (encontrado en producción 2026-08-25): una publicación
        `fulfillment` puede tener coexistencia Full/Flex (tag
        `self_service_in`) y despachar ALGUNAS ventas desde el depósito
        propio del vendedor, no desde Full. `/orders/search?order.status=
        paid` cuenta esas ventas igual que las de Full -- verificado con un
        caso real: la publicación `MLA1876051914` (inventory_id
        `FZBZ18741`) tiene 6 unidades vendidas y pagadas el 17/08 según
        `/orders/search`, pero el envío de esa orden específica
        (`/shipments/{id}`) da `"logistic_type": "self_service"`, no
        `"fulfillment"` -- esa venta nunca salió de Full y no debería
        contar para decidir cuánto reponerle a Full.

        La fuente correcta es `stock/fulfillment/operations/search`
        (confirmado contra la cuenta real, no de memoria):
        - Filtrado a `type=SALE_CONFIRMATION` está scopeado por diseño a
          movimientos del depósito Full -- no puede traer una venta
          self-service aunque quisiera. Confirmado con el mismo caso: para
          `inventory_id=FZBZ18741` en agosto completo devuelve `total: 0`.
        - `date_from`/`date_to` son fechas simples (`YYYY-MM-DD`), NO
          timestamps ISO como `/orders/search` -- y el rango tiene un tope
          real de 60 días (pedir más tira 400 "Date range can't be greater
          than 60 days"), lo clampea el llamador.
        - `inventory_id` acepta una lista separada por comas -- confirmado
          batcheando de a 20 (mismo tope que `detalle_items`).
        - Cada resultado trae `detail.available_quantity` (negativo = las
          unidades que descontó ESA operación puntual) y `date_created`
          (`YYYY-MM-DDTHH:MM:SSZ`).
        - Pagina con el token `scroll` de `paging.scroll` de la respuesta
          anterior -- confirmado que el nombre real es `scroll`, no
          `scroll_id` (se probó `scroll_id` primero: el servidor lo
          ignoraba en silencio y devolvía siempre la primera página)."""
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        acumulado: dict[str, dict] = {}
        for i in range(0, len(inventory_ids), 20):
            ops = self._operaciones_lote(cuenta, headers, inventory_ids[i:i + 20], desde, hasta, "SALE_CONFIRMATION")
            for op in ops or []:
                inv = op.get("inventory_id")
                if not inv:
                    continue
                cantidad = abs((op.get("detail") or {}).get("available_quantity") or 0)
                fecha = (op.get("date_created") or "")[:10]
                entrada = acumulado.setdefault(inv, {"unidades": 0, "primera": fecha, "ultima": fecha})
                entrada["unidades"] += cantidad
                if fecha and (not entrada["primera"] or fecha < entrada["primera"]):
                    entrada["primera"] = fecha
                if fecha and (not entrada["ultima"] or fecha > entrada["ultima"]):
                    entrada["ultima"] = fecha
        return acumulado

    def serie_full_por_inventory(self, cuenta: str, inventory_ids: list[str], desde: str, hasta: str) -> dict[str, dict]:
        """Día por día, para reconstruir CUÁNTOS DÍAS hubo stock en Full: las salidas (`SALE_CONFIRMATION`) y las unidades que se acreditaron como disponibles
        (`INBOUND_RECEPTION`). Los dos tipos salen de los mismos lotes que ya se leen (con caché no se vuelven a pedir). Cada envío trae su cantidad disponible ACUMULADA
        en cada evento (y a veces eventos repetidos): lo acreditado ese día es el aumento del máximo acumulado de ese envío, así un evento repetido no suma dos veces.
        Devuelve {inventory_id: {"ventas": {fecha: unidades}, "creditos": {fecha: unidades}}}, en unidades de paquete."""
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        out: dict[str, dict] = {}
        for i in range(0, len(inventory_ids), 20):
            lote = inventory_ids[i:i + 20]
            ventas = self._operaciones_lote(cuenta, headers, lote, desde, hasta, "SALE_CONFIRMATION")
            envios = self._operaciones_lote(cuenta, headers, lote, desde, hasta, "INBOUND_RECEPTION")
            if ventas is None or envios is None:
                continue          # el lote falló: esas filas siguen con el cálculo por ventana de ventas
            for op in ventas:
                inv = op.get("inventory_id")
                if inv:
                    d = out.setdefault(inv, {"ventas": {}, "creditos": {}})["ventas"]
                    f = (op.get("date_created") or "")[:10]
                    d[f] = d.get(f, 0) + abs((op.get("detail") or {}).get("available_quantity") or 0)
            por_envio: dict[tuple, list] = {}
            for op in envios:
                inv = op.get("inventory_id")
                refs = op.get("external_references") or []
                inbound = next((r.get("value") for r in refs if r.get("type") == "inbound_id"), None)
                disp = (op.get("result") or {}).get("available_quantity")
                if inv and inbound and disp is not None:
                    por_envio.setdefault((inv, inbound), []).append(((op.get("date_created") or ""), disp))
            for (inv, _), evs in por_envio.items():
                d = out.setdefault(inv, {"ventas": {}, "creditos": {}})["creditos"]
                maximo = 0
                for fecha, disp in sorted(evs):
                    if disp > maximo:
                        d[fecha[:10]] = d.get(fecha[:10], 0) + (disp - maximo)
                        maximo = disp
        return out

    def ventas_pagadas_por_item(self, cuenta: str, desde: str, hasta: str) -> tuple[dict[tuple, int], list[str]]:
        """Ventas PAGADAS de TODAS las publicaciones de la cuenta (salgan de Full o de mi depósito, normal o Flex), por (item_id, variation_id), en unidades de
        publicación (paquetes). Lee `orders/search` día por día (así no se choca con el tope de paginado de la API). Devuelve (acumulado, días que no se pudieron leer).
        Es solo lectura. Para no contar dos veces lo de Full, el llamador resta `ventas_full_por_inventory` (SALE_CONFIRMATION): las ventas de Full también son
        órdenes pagadas, así que el total pagado ya las incluye."""
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        seller_id = SELLERS[cuenta]
        d0, d1 = date.fromisoformat(desde), date.fromisoformat(hasta)
        acumulado: dict[tuple, int] = {}
        fallidos: list[str] = []
        dia = d0
        while dia <= d1:
            clave = f"{cuenta}|ORDERS|{dia.isoformat()}"
            lineas = self._cache.get(clave) if self._cache is not None else None
            if lineas is None:
                lineas, offset = [], 0
                try:
                    while True:
                        d = self._get("https://api.mercadolibre.com/orders/search", {
                            "seller": seller_id, "order.status": "paid", "limit": 50, "offset": offset, "sort": "date_asc",
                            "order.date_created.from": f"{dia.isoformat()}T00:00:00.000-03:00", "order.date_created.to": f"{dia.isoformat()}T23:59:59.999-03:00"}, headers)
                        for o in d.get("results", []):
                            for oi in o.get("order_items") or []:
                                it = oi.get("item") or {}
                                if it.get("id"):
                                    lineas.append([it["id"], it.get("variation_id"), oi.get("quantity") or 0])
                        offset += 50
                        if offset >= ((d.get("paging") or {}).get("total") or 0) or not d.get("results"):
                            break
                except MLCuotaAgotada:
                    fallidos.append(dia.isoformat())
                    lineas = None
                if lineas is not None and self._cache is not None:
                    self._cache.put(clave, lineas)
            for item_id, variation_id, cant in lineas or []:
                k = (item_id, str(variation_id) if variation_id else None)
                acumulado[k] = acumulado.get(k, 0) + cant
            dia += timedelta(days=1)
        return acumulado, fallidos

    def envios_pendientes_por_inventory(
        self, cuenta: str, inventory_ids: list[str], desde: str, hasta: str,
    ) -> dict[str, dict]:
        """Reposición pendiente REAL hacia Full, por `inventory_id` -- en
        PAQUETES (mismo criterio que `ventas_full_por_inventory`: esta
        endpoint ya reporta en la unidad propia de la publicación, no hay
        que aplicar el factor de pack acá). Pedido de Maxx 2026-09-01: no
        confiar solo en el número, mostrar también el `inbound_id` real
        para que lo pueda verificar a mano contra el panel de Full de ML.

        Mismo endpoint que `ventas_full_por_inventory`
        (`stock/fulfillment/operations/search`), `type=INBOUND_RECEPTION`
        en vez de `SALE_CONFIRMATION` -- confirmado en vivo contra la
        cuenta real (2026-09-01, `inventory_id=SMBG96818`):

            {"id": ..., "date_created": "2026-07-18T03:28:18Z",
             "detail": {"available_quantity": 3, ...},
             "result": {"total": 10, "available_quantity": 8,
                        "not_available_quantity": 2, ...},
             "external_references": [{"type": "inbound_id", "value": "71384203"}],
             "inventory_id": "SMBG96818"}

        `result` es una FOTO ACUMULADA del envío de reposición completo
        (`inbound_id`, en `external_references`) al momento de ESE evento
        -- NO un delta de esa fila puntual (eso es `detail`). Confirmado
        con un caso real que tuvo dos eventos para el mismo `inbound_id`
        el mismo día: el primero traía `not_available_quantity: 2`, el
        segundo (unos minutos después) `0` -- o sea, ya había terminado
        de acreditarse. Por eso acá se agrupa por `inbound_id` y se toma
        SOLO el evento con `date_created` más reciente por grupo -- los
        anteriores quedarían obsoletos y sumarían pendientes que en
        realidad ya se resolvieron.

        Devuelve, por `inventory_id`, `unidades` (suma de
        `not_available_quantity` de los `inbound_id` que siguen con algo
        pendiente -- los que ya llegaron a 0 no se cuentan) e
        `inbound_ids` (los números reales de esos envíos, para que Maxx
        los busque a mano en ML si quiere confirmar)."""
        headers = {"Authorization": f"Bearer {self._token(cuenta)}"}
        # inventory_id -> {inbound_id -> (fecha_mas_reciente, pendiente_a_esa_fecha)}
        ultimo_por_inbound: dict[str, dict[str, tuple[str, int]]] = {}
        for i in range(0, len(inventory_ids), 20):
            ops = self._operaciones_lote(cuenta, headers, inventory_ids[i:i + 20], desde, hasta, "INBOUND_RECEPTION")
            for op in ops or []:
                inv = op.get("inventory_id")
                refs = op.get("external_references") or []
                inbound_id = next((r.get("value") for r in refs if r.get("type") == "inbound_id"), None)
                if not inv or not inbound_id:
                    continue
                fecha = op.get("date_created") or ""
                resumen = op.get("result") or {}
                pendiente = resumen.get("not_available_quantity")
                if pendiente is None:
                    pendiente = max(0, (resumen.get("total") or 0) - (resumen.get("available_quantity") or 0))
                else:
                    pendiente = _pendiente_vigente(resumen, fecha, hasta, pendiente)
                mapa_inv = ultimo_por_inbound.setdefault(inv, {})
                previo = mapa_inv.get(inbound_id)
                if previo is None or fecha > previo[0]:
                    mapa_inv[inbound_id] = (fecha, pendiente)
        acumulado: dict[str, dict] = {}
        for inv, mapa in ultimo_por_inbound.items():
            pendientes = {inbound_id: cant for inbound_id, (_, cant) in mapa.items() if cant > 0}
            if pendientes:
                acumulado[inv] = {"unidades": sum(pendientes.values()), "inbound_ids": sorted(pendientes)}
        return acumulado


def detalle_operaciones(ml: MLFullClient, cuenta: str, inventory_id: str, desde: str, hasta: str) -> dict:
    """Las operaciones CRUDAS de un `inventory_id` en el rango pedido, para verificarlas a mano contra el panel de Full: las salidas (`SALE_CONFIRMATION`) con fecha y cantidad, y
    cada evento de los envíos (`INBOUND_RECEPTION`) con el total, lo disponible y lo NO disponible que informa Mercado Libre. Solo lectura, sin caché."""
    headers = {"Authorization": f"Bearer {ml._token(cuenta)}"}
    ventas = ml._operaciones_lote(cuenta, headers, [inventory_id], desde, hasta, "SALE_CONFIRMATION")
    envios = ml._operaciones_lote(cuenta, headers, [inventory_id], desde, hasta, "INBOUND_RECEPTION")
    if ventas is None or envios is None:
        raise RuntimeError("Mercado Libre respondió 429 (demasiadas consultas seguidas): probá de nuevo en un minuto")
    sal = [{"fecha": o.get("date_created"), "cantidad": abs((o.get("detail") or {}).get("available_quantity") or 0)} for o in ventas]
    sal.sort(key=lambda x: x["fecha"] or "")
    ev = []
    for o in envios:
        refs = o.get("external_references") or []
        r = o.get("result") or {}
        ev.append({"fecha": o.get("date_created"), "inbound_id": next((x.get("value") for x in refs if x.get("type") == "inbound_id"), None),
                   "cantidad_evento": (o.get("detail") or {}).get("available_quantity"), "total": r.get("total"), "disponible": r.get("available_quantity"),
                   "no_disponible": r.get("not_available_quantity"), "resultado_crudo": r, "referencias": refs, "detalle_crudo": o.get("detail")})
    ev.sort(key=lambda x: x["fecha"] or "")
    return {"inventory_id": inventory_id, "cuenta": cuenta, "desde": desde, "hasta": hasta, "ventas": sal, "total_ventas": sum(x["cantidad"] for x in sal),
            "envios": ev}


VIGENCIA_PROCESO_INTERNO_DIAS = 2
# Estados de «no disponible» que son unidades RECHAZADAS (no se van a acreditar), no mercadería pendiente: nunca cuentan como envío pendiente. Caso real (OVRA28323,
# envío 77766737): 1 u. `not_supported` en el último evento mientras el panel mostraba el envío procesado.
ESTADOS_NO_PENDIENTES = {"not_supported", "damaged", "expired", "defective", "rejected", "lost", "discarded"}


def _pendiente_vigente(resumen: dict, fecha_evento: str, hasta: str, no_disponible: int) -> int:
    """Unidades «no disponibles» de un envío que SIGUEN pendientes. Las que están en `internal_process` (Full las está procesando) son transitorias: si el último evento del
    envío tiene más de `VIGENCIA_PROCESO_INTERNO_DIAS` días, es una foto vieja (el envío ya terminó de procesarse, aunque ML no emita un evento final) y no cuentan. Caso real
    (ABCB37443, envío 78587761): último evento del 16/10 con 2 u. en `internal_process`; el panel de ML mostraba 0 «en camino». Los demás estados se cuentan siempre."""
    detalle = resumen.get("not_available_detail")
    if not isinstance(detalle, list) or not detalle:
        return no_disponible
    try:
        edad = (date.fromisoformat(hasta[:10]) - date.fromisoformat(fecha_evento[:10])).days
    except ValueError:
        return no_disponible
    vigente = 0
    for d in detalle:
        cant = d.get("quantity") or 0
        if d.get("status") in ESTADOS_NO_PENDIENTES:
            continue
        if d.get("status") == "internal_process" and edad > VIGENCIA_PROCESO_INTERNO_DIAS:
            continue
        vigente += cant
    return vigente


def _sku_de_item(item: dict) -> str | None:
    """El SKU propio puede vivir en `seller_custom_field` o en el atributo
    `SELLER_SKU` (pregunta abierta #1 de `02_MCP.md`, sin resolver
    todavía) — se intentan los dos, nunca se asume uno solo. Si ninguno
    resuelve, el llamador debe tratarlo como incidencia, no como SKU
    vacío silencioso."""
    scf = item.get("seller_custom_field")
    if scf:
        return scf
    for attr in item.get("attributes") or []:
        if attr.get("id") == "SELLER_SKU" and attr.get("value_name"):
            return attr["value_name"]
    return None


def extraer_publicaciones_activas(items: list[dict], cuenta: str) -> list[dict]:
    """Una entrada por publicación (o por variación) ACTIVA, sea o no de Full: solo los campos que necesita el simulador de reposición. No filtra nada."""
    out: list[dict] = []
    for item in items:
        lt = (item.get("shipping") or {}).get("logistic_type")
        titulo = item.get("title", "")
        variaciones = item.get("variations") or []
        if variaciones:
            for var in variaciones:
                sku = var.get("seller_custom_field")
                for attr in var.get("attributes") or []:
                    if attr.get("id") == "SELLER_SKU" and attr.get("value_name"):
                        sku = sku or attr["value_name"]
                sku = sku or _sku_de_item(item)
                attrs = {a["name"]: a["value_name"] for a in (var.get("attribute_combinations") or []) if a.get("name") and a.get("value_name")} or None
                out.append({"item_id": item.get("id"), "cuenta": cuenta, "variation_id": var.get("id"), "sku": sku, "inventory_id": var.get("inventory_id"),
                            "titulo": titulo, "logistic_type": lt, "variacion_attrs": attrs})
        else:
            out.append({"item_id": item.get("id"), "cuenta": cuenta, "variation_id": None, "sku": _sku_de_item(item), "inventory_id": item.get("inventory_id"),
                        "titulo": titulo, "logistic_type": lt, "variacion_attrs": None})
    return out


def extraer_items_full(items: list[dict], cuenta: str) -> tuple[list[ItemFullML], list[dict]]:
    """Filtra a `shipping.logistic_type == 'fulfillment'` y expande por
    variación (una variación = un `inventory_id` propio, nunca uno por
    publicación — confirmado en `01_MAPA_API.md` §2.3 y en
    `03_MODULO_FULL.md` §3.3). Devuelve (filas, incidencias de SKU no
    resuelto) — nunca descarta en silencio un ítem sin SKU."""
    filas: list[ItemFullML] = []
    incidencias: list[dict] = []
    for item in items:
        shipping = item.get("shipping") or {}
        if shipping.get("logistic_type") != "fulfillment":
            continue
        item_id = item.get("id")
        titulo = item.get("title", "")
        variaciones = item.get("variations") or []
        if variaciones:
            for var in variaciones:
                sku = var.get("seller_custom_field")
                for attr in var.get("attributes") or []:
                    if attr.get("id") == "SELLER_SKU" and attr.get("value_name"):
                        sku = sku or attr["value_name"]
                sku = sku or _sku_de_item(item)
                # {"Color": "Negro", ...} -- identifica la variación para
                # matchear contra la vinculación por variante de Ecom
                # (`EcomFullAdapter.factor_pack`), ver su docstring.
                attrs_variacion = {
                    a["name"]: a["value_name"]
                    for a in (var.get("attribute_combinations") or [])
                    if a.get("name") and a.get("value_name")
                } or None
                fila = ItemFullML(item_id=item_id, cuenta=cuenta, sku=sku,
                                   inventory_id=var.get("inventory_id"), titulo=titulo,
                                   variacion_attrs=attrs_variacion)
                filas.append(fila)
                if not sku:
                    incidencias.append({"item_id": item_id, "cuenta": cuenta, "motivo": "SIN_SKU"})
        else:
            sku = _sku_de_item(item)
            fila = ItemFullML(item_id=item_id, cuenta=cuenta, sku=sku,
                               inventory_id=item.get("inventory_id"), titulo=titulo)
            filas.append(fila)
            if not sku:
                incidencias.append({"item_id": item_id, "cuenta": cuenta, "motivo": "SIN_SKU"})
    return filas, incidencias


# ── Lado Ecom — depósito Full y factor de pack ──

_QUERY_WAREHOUSES = "{ productWarehouses { getAllWarehouses { id title typeFull } } }"

_QUERY_PRODUCT_STOCK = """
query($sku: String!) {
  products {
    readBySku(sku: $sku) {
      id
      variants { id sku variantWarehouses { warehouse_id warehouse_title warehouse_qty } }
    }
  }
}
"""

_QUERY_PRODUCTO_COSTOS = """
query($sku: String!) {
  products {
    readBySku(sku: $sku) {
      sku tax
      variants { sku cost variantAttributes { name options } }
    }
  }
}
"""

_QUERY_ML_LISTING = """
query($id: ID!) {
  mlListings {
    read(id: $id) {
      linked
      productListings {
        qty productId product { sku }
        productVariantListings { variant { sku variantAttributes { name options } } }
      }
    }
  }
}
"""


class EcomFullAdapter:
    """Lado Ecom de la conciliación. Un `EcomApiClient` inyectado (mismo
    cliente que usa `rentabilidad/ingesta_ecom_api.py` — no se reimplementa
    login ni manejo de cookie)."""

    def __init__(self, cliente: EcomApiClient):
        self._cliente = cliente
        self._warehouse_full_id: str | None = None
        self._deposito_disponible_id: str | None = None
        self._producto_cache: dict[str, dict | None] = {}

    def warehouse_full_id(self) -> str:
        """Nunca hardcodear el id del depósito Full — se resuelve en cada
        corrida por `typeFull`, no por nombre ni por id fijo (el nombre
        "ML Full" confirmado hoy podría cambiar). Si no hay exactamente
        uno marcado `typeFull`, es una configuración ambigua y se
        reporta, no se adivina cuál usar."""
        if self._warehouse_full_id is not None:
            return self._warehouse_full_id
        data = self._cliente.graphql(_QUERY_WAREHOUSES)
        candidatos = [w for w in data["productWarehouses"]["getAllWarehouses"] if w.get("typeFull")]
        if len(candidatos) != 1:
            raise EcomApiError(
                f"Se esperaba exactamente un depósito con typeFull=true, se encontraron {len(candidatos)}: {candidatos}"
            )
        self._warehouse_full_id = candidatos[0]["id"]
        return self._warehouse_full_id

    def deposito_disponible_id(self) -> str:
        """Depósito de Ecom con el stock realmente disponible para armar
        un envío a Full -- confirmado con Maxx (2026-08-20): es **Pitec**
        (antes se llamaba "Magaldi", mismo lugar, solo cambió de nombre).
        NO es "todo lo que no es Full": los depósitos Gaona/Outlet/
        Exposiciones/Showroom son marginales (exhibición, outlet) y no
        cuentan como stock enviable. Se resuelve por título contra la
        lista real de depósitos, igual que `warehouse_full_id`, nunca por
        id fijo."""
        if self._deposito_disponible_id is not None:
            return self._deposito_disponible_id
        data = self._cliente.graphql(_QUERY_WAREHOUSES)
        candidatos = [w for w in data["productWarehouses"]["getAllWarehouses"] if w.get("title") == "Pitec"]
        if len(candidatos) != 1:
            raise EcomApiError(
                f"Se esperaba exactamente un depósito 'Pitec', se encontraron {len(candidatos)}: {candidatos}"
            )
        self._deposito_disponible_id = candidatos[0]["id"]
        return self._deposito_disponible_id

    def _producto_por_sku(self, sku: str) -> dict | None:
        """Cachea la respuesta cruda por SKU dentro de la instancia --
        tanto `stock_full_por_sku` como `stock_disponible_por_sku` piden
        el mismo producto (`variantWarehouses` trae todos los depósitos
        en una sola llamada), así que el segundo pedido para el mismo SKU
        no vuelve a golpear la red."""
        if sku not in self._producto_cache:
            data = self._cliente.graphql(_QUERY_PRODUCT_STOCK, {"sku": sku})
            self._producto_cache[sku] = data.get("products", {}).get("readBySku")
        return self._producto_cache[sku]

    def variantes_con_costo(self, sku: str) -> list[dict]:
        """Variantes de un SKU madre LEÍDAS DE ECOM EN VIVO (un solo producto, una llamada): [{"sku", "costo_usd", "atributos": [{"name","options"}]}]. Sirve cuando la foto de costos guardada
        todavía no trae las variantes de ese madre. Una variante sin SKU propio se omite (su costo ya es el del madre)."""
        data = self._cliente.graphql(_QUERY_PRODUCTO_COSTOS, {"sku": sku})
        prod = (data.get("products") or {}).get("readBySku") or {}
        out = []
        for v in prod.get("variants") or []:
            vsku = (v.get("sku") or "").strip()
            if not vsku or vsku == sku:
                continue
            try:
                costo = Decimal(str(v.get("cost"))) if v.get("cost") is not None else None
            except Exception:  # noqa: BLE001
                costo = None
            out.append({"sku": vsku, "costo_usd": costo if costo and costo > 0 else None, "atributos": v.get("variantAttributes") or []})
        return out

    def _stock_en_deposito(self, sku: str, deposito_id: str, parent_sku: str | None = None) -> int | None:
        """`parent_sku` -- cuando `sku` es una variante puntual (color,
        talle), `readBySku` no la resuelve directo (confirmado contra la
        cuenta real: `readBySku("HTV-PVC-BLACK-G-50X1MT")` da `None`,
        solo el SKU padre `"HTV-PVC-G-50X1MT"` es una entrada real de
        `products`) -- hay que pedir el padre y quedarse con SU variante
        puntual, nunca sumar todas (eso tapa el stock de una variante con
        el de las demás, ver docstring de `factor_pack`)."""
        producto = self._producto_por_sku(parent_sku or sku)
        if not producto:
            return None
        variantes = producto.get("variants") or []
        if parent_sku and parent_sku != sku:
            variantes = [v for v in variantes if v.get("sku") == sku]
            if not variantes:
                return None
        total = 0
        for variante in variantes:
            for wh in variante.get("variantWarehouses") or []:
                if wh.get("warehouse_id") == deposito_id:
                    total += wh.get("warehouse_qty") or 0
        return total

    def stock_full_por_sku(self, sku: str, parent_sku: str | None = None) -> int | None:
        """`None` = el SKU no existe en Ecom (incidencia para el
        llamador, no un 0 silencioso). Si `sku` es una variante puntual
        (color/talle), pasar `parent_sku` -- ver `_stock_en_deposito`."""
        return self._stock_en_deposito(sku, self.warehouse_full_id(), parent_sku)

    def stock_disponible_por_sku(self, sku: str, parent_sku: str | None = None) -> int | None:
        """Stock en Pitec -- lo que hay para armar el próximo envío a
        Full. `None` = el SKU no existe en Ecom, igual que
        `stock_full_por_sku`."""
        return self._stock_en_deposito(sku, self.deposito_disponible_id(), parent_sku)

    def factor_pack(self, item_id: str) -> "FactorPack | None":
        """Factor real de multiplicación por venta.

        **Corregido 2026-08-20 contra un ítem real** (Maxx dio
        `MLA2693713220`, la publicación "X2 CB435A-436A-CE285AUNIVCOMP"):
        `mlListings.getKitComponents(itemId)` — mi primer intento — tira
        el error real `"La publicación no es un kit."` para ESTE mismo
        ítem, que sí es un pack. "Kits virtuales" es otra función de ML
        (combina productos DISTINTOS en una publicación), no esto.

        El dato correcto está en `mlListings.read(id).productListings[]`
        — confirmado con el ítem real: `qty=2`, `product.sku=
        "CB435A-436A-CE285AUNIVCOMP"`, coincide exacto con lo que Maxx
        describió. Un publicación simple vinculada debería dar `qty=1`
        sobre su propio SKU (no se probó contra un caso real todavía,
        pero se infiere de la semántica del campo).

        **Extendido 2026-08-26 para variaciones reales de ML** (Maxx
        reportó "me mostrás el stock del SKU madre, necesito la
        variante") -- confirmado contra un caso real (`MLA1516769711`,
        vinilo termotransferible con 2 colores activos en Full): a nivel
        ítem `product.sku` da un solo SKU "madre" (`HTV-PVC-G-50X1MT`)
        que en Ecom es apenas el contenedor de 18 variantes de color,
        cada una con su propio SKU y su propio stock -- confirmado por
        introspección directa del schema real de Ecom (no de memoria):
        `ProductListing.productVariantListings[].variant.{sku,
        variantAttributes}`. Usar solo `product.sku` para un ítem con
        variaciones reales colapsa el stock de todos los colores en un
        solo número, tapando el de la variante puntual que hay que
        reponer -- confirmado con el caso real: Blanco tenía 0 en Full,
        Negro tenía 3, pero las dos publicaciones de ML mostraban el
        mismo "SKU madre" sin distinguir cuál era cuál.

        `variantAttributes` (ej. `{"name": "Color", "options": "Negro"}`)
        es lo único que permite matchear cada variante de Ecom contra la
        variación real de ML (`ItemFullML.variacion_attrs`, extraído de
        `attribute_combinations`) -- no hay ningún id compartido entre
        los dos sistemas (`Variant.simIds` existe en el schema de Ecom
        para justamente esto, pero vino vacío en el caso real probado,
        así que no es una fuente confiable hoy).

        `None` = la publicación no está vinculada a ningún producto de
        Ecom (`linked: false`, `productListings` vacío — visto también
        en la realidad, en dos ítems sin pack). Es una incidencia de
        vinculación para el llamador, nunca un factor 1 asumido en
        silencio."""
        data = self._cliente.graphql(_QUERY_ML_LISTING, {"id": item_id})
        listing = (data.get("mlListings") or {}).get("read")
        entradas = (listing or {}).get("productListings") or []
        if not entradas:
            return None
        item_sku: dict[str, int] = {}
        variantes: list[dict] = []
        for pl in entradas:
            producto = pl.get("product")
            sku_padre = producto.get("sku") if producto else None
            if sku_padre:
                item_sku[sku_padre] = item_sku.get(sku_padre, 0) + (pl.get("qty") or 0)
            for pvl in pl.get("productVariantListings") or []:
                variante = pvl.get("variant") or {}
                sku_variante = variante.get("sku")
                atributos = {
                    a["name"]: a["options"] for a in (variante.get("variantAttributes") or [])
                    if a.get("name") and a.get("options")
                }
                if sku_variante and atributos:
                    variantes.append({
                        "atributos": atributos, "sku": sku_variante,
                        "qty": pl.get("qty") or 0, "parent_sku": sku_padre,
                    })
        if not item_sku and not variantes:
            return None
        return FactorPack(item_sku=item_sku, variantes=variantes)


@dataclass
class FactorPack:
    item_sku: dict[str, int]              # sku "madre" -> qty, resolución a nivel ítem (packs, publicaciones simples)
    variantes: list[dict] = field(default_factory=list)  # [{"atributos", "sku", "qty", "parent_sku"}]


# ── Táctica — stock, sin fuente SQL/API todavía ──

# Sheet externo "Stock e Importaciones" (cuenta personal, no de este repo),
# pestaña "Global". Confirmado con Maxx (2026-08-25): columna A=SKU,
# columna E=Stock Táctica -- se actualiza todas las mañanas, no es en vivo.
# Es la misma situación que ya resolvió `rentabilidad/` para costo/IVA de
# Táctica (ver memoria `project_rentabilidad-architecture`): un Sheet es
# solo la fuente ACTUAL porque no hay SQL/API para stock todavía, no una
# fuente permanente -- reemplazar cuando Táctica exponga esto directo.
_SHEET_STOCK_IMPORTACIONES = "1xtD_C07rN9Oesn277mD8x-ERPgsZxup3WqF_c_qXJp8"
_TAB_STOCK_TACTICA = "Global"

LeerValoresFn = Callable[[str, str], list]


class TacticaStockSheetAdapter:
    """Lee el Sheet una sola vez por instancia (una corrida de job) y cachea
    en memoria -- el mismo patrón de cache-por-instancia que
    `EcomFullAdapter._producto_cache`. `leer_fn` inyectable para tests, sin
    red real (mismo patrón que `GetFn` de `MLFullClient`)."""

    def __init__(self, leer_fn: LeerValoresFn | None = None):
        self._leer = leer_fn or gsheets.leer_valores
        self._stock_por_sku: dict[str, int] | None = None

    def _cargar(self) -> dict[str, int]:
        if self._stock_por_sku is not None:
            return self._stock_por_sku
        filas = self._leer(_SHEET_STOCK_IMPORTACIONES, _TAB_STOCK_TACTICA)
        idx_header = gsheets.encontrar_fila_headers(filas, ["SKU"])
        mapa = gsheets.mapa_columnas(filas[idx_header])
        idx_sku = gsheets.indice_columna(mapa, ["sku"])
        idx_stock = gsheets.indice_columna(mapa, ["stock tactica"])
        resultado: dict[str, int] = {}
        if idx_sku is not None and idx_stock is not None:
            for fila in filas[idx_header + 1:]:
                sku = gsheets.valor(fila, idx_sku)
                if not sku:
                    continue
                crudo = gsheets.valor(fila, idx_stock).replace(",", "").replace("$", "")
                if crudo in ("", "-"):
                    resultado[sku] = 0
                    continue
                try:
                    resultado[sku] = int(float(crudo))
                except ValueError:
                    continue
        self._stock_por_sku = resultado
        return resultado

    def stock_por_sku(self, sku: str) -> int | None:
        """`None` = el SKU no aparece en el Sheet -- igual criterio que
        `EcomFullAdapter.stock_full_por_sku` (incidencia, no 0 silencioso)."""
        return self._cargar().get(sku)


# ── Conciliación ──

@dataclass
class FilaConciliacion:
    sku: str
    stock_ml: int
    stock_ecom: int | None
    diferencia: int | None
    publicaciones: list[dict] = field(default_factory=list)  # [{item_id, cuenta, inventory_id, cantidad_en_full}]
    parent_sku: str | None = None  # si `sku` es una variante puntual, el SKU "madre" para consultar Ecom (ver factor_pack)


@dataclass
class ResultadoConciliacion:
    filas: list[FilaConciliacion]
    incidencias_sku: list[dict]  # items ML sin SKU resuelto (ver extraer_items_full)
    incidencias_sin_vincular: list[dict]  # items ML sin vinculación en Ecom -- factor 1 asumido, no confirmado
    skus_no_en_ecom: list[str]
    skus_incompletos: list[str] = field(default_factory=list)  # SKU cuyo stock de ML no se pudo leer (cuota agotada): NO están en `filas`
    # TODAS las publicaciones activas de las cuentas (Full o no), compactas: las usa el simulador de reposición para sumar las ventas del depósito propio.
    publicaciones_activas: list[dict] = field(default_factory=list)


def conciliar(
    ml: MLFullClient, ecom: EcomFullAdapter, cuentas: list[str] | None = None,
    progreso_cb: Callable[[int, int, str], None] | None = None,
) -> ResultadoConciliacion:
    """Orquesta todo el módulo (puntos 1 a 4 de `03_MODULO_FULL.md` §10):
    traer publicaciones Full de las DOS cuentas, deduplicar por
    `inventory_id` (§3.3 — dos publicaciones de la misma variación
    comparten inventario y sumarlas lo duplicaría), resolver el factor real
    contra la vinculación de Ecom (`EcomFullAdapter.factor_pack`, cubre
    packs, publicaciones simples vinculadas, Y variaciones reales de ML
    vinculadas por variante -- ver `_resolver_vinculacion`), sumar por SKU
    (el SKU real de la variante cuando aplica, nunca el "SKU madre"), y
    comparar contra el depósito Full de Ecom.

    `progreso_cb(procesados, total, fase)` opcional -- pedido de Maxx
    2026-08-27 (barra de % real en vez de "corriendo..." indeterminado,
    mismo criterio que `ofertas_propias_activas` en `ml_ofertas.py`). Las
    dos fases que reportan son las que pegan una llamada por ítem único
    (`stock_fulfillment`/`factor_pack`) -- el resto de este pipeline es
    trabajo en memoria, no vale la pena instrumentarlo."""
    cuentas = cuentas or list(SELLERS.keys())

    filas_ml: list[ItemFullML] = []
    incidencias_sku: list[dict] = []
    publicaciones_activas: list[dict] = []
    for cuenta in cuentas:
        ids = ml.items_activos(cuenta)
        items = ml.detalle_items(ids, cuenta)
        publicaciones_activas.extend(extraer_publicaciones_activas(items, cuenta))
        filas, incid = extraer_items_full(items, cuenta)
        filas_ml.extend(filas)
        incidencias_sku.extend(incid)

    # Deduplicar por inventory_id — nunca sumar por publicación (§3.3).
    vistos: set[str] = set()
    filas_dedup: list[ItemFullML] = []
    for fila in filas_ml:
        clave = fila.inventory_id or f"sin-inventory-id:{fila.item_id}"
        if clave in vistos:
            continue
        vistos.add(clave)
        filas_dedup.append(fila)

    # Stock por inventory_id (una llamada por inventario único).
    stock_por_inventory: dict[str, dict] = {}
    inventarios_fallidos: set[str] = set()
    for i, fila in enumerate(filas_dedup):
        if not fila.inventory_id:
            continue
        if progreso_cb:
            progreso_cb(i, len(filas_dedup), "Consultando stock Full")
        try:
            stock_por_inventory[fila.inventory_id] = ml.stock_fulfillment(fila.inventory_id, fila.cuenta)
        except (MLCuotaAgotada, requests.RequestException):
            inventarios_fallidos.add(fila.inventory_id)  # sigue con el resto: resultado parcial en vez de perder todo
    if progreso_cb:
        progreso_cb(len(filas_dedup), len(filas_dedup), "Consultando stock Full")

    # Factor real por item_id único (una llamada por publicación única) --
    # `factor_pack` ya cubre packs Y publicaciones simples vinculadas, con
    # el mismo mecanismo (`mlListings.read(id).productListings`), y ahora
    # también variaciones reales de ML (`productVariantListings`).
    factor_por_item: dict[str, FactorPack | None] = {}
    for i, fila in enumerate(filas_dedup):
        if fila.item_id not in factor_por_item:
            if progreso_cb:
                progreso_cb(i, len(filas_dedup), "Consultando vinculación Ecom")
            factor_por_item[fila.item_id] = ecom.factor_pack(fila.item_id)
    if progreso_cb:
        progreso_cb(len(filas_dedup), len(filas_dedup), "Consultando vinculación Ecom")

    # Sumar por SKU. Si Ecom confirma vinculación (a nivel ítem o a nivel
    # variante), se usa SU sku+factor (autoritativo). Si no está vinculada
    # -- o si la variación real de ML no matchea contra ninguna variante
    # vinculada -- se cae al SKU que ya trajo ML con factor 1, pero eso es
    # una ASUNCIÓN sin confirmar y se registra como incidencia aparte
    # (nunca en silencio, ver `_resolver_vinculacion`).
    acumulado: dict[str, int] = {}
    parent_sku_por_sku: dict[str, str | None] = {}
    publicaciones_por_sku: dict[str, list[dict]] = {}
    incidencias_sin_vincular: list[dict] = []
    skus_incompletos: set[str] = set()
    for fila in filas_dedup:
        if not fila.inventory_id:
            continue
        factor_ecom = factor_por_item.get(fila.item_id)
        pares, vinculado, incidencia = _resolver_vinculacion(fila, factor_ecom)
        if fila.inventory_id in inventarios_fallidos:
            skus_incompletos.update(sku_r for sku_r, _, _ in pares)
            continue
        disponible = (stock_por_inventory.get(fila.inventory_id) or {}).get("available_quantity", 0) or 0
        if incidencia:
            incidencias_sin_vincular.append(incidencia)
        for sku_resuelto, cantidad, parent_sku in pares:
            acumulado[sku_resuelto] = acumulado.get(sku_resuelto, 0) + disponible * cantidad
            parent_sku_por_sku[sku_resuelto] = parent_sku
            publicaciones_por_sku.setdefault(sku_resuelto, []).append({
                "item_id": fila.item_id, "cuenta": fila.cuenta, "inventory_id": fila.inventory_id,
                "disponible": disponible, "factor": cantidad, "vinculado": vinculado,
                "titulo": fila.titulo, "sku_ml": fila.sku,
            })

    filas_resultado: list[FilaConciliacion] = []
    skus_no_en_ecom: list[str] = []
    # Un SKU con alguna publicación sin leer tendría un total falso: no se muestra (se avisa en `skus_incompletos`).
    for sku, total_ml in [(k, v) for k, v in acumulado.items() if k not in skus_incompletos]:
        parent_sku = parent_sku_por_sku.get(sku)
        stock_ecom = ecom.stock_full_por_sku(sku, parent_sku)
        if stock_ecom is None:
            skus_no_en_ecom.append(sku)
        diferencia = None if stock_ecom is None else total_ml - stock_ecom
        filas_resultado.append(FilaConciliacion(
            sku=sku, stock_ml=total_ml, stock_ecom=stock_ecom, diferencia=diferencia,
            publicaciones=publicaciones_por_sku.get(sku, []), parent_sku=parent_sku,
        ))

    return ResultadoConciliacion(
        filas=filas_resultado, incidencias_sku=incidencias_sku,
        incidencias_sin_vincular=incidencias_sin_vincular, skus_no_en_ecom=skus_no_en_ecom,
        skus_incompletos=sorted(skus_incompletos), publicaciones_activas=publicaciones_activas,
    )


# ── Historial de conciliación en Sheets -- pedido de Maxx 2026-09-15:
# "quiero un histórico cada vez que quiera conciliar". Formato ANCHO (no
# el mismo que "Historial Competidores" de main.py, que es por filas): la
# columna A es el SKU y queda ESTABLE fila a fila entre corridas (un SKU
# nuevo se agrega al final, uno que deja de aparecer conserva su fila con
# huecos en las columnas siguientes); cada corrida agrega una columna
# nueva a la derecha, encabezada con fecha y hora, con la diferencia
# (+/-, en blanco si no hay match en Ecom) de esa corrida. No toca ningún
# canal ni Ecom -- ver docs/business/COMERCIAL/00_LEEME.md §5, esto es
# lectura/diagnóstico (guarda lo que ya se ve en pantalla), no escritura
# al canal. Usa `rentabilidad.gsheets.get_client()` (no `main.get_gs()`)
# para no acoplar este módulo a main.py, mismo criterio que el resto del
# archivo (ver el comentario de `_jobs` más abajo).
#
# ID fijo, NO se crea por título -- confirmado en vivo 2026-09-16 (`APIError
# [403]: The user's Drive storage quota has been exceeded`): una cuenta de
# servicio de Google Cloud sin Workspace tiene 0 bytes de cuota propia en
# Drive, así que `gs.create(...)` nunca puede funcionar para ella, es una
# limitación estructural de Google, no algo que se resuelva habilitando la
# API o dando permisos. La única forma real: Maxx crea la planilla en SU
# propio Drive (`maximilianoayalait@gmail.com`) y la comparte como Editor
# con la cuenta de servicio -- mismo patrón que el resto de los Sheets que
# ya usa este backend (todos creados por Maxx, nunca por el service account).
HIST_CONCILIACION_SPREADSHEET_ID = "1KFASunOIc2brfiwec0neV1Vfde0MOkkv10m2uyXnFMY"
# Lista, no un solo mail -- pedido de Maxx 2026-09-16: sumar un segundo
# destinatario. `_asegurar_compartido` converge esta lista contra los
# permisos reales del Sheet en cada corrida, para que un mail agregado
# después de que el Sheet ya existía también reciba acceso -- sin volver a
# notificar a quien ya lo tenía (chequea permisos existentes antes de
# compartir, `ss.share()` sin ese chequeo reenviaría el mail de "se
# compartió con vos" en cada corrida). No hace falta cuota de Drive para
# esto -- compartir un archivo ajeno (la cuenta de servicio es Editora, no
# dueña) no es "crear" uno nuevo.
HIST_CONCILIACION_COMPARTIR_CON = [
    "maximilianoayala@globalecom.ar",
    "maximilianoingleseit@gmail.com",
]


_TZ_AR = timezone(timedelta(hours=-3))


def _ahora_ar() -> datetime:
    """Hora de Argentina (UTC-3 fijo, no tiene horario de verano) --
    bug real reportado por Maxx 2026-09-16: el encabezado del historial
    salía en UTC (la hora del contenedor de Railway), 3 horas adelantado
    de la hora real. `timezone` con offset fijo en vez de `zoneinfo` +
    tzdata IANA para no depender de que la imagen de Docker tenga el
    paquete de zonas horarias instalado."""
    return datetime.now(_TZ_AR)


def _col_letra(n: int) -> str:
    """1 -> 'A', 26 -> 'Z', 27 -> 'AA', ..."""
    letra = ""
    while n > 0:
        n, resto = divmod(n - 1, 26)
        letra = chr(65 + resto) + letra
    return letra


def _asegurar_compartido(ss) -> None:
    """Comparte con todo mail de HIST_CONCILIACION_COMPARTIR_CON que
    todavía no tenga acceso -- se llama en CADA corrida (no solo al crear
    el Sheet) para que un mail agregado después converja solo, incluso
    sobre un Sheet que ya existía. Chequea permisos reales primero para no
    reenviar el mail de "se compartió con vos" a quien ya lo tiene. Nunca
    debe tumbar la corrida por un permiso que no se pudo otorgar."""
    try:
        ya_compartido = {p.get("emailAddress") for p in ss.list_permissions()}
    except Exception:
        ya_compartido = set()
    for email in HIST_CONCILIACION_COMPARTIR_CON:
        if email in ya_compartido:
            continue
        try:
            ss.share(email, perm_type="user", role="writer", notify=True)
        except Exception:
            pass


def _hist_conciliacion_worksheet(gs):
    """Abre el Sheet fijo (ver HIST_CONCILIACION_SPREADSHEET_ID más arriba
    -- NUNCA se crea desde acá, la cuenta de servicio no puede)."""
    import gspread
    ss = gs.open_by_key(HIST_CONCILIACION_SPREADSHEET_ID)
    _asegurar_compartido(ss)
    try:
        ws = ss.worksheet("Historial")
    except gspread.WorksheetNotFound:
        ws = ss.sheet1
        ws.update_title("Historial")
    return ss, ws


def registrar_historial_conciliacion(resultado: ResultadoConciliacion) -> str:
    """Agrega una columna al historial (ver comentario de arriba). Devuelve
    la URL del Sheet, para loguearla al terminar el job. Se llama desde
    `iniciar_job` DESPUÉS de tener `resultado` -- si esto falla (Sheets
    caído, credenciales, lo que sea), no debe tirar abajo la conciliación
    que Maxx ya está viendo en pantalla; el caller decide si lo atrapa."""
    gs = gsheets.get_client()
    ss, ws = _hist_conciliacion_worksheet(gs)
    existentes = ws.get_all_values()
    filas_actuales = [f for f in existentes[1:] if f] if len(existentes) > 1 else []
    fila_de_sku = {f[0]: i for i, f in enumerate(filas_actuales)}

    diferencia_por_sku = {f.sku: f.diferencia for f in resultado.filas if f.sku}
    for sku in diferencia_por_sku:
        if sku not in fila_de_sku:
            fila_de_sku[sku] = len(filas_actuales)
            filas_actuales.append([sku])

    # Columna A completa (por si se agregaron SKU nuevos al final).
    col_a = ["SKU"] + [f[0] for f in filas_actuales]
    ws.update(values=[[v] for v in col_a], range_name=f"A1:A{len(col_a)}")

    # Columna nueva de esta corrida, en el mismo orden de filas que A.
    # Corregido 2026-09-16 (bug real, encontrado con Maxx: le apareció una
    # sola columna de diferencias y ningún SKU): si la fila de encabezado
    # venía más corta de lo esperado (p.ej. `existentes[0] == []`, un
    # estado real que puede darse si dos corridas escriben casi al mismo
    # tiempo), `len(existentes[0])+1` daba columna A -- la escritura de la
    # diferencia pisaba justo la columna de SKU que se acababa de escribir
    # arriba. Se toma el ancho MÁXIMO entre TODAS las filas (no solo la de
    # encabezado) y nunca menos que 1, así el próximo índice de columna
    # nunca puede caer en la A.
    ancho_actual = max((len(f) for f in existentes), default=1)
    col_idx = max(ancho_actual, 1) + 1
    col_letra = _col_letra(col_idx)
    encabezado = _ahora_ar().strftime("%d/%m/%Y %H:%M")
    columna = [encabezado]
    for fila in filas_actuales:
        dif = diferencia_por_sku.get(fila[0])
        columna.append(dif if dif is not None else "")
    ws.update(values=[[v] for v in columna], range_name=f"{col_letra}1:{col_letra}{len(columna)}")
    return ss.url


def _resolver_vinculacion(
    fila: ItemFullML, factor_ecom: "FactorPack | None",
) -> tuple[list[tuple[str, int, str | None]], bool, dict | None]:
    """Resuelve UNA publicación/variación a `[(sku, factor, parent_sku), ...]`
    -- nunca cae en silencio al SKU madre cuando ML trae una variación real
    y Ecom no la vincula a ese nivel (ver docstring de `factor_pack`).

    Orden de resolución:
    1. Es una variación de ML (`variacion_attrs`) y Ecom vinculó por
       variante (`factor_ecom.variantes`) -- matchea por atributos
       (Color/Talle/etc). Si matchea, autoritativo. Si NO matchea
       ninguna, es una incidencia propia (`VARIANTE_SIN_MATCH_EN_ECOM`) --
       nunca se asume la variante que sea, cae al SKU de ML con factor 1.
    2. Vinculación a nivel ítem (`factor_ecom.item_sku`, caso de siempre:
       packs y publicaciones simples). Si la fila SÍ es una variación de
       ML pero acá no hay desglose por variante, se usa igual (mejor que
       nada) pero se deja una incidencia visible
       (`VARIANTE_VINCULADA_SOLO_A_NIVEL_ITEM`) en vez de tapar el hueco.
    3. Sin vinculación en Ecom -- cae al SKU de ML, factor 1, incidencia
       (comportamiento de siempre)."""
    if factor_ecom and fila.variacion_attrs and factor_ecom.variantes:
        for v in factor_ecom.variantes:
            if all(v["atributos"].get(k) == val for k, val in fila.variacion_attrs.items()):
                return [(v["sku"], v["qty"], v["parent_sku"])], True, None
        incidencia = {
            "item_id": fila.item_id, "cuenta": fila.cuenta, "sku_ml": fila.sku,
            "motivo": "VARIANTE_SIN_MATCH_EN_ECOM_FACTOR_1_ASUMIDO",
        }
        return ([(fila.sku, 1, None)] if fila.sku else []), False, incidencia

    if factor_ecom and factor_ecom.item_sku:
        pares = [(sku, cantidad, None) for sku, cantidad in factor_ecom.item_sku.items()]
        incidencia = None
        if fila.variacion_attrs:
            incidencia = {
                "item_id": fila.item_id, "cuenta": fila.cuenta, "sku_ml": fila.sku,
                "motivo": "VARIANTE_VINCULADA_SOLO_A_NIVEL_ITEM",
            }
        return pares, True, incidencia

    if fila.sku:
        incidencia = {
            "item_id": fila.item_id, "cuenta": fila.cuenta, "sku_ml": fila.sku,
            "motivo": "SIN_VINCULAR_EN_ECOM_FACTOR_1_ASUMIDO",
        }
        return [(fila.sku, 1, None)], False, incidencia

    return [], False, None


# ── Job en background — mismo patrón que /ml/tracker/run y /ml/vendedor/run
# de main.py (job_status propio, no compartido, para no acoplar con main). ──

_jobs: dict[str, dict] = {}


def iniciar_job(job_id: str, ecom_email: str | None = None, ecom_password: str | None = None) -> None:
    _jobs[job_id] = {"status": "running", "log": ["Iniciando conciliación Full..."], "result": None, "progress": None}
    try:
        ml = MLFullClient()
        ecom = EcomFullAdapter(EcomApiClient(email=ecom_email, password=ecom_password))

        def _progreso(actual, total, fase):
            _jobs[job_id]["progress"] = {"current": actual, "total": total, "label": fase}

        resultado = conciliar(ml, ecom, progreso_cb=_progreso)
        _jobs[job_id]["progress"] = None
        _jobs[job_id]["result"] = {
            "filas": [
                {"sku": f.sku, "stock_ml": f.stock_ml, "stock_ecom": f.stock_ecom,
                 "diferencia": f.diferencia, "publicaciones": f.publicaciones, "parent_sku": f.parent_sku}
                for f in resultado.filas
            ],
            "incidencias_sku": resultado.incidencias_sku,
            "incidencias_sin_vincular": resultado.incidencias_sin_vincular,
            "skus_no_en_ecom": resultado.skus_no_en_ecom,
        }
        _jobs[job_id]["status"] = "done"
        _jobs[job_id]["log"].append(f"Listo: {len(resultado.filas)} SKUs conciliados.")
        # Historial en Sheets -- pedido de Maxx 2026-09-15. Nunca debe tumbar
        # una conciliación que ya salió bien; si falla (Sheets caído,
        # credenciales, lo que sea) se deja constancia en el log y se sigue.
        try:
            url = registrar_historial_conciliacion(resultado)
            _jobs[job_id]["log"].append(f"📋 Historial actualizado en Sheets: {url}")
        except Exception as e:
            _jobs[job_id]["log"].append(f"⚠ No se pudo actualizar el historial en Sheets: {e}")
    except Exception as e:
        _jobs[job_id]["status"] = "error"
        _jobs[job_id]["log"].append(f"Error: {e}")


def estado_job(job_id: str) -> dict | None:
    return _jobs.get(job_id)
