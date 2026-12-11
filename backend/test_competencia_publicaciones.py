import pytest

import competencia_publicaciones as cp
from ml_full import MLFullClient


def cliente(respuestas, fallar=()):
    llamadas = []

    def get(url, params, headers):
        llamadas.append((url, dict(params), headers["Authorization"]))
        if url.endswith("/items/search"):
            cuenta = "IT" if "115764017" in url else "MT"
            if cuenta in fallar:
                raise RuntimeError("403 forbidden")
            return {"results": respuestas.get(cuenta, [])}
        ids = params["ids"].split(",")
        return [{"code": 200, "body": respuestas["items"][i]} for i in ids if i in respuestas["items"]]
    c = MLFullClient(get_fn=get, token_fn=lambda cuenta: "T-" + cuenta)
    c.llamadas = llamadas
    return c


def item(i, sku, precio=1000, status="active", via="custom"):
    d = {"id": i, "title": "Toner " + i, "price": precio, "original_price": None, "permalink": f"https://articulo.mercadolibre.com.ar/{i}",
         "status": status, "catalog_listing": False, "available_quantity": 5}
    if via == "custom":
        d["seller_custom_field"] = sku
    else:
        d["attributes"] = [{"id": "SELLER_SKU", "value_name": sku}]
    return d


R = {"IT": ["MLA1", "MLA2"], "MT": ["MLA3"],
     "items": {"MLA1": item("MLA1", "PV-100", 24990), "MLA2": item("MLA2", "PV-1000"), "MLA3": item("MLA3", "pv-100", 25500, "paused", via="attr")}}


def test_busca_en_las_dos_cuentas_confirma_el_sku_exacto_y_ordena_activas_primero():
    c = cliente(R)
    r = cp.publicaciones_por_sku("PV-100", c)
    assert [(p["item_id"], p["cuenta"], p["estado"]) for p in r["publicaciones"]] == [("MLA1", "IT", "active"), ("MLA3", "MT", "paused")]   # MLA2 (PV-1000) no es el SKU
    assert r["errores"] == [] and r["publicaciones"][0]["precio"] == 24990
    busquedas = [x for x in c.llamadas if x[0].endswith("/items/search")]
    assert {x[2] for x in busquedas} == {"Bearer T-IT", "Bearer T-MT"} and all(x[1]["seller_sku"] == "PV-100" for x in busquedas)


def test_una_cuenta_con_error_no_corta_la_otra():
    r = cp.publicaciones_por_sku("PV-100", cliente(R, fallar=("IT",)))
    assert [p["item_id"] for p in r["publicaciones"]] == ["MLA3"] and r["errores"][0]["cuenta"] == "IT" and "403" in r["errores"][0]["error"]


def test_sku_sin_publicaciones_y_sku_vacio():
    assert cp.publicaciones_por_sku("NO-EXISTE", cliente({"IT": [], "MT": [], "items": {}})) == {"sku": "NO-EXISTE", "publicaciones": [], "errores": [], "sin_permiso": {"total": 0, "items": []}}
    with pytest.raises(ValueError):
        cp.publicaciones_por_sku("  ")


# ── precio real (E2) ──
from ml_ofertas import MLOfertasClient


def cliente_ofertas(promos, fallar_promos=()):
    llamadas = []

    def get(url, params, headers):
        llamadas.append(url)
        if url.endswith("/items/search"):
            return {"results": R["IT"] if "115764017" in url else R["MT"]}
        if "/seller-promotions/items/" in url:
            i = url.rsplit("/", 1)[1]
            if i in fallar_promos:
                raise RuntimeError("500")
            return promos.get(i, [])
        if "/seller-promotions/users/" in url:
            return {"results": [{"id": "C1", "name": "Hot Sale"}]}
        ids = params["ids"].split(",")
        return [{"code": 200, "body": R["items"][i]} for i in ids if i in R["items"]]
    c = MLOfertasClient(get_fn=get, token_fn=lambda cuenta: "T-" + cuenta)
    c.llamadas = llamadas
    return c


