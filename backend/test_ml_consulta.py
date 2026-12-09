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


def test_tramos_en_unidades_base_con_vinculo():
    filas = [dict(_f(2, c), item_ml="MLA1") for c in (9000, 9100, 9200, 9300, 9400)] + [dict(_f(1, 5000), item_ml="MLA2")] * 5 + [dict(_f(1, 1), item_ml="MLA3")]
    t = C.tabla_envio_real(filas, HOY, 90, factores={"MLA1": 4, "MLA2": 1, "MLA3": None})
    r = {(x["sku"], x["tramo"]): x for x in t["tramos"]}
    assert r[("tn1060", "6-11")]["n_usadas"] == 5 and r[("tn1060", "1")]["n_usadas"] == 5      # 2 packs de 4 = 8 unidades base → tramo 6-11
    assert t["descartadas"]["sin_vinculo"] == 1


def test_factor_de_vinculo_y_resolver_con_tope():
    class FP:
        item_sku = {"tn1060": 4}
        variantes = []
    assert C.factor_de_vinculo(FP()) == 4 and C.factor_de_vinculo(None) is None
    class FP2:
        item_sku = {"a": 1, "b": 2}
        variantes = []
    assert C.factor_de_vinculo(FP2()) is None
    cache = {}
    r = C.resolver_factores(["A", "B", "C"], lambda i: 2, maximo=2, cache=cache)
    assert r["pendientes"] == 1 and r["factores"] == {"A": 2, "B": 2}
    r = C.resolver_factores(["A", "B", "C"], lambda i: 2, maximo=2, cache=cache)
    assert r["pendientes"] == 0


def test_resolver_informa_error_sin_secretos():
    def boom(i): raise RuntimeError("clave=SECRETO")
    r = C.resolver_factores(["A"], boom, cache={})
    assert r["error"] == "RuntimeError" and "SECRETO" not in str(r)


def test_correr_y_excel():
    filas = [dict(_f(1, c), item_ml="MLA1") for c in (7000, 7100, 7200, 7300, 7400)]
    res = C.correr_envio_real(None, 5, True, 10, factor_fn=lambda i: 1, filas_fn=lambda sku: (HOY, filas))
    assert res["vinculos"]["resueltas"] == 1 and res["ventana_90"]["tramos"][0]["mediana"] == 7200
    from io import BytesIO
    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(C.excel_envio_real(res)))
    assert wb.sheetnames == ["90 días", "180 días", "Comparación 90 vs 180", "Criterios"] and wb["90 días"]["H3"].value == 7200


def test_rotulos_confirmado_y_supuesto(monkeypatch):
    class ML:
        def _token(self, c): return "T"
        def _get(self, url, params, headers):
            if url.endswith("/shipping_options"): return {"options": [{"name": "x", "cost": 0, "list_cost": 7000}]}
            return {"title": "Pack", "price": 100, "seller_id": 111, "tags": [], "shipping": {"free_shipping": True}}
        def precios_item(self, i, c):
            return [{"id": "1", "type": "standard", "amount": 100, "conditions": {}}, {"id": "2", "type": "standard", "amount": 94, "conditions": {"min_purchase_unit": 5}}]
    import ml_full
    monkeypatch.setitem(ml_full.SELLERS, "IT", 111)
    r = C.leer_publicacion(ML(), "MLA1", "IT")
    d = {x["dato"]: x for x in r["datos"]}
    assert d["Es nuestra"]["valor"] == "sí" and d["Escalas de precio (mayorista)"]["estado"] == "CONFIRMADO"
    assert d["Descuento de la escala ≥5 u."]["valor"].startswith("6.0%")
    assert d["Costo de envío con más de 1 unidad"]["estado"] == "SUPUESTO" and d["Quién puede comprar a precio mayorista"]["estado"] == "SUPUESTO"
