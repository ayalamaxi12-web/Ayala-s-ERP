"""410 (Gone) en `GET /items?ids=`: una publicación eliminada no tira el lote; si ML retiró el multiget se lee ítem por ítem; freno si TODO da 410. Sin red."""
import pytest
import requests

import ml_full
from ml_full import MLEndpointRetirado, MLFullClient, MLGone, items_multiget, motivo_ml


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b, self.text = code, body, str(body or "")
        self.headers = {}

    def json(self):
        if self._b is None:
            raise ValueError("sin json")
        return self._b


def e410(msg="resource gone"):
    return MLGone("https://api.mercadolibre.com/items", Resp(410, {"message": msg, "error": "gone"}))


@pytest.fixture(autouse=True)
def limpiar(monkeypatch):
    ml_full._ELIMINADAS.clear()
    ml_full._SIN_PERMISO.clear()


def cliente(get):
    return MLFullClient(get_fn=get, token_fn=lambda c: "tok")


def get_con_borradas(borradas, multiget_retirado=False):
    """Un multiget da 410 si trae alguna borrada (o siempre si está retirado); el pedido suelto da 410 solo en las borradas."""
    llamadas = {"multi": 0, "suelto": 0}

    def get(url, params, headers):
        if url.endswith("/items"):
            llamadas["multi"] += 1
            ids = params["ids"].split(",")
            if multiget_retirado or any(i in borradas for i in ids):
                raise e410()
            return [{"code": 200, "body": {"id": i, "title": "t"}} for i in ids]
        iid = url.rsplit("/", 1)[1]
        llamadas["suelto"] += 1
        if iid in borradas:
            raise e410()
        return {"id": iid, "title": "t", "price": 5, "extra": "x"}
    get.llamadas = llamadas
    return get


IDS = [f"MLA{600000000 + i}" for i in range(20)]


def test_un_id_eliminado_se_aisla_y_el_resto_se_lee():
    get = get_con_borradas({IDS[7]})
    ml = cliente(get)
    r = items_multiget(ml, IDS, "IT", "id,title")
    assert sorted(x["body"]["id"] for x in r) == sorted(i for i in IDS if i != IDS[7])
    assert [(x["item_id"], x["codigo"]) for x in ml.items_sin_acceso] == [(IDS[7], 410)] and "410" in ml.items_sin_acceso[0]["motivo"]
    assert not ml.__dict__.get("_multiget_410")                                       # un id suelto no marca el multiget como retirado
    assert get.llamadas["multi"] < 20                                                  # se aisló partiendo a la mitad, no ítem por ítem


def test_si_el_multiget_esta_retirado_se_lee_item_por_item():
    get = get_con_borradas(set(), multiget_retirado=True)
    ml = cliente(get)
    r = items_multiget(ml, IDS, "IT", "id,title")
    assert sorted(x["body"]["id"] for x in r) == sorted(IDS) and ml.items_sin_acceso == []
    assert ml.__dict__["_multiget_410"] is True and all(set(x["body"]) <= {"id", "title"} for x in r)      # recortado a los campos pedidos
    antes = get.llamadas["multi"]
    items_multiget(ml, IDS[:5], "IT", "id,title")                                        # el siguiente lote ya no intenta el multiget
    assert get.llamadas["multi"] == antes


def test_el_freno_corta_con_un_mensaje_claro_si_todo_da_410():
    def get(url, params, headers):
        raise e410("endpoint retired")
    ml = cliente(get)
    with pytest.raises(MLEndpointRetirado) as e:
        items_multiget(ml, IDS, "IT", "id,title")
    m = str(e.value)
    assert "retirado el endpoint" in m and "endpoint retired" in m and "MLA6" not in m


def test_una_lectura_buena_reinicia_el_freno():
    borradas = set(IDS[:9])                                 # 9 eliminadas seguidas (< 10) y después hay publicaciones sanas
    ml = cliente(get_con_borradas(borradas))
    r = items_multiget(ml, IDS, "IT", "id,title")
    assert len(r) == 11 and len(ml.items_sin_acceso) == 9


