"""Sonda «¿dónde está el número de venta de ML en Ecom?»: sin red (cliente de Ecom y de ML simulados), solo lectura."""
from datetime import date

import pytest

import ecom_sonda as S


@pytest.fixture(autouse=True)
def _parcial(monkeypatch):
    """El cliente simulado responde por `graphql`: se adapta a (data, errors) como la lectura parcial real."""
    def f(c, q, v):
        try:
            return c.graphql(q, v), []
        except Exception as e:  # noqa: BLE001
            return {}, [{"message": str(e), "path": ["orders", "find", "data", 0, "x"]}]
    monkeypatch.setattr(S, "_gql_parcial", f)


def _t(n, k="SCALAR"):
    return {"name": n, "kind": k, "ofType": None}


ESQUEMA = {
    "Order": {"name": "Order", "kind": "OBJECT", "possibleTypes": None, "fields": [
        {"name": "id", "args": [], "type": _t("ID")}, {"name": "customOrderId", "args": [], "type": _t("String")},
        {"name": "owner", "args": [], "type": _t("String")}, {"name": "ownerDisplayId", "args": [], "type": _t("String")}, {"name": "buyerEmail", "args": [], "type": _t("String")},
        {"name": "ownerData", "args": [], "type": _t("OrderOwner", "UNION")},
        {"name": "payments", "args": [], "type": {"kind": "LIST", "name": None, "ofType": _t("Payment", "OBJECT")}},
        {"name": "shipping", "args": [], "type": _t("Shipping", "OBJECT")}]},
    "OrderOwner": {"name": "OrderOwner", "kind": "UNION", "fields": None, "possibleTypes": [{"name": "MlOrder"}, {"name": "ChChannelOrder"}]},
    "MlOrder": {"name": "MlOrder", "kind": "OBJECT", "possibleTypes": None, "fields": [{"name": "mlOrderId", "args": [], "type": _t("String")}, {"name": "packId", "args": [], "type": _t("String")}]},
    "ChChannelOrder": {"name": "ChChannelOrder", "kind": "OBJECT", "possibleTypes": None, "fields": [{"name": "ownerId", "args": [], "type": _t("String")}, {"name": "chAccountId", "args": [], "type": _t("String")}]},
    "Payment": {"name": "Payment", "kind": "OBJECT", "possibleTypes": None, "fields": [{"name": "details", "args": [], "type": _t("Json")}, {"name": "transactionAmount", "args": [], "type": _t("Float")}]},
    "Shipping": {"name": "Shipping", "kind": "OBJECT", "possibleTypes": None, "fields": [{"name": "cost", "args": [], "type": _t("Float")}]},
}


class FakeEcom:
    def __init__(self):
        self.consultas = []

    def graphql(self, q, v=None):
        self.consultas.append(q)
        if "__type(" in q:
            return {"__type": ESQUEMA[v["n"]]}
        orden = {"id": "71", "customOrderId": "1309999", "owner": "MlShipping", "buyerEmail": "x@y.z",
                 "ownerData": {"__typename": "MlOrder", "mlOrderId": "2000012345678901", "packId": None},
                 "payments": [{"details": '{"id": 1234567890, "order": {"id": 2000012345678901}}', "transactionAmount": 100.0}],
                 "shipping": {"cost": 5.0}}
        pagina = v["page"]
        return {"orders": {"find": {"pageInfo": {"count": 1}, "data": [orden] if pagina == 1 and v["tab"] == "closed" else []}}}


def _ml(url, cuenta):
    if url.endswith("/2000012345678901") and cuenta == "MT":
        return {"id": 2000012345678901, "status": "paid", "pack_id": None, "payments": [{"id": 1234567890}]}
    raise RuntimeError("403")


def test_encuentra_el_campo_y_lo_confirma_con_ml():
    c = FakeEcom()
    r = S.sondear(c, "1309999", date(2026, 12, 10), _ml)
    assert r["encontrada"] is True
    rutas = {x["ruta"]: x for x in r["candidatos"]}
    assert rutas["ownerData[MlOrder].mlOrderId"]["ml"] == "CONFIRMADO" and rutas["ownerData[MlOrder].mlOrderId"]["cuenta"] == "MT"
    assert "payments.details[0].order.id" in rutas and rutas["payments.details[0].order.id"]["ml"] == "CONFIRMADO"
    assert rutas["payments.details[0].id"]["ml"] == "SUPUESTO"          # 10 dígitos: ML no la conoce como orden (es el pago de MP)
    assert [x["ruta"] for x in r["resumen"]]
    assert "buyerEmail" not in " ".join(c.consultas[2:]) and "buyerEmail" in r["esquema"]["omitidos_por_ser_datos_personales"]


def test_orden_que_no_esta_avisa_y_no_inventa():
    r = S.sondear(FakeEcom(), "999", date(2026, 12, 10), _ml)
    assert r["encontrada"] is False and "No encontré" in r["aviso"]


def test_un_bloque_que_falla_no_tira_a_los_demas():
    class Roto(FakeEcom):
        def graphql(self, q, v=None):
            if "shipping {" in q:
                raise RuntimeError("campo prohibido")
            return super().graphql(q, v)
    r = S.sondear(Roto(), "1309999", date(2026, 12, 10), _ml)
    assert "shipping.cost" in r["errores"] and "ownerData" in r["bloques"] and r["campos"]["Order.owner"]["estado"] == "ok"


def test_endpoint_solo_lectura_y_solo_admin():
    import re
    src = open(S.__file__, encoding="utf-8").read()
    assert "_admin(request)" in src and not re.search(r"\.(post|put|delete|patch)\(", src, re.I) and "mutation" not in src.lower().replace("no escribe", "")