def test_precio_real_usa_la_promocion_activa_y_el_precio_de_lista_es_el_tachado():
    c = cliente_ofertas({"MLA1": [{"type": "SELLER_CAMPAIGN", "promotion_id": "C1", "status": "started", "price": 21000, "original_price": 24990},
                                  {"type": "DEAL", "status": "candidate", "price": 15000}]})
    r = cp.precio_real_por_sku("PV-100", c)
    a, b = r["publicaciones"]
    assert (a["item_id"], a["precio_real"], a["precio_tachado"], a["precio_lista"]) == ("MLA1", 21000.0, 24990.0, 24990.0)
    assert a["campana"] == {"nombre": "Hot Sale", "tipo": "SELLER_CAMPAIGN"}
    assert b["item_id"] == "MLA3" and b["precio_real"] == 25500.0 and b["campana"] is None          # pausada: no se consultan promociones
    assert not any(u.endswith("/MLA3") for u in c.llamadas if "seller-promotions/items" in u)


def test_sin_promocion_el_precio_real_es_el_de_lista_y_error_de_promos_se_avisa():
    r = cp.precio_real_por_sku("PV-100", cliente_ofertas({}))
    assert r["publicaciones"][0]["precio_real"] == 24990.0 and r["publicaciones"][0]["campana"] is None
    r = cp.precio_real_por_sku("PV-100", cliente_ofertas({}, fallar_promos=("MLA1",)))
    assert r["publicaciones"][0]["precio_real"] == 24990.0 and "MLA1" in r["errores"][0]["error"]


def test_cache_5_min_y_no_cachea_con_errores():
    cp._cache_precio.clear()
    c = cliente_ofertas({})
    t = [1000.0]
    cp.precio_real_cacheado("PV-100", cliente=c, ahora=lambda: t[0])
    n = len(c.llamadas)
    cp.precio_real_cacheado("PV-100", cliente=c, ahora=lambda: t[0] + 10)
    assert len(c.llamadas) == n                                              # cache
    cp.precio_real_cacheado("PV-100", cliente=c, ahora=lambda: t[0] + 400)
    assert len(c.llamadas) > n                                               # venció
    cp._cache_precio.clear()
    e = cliente_ofertas({}, fallar_promos=("MLA1",))
    cp.precio_real_cacheado("PV-100", cliente=e, ahora=lambda: t[0]); m = len(e.llamadas)
    cp.precio_real_cacheado("PV-100", cliente=e, ahora=lambda: t[0] + 1)
    assert len(e.llamadas) > m
    cp._cache_precio.clear()


# ── packs y combos (vinculación de Ecom, la fuente de Full) ───────────────────────────────────────────────
from ml_full import FactorPack


class EcomFalso:
    def __init__(self, tabla, caido=False):
        self.tabla, self.caido, self.pedidas = tabla, caido, []

    def factor_pack(self, item_id):
        self.pedidas.append(item_id)
        if self.caido:
            raise RuntimeError("Ecom caído")
        return self.tabla.get(item_id)


def _cliente_con_titulo(R, por_titulo, fallar_q=False):
    llamadas = []

    def get(url, params, headers):
        llamadas.append((url, dict(params)))
        if url.endswith("/items/search"):
            cuenta = "IT" if "115764017" in url else "MT"
            if "q" in params:
                if fallar_q:
                    raise RuntimeError("400 q no soportado")
                return {"results": por_titulo.get(cuenta, [])}
            return {"results": R.get(cuenta, [])}
        ids = params["ids"].split(",")
        return [{"code": 200, "body": R["items"][i]} for i in ids if i in R["items"]]
    c = MLFullClient(get_fn=get, token_fn=lambda cuenta: "T-" + cuenta)
    c.llamadas = llamadas
    return c


RP = {"IT": ["MLA1"], "MT": [], "items": {"MLA1": item("MLA1", "CB435A", 24990), "MLA2": item("MLA2", "", 90000), "MLA3": item("MLA3", "X5-OTRO", 50000), "MLA4": item("MLA4", "", 30000)}}
RP["items"]["MLA2"]["title"] = "X4 CB435A pack"
TABLA = {"MLA1": FactorPack({"CB435A": 1}), "MLA2": FactorPack({"CB435A": 4}), "MLA3": FactorPack({"CB435A": 1, "CE285A": 2}), "MLA4": FactorPack({"OTRO": 1})}


