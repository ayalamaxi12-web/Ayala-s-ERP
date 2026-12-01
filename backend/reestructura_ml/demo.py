"""API de Mercado Libre SIMULADA (solo para probar el pipeline sin credenciales; los datos son inventados). `python -m reestructura_ml demo`."""
from __future__ import annotations

import math
import random
from datetime import date, timedelta

from ml_auth import SELLERS

HOY = date(2026, 12, 1)
CATEGORIAS = {"MLA1": "Auriculares", "MLA2": "Cargadores", "MLA3": "Cables", "MLA4": "Parlantes"}


def _poisson(rng: random.Random, lam: float) -> int:
    if lam <= 0:
        return 0
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= L:
            return k
        k += 1


# arquetipo -> (edad_dias, tasa(d) con d = días hacia atrás)
def _tasa(arq: str, d: int) -> float:
    if arq == "estrella":
        return 3.0
    if arq == "estable":
        return 0.8
    if arq == "cayo":
        return 2.5 if d >= 90 else 0.15
    if arq == "debil":
        return 0.04
    if arq == "muerta":
        return 0.0
    if arq == "nueva":
        return 0.5
    if arq == "estacional_hoy":      # pico en el último trimestre de cada año: hoy está alto
        return 3.0 if (d < 90 or 365 <= d < 455 or 730 <= d) else 0.1
    if arq == "estacional_baja":     # pico en otra época: hoy está bajo, pero el año pasado en este período también estaba bajo
        return 3.0 if (150 <= d < 260 or 515 <= d < 625) else 0.1
    raise ValueError(arq)


EDAD = {"nueva": 60}


