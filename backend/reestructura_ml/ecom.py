"""Ecom: inventario (costo, precio, stock) y vinculación publicación <-> SKU. SOLO LECTURA.

El repo NO documenta el esquema de inventario de Ecom (solo órdenes por GraphQL y `/api/mt_listings` para buscar un MLA), así que no se
inventa: el análisis lee dos archivos con un contrato fijo, y `volcar-listings` baja crudo lo que devuelve `/api/mt_listings` para
descubrir en qué campo viene el SKU y poder armar `ecom_vinculos.csv`.

`ecom_inventario.csv` (encabezados flexibles; se normalizan mayúsculas/tildes/espacios):
    sku, sku_madre (vacío si el SKU ES el madre), producto, atributos ("Color: Negro | Talle: M"), costo_usd (costo vigente en USD, sin IVA),
    iva (21 / 10.5, o el factor 1,21 / 1,105), stock
`ecom_vinculos.csv`:
    mla, sku, cantidad (opcional)   (una fila por publicación vinculada en Ecom; el sku puede ser el madre; cantidad = unidades del SKU en el pack)
`ecom_catalogo.json` (preferido para costo e IVA): lo baja `python -m reestructura_ml ecom-catalogo` con `rentabilidad.costos_ecom.descargar_catalogo`,
la MISMA fuente de costo del ERP (CRITERIOS_MARGEN §7). El CSV de inventario completa lo que ese catálogo no trae (p. ej. atributos de variantes).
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


def factor_iva(v) -> float | None:
    """Mismo criterio que `costos_ecom._factor_iva_de_tax`: solo 21 → 1,21 y 10,5 → 1,105 (acepta también el factor ya hecho). Otra cosa → None: no se inventa."""
    n = _num(v)
    if n is None:
        return None
    return {21.0: 1.21, 1.21: 1.21, 10.5: 1.105, 1.105: 1.105}.get(round(n, 3))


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
    "costo_usd": ("costousd", "costovigente", "costo", "costosiniva"), "iva": ("iva", "tax", "alicuota", "ivaproducto", "factoriva"), "stock": ("stock", "existencia"),
    "cantidad": ("cantidad", "cantidadvinculada", "unidades", "qty"), "mla": ("mla", "idpublicacion", "publicacion", "itemid", "mlitemid"),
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
                              "atributos": parsear_atributos(f["atributos"]), "costo_usd": _num(f["costo_usd"]), "iva_factor": factor_iva(f["iva"]), "stock": _num(f["stock"])}
        if madre and madre != k:
            inv["variantes_de"].setdefault(madre, []).append(k)
    return inv


def cargar_vinculos(ruta: str | None) -> dict[str, str]:
    if not ruta:
        return {}
    return {f["mla"].strip().upper(): f["sku"] for f in _leer_csv(ruta) if f["mla"] and f["sku"]}


def cargar_cantidades(ruta: str | None) -> dict[str, float]:
    """{MLA: unidades del SKU vinculadas a la publicación} (packs/kits); solo las filas que informan `cantidad`."""
    if not ruta:
        return {}
    return {f["mla"].strip().upper(): _num(f["cantidad"]) for f in _leer_csv(ruta) if f["mla"] and _num(f["cantidad"])}


def cargar_costos(catalogo_json: str | None, inventario: dict) -> dict[str, dict]:
    """{sku_norm: {costo_usd, iva_factor, estado}} — costo (USD) e IVA por SKU. Prioridad: catálogo de Ecom del ERP; el CSV completa lo que falte.
    estado: ok / ambiguo (variantes con costos distintos) / sin_costo (costo 0 en Ecom) / no_existe."""
    import json
    out: dict[str, dict] = {}
    if catalogo_json and os.path.exists(catalogo_json):
        from rentabilidad.costos_ecom import _armar
        with open(catalogo_json, encoding="utf-8") as f:
            cat = _armar(json.load(f), 0.0)
        for sku, _est, _iva in cat.todos_los_skus():
            c = cat.costo(sku)
            iv = cat.factor_iva(sku)
            out[norm_sku(sku)] = {"sku": sku, "costo_usd": float(c) if c is not None else None, "iva_factor": float(iv) if iv is not None else None, "estado": cat.estado_costo(sku)}
    for k, v in inventario["por_sku"].items():
        cur = out.get(k)
        if cur is None:
            out[k] = {"sku": v["sku"], "costo_usd": v["costo_usd"], "iva_factor": v["iva_factor"], "estado": "ok" if v["costo_usd"] else "sin_costo"}
        else:
            if cur["costo_usd"] is None and v["costo_usd"] and cur["estado"] != "ambiguo":
                cur["costo_usd"], cur["estado"] = v["costo_usd"], "ok"
            if cur["iva_factor"] is None:
                cur["iva_factor"] = v["iva_factor"]
    return out


def descargar_catalogo_ecom(destino: str) -> int:
    """Baja el catálogo de artículos de Ecom (costo USD + IVA por SKU) con el código del ERP y lo deja en `destino`. Solo lectura (RENT_ECOM_EMAIL / RENT_ECOM_PASSWORD)."""
    from rentabilidad.costos_ecom import catalogo_a_json, descargar_catalogo
    cat = descargar_catalogo(log=print)
    with open(destino, "w", encoding="utf-8") as f:
        f.write(catalogo_a_json(cat))
    return len(cat.costos) + len(cat.ambiguos) + len(cat.sin_costo)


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
