"""Extracción SOLO LECTURA desde la API de Mercado Libre, con checkpoints en archivos para no repetir nada.

Cada etapa escribe en la carpeta `crudo/` (JSONL/JSON) a medida que avanza; si se corta (cuota, red, Ctrl+C) y se vuelve a correr,
retoma donde quedó. Todo son GET. Los lotes que ML rechaza (403) o no responde (429/503 tras reintentos) se anotan en `fallos.jsonl`
y se informan al final: nunca se descartan en silencio.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, timedelta
from typing import Callable, Iterable

import requests

from ml_auth import SELLERS, token_de
from ml_full import MLCuotaAgotada, MLSinAcceso, _get_real

from .http_ml import describir, limpiar, motivo

API = "https://api.mercadolibre.com"
ESTADOS_DEFECTO = ("active", "paused", "under_review", "inactive")
# Límites de los períodos (en días hacia atrás desde `hoy`): 0-90, 0-365, 365-455 (mismo período del año anterior), 365-730 (12-24 meses previos).
BORDES_VISITAS = (0, 90, 182, 274, 365, 455, 547, 638, 730)
DIAS_HISTORIA = 730
# `/items/visits` rechaza `date_from` anterior a 2 años (HTTP 400 «invalid time window, date_from must not be earlier than 2 years», visto en producción en el tramo 8 de IT, que pedía
# «hoy − 729 días»). `date_from` nunca es anterior a «hoy − 2 años + MARGEN_DIAS_VISITAS»; el último tramo se ACORTA en vez de fallar. Si ML todavía lo rechaza, se corre un día más y se repite.
ANIOS_MAX_VISITAS = 2
MARGEN_DIAS_VISITAS = 2
REINTENTOS_VENTANA = 4
_RE_VENTANA_2_ANIOS = re.compile(r"time window|earlier than 2 years", re.I)


def fecha_minima_visitas(hoy: date) -> date:
    """La fecha más antigua que se le pide a `/items/visits`: hoy − 2 años (29/02 → 28/02) más el margen."""
    try:
        base = hoy.replace(year=hoy.year - ANIOS_MAX_VISITAS)
    except ValueError:
        base = hoy.replace(year=hoy.year - ANIOS_MAX_VISITAS, day=28)
    return base + timedelta(days=MARGEN_DIAS_VISITAS)


def es_error_ventana_2_anios(status, cuerpo: str) -> bool:
    return status == 400 and bool(_RE_VENTANA_2_ANIOS.search(cuerpo or ""))
VENTANA_ORDENES_DIAS = 7
LIMITE_ORDENES_VENTANA = 4000   # si una ventana trae más órdenes que esto se parte a la mitad (ML limita el offset)
# `GET /items?ids=` va SIN `attributes`: con ese parámetro ML responde 403 «ResourceDeprecated» (confirmado con «Probar conexión»). Sin él devuelve el cuerpo completo y `_reducir_item` se queda con lo que usa el análisis.
ATRIBUTOS_UTILES = {"SELLER_SKU", "GTIN", "EAN", "BRAND", "MODEL", "COLOR", "SIZE"}

GetFn = Callable[[str, dict, dict], object]


class Interrumpida(Exception):
    """La corrida debe cortarse (otra instancia la tomó o se canceló). No es un fallo de ML: no se anota ni se traga."""


class EtapaCortada(RuntimeError):
    """ML rechazó `LIMITE_SEGUIDOS` pedidos seguidos de una etapa sin aceptar ninguno: algo es sistemático (parámetro, permiso, token). Se corta para no anotar miles de fallos iguales."""


LIMITE_SEGUIDOS = 30


# Ritmo propio de la extracción dentro del servicio de producción: comparte token y cuota de ML con los demás módulos, así que va más lento que `ml_full`.
PAUSA_EXTRACCION_SEG = 0.5
ENFRIAMIENTO_429_SEG = 45.0


class Almacen:
    """Carpeta de checkpoints. Escritura atómica para JSON; JSONL se anexa línea a línea."""

    def __init__(self, carpeta: str):
        self.carpeta = carpeta
        os.makedirs(carpeta, exist_ok=True)

    def ruta(self, nombre: str) -> str:
        return os.path.join(self.carpeta, nombre)

    def existe(self, nombre: str) -> bool:
        return os.path.exists(self.ruta(nombre))

    def leer_json(self, nombre: str, defecto=None):
        if not self.existe(nombre):
            return defecto
        with open(self.ruta(nombre), encoding="utf-8") as f:
            return json.load(f)

    def escribir_json(self, nombre: str, obj) -> None:
        tmp = self.ruta(nombre) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, self.ruta(nombre))

    def leer_jsonl(self, nombre: str) -> list[dict]:
        if not self.existe(nombre):
            return []
        out = []
        with open(self.ruta(nombre), encoding="utf-8") as f:
            for linea in f:
                linea = linea.strip()
                if linea:
                    try:
                        out.append(json.loads(linea))
                    except ValueError:
                        pass  # última línea cortada por una interrupción: se vuelve a pedir
        return out

    def anexar(self, nombre: str, obj: dict) -> None:
        with open(self.ruta(nombre), "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def ventanas_esperadas(hoy: date) -> list[tuple[date, date]]:
    """Las ventanas de 7 días de las órdenes pagas que cubren los últimos 24 meses (las mismas que baja `Extractor.ventas` y que revisan los pendientes y el análisis)."""
    out, d = [], hoy - timedelta(days=DIAS_HISTORIA)
    while d <= hoy:
        h = min(d + timedelta(days=VENTANA_ORDENES_DIAS - 1), hoy)
        out.append((d, h))
        d = h + timedelta(days=1)
    return out


def _lotes(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _reducir_item(it: dict) -> dict:
    """Deja solo lo que usa el análisis (el JSON completo de una publicación pesa mucho)."""
    attrs = {a["id"]: a.get("value_name") for a in (it.get("attributes") or []) if a.get("id") in ATRIBUTOS_UTILES and a.get("value_name")}
    variaciones = []
    for v in it.get("variations") or []:
        va = {a["id"]: a.get("value_name") for a in (v.get("attributes") or []) if a.get("id") in ATRIBUTOS_UTILES and a.get("value_name")}
        variaciones.append({
            "id": v.get("id"), "seller_custom_field": v.get("seller_custom_field"), "attributes": va,
            "combinaciones": [{"name": c.get("name"), "value_name": c.get("value_name")} for c in (v.get("attribute_combinations") or [])],
            "available_quantity": v.get("available_quantity"), "sold_quantity": v.get("sold_quantity"), "price": v.get("price"),
        })
    envio = it.get("shipping") or {}
    return {
        "id": it.get("id"), "title": it.get("title"), "category_id": it.get("category_id"), "domain_id": it.get("domain_id"),
        "price": it.get("price"), "original_price": it.get("original_price"), "available_quantity": it.get("available_quantity"),
        "sold_quantity": it.get("sold_quantity"), "status": it.get("status"), "sub_status": it.get("sub_status"),
        "listing_type_id": it.get("listing_type_id"), "buying_mode": it.get("buying_mode"), "condition": it.get("condition"),
        "catalog_product_id": it.get("catalog_product_id"), "catalog_listing": it.get("catalog_listing"),
        "seller_custom_field": it.get("seller_custom_field"), "attributes": attrs, "variations": variaciones,
        "logistic_type": envio.get("logistic_type"), "date_created": it.get("date_created"), "start_time": it.get("start_time"),
        "last_updated": it.get("last_updated"), "tags": it.get("tags") or [], "permalink": it.get("permalink"),
    }


class Extractor:
    def __init__(self, almacen: Almacen, get_fn: GetFn | None = None, token_fn: Callable[[str], str] | None = None,
                 hoy: date | None = None, log: Callable[[str], None] = print, tc_fn: Callable[[], dict] | None = None,
                 pausa: float = 0.0, enfriamiento: float = 0.0, dormir: Callable[[float], None] = time.sleep,
                 control: Callable[[], None] | None = None, progreso: Callable[..., None] | None = None, vinculos_fn: Callable[[str], object] | None = None):
        self.alm = almacen
        self._vinculos_fn = vinculos_fn
        self._get_base = get_fn or _get_real
        self._pausa, self._enfriamiento, self._dormir = pausa, enfriamiento, dormir
        self._control = control or (lambda: None)       # se llama antes de cada pedido: latido y corte (levanta Interrumpida)
        self.progreso = progreso or (lambda *a, **k: None)
        self._token = token_fn or token_de
        self.log = log
        self._tc_fn = tc_fn
        self.cuentas = list(SELLERS)   # cuentas con las que se lee (las pide `todo`); catálogo/reputación usan solo estas
        meta = self.alm.leer_json("meta.json")
        if meta and not hoy:
            self.hoy = date.fromisoformat(meta["hoy"])
        else:
            self.hoy = hoy or date.today()
            self.alm.escribir_json("meta.json", {"hoy": self.hoy.isoformat()})
        self.fallos = 0
        self.pendiente = 0            # fallos TRANSITORIOS (429/503/timeout) desde que se puso en 0: la etapa quedó incompleta y «Reanudar» tiene que reintentarla
        self._seguidos: dict[str, int] = {}

    # ── utilidades ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def _get(self, url: str, params: dict, headers: dict):
        """Todo pedido a ML pasa por acá: control/latido, pausa fija entre pedidos y, si ML agotó los reintentos con 429, un enfriamiento antes del siguiente."""
        self._control()
        if self._pausa:
            self._dormir(self._pausa)
        try:
            return self._get_base(url, params, headers)
        except MLCuotaAgotada:
            if self._enfriamiento:
                self._dormir(self._enfriamiento)
            raise

    def _headers(self, cuenta: str) -> dict:
        return {"Authorization": f"Bearer {self._token(cuenta)}"}

    def _pedir(self, etapa: str, cuenta: str, detalle: str, url: str, params: dict, headers: dict | None = None, parametros: str = "", corte: bool = True, anotar: bool = True):
        """GET tolerante. Devuelve `(datos, None)` si ML respondió bien, o `(None, info)` con `info = {status, cuerpo, transitorio}` si no.
        Todo fallo queda en `fallos.jsonl` / `rml_fallo` con el código HTTP, el cuerpo de ML (sin tokens) y los parámetros del pedido. Si `corte`, `LIMITE_SEGUIDOS` fallos
        seguidos de la etapa sin ningún pedido bueno levantan `EtapaCortada`."""
        try:
            d = self._get(url, params, headers if headers is not None else self._headers(cuenta))
        except (MLSinAcceso, MLCuotaAgotada, requests.RequestException) as e:
            status, cuerpo, trans = describir(e)
            cuerpo = limpiar(cuerpo)
            if not anotar:      # el llamador decide si lo anota (p. ej. visitas reintenta antes con otra ventana): devuelve el detalle del rechazo
                return None, {"status": status, "cuerpo": cuerpo, "transitorio": trans, "error": type(e).__name__}
            self.fallos += 1
            if trans:
                self.pendiente += 1
            self.alm.anexar("fallos.jsonl", {"etapa": etapa, "cuenta": cuenta, "detalle": detalle, "error": type(e).__name__, "http_status": status, "cuerpo": cuerpo, "parametros": parametros})
            self.log(f"  ! {etapa} {cuenta}: {type(e).__name__} HTTP {status} en {detalle} (anotado en fallos)")
            if corte:
                self._seguidos[etapa] = self._seguidos.get(etapa, 0) + 1
                if self._seguidos[etapa] >= LIMITE_SEGUIDOS:
                    raise EtapaCortada(f"{etapa} {cuenta}: ML rechazó {LIMITE_SEGUIDOS} pedidos seguidos sin aceptar ninguno (último: HTTP {status} {motivo(cuerpo) or 'sin cuerpo'}; pedido: {parametros or detalle}). "
                                       "Es algo sistemático: usá «Probar conexión» para ver qué responde ML antes de reanudar.") from e
            return None, {"status": status, "cuerpo": cuerpo, "transitorio": trans, "error": type(e).__name__}
        if corte:
            self._seguidos[etapa] = 0
        return d, None

    def _anotar_rechazo(self, etapa: str, cuenta: str, detalle: str, info: dict, parametros: str = "") -> None:
        """Anota un rechazo que se pidió con `anotar=False` (mismo registro y mismo corte por rechazos seguidos que `_pedir`)."""
        self.fallos += 1
        if info.get("transitorio"):
            self.pendiente += 1
        self.alm.anexar("fallos.jsonl", {"etapa": etapa, "cuenta": cuenta, "detalle": detalle, "error": info.get("error", "HTTPError"), "http_status": info.get("status"),
                                          "cuerpo": info.get("cuerpo", ""), "parametros": parametros})
        self.log(f"  ! {etapa} {cuenta}: {info.get('error', 'HTTPError')} HTTP {info.get('status')} en {detalle} (anotado en fallos)")
        self._seguidos[etapa] = self._seguidos.get(etapa, 0) + 1
        if self._seguidos[etapa] >= LIMITE_SEGUIDOS:
            raise EtapaCortada(f"{etapa} {cuenta}: ML rechazó {LIMITE_SEGUIDOS} pedidos seguidos sin aceptar ninguno (último: HTTP {info.get('status')} {motivo(info.get('cuerpo', '')) or 'sin cuerpo'}; "
                               f"pedido: {parametros or detalle}). Es algo sistemático: usá «Probar conexión» para ver qué responde ML antes de reanudar.")

    def _intentar(self, etapa: str, cuenta: str, detalle: str, url: str, params: dict, headers: dict | None = None, parametros: str = ""):
        """GET tolerante: devuelve None (y anota el fallo con código y cuerpo) si ML rechaza o no responde tras los reintentos."""
        return self._pedir(etapa, cuenta, detalle, url, params, headers, parametros)[0]

    # ── 1. publicaciones ────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def ids_publicaciones(self, cuenta: str, estados: Iterable[str] = ESTADOS_DEFECTO) -> list[str]:
        """Todos los ids por estado con `search_type=scan` + `scroll_id` (el mismo mecanismo que usa `ml_full.items_activos`)."""
        guardado = self.alm.leer_json(f"ids_{cuenta}.json", {})
        for estado in estados:
            if estado in guardado:
                continue
            ids: list[str] = []
            params = {"search_type": "scan", "limit": 100, "status": estado}
            completo = True
            while True:
                d = self._intentar("ids", cuenta, f"estado={estado}", f"{API}/users/{SELLERS[cuenta]}/items/search", params)
                if d is None:
                    completo = False
                    break
                res = d.get("results") or []
                if not res:
                    break
                ids.extend(res)
                if not d.get("scroll_id"):
                    break
                params = {**params, "scroll_id": d["scroll_id"]}
            if completo:
                guardado[estado] = list(dict.fromkeys(ids))
                self.alm.escribir_json(f"ids_{cuenta}.json", guardado)
                self.log(f"  {cuenta} {estado}: {len(guardado[estado])} publicaciones")
        return [i for e in estados for i in guardado.get(e, [])]

    def _guardar_rechazo(self, cuenta: str, iid: str, status, cuerpo: str, estado: str | None) -> None:
        """Publicación que ML rechaza de forma definitiva (403/404…): queda en `items_rechazados_<cuenta>.json` con el motivo y NO se vuelve a pedir en cada reanudación."""
        rech = self.alm.leer_json(f"items_rechazados_{cuenta}.json", {})
        rech[iid] = {"http": status, "motivo": motivo(cuerpo), "estado": estado}
        self.alm.escribir_json(f"items_rechazados_{cuenta}.json", rech)

    def _items_de_respuesta(self, cuenta: str, d, estado_de: dict) -> list[dict]:
        """Procesa un multiget: devuelve los cuerpos buenos; los ítems que ML contesta con otro código se anotan (los definitivos quedan como rechazados)."""
        buenos = []
        for e in d if isinstance(d, list) else [d]:
            body = e.get("body") if isinstance(e, dict) and "body" in e else e
            code = e.get("code") if isinstance(e, dict) else None
            if code not in (None, 200):
                iid = str((body or {}).get("id") or "")
                cuerpo = limpiar(json.dumps(body, ensure_ascii=False) if body else "")[:600]
                self.fallos += 1
                self.alm.anexar("fallos.jsonl", {"etapa": "items", "cuenta": cuenta, "detalle": iid, "error": f"code {code}", "http_status": code, "cuerpo": cuerpo, "parametros": "respuesta de un ítem dentro del lote"})
                if isinstance(code, int) and code >= 500:
                    self.pendiente += 1
                elif iid:
                    self._guardar_rechazo(cuenta, iid, code, cuerpo, estado_de.get(iid))
                continue
            if body and body.get("id"):
                buenos.append(body)
        return buenos

    def _bajar_lote_items(self, cuenta: str, lote: list[str], estado_de: dict) -> list[dict]:
        """Un lote de `/items` (un solo pedido por lote, sin `attributes`). Si ML igual lo rechaza (403/400), se pide ÍTEM POR ÍTEM: así se aísla cuáles publicaciones lo disparan,
        se baja todo lo que ML entrega y cada rechazo definitivo queda con su código y cuerpo."""
        from ml_full import marcar_multiget_retirado, multiget_retirado
        if not multiget_retirado():
            # ML retiró el multiget (410 Gone de nginx): al primer 410 se marca «retirado» (una hora, en memoria; lo comparte toda la app) y se va directo ítem por ítem, SIN anotarlo como fallo.
            d, info = self._pedir("items", cuenta, f"{len(lote)} ids desde {lote[0]}", f"{API}/items", {"ids": ",".join(lote)}, parametros=f"lote de {len(lote)} publicaciones", anotar=False)
            if info is None:
                return self._items_de_respuesta(cuenta, d, estado_de)
            if info.get("status") == 410:
                marcar_multiget_retirado(motivo(info.get("cuerpo")) or "410 Gone")
                self.log(f"  {cuenta}: ML respondió 410 al multiget /items?ids=: está retirado; se lee publicación por publicación")
            else:
                self._anotar_rechazo("items", cuenta, f"{len(lote)} ids desde {lote[0]}", info, f"lote de {len(lote)} publicaciones")
                if info["transitorio"]:
                    return []             # 429/503/timeout: queda sin bajar y «Reanudar» lo reintenta
        buenos = []
        for iid in lote:
            d, info = self._pedir("items", cuenta, iid, f"{API}/items/{iid}", {}, parametros="una sola publicación", corte=False)
            if info is None:
                buenos += self._items_de_respuesta(cuenta, d, estado_de)
            elif not info["transitorio"]:
                self._guardar_rechazo(cuenta, iid, info["status"], info["cuerpo"], estado_de.get(iid))
        return buenos

    def publicaciones(self, cuenta: str, estados: Iterable[str] = ESTADOS_DEFECTO) -> int:
        ids = self.ids_publicaciones(cuenta, estados)
        estado_de = {i: e for e, lista in (self.alm.leer_json(f"ids_{cuenta}.json", {}) or {}).items() for i in lista}
        hechos = {r["id"] for r in self.alm.leer_jsonl(f"items_{cuenta}.jsonl")} | set(self.alm.leer_json(f"items_rechazados_{cuenta}.json", {}) or {})
        pend = [i for i in ids if i not in hechos]
        self.log(f"{cuenta}: {len(ids)} publicaciones, {len(pend)} por bajar")
        for k, lote in enumerate(_lotes(pend, 20)):
            self.progreso("items", cuenta, k * 20, len(pend))
            for body in self._bajar_lote_items(cuenta, lote, estado_de):
                self.alm.anexar(f"items_{cuenta}.jsonl", _reducir_item(body))
        return len(self.alm.leer_jsonl(f"items_{cuenta}.jsonl"))

    # ── 2. ventas (órdenes pagas, por día) ──────────────────────────────────────────────────────────────────────────────────────────
    def _ventana_ordenes(self, cuenta: str, desde: date, hasta: date) -> dict | None:
        """Unidades y $ por publicación y día en [desde, hasta]. Si la ventana es muy grande se parte; None = no se pudo leer."""
        base = {"seller": SELLERS[cuenta], "order.status": "paid", "order.date_closed.from": f"{desde.isoformat()}T00:00:00.000-03:00",
                "order.date_closed.to": f"{hasta.isoformat()}T23:59:59.999-03:00", "limit": 50}
        acum: dict[str, dict[str, list]] = {}
        offset = 0
        while True:
            d = self._intentar("ventas", cuenta, f"{desde}..{hasta} offset {offset}", f"{API}/orders/search", {**base, "offset": offset})
            if d is None:
                return None
            total = (d.get("paging") or {}).get("total", 0)
            if offset == 0 and total > LIMITE_ORDENES_VENTANA and desde < hasta:
                medio = desde + (hasta - desde) // 2
                a = self._ventana_ordenes(cuenta, desde, medio)
                b = self._ventana_ordenes(cuenta, medio + timedelta(days=1), hasta)
                if a is None or b is None:
                    return None
                for parte in (a, b):
                    for iid, dias in parte.items():
                        for dia, (q, m) in dias.items():
                            x = acum.setdefault(iid, {}).setdefault(dia, [0, 0.0])
                            x[0] += q
                            x[1] += m
                return acum
            res = d.get("results") or []
            for o in res:
                dia = (o.get("date_closed") or o.get("date_created") or "")[:10]
                for oi in o.get("order_items") or []:
                    iid = (oi.get("item") or {}).get("id")
                    if not iid or not dia:
                        continue
                    q = oi.get("quantity") or 0
                    x = acum.setdefault(iid, {}).setdefault(dia, [0, 0.0])
                    x[0] += q
                    x[1] += q * float(oi.get("unit_price") or 0)
            offset += len(res)
            if not res or offset >= total:
                return acum

    def ventas(self, cuenta: str) -> int:
        """24 meses de ventas, en ventanas de 7 días. Cada ventana terminada queda en `ventas_<cuenta>.jsonl`."""
        hechas = {(r["desde"], r["hasta"]) for r in self.alm.leer_jsonl(f"ventas_{cuenta}.jsonl")}
        ventanas = ventanas_esperadas(self.hoy)
        pend = [(a, b) for a, b in ventanas if (a.isoformat(), b.isoformat()) not in hechas]
        self.log(f"{cuenta}: ventas, {len(pend)} de {len(ventanas)} ventanas por bajar")
        for k, (a, b) in enumerate(pend):
            self.progreso("ventas", cuenta, k, len(pend))
            datos = self._ventana_ordenes(cuenta, a, b)
            if datos is not None:
                self.alm.anexar(f"ventas_{cuenta}.jsonl", {"desde": a.isoformat(), "hasta": b.isoformat(), "datos": datos})
        return len(self.alm.leer_jsonl(f"ventas_{cuenta}.jsonl"))

    # ── 3. visitas (por tramos de ~90 días) ─────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _parsear_visitas(d) -> dict[str, int]:
        """Visitas por publicación a partir de lo que devuelve ML. Reconoce: un objeto `{item_id, total_visits}`, una lista de ellos o un dict `{MLA…: n}`.
        Si la forma es otra devuelve {} (el llamador lo anota como fallo: NO se guarda un 0 inventado)."""
        if isinstance(d, dict):
            if d.get("item_id") is not None and ("total_visits" in d or "visits" in d):
                return {str(d["item_id"]): int(d.get("total_visits", d.get("visits", 0)) or 0)}
            return {k: int(v) for k, v in d.items() if re.match(r"^[A-Z]{3}\d+$", str(k)) and isinstance(v, (int, float))}
        out = {}
        for e in d if isinstance(d, list) else []:
            if isinstance(e, dict) and e.get("item_id"):
                out[e["item_id"]] = int(e.get("total_visits", e.get("visits", 0)) or 0)
        return out

    def visitas(self, cuenta: str) -> int:
        """`/items/visits` acepta UN solo ítem por pedido (ML: «maximum amount of items to query is 1»): un pedido por publicación y tramo, guardado de a 50 para no perder
        nada si se corta. Una respuesta que no se reconoce o un rechazo se anota con código y cuerpo; nunca se guarda un 0 por las dudas."""
        ids = [r["id"] for r in self.alm.leer_jsonl(f"items_{cuenta}.jsonl")]
        hechos = {(r["tramo"], i) for r in self.alm.leer_jsonl(f"visitas_{cuenta}.jsonl") for i in r["visitas"]}
        minimo = fecha_minima_visitas(self.hoy)      # ML no acepta date_from anterior a 2 años: el último tramo se acorta
        for t in range(len(BORDES_VISITAS) - 1):
            a, b = BORDES_VISITAS[t], BORDES_VISITAS[t + 1]
            # El tramo t cubre los días «hace a» .. «hace b-1» (b-a días): el 0 es hoy. Mismo criterio que `analizar` para ventas.
            desde = self.hoy - timedelta(days=b - 1)
            hasta = self.hoy - timedelta(days=a)
            if hasta < minimo:      # tramo entero fuera de lo que ML deja pedir: no hay nada que pedir
                self.log(f"{cuenta}: visitas tramo {t} ({desde}..{hasta}) queda fuera del límite de {ANIOS_MAX_VISITAS} años (desde {minimo}): se omite")
                continue
            pend = [i for i in ids if (t, i) not in hechos]
            if desde < minimo:
                self.log(f"{cuenta}: visitas tramo {t} acortado: date_from {desde} → {minimo} (límite de {ANIOS_MAX_VISITAS} años de ML)")
            self.log(f"{cuenta}: visitas tramo {t} ({max(desde, minimo)}..{hasta}), {len(pend)} publicaciones")
            for k, grupo in enumerate(_lotes(pend, 50)):
                self.progreso("visitas", cuenta, k * 50, len(pend), f"tramo {t + 1} de {len(BORDES_VISITAS) - 1}")
                bajadas: dict[str, int] = {}
                for iid in grupo:
                    for _ in range(REINTENTOS_VENTANA):
                        d, info = self._pedir("visitas", cuenta, f"tramo {t}, {iid}", f"{API}/items/visits",
                                              {"ids": iid, "date_from": max(desde, minimo).isoformat(), "date_to": hasta.isoformat()}, parametros="un ítem por pedido", anotar=False)
                        if info is not None and es_error_ventana_2_anios(info.get("status"), info.get("cuerpo")) and minimo < hasta:
                            minimo += timedelta(days=1)       # ML cuenta los 2 años distinto de lo previsto: se corre un día y se repite (el ajuste vale para el resto de la etapa)
                            self.log(f"  ! visitas {cuenta}: ML rechazó la ventana de 2 años; date_from mínimo → {minimo}")
                            continue
                        break
                    if info is not None:
                        self._anotar_rechazo("visitas", cuenta, f"tramo {t}, {iid}", info, "un ítem por pedido")
                        continue
                    self._seguidos["visitas"] = 0
                    v = self._parsear_visitas(d)
                    if iid not in v:
                        self.fallos += 1
                        self.alm.anexar("fallos.jsonl", {"etapa": "visitas", "cuenta": cuenta, "detalle": f"tramo {t}, {iid}", "error": "FormaInesperada", "http_status": 200,
                                                          "cuerpo": limpiar(json.dumps(d, ensure_ascii=False))[:600], "parametros": "un ítem por pedido"})
                        self._seguidos["visitas"] = self._seguidos.get("visitas", 0) + 1
                        if self._seguidos["visitas"] >= LIMITE_SEGUIDOS:
                            raise EtapaCortada(f"visitas {cuenta}: ML contestó {LIMITE_SEGUIDOS} veces seguidas con una forma que no se reconoce (ver el cuerpo en los fallos); usá «Probar conexión».")
                        continue
                    bajadas[iid] = v[iid]
                if bajadas:
                    self.alm.anexar(f"visitas_{cuenta}.jsonl", {"tramo": t, "visitas": bajadas, "desde": max(desde, minimo).isoformat()})
        return len(self.alm.leer_jsonl(f"visitas_{cuenta}.jsonl"))

    # ── 3b. vinculación con Ecom (MLA → SKU y cantidad del pack) ──────────────────────────────────────────
    def vinculos(self, cuenta: str) -> int:
        """Por publicación con datos: la vinculación que Ecom tiene de ese MLA (`EcomFullAdapter.factor_pack`, la MISMA fuente del módulo Full): SKU(s) y cantidad del pack, y por variante
        si Ecom la trae. «Sin vincular» es una respuesta válida y se guarda como tal; una consulta que falla (Ecom caído, sin credenciales…) se anota y NO se guarda: «Reanudar» la repite.
        SOLO LECTURA sobre Ecom. Una fila por publicación en `vinculos_<cuenta>.jsonl`."""
        ids = [r["id"] for r in self.alm.leer_jsonl(f"items_{cuenta}.jsonl")]
        hechos = {r["id"] for r in self.alm.leer_jsonl(f"vinculos_{cuenta}.jsonl")}
        pend = [i for i in ids if i not in hechos]
        if not pend:
            return len(hechos)
        if self._vinculos_fn is None:
            from ml_full import EcomFullAdapter
            from rentabilidad.ingesta_ecom_api import EcomApiClient
            adaptador = EcomFullAdapter(EcomApiClient())
            self._vinculos_fn = adaptador.factor_pack
        self.log(f"{cuenta}: vinculación con Ecom, {len(pend)} publicaciones")
        for k, grupo in enumerate(_lotes(pend, 50)):
            self.progreso("vinculos", cuenta, k * 50, len(pend), "consultando Ecom")
            filas = []
            for iid in grupo:
                self._control()
                try:
                    fp = self._vinculos_fn(iid)
                except Exception as e:  # noqa: BLE001 — Ecom no respondió: se anota (sin secretos: solo tipo y código) y queda pendiente
                    self.fallos += 1
                    self.pendiente += 1
                    cod = getattr(getattr(e, "response", None), "status_code", None)
                    self.alm.anexar("fallos.jsonl", {"etapa": "vinculos", "cuenta": cuenta, "detalle": iid, "error": type(e).__name__, "http_status": cod if isinstance(cod, int) else None,
                                                      "cuerpo": limpiar(str(e))[:300], "parametros": "una publicación por consulta a Ecom"})
                    self._seguidos["vinculos"] = self._seguidos.get("vinculos", 0) + 1
                    if self._seguidos["vinculos"] >= LIMITE_SEGUIDOS:
                        raise EtapaCortada(f"vinculos {cuenta}: Ecom falló {LIMITE_SEGUIDOS} veces seguidas ({type(e).__name__}); revisá la conexión con Ecom y usá «Reanudar».") from e
                    continue
                self._seguidos["vinculos"] = 0
                filas.append({"id": iid, "vinculada": fp is not None, "item_sku": dict(fp.item_sku) if fp else {}, "variantes": list(fp.variantes) if fp else []})
            for f in filas:
                self.alm.anexar(f"vinculos_{cuenta}.jsonl", f)
        return len(self.alm.leer_jsonl(f"vinculos_{cuenta}.jsonl"))

    # ── 4. categorías, catálogo (por GTIN) y reputación ─────────────────────────────────────────────────────────────────────────────
    def categorias(self) -> int:
        nombres = self.alm.leer_json("categorias.json", {})
        ids = {r.get("category_id") for c in SELLERS for r in self.alm.leer_jsonl(f"items_{c}.jsonl")} - {None}
        for cid in sorted(ids - set(nombres)):
            d = self._intentar("categorias", "IT", cid, f"{API}/categories/{cid}", {}, headers={})
            if d:
                nombres[cid] = {"name": d.get("name"), "ruta": " > ".join(p.get("name", "") for p in d.get("path_from_root") or [])}
                self.alm.escribir_json("categorias.json", nombres)
        return len(nombres)

    def catalogo(self) -> int:
        """Para publicaciones SIN producto de catálogo y con GTIN: ¿existe un producto de catálogo en ML para ese GTIN? (lectura)."""
        cache = self.alm.leer_json("catalogo_gtin.json", {})
        gtins = set()
        for c in SELLERS:
            for it in self.alm.leer_jsonl(f"items_{c}.jsonl"):
                if it.get("catalog_product_id"):
                    continue
                cands = [it["attributes"].get("GTIN") or it["attributes"].get("EAN")] + [(v["attributes"].get("GTIN") or v["attributes"].get("EAN")) for v in it["variations"]]
                gtins.update(re.sub(r"\D", "", g) for g in cands if g)
        pend = sorted(g for g in gtins if g and g not in cache)
        self.log(f"catálogo: {len(pend)} GTIN por consultar")
        for g in pend:
            d = self._intentar("catalogo", self.cuentas[0], g, f"{API}/products/search", {"status": "active", "site_id": "MLA", "product_identifier": g})
            if d is None:
                continue
            cache[g] = [p.get("id") for p in (d.get("results") or []) if p.get("id")]
            if len(cache) % 50 == 0:
                self.alm.escribir_json("catalogo_gtin.json", cache)
        self.alm.escribir_json("catalogo_gtin.json", cache)
        return len(cache)

    def reputacion(self) -> None:
        rep = self.alm.leer_json("reputacion.json", {})
        for c in self.cuentas:
            sid = SELLERS[c]
            d = self._intentar("reputacion", c, sid, f"{API}/users/{sid}", {})
            if d:
                rep[c] = d.get("seller_reputation") or {}
        self.alm.escribir_json("reputacion.json", rep)

    def tc(self) -> dict | None:
        """TC del margen: el MISMO del motor (`rentabilidad.tc_bna`: BNA dólar billete venta; si el BNA no responde, el último guardado). Queda en `tc.json` con su fecha de
        referencia. Si no se puede obtener no se inventa uno: se informa y `analizar` pide `--tc`."""
        try:
            if self._tc_fn:
                info = self._tc_fn()
            else:
                from rentabilidad.tc_bna import TcBnaClient
                info = TcBnaClient().obtener_info()
        except Exception as e:  # noqa: BLE001
            self.fallos += 1
            self.alm.anexar("fallos.jsonl", {"etapa": "tc", "cuenta": "", "detalle": str(e)[:200], "error": type(e).__name__})
            self.log(f"  ! TC: {e} -> pasar --tc VALOR --tc-fecha AAAA-MM-DD a `analizar`")
            return None
        fecha = info.get("fecha")
        d = {"tc": str(info["tc"]), "origen": {"bna": "BNA dólar billete venta (en el momento de extraer)", "cache": "BNA (caché del proceso)", "ultimo_guardado": "último TC guardado en el ERP (el BNA no respondió)"}.get(info.get("source"), info.get("source")),
             "fecha": fecha.isoformat(timespec="minutes") if hasattr(fecha, "isoformat") else (str(fecha) if fecha else self.hoy.isoformat())}
        self.alm.escribir_json("tc.json", d)
        self.log(f"TC {d['tc']} — {d['origen']} — {d['fecha']}")
        return d

    # ── todo ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def todo(self, cuentas: Iterable[str] = ("IT", "MT"), pasos: Iterable[str] | None = None, estados: Iterable[str] = ESTADOS_DEFECTO) -> int:
        self.cuentas = list(cuentas)
        pasos = list(pasos or ["items", "ventas", "visitas", "categorias", "catalogo", "reputacion", "tc"])
        for c in cuentas:
            if "items" in pasos:
                self.publicaciones(c, estados)
            if "ventas" in pasos:
                self.ventas(c)
            if "visitas" in pasos:
                self.visitas(c)
        if "categorias" in pasos:
            self.categorias()
        if "catalogo" in pasos:
            self.catalogo()
        if "reputacion" in pasos:
            self.reputacion()
        if "tc" in pasos:
            self.tc()
        return self.fallos


def smoke(ext: Extractor, cuenta: str) -> None:
    """Prueba cada endpoint con muy pocos datos e imprime la forma de la respuesta: conviene correrlo ANTES de la extracción larga."""
    sid = SELLERS[cuenta]
    h = ext._headers(cuenta)
    d = ext._get(f"{API}/users/{sid}/items/search", {"search_type": "scan", "limit": 5, "status": "active"}, h)
    ids = d.get("results") or []
    print("items/search (scan):", {k: (v if k != "results" else f"{len(v)} ids") for k, v in d.items() if k != "paging"}, "paging:", d.get("paging"))
    if not ids:
        return
    it = ext._get(f"{API}/items", {"ids": ",".join(ids[:3])}, h)
    print("items multiget -> claves de la 1.ª:", sorted((it[0].get("body") or {}).keys()))
    hoy = ext.hoy
    v = ext._get(f"{API}/items/visits", {"ids": ids[0], "date_from": (hoy - timedelta(days=90)).isoformat(), "date_to": hoy.isoformat()}, h)
    print("items/visits ->", json.dumps(v)[:300], "| parseado:", ext._parsear_visitas(v))
    o = ext._get(f"{API}/orders/search", {"seller": sid, "order.status": "paid", "limit": 2, "order.date_closed.from": f"{(hoy - timedelta(days=7)).isoformat()}T00:00:00.000-03:00"}, h)
    print("orders/search -> total", (o.get("paging") or {}).get("total"), "| claves de orden:", sorted((o.get("results") or [{}])[0].keys())[:12])
    u = ext._get(f"{API}/users/{sid}", {}, h)
    print("reputación ->", json.dumps(u.get("seller_reputation"))[:200])