def test_incluye_packs_y_combos_vinculados_con_su_cantidad_y_tipo():
    c = _cliente_con_titulo(RP, {"IT": ["MLA2", "MLA3", "MLA4"]})
    r = cp.publicaciones_con_packs("CB435A", c, EcomFalso(TABLA))
    por = {p["item_id"]: p for p in r["publicaciones"]}
    assert set(por) == {"MLA1", "MLA2", "MLA3"}                                               # MLA4 (candidata por título) está vinculada a OTRO SKU: no participa
    assert (por["MLA1"]["tipo"], por["MLA1"]["factor"]) == ("Simple", 1)
    assert (por["MLA2"]["tipo"], por["MLA2"]["factor"]) == ("Pack x4", 4)
    assert por["MLA3"]["tipo"] == "Combo" and por["MLA3"]["factor"] == 1 and {x["sku"]: x["qty"] for x in por["MLA3"]["componentes"]} == {"CB435A": 1, "CE285A": 2}
    assert all(p["vinculo"] == "ecom" for p in por.values())


def test_si_la_busqueda_por_titulo_falla_se_sigue_y_se_avisa():
    r = cp.publicaciones_con_packs("CB435A", _cliente_con_titulo(RP, {}, fallar_q=True), EcomFalso(TABLA))
    assert [p["item_id"] for p in r["publicaciones"]] == ["MLA1"] and any("título" in e["error"] for e in r["errores"])


def test_ecom_caido_deja_lo_de_siempre_marcado_y_avisa_una_vez():
    r = cp.publicaciones_con_packs("CB435A", _cliente_con_titulo(RP, {"IT": ["MLA2"]}), EcomFalso(TABLA, caido=True))
    assert [p["item_id"] for p in r["publicaciones"]] == ["MLA1"] and r["publicaciones"][0]["vinculo"] == "sin consulta a Ecom"
    assert sum("Ecom no respondió" in e["error"] for e in r["errores"]) == 1


def test_sin_ecom_o_publicacion_sin_vincular_o_con_otro_sku_no_se_inventa_el_factor():
    sin = cp.publicaciones_con_packs("CB435A", _cliente_con_titulo(RP, {}), None)
    assert sin["publicaciones"][0]["vinculo"] == "sin consulta a Ecom" and sin["publicaciones"][0]["factor"] == 1
    r = cp.publicaciones_con_packs("CB435A", _cliente_con_titulo(RP, {}), EcomFalso({}))
    assert r["publicaciones"][0]["vinculo"] == "sin vincular en Ecom"
    r = cp.publicaciones_con_packs("CB435A", _cliente_con_titulo(RP, {}), EcomFalso({"MLA1": FactorPack({"OTRO": 1})}))
    assert r["publicaciones"][0]["vinculo"] == "Ecom vincula otro SKU" and r["publicaciones"][0]["factor"] is None


def test_variantes_del_mismo_producto_no_hacen_combo_y_precio_real_trae_tipo_y_factor():
    fp = FactorPack({"P": 1}, [{"atributos": {"Color": "Negro"}, "sku": "P-NEG", "qty": 2, "parent_sku": "P"}, {"atributos": {"Color": "Blanco"}, "sku": "P-BLA", "qty": 2, "parent_sku": "P"}])
    assert cp.participacion(fp, "P-NEG") == (2, [{"sku": "P", "qty": 1}, {"sku": "P-NEG", "qty": 2}, {"sku": "P-BLA", "qty": 2}], "Pack x2")
    assert cp.participacion(None, "X") is None and cp.participacion(FactorPack({"A": 1}), "B") is None
    ofertas = MLOfertasClient(get_fn=lambda u, p, h: ([{"code": 200, "body": RP["items"]["MLA2"]}] if u.endswith("/items") else {"results": ["MLA2"]} if u.endswith("/items/search") else []), token_fn=lambda c: "T")
    ofertas.promociones_item = lambda i, c: []
    r = cp.precio_real_por_sku("CB435A", ofertas, ecom=EcomFalso(TABLA))
    assert r["publicaciones"][0]["tipo"] == "Pack x4" and r["publicaciones"][0]["factor"] == 4