def test_un_404_suelto_tambien_es_eliminada():
    def get(url, params, headers):
        if url.endswith("/items"):
            raise e410()
        raise requests.HTTPError("404", response=Resp(404, {"message": "Item not found"}))
    ml = cliente(get)
    assert items_multiget(ml, IDS[:1], "IT", "id") == [] and ml.items_sin_acceso[0]["codigo"] == 410


def test_las_eliminadas_se_recuerdan_y_no_se_vuelven_a_pedir():
    get = get_con_borradas({IDS[3]})
    ml = cliente(get)
    items_multiget(ml, IDS[:8], "IT", "id,title")
    n = sum(get.llamadas.values())
    items_multiget(ml, IDS[:8], "IT", "id,title")
    assert sum(get.llamadas.values()) - n == 1                                          # una sola consulta (las 7 sanas): la eliminada no se vuelve a pedir
    assert len({x["item_id"] for x in ml.items_sin_acceso}) == 1


def test_un_403_sigue_funcionando_como_antes():
    def get(url, params, headers):
        ids = params["ids"].split(",")
        if IDS[2] in ids:
            raise ml_full.MLSinAcceso(url)
        return [{"code": 200, "body": {"id": i}} for i in ids]
    ml = cliente(get)
    r = items_multiget(ml, IDS[:6], "IT", "id")
    assert len(r) == 5 and ml.items_sin_acceso == [{"item_id": IDS[2], "cuenta": "IT", "motivo": ml_full.MOTIVO_403}]


def test_otros_errores_suben_sin_tocar():
    def get(url, params, headers):
        raise ml_full.MLCuotaAgotada(429)
    with pytest.raises(ml_full.MLCuotaAgotada):
        items_multiget(cliente(get), IDS[:3], "IT", "id")


# ── el 410 desde _get_real: con el mensaje de ML, sin ids ni tokens ──
def test_get_real_levanta_MLGone_con_el_motivo_sin_ids(monkeypatch):
    r = Resp(410, {"message": "Item MLA614126559 was removed, token APP_USR-123456789-abcdef-xyz, user 115764017", "error": "gone"})
    monkeypatch.setattr(ml_full.requests, "get", lambda *a, **k: r)
    monkeypatch.setattr(ml_full, "_esperar_turno", lambda url: None)
    with pytest.raises(MLGone) as e:
        ml_full._get_real("https://api.mercadolibre.com/items", {"ids": "MLA614126559,MLA614126554"}, {"Authorization": "Bearer SECRETO"})
    m = str(e.value)
    assert "410" in m and "was removed" in m
    assert "MLA614126559" not in m and "614126559" not in m and "APP_USR" not in m and "SECRETO" not in m and "115764017" not in m and "?ids" not in m
    assert e.value.response.status_code == 410 and isinstance(e.value, requests.HTTPError)


def test_motivo_ml_sin_json_no_rompe():
    assert motivo_ml(Resp(410, None)) == ""


# ── campañas ML: misma puerta ──
def test_campanas_ml_detectar_aisla_y_avisa_las_eliminadas():
    import campanas_ml_cuentas as C
    C.limpiar_cache()
    ids = [f"MLA{700000000 + i}" for i in range(6)]

    def get(url, params, headers):
        if url.endswith("/items"):
            lista = params["ids"].split(",")
            if ids[2] in lista:
                raise e410()
            return [{"code": 200, "body": {"id": i, "seller_id": 115764017, "seller_custom_field": "SKU1", "category_id": "C", "listing_type_id": "gold_special"}} for i in lista]
        raise e410()
    detalle = []
    res, avisos = C.detectar(ids, get_fn=get, token_fn=lambda c: "t", workers=1, detalle=detalle)
    assert set(res) == set(ids) - {ids[2]}
    assert any("eliminada o retirada (410)" in a for a in avisos) and any("Eliminadas (410)" in d and ids[2] in d for d in detalle)
    C.limpiar_cache()


def test_campanas_ml_no_tiene_mas_su_propia_copia_del_aislamiento():
    src = open("campanas_ml_cuentas.py", encoding="utf-8").read()
    assert "items_multiget" in src and "_lote_aislando" not in src
