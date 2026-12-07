"""Qué respondió ML cuando un pedido falló: código HTTP + cuerpo, SIEMPRE sin tokens ni secrets. Solo lectura (no hace pedidos).

`ml_full._get_real` levanta `MLSinAcceso` (403), `MLCuotaAgotada` (429/503 agotados) o `requests.HTTPError` (400 y el resto) y deja la respuesta en `e.response`:
de ahí sale el cuerpo. Lo que se guarda en `rml_fallo` y se muestra en el panel pasa antes por `limpiar()`.
"""
from __future__ import annotations

import re

import requests

from ml_full import MLCuotaAgotada, MLSinAcceso

CUERPO_MAX = 600

# Tokens de ML (`APP_USR-…`, `TG-…`), cabeceras `Bearer …` y pares `access_token`/`refresh_token`/`client_secret` en JSON o en query string.
_PATRONES = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=\-]+"),
    re.compile(r"\b(?:APP_USR|TG)-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)((?:access_token|refresh_token|client_secret|code)[\"']?\s*[:=]\s*[\"']?)[^\"'&,\s}]+"),
)


def limpiar(texto: str, secretos: tuple[str, ...] = ()) -> str:
    """Borra tokens/secrets de un texto (los patrones conocidos y los valores exactos que se pasen)."""
    t = str(texto or "")
    for s in secretos:
        if s and len(s) >= 8:
            t = t.replace(s, "***")
    t = _PATRONES[0].sub("Bearer ***", t)
    t = _PATRONES[1].sub("***", t)
    t = _PATRONES[2].sub(r"\1***", t)
    return t


def cuerpo_de(resp) -> str:
    """Cuerpo de una respuesta de ML, en una línea, limpio y acotado. Si no hay respuesta o no tiene cuerpo, ''."""
    if resp is None:
        return ""
    try:
        txt = resp.text
    except Exception:  # noqa: BLE001
        txt = ""
    if not isinstance(txt, str):
        txt = ""
    return limpiar(" ".join(txt.split()))[:CUERPO_MAX]


def describir(e: BaseException) -> tuple[int | None, str, bool]:
    """(código HTTP o None, cuerpo limpio, transitorio) de un error de lectura de ML.

    Transitorio = vale la pena reintentar más tarde (429/503 agotados, 5xx, timeout, corte de red). Un 400/403/404 no cambia solo: es una respuesta de ML sobre ese pedido."""
    resp = getattr(e, "response", None)
    status = getattr(resp, "status_code", None)
    if isinstance(e, MLCuotaAgotada):
        status = e.status
    if isinstance(e, MLSinAcceso):
        status = 403
    cuerpo = cuerpo_de(resp)
    transitorio = isinstance(e, MLCuotaAgotada) or (status is not None and status >= 500) or (status is None and isinstance(e, requests.RequestException))
    return status, cuerpo, transitorio


def motivo(cuerpo: str) -> str:
    """Resumen corto y agrupable del cuerpo de ML (`message` / `error` / `blocked_by`), para contar rechazos por tipo."""
    for clave in ("message", "error", "blocked_by", "status"):
        m = re.search(rf'"{clave}"\s*:\s*"([^"]{{1,120}})"', cuerpo or "")
        if m:
            return m.group(1)
    return (cuerpo or "")[:80]
