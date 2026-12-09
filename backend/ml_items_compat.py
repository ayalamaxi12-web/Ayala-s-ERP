"""Compatibilidad con `GET /items?ids=…&attributes=…`: Mercado Libre lo da de baja y responde 403 `ResourceDeprecated` (visto en producción: «Mercado Libre respondió 403
(sin permiso) en /items»). Sin `attributes` responde 200. Acá vive el arreglo ÚNICO: no se manda `attributes` y la respuesta se recorta localmente a los campos pedidos,
así quien llamaba recibe la misma forma de antes. SOLO LECTURA; no toca tokens."""
from __future__ import annotations

import re

_MULTI = re.compile(r"/items/?$")


def es_multiget(url: str, params: dict | None) -> bool:
    return bool(_MULTI.search(url.split("?")[0])) and bool(params) and "ids" in params


def campos_pedidos(params: dict | None) -> list[str] | None:
    a = (params or {}).get("attributes")
    return [c.strip() for c in str(a).split(",") if c.strip()] if a else None


def sin_attributes(url: str, params: dict | None) -> tuple[dict | None, list[str] | None]:
    """Si es el multiget de `/items` con `attributes`: (params sin `attributes`, campos a conservar). Si no: (params tal cual, None) — el resto de los endpoints no cambia."""
    if es_multiget(url, params) and "attributes" in params:
        return {k: v for k, v in params.items() if k != "attributes"}, campos_pedidos(params)
    return params, None


def recortar(cuerpo, campos: list[str] | None):
    """Multiget: [{code, body}] → cada body (code 200) queda solo con `campos`. Un ítem suelto (dict) también. Sin campos: igual."""
    if not campos:
        return cuerpo
    def uno(d):
        return {k: d[k] for k in campos if k in d} if isinstance(d, dict) else d
    if isinstance(cuerpo, list):
        return [({**x, "body": uno(x.get("body"))} if isinstance(x, dict) and x.get("code") == 200 and isinstance(x.get("body"), dict) else x) for x in cuerpo]
    return uno(cuerpo)


def sin_attributes_en_url(url: str) -> tuple[str, list[str] | None]:
    """Para URLs con la query ya armada (`/items?ids=…&attributes=…`, tracker y /ml-proxy): saca `attributes` y devuelve los campos."""
    if "?" not in url:
        return url, None
    base, q = url.split("?", 1)
    if not _MULTI.search(base):
        return url, None
    partes = [p for p in q.split("&") if p]
    if not any(p.startswith("ids=") for p in partes):
        return url, None
    campos = next((p.split("=", 1)[1].split(",") for p in partes if p.startswith("attributes=")), None)
    return base + "?" + "&".join(p for p in partes if not p.startswith("attributes=")), campos