def test_consulta_ml_tiene_la_caja_del_numero_de_venta():
    import os
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()
    assert 'id="cml-ev-orden"' in src and 'onclick="cmlEcomVenta()"' in src
    f = extraer_funcion(src, "cmlEcomVenta")
    assert "/ml-consulta/ecom-venta-ml?" in f and "operaciones=" in f and "cmlGet(" in f
    assert "cmlRotulo(c.ml||'SUPUESTO')" in extraer_funcion(src, "cmlEcomVentaHtml")


def test_ubica_el_numero_por_su_valor_aunque_venga_en_una_lista_con_comas():
    bloques = {"orden": {"channelOperationId": "2000020146036038, 2000020146032392,2000020146034094", "owner": "MlShipping"}}
    u = S.ubicar_valores(bloques, ["2000020146032392", "2000020146034094", "999"])
    assert {x["numero"] for x in u} == {"2000020146032392", "2000020146034094"}
    assert all(x["rutas"] == ["orden.channelOperationId"] for x in u)
    assert [c["valor"] for c in S.recolectar(bloques["orden"], "orden")] == ["2000020146036038", "2000020146032392", "2000020146034094"]


def _ml_carrito(url, cuenta):
    mapa = {"2000020146036038": 1, "2000020146032392": 2, "2000020146034094": 3}
    n = url.rsplit("/", 1)[1]
    if cuenta == "IT" and n in mapa:
        return {"id": int(n), "status": "paid", "pack_id": 2000016591547999, "shipping": {"id": 48802180000}, "payments": [{"id": 777, "status": "approved", "transaction_amount": 10}]}
    raise RuntimeError("403")


def test_tres_ordenes_del_mismo_carrito_comparten_pack_envio_y_pago():
    r = S.validar_operaciones(["2000020146036038", "2000020146032392", "2000020146034094"], _ml_carrito, "2000016591547999")
    assert r["mismo_pack"] is True and r["mismos_pagos"] is True and r["mismo_envio"] is True
    assert len(r["pack_esperado"]["coincide"]) == 3 and r["operacion_mp"]["es_pack"] is True and r["operacion_mp"]["es_id_de_pago"] is False


def test_orden_que_ml_no_reconoce_queda_sin_confirmar_y_el_pack_distinto_se_detecta():
    def ml(url, cuenta):
        n = url.rsplit("/", 1)[1]
        if n == "2000020146194220" and cuenta == "MT":
            return {"id": int(n), "status": "paid", "pack_id": 2000016591547521, "payments": [{"id": 5551234}]}
        if n == "2000020146194221" and cuenta == "MT":
            return {"id": int(n), "status": "paid", "pack_id": 2000016591540000, "payments": [{"id": 5551235}]}
        raise RuntimeError("404")
    r = S.validar_operaciones(["2000020146194220", "2000020146194221", "2000020146190000"], ml, "2000016591547521")
    assert [f["reconocida"] for f in r["filas"]] == [True, True, False]
    assert r["mismo_pack"] is False and r["mismos_pagos"] is False
    assert r["pack_esperado"]["coincide"] == ["2000020146194220"]


def test_campo_que_falla_se_aisla_y_los_demas_se_informan_con_su_valor():
    """ownerDisplayId da error interno en la fila 0: se informa el error de ESE campo y el resto sigue con su valor."""
    class Parcial(FakeEcom):
        pass
    def f(c, q, v):
        if "__type(" in q:
            return c.graphql(q, v), []
        d = c.graphql(q, v)
        if "ownerDisplayId" in q:
            d["orders"]["find"]["data"][0]["ownerDisplayId"] = None
            return d, [{"message": "Internal server error", "path": ["orders", "find", "data", 0, "ownerDisplayId"]}]
        d["orders"]["find"]["data"][0]["ownerDisplayId"] = "2000020146194220"
        return d, []
    import ecom_sonda
    orig = ecom_sonda._gql_parcial
    ecom_sonda._gql_parcial = f
    try:
        r = S.sondear(Parcial(), "1309999", date(2026, 12, 10), _ml)
    finally:
        ecom_sonda._gql_parcial = orig
    assert r["campos"]["Order.ownerDisplayId"]["estado"] == "error" and "Internal" in r["campos"]["Order.ownerDisplayId"]["error"]
    assert r["campos"]["Order.owner"] == {"estado": "ok", "valor": "MlShipping"}
    assert r["campos"]["ownerData[ChChannelOrder].chAccountId"]["estado"] == "ok"
    assert r["alternativas"] and "exportacion_en_ecom" in r


def test_otras_fechas_dice_por_orden_si_el_campo_falla():
    r = S.probar_otras_fechas(FakeEcom(), [date(2026, 12, 9)], S.introspeccionar(FakeEcom()))
    assert r and r[0]["orden"] == "1309999" and "Order.ownerDisplayId" in r[0]["campos"]


def test_mp_devuelve_solo_codigo_y_nombres_de_campos():
    def mp(url, cuenta):
        assert url.startswith("https://api.mercadopago.com/v1/payments/")
        return (200, ["id", "order", "status"], {"status": "approved", "money_release_date": "2026-12-20T10:00:00.000-04:00"}) if cuenta == "MT" else (404, ["error", "message"])
    r = S.probar_mp([("193565583327", "payments[0].ownerId"), ("193565583327", "otra"), ("abc", "x")], mp)
    assert len(r) == 1 and r[0]["cuentas"]["MT"]["claves"]["status"] == "approved" and r[0]["cuentas"]["MT"]["campos"] == ["id", "order", "status"] and r[0]["cuentas"]["IT"]["codigo"] == 404
