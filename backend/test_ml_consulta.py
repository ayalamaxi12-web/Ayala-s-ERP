from datetime import date, timedelta

import ml_consulta as C

HOY = date(2026, 12, 9)


def _f(unid, costo, dias=10, sku="tn1060", full=False, canal="Mercadolibre Carrito"):
    return {"skus_vendidos": sku, "unidades": unid, "costo_envio": costo, "es_full": full, "canal_de_venta": canal, "fecha": HOY - timedelta(days=dias)}


def test_tramos():
    assert [C.tramo_de(u) for u in (1, 2, 5, 6, 11, 12, 40)] == ["1", "2-5", "2-5", "6-11", "6-11", "12+", "12+"]


def test_mediana_rango_y_outlier():
    filas = [_f(1, c) for c in (7000, 7100, 7200, 7300, 7400, 30000)]
    r = C.tabla_envio_real(filas, HOY, 90)["tramos"][0]
    assert r["outliers"] == 1 and r["n_usadas"] == 5 and r["mediana"] == 7200 and r["suficiente"]
    assert r["p25"] == 7100 and r["p75"] == 7300


def test_minimo_5_y_exclusiones():
    filas = [_f(1, 7000)] * 4 + [_f(1, 7000, full=True), _f(1, 7000, full=None), _f(1, 7000, canal="Web"), _f(1, 7000, sku="a,b"), _f(1, 7000, dias=200)]
    t = C.tabla_envio_real(filas, HOY, 90)
    assert t["tramos"][0]["n_usadas"] == 4 and not t["tramos"][0]["suficiente"]
    assert t["descartadas"] == {"fuera_de_ventana": 1, "no_ml": 1, "full_o_sin_dato": 2, "varios_sku": 1, "sin_unidades": 0}


def test_sin_cargo_no_baja_la_mediana():
    filas = [_f(1, 8000)] * 5 + [_f(1, 0)] * 3
    r = C.tabla_envio_real(filas, HOY, 90)["tramos"][0]
    assert r["mediana"] == 8000 and r["sin_cargo"] == 3 and r["n_ordenes"] == 8


def test_comparar_ventanas():
    filas = [_f(1, 8000, dias=10)] * 5 + [_f(1, 6000, dias=120)] * 5
    c = C.comparar_ventanas(filas, HOY)
    assert c[0]["mediana_90"] == 8000 and c[0]["mediana_180"] == 7000 and c[0]["dif_pct"] == 14.3


def test_leer_publicacion_sin_tokens():
    class ML:
        def _token(self, c): return "SECRETO"
        def _get(self, url, params, headers):
            if url.endswith("/shipping_options"): return {"options": [{"name": "x", "cost": 0, "list_cost": 7000}]}
            return {"title": "Pack", "price": 100, "tags": ["standard_price_by_quantity"], "shipping": {"free_shipping": True}}
        def precios_item(self, i, c):
            return [{"id": "1", "type": "standard", "amount": 100, "conditions": {}}, {"id": "2", "type": "standard", "amount": 94, "conditions": {"min_purchase_unit": 5}}]
    r = C.leer_publicacion(ML(), "MLA1", "IT")
    assert r["tiene_mayorista"] and r["precios"][1]["min_unidades"] == 5 and "SECRETO" not in str(r)