class MLSimulado:
    """Callable con la firma de `_get_real(url, params, headers)`."""

    def __init__(self, n_por_cuenta: int = 220, semilla: int = 7):
        self.rng = random.Random(semilla)
        self.items: dict[str, dict] = {}
        self.ventas: dict[str, list] = {}      # item_id -> [(dia, qty)]
        self.visitas: dict[str, dict] = {}     # item_id -> {offset: n}
        self.ecom_inventario: list[dict] = []
        self.ecom_vinculos: list[dict] = []
        arqs = ["estrella"] * 3 + ["estable"] * 5 + ["cayo"] * 2 + ["debil"] * 4 + ["muerta"] * 3 + ["nueva"] + ["estacional_hoy", "estacional_baja"] * 1
        n_skus = n_por_cuenta * 3 // 4
        contador = 1
        for c, sid in SELLERS.items():
            for i in range(n_por_cuenta):
                arq = self.rng.choice(arqs)
                contador += 1
                iid = f"MLA{1000000 + contador}"
                sku_n = (i * 7 + (0 if c == "IT" else 40)) % n_skus   # IT y MT comparten algunos SKUs a propósito
                sku = f"SKU{sku_n:04d}"
                cat = f"MLA{1 + (sku_n % 4)}"
                edad = EDAD.get(arq, 800)
                precio = float(self.rng.choice([4500, 8900, 15900, 32000, 54000]))
                variantes = self.rng.random() < 0.12
                it = {"id": iid, "title": f"Producto {sku} {c}", "category_id": cat, "domain_id": "MLA-X", "price": precio, "available_quantity": 0 if arq == "muerta" and self.rng.random() < .3 else self.rng.randint(1, 80),
                      "sold_quantity": 0, "status": "paused" if arq == "muerta" and self.rng.random() < .15 else "active", "listing_type_id": self.rng.choice(["gold_pro", "gold_special"]),
                      "buying_mode": "buy_it_now", "condition": "new", "catalog_listing": False, "shipping": {"logistic_type": self.rng.choice(["fulfillment", "cross_docking", "xd_drop_off"])},
                      "date_created": (HOY - timedelta(days=edad)).isoformat() + "T10:00:00.000Z", "start_time": (HOY - timedelta(days=edad)).isoformat() + "T10:00:00.000Z",
                      "last_updated": (HOY - timedelta(days=3)).isoformat() + "T10:00:00.000Z", "tags": [], "permalink": f"https://articulo.mercadolibre.com.ar/{iid}", "attributes": [], "variations": []}
                # SKU: 70 % en seller_custom_field, 15 % solo en Ecom, 15 % sin ninguno
                r = self.rng.random()
                if variantes:
                    for k, color in enumerate(("Negro", "Blanco", "Rojo")):
                        v = {"id": 9000 + k, "attribute_combinations": [{"name": "Color", "value_name": color}], "available_quantity": 5, "sold_quantity": 0, "price": precio, "attributes": []}
                        if r < 0.5:
                            v["seller_custom_field"] = f"{sku}-{color[:3].upper()}"
                        elif r < 0.75 and k < 2:   # la 3.ª queda sin resolver; las otras 2 se resuelven por atributos contra Ecom
                            pass
                        it["variations"].append(v)
                    if r >= 0.5:
                        it["seller_custom_field"] = sku if r < 0.75 else None
                    for color in ("Negro", "Blanco", "Rojo"):
                        if color == "Rojo" and 0.5 <= r < 0.65:
                            continue   # esa variante no existe en Ecom: queda «variante sin resolver»
                        self.ecom_inventario.append({"sku": f"{sku}-{color[:3].upper()}", "sku_madre": sku, "producto": f"Producto {sku}", "atributos": f"Color: {color}", "costo_usd": round(precio / 1.21 * 0.55 / 1500, 2), "iva": "21", "stock": 10})
                    if 0.5 <= r < 0.75:
                        self.ecom_vinculos.append({"mla": iid, "sku": sku})
                else:
                    if r < 0.70:
                        it["seller_custom_field"] = sku
                    elif r < 0.85:
                        self.ecom_vinculos.append({"mla": iid, "sku": sku})
                    self.ecom_inventario.append({"sku": sku, "sku_madre": "", "producto": f"Producto {sku}", "atributos": "", "costo_usd": round(precio / 1.21 * self.rng.uniform(.30, .80) / 1500, 2), "iva": self.rng.choice(["21", "21", "21", "10.5"]), "stock": 10})
                # GTIN / catálogo
                g = self.rng.random()
                if g < 0.5:
                    it["catalog_product_id"] = f"MLA-CAT-{sku_n}"
                elif g < 0.8:
                    it["attributes"].append({"id": "GTIN", "value_name": f"779{sku_n:010d}"})
                if self.rng.random() < 0.05 and it.get("catalog_product_id"):
                    it["catalog_product_id"] = f"MLA-CAT-OTRO-{sku_n}"   # inconsistencia a propósito
                self.items[iid] = {"cuenta": c, "arq": arq, "body": it}
                vs, vis = [], {}
                for d in range(0, min(edad, 730)):
                    q = _poisson(self.rng, _tasa(arq, d))
                    if q:
                        vs.append((HOY - timedelta(days=d), q))
                    vis[d] = _poisson(self.rng, 12 * _tasa(arq, d) + (0.02 if arq == "muerta" else 0.3))
                self.ventas[iid] = vs
                self.visitas[iid] = vis
                it["sold_quantity"] = sum(q for _d, q in vs)
        self.ordenes = {c: sorted(((d, iid, q) for iid, v in self.ventas.items() if self.items[iid]["cuenta"] == c for d, q in v), key=lambda x: x[0]) for c in SELLERS}
        self.llamadas = 0

    # ── API ──
    def __call__(self, url: str, params: dict, headers: dict):
        self.llamadas += 1
        ruta = url.replace("https://api.mercadolibre.com", "")
        sid_a_cuenta = {v: k for k, v in SELLERS.items()}
        if ruta.endswith("/items/search"):
            cuenta = sid_a_cuenta[ruta.split("/")[2]]
            ids = [i for i, x in self.items.items() if x["cuenta"] == cuenta and x["body"]["status"] == params["status"]]
            off = int(params["scroll_id"].split(":")[1]) if params.get("scroll_id") else 0
            pag = ids[off:off + params["limit"]]
            return {"results": pag, "scroll_id": f"s:{off + len(pag)}" if pag else None, "paging": {"total": len(ids)}}
        if ruta == "/items":
            return [{"code": 200, "body": self.items[i]["body"]} if i in self.items else {"code": 404, "body": {"id": i}} for i in params["ids"].split(",")]
        if ruta == "/orders/search":
            cuenta = sid_a_cuenta[str(params["seller"])]
            d1 = date.fromisoformat(params["order.date_closed.from"][:10])
            d2 = date.fromisoformat(params["order.date_closed.to"][:10])
            todos = [o for o in self.ordenes[cuenta] if d1 <= o[0] <= d2]
            pag = todos[params["offset"]:params["offset"] + params["limit"]]
            return {"paging": {"total": len(todos), "offset": params["offset"]}, "results": [
                {"date_closed": f"{d.isoformat()}T12:00:00.000-03:00", "order_items": [{"item": {"id": iid}, "quantity": q, "unit_price": self.items[iid]["body"]["price"]}]} for d, iid, q in pag]}
        if ruta == "/items/visits":
            a, b = (HOY - date.fromisoformat(params["date_to"])).days, (HOY - date.fromisoformat(params["date_from"])).days
            return [{"item_id": i, "total_visits": sum(n for d, n in self.visitas[i].items() if a <= d <= b)} for i in params["ids"].split(",")]
        if ruta.startswith("/categories/"):
            cid = ruta.split("/")[2]
            return {"name": CATEGORIAS[cid], "path_from_root": [{"name": "Electrónica"}, {"name": CATEGORIAS[cid]}]}
        if ruta.startswith("/users/"):
            return {"seller_reputation": {"level_id": "5_green" if ruta.endswith("115764017") else "4_light_green", "power_seller_status": "platinum" if ruta.endswith("115764017") else None}}
        if ruta == "/products/search":
            g = params["product_identifier"]
            return {"results": [{"id": f"MLA-CAT-{int(g[3:])}"}] if int(g[3:]) % 3 else []}
        raise AssertionError(f"endpoint simulado no implementado: {ruta}")
