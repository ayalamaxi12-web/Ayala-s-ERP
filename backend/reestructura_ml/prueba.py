"""«Probar conexión»: una muestra CHICA (5 publicaciones por cuenta) contra la API real de ML, etapa por etapa, para ver qué responde cada pedido ANTES de la corrida larga.
SOLO LECTURA: únicamente GET, y nunca devuelve ni registra tokens (el cuerpo de ML pasa por `http_ml.limpiar`).

Para cada etapa de la extracción hace el mismo pedido que hará la corrida (mismos endpoints y parámetros) y devuelve una fila por pedido: código HTTP, qué contestó ML (forma de la
respuesta o motivo del rechazo) y, en `/items`, el lote (como lo pide la corrida, sin `attributes`) y cada publicación sola, que es lo que permite ver qué dispara un 403.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Callable

import requests

from ml_auth import SELLERS, token_de
from ml_full import MLCuotaAgotada, MLSinAcceso, _get_real

from .extraer import API, BORDES_VISITAS, Extractor
from .http_ml import describir, limpiar, motivo

MUESTRA = 5
# (last, unit) a probar en `/items/{id}/visits/time_window`. ML (confirmado con esta misma prueba) responde 400 «should be smaller or equal to 150 days» para last=180/365/730 y, con
# unit=month, interpreta el número como DÍAS: ninguna ventana de este endpoint puede pasar de 150 días (`MAX_DIAS_VENTANA_VISITAS`). Por eso solo se prueban 30/90/150 días.
MAX_DIAS_VENTANA_VISITAS = 150
VENTANAS_PRUEBA = ((30, "day"), (90, "day"), (MAX_DIAS_VENTANA_VISITAS, "day"))


def _describir_ventana(d) -> str:
    """Forma de una respuesta de `time_window`: total, cuántos elementos trae `results`, cómo es cada uno y si la suma de `results` coincide con `total_visits`."""
    if not isinstance(d, dict):
        return _forma(d)
    res = d.get("results")
    n = len(res) if isinstance(res, list) else None
    ej = res[0] if n else None
    suma = None
    if n:
        vals = [e.get("total", e.get("visits")) for e in res if isinstance(e, dict)]
        suma = sum(v for v in vals if isinstance(v, (int, float))) if vals and all(isinstance(v, (int, float)) for v in vals) else None
    return (f"total_visits {d.get('total_visits')}; last {d.get('last')} {d.get('unit')}; results: {n} elementos"
            + (f", 1.º {limpiar(json.dumps(ej, ensure_ascii=False))[:90]}" if ej is not None else "")
            + (f"; suma de results {suma} ({'coincide' if suma == d.get('total_visits') else 'NO coincide'} con total_visits)" if suma is not None else ""))


def _forma(d, largo: int = 220) -> str:
    """Resumen corto de una respuesta buena: claves o primeros valores, sin volcar datos."""
    if isinstance(d, list):
        return f"lista de {len(d)}" + (f"; 1.º con claves {sorted(d[0].keys())[:8]}" if d and isinstance(d[0], dict) else "")
    if isinstance(d, dict):
        return "claves " + ", ".join(sorted(d.keys())[:12])
    return limpiar(json.dumps(d, ensure_ascii=False))[:largo]


def probar(cuentas=("IT", "MT"), get_fn: Callable | None = None, token_fn: Callable[[str], str] | None = None, ecom_fn: Callable | None = None,
           tc_fn: Callable | None = None, hoy: date | None = None, muestra: int = MUESTRA) -> dict:
    get = get_fn or _get_real
    tok = token_fn or token_de
    hoy = hoy or date.today()
    filas: list[dict] = []

    def fila(etapa, cuenta, pedido, http, ok, resultado, publicacion="", cuerpo=""):
        filas.append({"etapa": etapa, "cuenta": cuenta, "publicacion": publicacion, "pedido": pedido, "http": http, "ok": ok, "resultado": limpiar(str(resultado))[:300], "cuerpo": cuerpo})

    def llamar(etapa, cuenta, pedido, url, params, headers, publicacion="", describe: Callable | None = None):
        """Un GET. Devuelve los datos o None; siempre agrega la fila con lo que respondió ML."""
        try:
            d = get(url, params, headers)
        except (MLSinAcceso, MLCuotaAgotada, requests.RequestException) as e:
            st, cu, _ = describir(e)
            fila(etapa, cuenta, pedido, st, False, f"{type(e).__name__}: {motivo(cu) or 'sin cuerpo'}", publicacion, cu)
            return None
        fila(etapa, cuenta, pedido, 200, True, describe(d) if describe else _forma(d), publicacion)
        return d

    for c in cuentas:
        sid = SELLERS[c]
        try:
            h = {"Authorization": f"Bearer {tok(c)}"}
        except Exception as e:  # noqa: BLE001  — el mensaje de un error de token no lleva el token; igual pasa por limpiar
            fila("token", c, "obtener el token de la cuenta", None, False, f"{type(e).__name__}: {limpiar(str(e))[:200]}")
            continue
        d = llamar("ids", c, f"GET /users/{sid}/items/search?search_type=scan&status=active&limit={muestra}", f"{API}/users/{sid}/items/search",
                   {"search_type": "scan", "limit": muestra, "status": "active"}, h,
                   describe=lambda d: f"{len(d.get('results') or [])} ids; total en la cuenta {(d.get('paging') or {}).get('total')}")
        ids = (d or {}).get("results") or []
        if not ids:
            fila("items", c, "—", None, None, "sin publicaciones de muestra: no se pueden probar las etapas que dependen de ellas")
        else:
            lista = ",".join(ids)
            llamar("items", c, f"GET /items?ids=<{len(ids)} ids> (como la corrida, sin attributes)", f"{API}/items", {"ids": lista}, h,
                   describe=lambda d: "; ".join(f"{(e.get('body') or {}).get('id', '?')}: code {e.get('code')}" for e in d[:muestra]) if isinstance(d, list) else _forma(d))
            cuerpos: dict[str, dict] = {}
            for iid in ids:
                it = llamar("items", c, "GET /items/{id} (una sola)", f"{API}/items/{iid}", {}, h, publicacion=iid,
                            describe=lambda d: f"estado {d.get('status')}, tipo {d.get('listing_type_id')}, logística {(d.get('shipping') or {}).get('logistic_type')}, con {len(d.get('variations') or [])} variaciones")
                if isinstance(it, dict):
                    cuerpos[iid] = it
            for iid in ids:
                llamar("visitas", c, f"GET /items/visits?ids={{id}}&date_from=…&date_to=… (UN ítem por pedido, últimos {BORDES_VISITAS[1]} días)", f"{API}/items/visits",
                       {"ids": iid, "date_from": (hoy - timedelta(days=BORDES_VISITAS[1] - 1)).isoformat(), "date_to": hoy.isoformat()}, h, publicacion=iid,
                       describe=lambda d, iid=iid: (f"visitas {Extractor._parsear_visitas(d)[iid]}" if iid in Extractor._parsear_visitas(d) else f"FORMA NO RECONOCIDA: {_forma(d)}"))
            # Alternativa para bajar el tiempo de la etapa: `/items/{id}/visits/time_window`. Cada combinación de `last`/`unit` con las mismas publicaciones: si responde, cuántos
            # elementos trae `results` (diario o mensual) y si el total coincide con la suma de `results`. Solo informativo: la etapa de visitas NO usa este endpoint todavía.
            for last, unit in VENTANAS_PRUEBA:
                for iid in ids:
                    llamar("visitas-ventana", c, f"GET /items/{{id}}/visits/time_window?last={last}&unit={unit}", f"{API}/items/{iid}/visits/time_window", {"last": last, "unit": unit}, h,
                           publicacion=iid, describe=lambda d, last=last, unit=unit: _describir_ventana(d))
            # Control: ¿la ventana de 90 días de hoy hacia atrás da lo mismo que el tramo 0 de la corrida actual (mismas fechas)?
            iid = ids[0]
            v0 = llamar("visitas-ventana", c, f"CONTROL tramo 0 de la corrida (date_from/date_to, 90 días) para comparar con last=90&unit=day", f"{API}/items/visits",
                        {"ids": iid, "date_from": (hoy - timedelta(days=BORDES_VISITAS[1] - 1)).isoformat(), "date_to": hoy.isoformat()}, h, publicacion=iid,
                        describe=lambda d, iid=iid: f"visitas {Extractor._parsear_visitas(d).get(iid)}")
            cats = list(dict.fromkeys(b.get("category_id") for b in cuerpos.values() if b.get("category_id")))[:muestra]
            for cid in cats:
                llamar("categorias", c, "GET /categories/{id} (sin token)", f"{API}/categories/{cid}", {}, {}, publicacion=cid, describe=lambda d: f"{d.get('name')}")
            if not cats:
                fila("categorias", c, "—", None, None, "las publicaciones de muestra no se pudieron leer: no hay categorías para probar")
            gtins = []
            for b in cuerpos.values():
                for a in b.get("attributes") or []:
                    if a.get("id") in ("GTIN", "EAN") and a.get("value_name"):
                        gtins.append((b["id"], "".join(ch for ch in str(a["value_name"]) if ch.isdigit())))
                        break
            for iid, g in gtins[:muestra]:
                llamar("catalogo", c, "GET /products/search?product_identifier={GTIN}", f"{API}/products/search", {"status": "active", "site_id": "MLA", "product_identifier": g}, h, publicacion=iid,
                       describe=lambda d: f"{len(d.get('results') or [])} productos de catálogo para ese GTIN")
            if not gtins:
                fila("catalogo", c, "—", None, None, "ninguna de las publicaciones de muestra trae GTIN/EAN: no se pudo probar esta etapa")
        llamar("ventas", c, f"GET /orders/search?seller={{id}}&order.status=paid (últimos 7 días, limit {muestra})", f"{API}/orders/search",
               {"seller": sid, "order.status": "paid", "limit": muestra, "offset": 0, "order.date_closed.from": f"{(hoy - timedelta(days=7)).isoformat()}T00:00:00.000-03:00",
                "order.date_closed.to": f"{hoy.isoformat()}T23:59:59.999-03:00"}, h,
               describe=lambda d: f"total de órdenes {(d.get('paging') or {}).get('total')}; trae {len(d.get('results') or [])}")
        llamar("reputacion", c, "GET /users/{id}", f"{API}/users/{sid}", {}, h,
               describe=lambda d: f"nivel {((d.get('seller_reputation') or {}).get('level_id'))}")

    # Etapas que no dependen de la cuenta
    try:
        if tc_fn:
            info = tc_fn()
        else:
            from rentabilidad.tc_bna import TcBnaClient
            info = TcBnaClient().obtener_info()
        fila("tc", "", "TC del motor de rentabilidad", 200, True, f"TC {info.get('tc')} ({info.get('source')})")
    except Exception as e:  # noqa: BLE001
        fila("tc", "", "TC del motor de rentabilidad", None, False, f"{type(e).__name__}: {limpiar(str(e))[:200]}")
    try:
        if ecom_fn:
            cat = ecom_fn()
        else:
            from rentabilidad.costos_ecom import catalogo_a_json, obtener_catalogo
            cat = json.loads(catalogo_a_json(obtener_catalogo()))
        fila("ecom", "", "catálogo de costos de Ecom", 200, True, f"{len((cat or {}).get('costos') or {})} SKUs con costo")
    except Exception as e:  # noqa: BLE001
        fila("ecom", "", "catálogo de costos de Ecom", None, False, f"{type(e).__name__}: {limpiar(str(e))[:200]}")

    fallas = [f for f in filas if f["ok"] is False]
    conclusion = [f"{f['etapa']}{' ' + f['cuenta'] if f['cuenta'] else ''}{' ' + f['publicacion'] if f['publicacion'] else ''}: HTTP {f['http'] if f['http'] is not None else 'sin respuesta'} — {f['resultado']}" for f in fallas]
    return {"ok": not fallas, "filas": filas, "conclusion": conclusion, "muestra": muestra}
