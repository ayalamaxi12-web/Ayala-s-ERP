"""Ecom: inventario (costo, precio, stock) y vinculación publicación <-> SKU. SOLO LECTURA.

El repo NO documenta el esquema de inventario de Ecom (solo órdenes por GraphQL y `/api/mt_listings` para buscar un MLA), así que no se
inventa: el análisis lee dos archivos con un contrato fijo, y `volcar-listings` baja crudo lo que devuelve `/api/mt_listings` para
descubrir en qué campo viene el SKU y poder armar `ecom_vinculos.csv`.

`ecom_inventario.csv` (encabezados flexibles; se normalizan mayúsculas/tildes/espacios):
    sku, sku_madre (vacío si el SKU ES el madre), producto, atributos ("Color: Negro | Talle: M"), costo (sin IVA, en $), precio ($), stock
`ecom_vinculos.csv`:
    mla, sku        (una fila por publicación vinculada en Ecom; el sku puede ser el madre)
"""
from __future__ import annotations

import csv
import os
import re
import unicodedata

import requests

ECOM_APP = "https://app.ecomexperts.com"
ECOM_API = "https://api.ecomexperts.com"


def _n(s) -> str:
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def norm_sku(s) -> str:
    return re.sub(r"[\s​-‍﻿]+", "", str(s or "")).lower()


def _num(s) -> float | None:
    s = str(s or "").strip().replace("$", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parsear_atributos(texto: str) -> dict[str, str]:
    """«Color: Negro | Talle: M» (separadores | ; ,) -> {"color": "negro", "talle": "m"} normalizado."""
    out = {}
    for par in re.split(r"[|;]", str(texto or "")):
        if ":" in par or "=" in par:
            k, v = re.split(r"[:=]", par, maxsplit=1)
            if _n(k) and _n(v):
                out[_n(k)] = _n(v)
    return out


ALIAS = {
    "sku": ("sku", "codigo", "skuvariante"), "sku_madre": ("skumadre", "madre", "skupadre", "productomadre"),
    "producto": ("producto", "nombre", "titulo", "descripcion"), "atributos": ("atributos", "variante", "variantes", "combinacion"),
    "costo": ("costo", "costosiniva", "costoneto"), "precio": ("precio", "preciolista", "preciofinal"), "stock": ("stock", "existencia", "cantidad"),
    "mla": ("mla", "idpublicacion", "publicacion", "itemid", "mlitemid"),
}


def _leer_csv(ruta: str) -> list[dict]:
    with open(ruta, encoding="utf-8-sig", newline="") as f:
        muestra = f.read(4096)
        f.seek(0)
        delim = ";" if muestra.count(";") > muestra.count(",") else ","
        filas = list(csv.DictReader(f, delimiter=delim))
    out = []
    for fila in filas:
        norm = {_n(k): (v or "").strip() for k, v in fila.items() if k}
        out.append({campo: next((norm[a] for a in alias if norm.get(a)), "") for campo, alias in ALIAS.items()})
    return out


def cargar_inventario(ruta: str | None) -> dict:
    """{"por_sku": {sku_norm: {...}}, "variantes_de": {madre_norm: [sku_norm...]}}. Sin archivo = inventario vacío (todo queda sin costo)."""
    inv = {"por_sku": {}, "variantes_de": {}}
    if not ruta:
        return inv
    for f in _leer_csv(ruta):
        if not f["sku"]:
            continue
        k = norm_sku(f["sku"])
        madre = norm_sku(f["sku_madre"]) if f["sku_madre"] else None
        inv["por_sku"][k] = {"sku": f["sku"], "sku_madre": f["sku_madre"] or None, "producto": f["producto"],
                              "atributos": parsear_atributos(f["atributos"]), "costo": _num(f["costo"]), "precio": _num(f["precio"]), "stock": _num(f["stock"])}
        if madre and madre != k:
            inv["variantes_de"].setdefault(madre, []).append(k)
    return inv


def cargar_vinculos(ruta: str | None) -> dict[str, str]:
    if not ruta:
        return {}
    return {f["mla"].strip().upper(): f["sku"] for f in _leer_csv(ruta) if f["mla"] and f["sku"]}


def volcar_listings(destino: str, email: str | None = None, password: str | None = None, max_paginas: int = 2000) -> int:
    """Exploración: baja crudas las páginas de `/api/mt_listings` (pestaña MercadoLibre) a un JSONL para descubrir dónde viene el SKU.
    Usa RENT_ECOM_EMAIL / RENT_ECOM_PASSWORD (mismo criterio que `rentabilidad/ingesta_ecom_api.py`). Solo GET (+ login)."""
    import json
    email = email or os.getenv("RENT_ECOM_EMAIL")
    password = password or os.getenv("RENT_ECOM_PASSWORD")
    if not email or not password:
        raise SystemExit("Faltan RENT_ECOM_EMAIL / RENT_ECOM_PASSWORD")
    s = requests.Session()
    r = s.post(f"{ECOM_API}/users/users/doLogin.json", json={"User": {"email_address": email, "password": password}}, timeout=30)
    r.raise_for_status()
    cookie = next((c.value for c in s.cookies if c.name == "CAKEPHP"), None)
    if not cookie:
        raise SystemExit("Ecom no devolvió la cookie CAKEPHP")
    n = 0
    with open(destino, "w", encoding="utf-8") as f:
        for pagina in range(1, max_paginas + 1):
            r = s.get(f"{ECOM_APP}/api/mt_listings", params={"tab": "tabmercadolibre", "filter_m_status": "active", "filter_status": "active", "page": pagina},
                      headers={"Cookie": f"CAKEPHP={cookie}", "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}, timeout=60)
            r.raise_for_status()
            data = (r.json() or {}).get("data") or []
            if not data:
                break
            for fila in data:
                f.write(json.dumps(fila, ensure_ascii=False) + "\n")
                n += 1
    return n
