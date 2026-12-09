"""`GET /items?ids=&attributes=` → 403 ResourceDeprecated en ML: el cliente compartido (`ml_full._get_real`), el refresco de precios de main.py y `/ml-proxy` no lo mandan y recortan localmente."""
import ml_full
from ml_items_compat import recortar, sin_attributes, sin_attributes_en_url


class _Resp:
    def __init__(self, status, data, text=""):
        self.status_code, self._d, self.text, self.headers = status, data, text, {}

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


COMPLETO = [{"code": 200, "body": {"id": "MLA1", "title": "T", "price": 10, "status": "active", "secreto": 1}}, {"code": 404, "body": {"message": "x"}}]


def _ml(monkeypatch, pedidos, deprecado_sueltos=False):
    def get(url, params=None, headers=None, timeout=None):
        pedidos.append((url, dict(params or {})))
        if "attributes" in (params or {}):
            return _Resp(403, {"message": "Resource deprecated", "error": "ResourceDeprecated"}, '{"error":"ResourceDeprecated"}')
        return _Resp(200, COMPLETO if url.endswith("/items") else COMPLETO[0]["body"])
    monkeypatch.setattr(ml_full.requests, "get", get)
    monkeypatch.setattr(ml_full, "_esperar_turno", lambda *_: None)


def test_get_real_no_manda_attributes_en_el_multiget_y_recorta_la_respuesta(monkeypatch):
    pedidos = []
    _ml(monkeypatch, pedidos)
    r = ml_full._get_real("https://api.mercadolibre.com/items", {"ids": "MLA1,MLA2", "attributes": "id,title,price"}, {})
    assert len(pedidos) == 1 and "attributes" not in pedidos[0][1]                     # un solo pedido, sin el parámetro
    assert r[0]["body"] == {"id": "MLA1", "title": "T", "price": 10} and r[1] == COMPLETO[1]   # solo lo pedido; lo que no es 200 queda igual


def test_get_real_item_suelto_con_attributes_reintenta_sin_el_solo_ante_resourcedeprecated(monkeypatch):
    pedidos = []
    _ml(monkeypatch, pedidos)
    r = ml_full._get_real("https://api.mercadolibre.com/items/MLA1", {"attributes": "id,price"}, {})
    assert r == {"id": "MLA1", "price": 10} and len(pedidos) == 2 and "attributes" not in pedidos[1][1]


def test_otros_endpoints_y_el_403_comun_no_cambian(monkeypatch):
    pedidos = []
    monkeypatch.setattr(ml_full, "_esperar_turno", lambda *_: None)
    monkeypatch.setattr(ml_full.requests, "get", lambda url, params=None, headers=None, timeout=None: (pedidos.append(dict(params or {})), _Resp(403, {"error": "forbidden"}, "forbidden"))[1])
    try:
        ml_full._get_real("https://api.mercadolibre.com/items/MLA1", {"attributes": "id"}, {})
        raise AssertionError("debía levantar MLSinAcceso")
    except ml_full.MLSinAcceso:
        pass
    assert len(pedidos) == 1                                                            # un 403 que no es ResourceDeprecated no se reintenta ni se disfraza
    assert sin_attributes("https://api.mercadolibre.com/users/1/items/search", {"attributes": "x"}) == ({"attributes": "x"}, None)


def test_url_armada_del_refresco_y_del_proxy():
    u, c = sin_attributes_en_url("https://api.mercadolibre.com/items?ids=MLA1,MLA2&attributes=id,price")
    assert u == "https://api.mercadolibre.com/items?ids=MLA1,MLA2" and c == ["id", "price"]
    assert sin_attributes_en_url("https://api.mercadolibre.com/items/MLA1?attributes=id") == ("https://api.mercadolibre.com/items/MLA1?attributes=id", None)
    assert sin_attributes_en_url("https://api.mercadolibre.com/items/visits?ids=1") == ("https://api.mercadolibre.com/items/visits?ids=1", None)
    assert recortar(COMPLETO, None) is COMPLETO


def test_main_no_manda_attributes_a_items():
    src = open("main.py", encoding="utf-8").read()
    assert "items?ids={','.join(batch)}&attributes" not in src and "sin_attributes_en_url" in src
