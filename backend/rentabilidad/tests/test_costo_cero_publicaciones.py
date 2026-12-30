"""Costo 0 por publicación: mapeo manual con prioridad, informe agrupado, diagnóstico, respaldo en la ingesta."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from rentabilidad import correccion_costo_cero as C
from rentabilidad import costo_cero_publicaciones as CP
from rentabilidad import ingesta_ecom_api as I
from rentabilidad.costos_ecom import CatalogoCostos
from rentabilidad.models import CorreccionCostoCero, PublicacionSku, VentaEcom

D = Decimal
PERM = "https://articulo.mercadolibre.com.ar/MLA-111222333-plancha-de-pelo-profesional-_JM"


def _cat():
    return CatalogoCostos(costos={"SIMPLE": D(7), "OTRO": D(9), "MAD-A1": D(10), "MAD-A2": D(10), "MAD-B1": D(10), "MAD-B2": D(12)}, sin_costo={"SINCOSTO"},
                          hijas={"MAD-A": ["MAD-A1", "MAD-A2"], "MAD-B": ["MAD-B1", "MAD-B2"]})


def _v(o, sku="", item="MLA111222333", unidades=2, costo=0, dia=date(2026, 12, 10), usuario="GLOBALELECTRONICSGROUP", **kw):
    base = dict(periodo="2026-12", numero_orden=o, skus_vendidos=sku, fecha_creacion_venta=dia, costo_sin_iva=D(costo), comision_venta=D(1000), costo_envio=D(0), precio_final=D(121000),
                precio_sin_iva=D(100000), tc=D(1500), unidades=unidades, item_ml=item, permalink_ml=PERM if item else None, canal_de_venta="Mercadolibre", usuario_integracion=usuario, origen_comision="API")
    base.update(kw)
    return VentaEcom(**base)


@pytest.fixture()
def datos(db_session):
    db_session.add_all([
        _v("1"), _v("2", dia=date(2026, 12, 12), usuario="GLOBALELECTRONICSARG"), _v("3", unidades=None),                            # publicación A, vacía, sin SKU previo único
        _v("P1", "SIMPLE", costo=14, neto=D(1), rentabilidad=D(1)), _v("P2", "OTRO", costo=18, neto=D(1), rentabilidad=D(1)),    # A se vendió antes con 2 SKU distintos
        _v("4", item="MLA999000111", dia=date(2026, 12, 3)),                                                                           # publicación B, sin mapeo
    ])
    db_session.commit()
    return db_session


def _plan(db, mapeo=None):
    if mapeo:
        for item, sku in mapeo.items():
            db.add(PublicacionSku(item_ml=item, variacion_id="", sku=sku))
        db.commit()
    return C.simular(db, _cat(), None, D(0))


def test_sin_mapeo_quedan_a_mano_y_el_informe_agrupa_por_publicacion(datos):
    r = _plan(datos)
    assert r["resumen"]["se_corrigen"] == 0 and r["resumen"]["quedan_a_mano"] == 4 and r["resumen"]["publicaciones_a_mano"] == 2
    g = {x["item_ml"]: x for x in r["por_publicacion"]}
    a = g["MLA111222333"]
    assert a["cantidad_ordenes"] == 3 and a["fecha_desde"] == "2026-12-10" and a["fecha_hasta"] == "2026-12-12" and a["cuentas"] == ["IT", "MT"] and a["canales"] == ["Mercadolibre"]
    assert a["importe_iva"] == 363000.0 and a["titulo_aprox"] == "plancha de pelo profesional" and a["mapeo_actual"] is None
    assert {(x["sku"], x["costo_usd"], x["ordenes"]) for x in a["skus_previos"]} == {("SIMPLE", 7.0, 1), ("OTRO", 9.0, 1)}
    assert [o["orden"] for o in a["ordenes"]] == ["1", "3", "2"] and r["por_publicacion"][0]["item_ml"] == "MLA111222333"      # ordenado por importe
    assert g["MLA999000111"]["skus_previos"] == [] and "POR PUBLICACIÓN" in r["informe"]
    assert [x["numero_orden"] for x in r["sin_cantidad_guardada"]] == ["3"]


def test_mapeo_manual_corrige_todas_las_ordenes_del_grupo_con_prioridad(datos):
    r = _plan(datos, {"MLA111222333": "SIMPLE"})
    corr = {p["numero_orden"]: p for p in r["corregir"]}
    assert set(corr) == {"1", "2"} and corr["1"]["costo_nuevo"] == 14.0 and corr["1"]["regla"] == "mapeo_publicacion" and "mapeo manual" in corr["1"]["fuente_sku"]
    mano = {p["numero_orden"]: p for p in r["a_mano"]}
    assert "cantidad" in mano["3"]["motivo"] and "4" in mano                                                                         # sin cantidad no se toca; la otra publicación sigue a mano


def test_mapeo_con_sku_sin_costo_o_madre_con_costos_distintos_no_corrige(datos):
    for sku in ("SINCOSTO", "MAD-B", "NOEXISTE"):
        datos.query(PublicacionSku).delete()
        datos.commit()
        r = _plan(datos, {"MLA111222333": sku})
        assert r["resumen"]["se_corrigen"] == 0
        assert all("mapeo manual" in p["motivo"] for p in r["a_mano"] if p["numero_orden"] in ("1", "2"))
    datos.query(PublicacionSku).delete()
    datos.commit()
    assert {p["numero_orden"] for p in _plan(datos, {"MLA111222333": "MAD-A"})["corregir"]} == {"1", "2"}                            # madre con variantes de igual costo


def test_simulacion_no_escribe_y_aplicar_con_mapeo_audita_y_no_repite(datos):
    plan = _plan(datos, {"MLA111222333": "SIMPLE"})
    assert datos.query(CorreccionCostoCero).count() == 0
    lote = C.preparar_lote(datos, plan["corregir"])
    datos.commit()

    @contextmanager
    def f():
        yield datos
    assert C.aplicar_tanda(f, None, lote, 10, lambda db: D(0))["procesadas"] == 2
    v = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    assert v.costo_sin_iva == D(14) and v.neto is not None and v.rentabilidad is not None
    a = datos.query(CorreccionCostoCero).filter_by(numero_orden="1").one()
    assert a.estado == "completa" and a.regla == "mapeo_publicacion" and a.valores_erp_viejos["costo_sin_iva"] is not None
    assert C.aplicar_tanda(f, None, lote, 10, lambda db: D(0))["procesadas"] == 0
    assert "1" not in {p["numero_orden"] for p in C.simular(datos, _cat(), None, D(0))["corregir"]}


def test_secciones_aparte_sin_cantidad_y_solo_en_el_sheet(datos):
    filas = {"777": [{"fila": 5, "costo": D(0), "rentabilidad": None, "neto": None, "sku": "X", "fecha": "01/12/2026"}]}
    r = C.simular(datos, _cat(), filas, D(0))
    assert [x["numero_orden"] for x in r["solo_en_el_sheet"]] == ["777"] and [x["numero_orden"] for x in r["sin_cantidad_guardada"]] == ["3"]
    assert "EN EL SHEET Y NO EN EL ERP (1)" in r["informe"] and "SIN CANTIDAD GUARDADA (1)" in r["informe"]


# ── ingesta ──
def _orden(cost, sku="", item="MLA111222333", variant=True, qty=2):
    linea = {"quantity": qty, "subtotal": 100, "subtotalSinImpuestos": 82, "listing": {"owner": "MlItem", "ownerId": item, "ownerData": {"permalink": PERM}}}
    linea["variant"] = {"sku": sku, "cost": cost, "product": {"sku": None}} if variant else None
    return {"id": "9", "customOrderId": "1", "created": "2026-12-01 10:00:00", "owner": next(iter(I._OWNERS_MERCADOLIBRE)), "paymentStatus": "x", "shipping": {"listCost": 0, "cost": 0}, "payments": [], "orderLists": [linea]}


def test_ingesta_usa_el_mapeo_solo_cuando_la_linea_no_trae_costo():
    resp = {"MLA111222333": ("SIMPLE", D(7))}
    for variant in (False, True):                                                                     # sin variante vinculada / variante sin costo
        f = I._fila_desde_orden(_orden(0 if variant else None, variant=variant), D(1500), {}, {}, frozenset(), respaldo_costo=resp)
        assert f.costo_sin_iva == D(14) and f.incidencia is None and f.skus_vendidos == "SIMPLE" and f.unidades == 2
    sin = I._fila_desde_orden(_orden(0, variant=True), D(1500), {}, {}, frozenset(), respaldo_costo=None)
    assert sin.incidencia == "COSTO_NO_RESUELTO" and sin.costo_sin_iva == 0
    propio = I._fila_desde_orden(_orden(20, sku="A", variant=True), D(1500), {}, {}, frozenset(), respaldo_costo=resp)
    assert propio.costo_sin_iva == D(40) and propio.skus_vendidos == "A"                              # el costo propio manda; el mapeo es respaldo
    otra = I._fila_desde_orden(_orden(0, item="MLA5", variant=True), D(1500), {}, {}, frozenset(), respaldo_costo=resp)
    assert otra.incidencia == "COSTO_NO_RESUELTO"


def test_respaldo_solo_incluye_skus_con_costo_positivo(db_session):
    for item, sku in (("MLA1000001", "SIMPLE"), ("MLA1000002", "SINCOSTO"), ("MLA1000003", "MAD-B"), ("MLA1000004", "MAD-A")):
        db_session.add(PublicacionSku(item_ml=item, variacion_id="", sku=sku))
    db_session.commit()
    assert CP.cargar_fallback_costo(db_session, _cat()) == {"MLA1000001": ("SIMPLE", D(7)), "MLA1000004": ("MAD-A", D(10))}


def test_adapter_toma_el_respaldo_inyectado(monkeypatch):
    visto = {}
    monkeypatch.setattr(I, "_fila_desde_orden", lambda orden, tc, canales, estados, full, flex=None, reglas=None, respaldo=None: visto.setdefault("r", respaldo) or (_ for _ in ()).throw(RuntimeError("x")))
    a = I.EcomApiAdapter(cliente=object(), respaldo_fn=lambda: {"MLA1": ("S", D(1))})
    assert a._respaldo_costo() == {"MLA1": ("S", D(1))}


# ── endpoints del mapeo ──
def test_endpoints_del_mapeo(db_session, monkeypatch):
    @contextmanager
    def ses():
        yield db_session
    monkeypatch.setattr(CP, "sesion", ses)
    import rentabilidad.costos_ecom as CE
    monkeypatch.setattr(CE, "leer_snapshot", lambda f=None: (_cat(), {}))
    with pytest.raises(HTTPException) as e:
        CP.ep_guardar({"item_ml": "XYZ", "sku": "SIMPLE"})
    assert e.value.status_code == 422
    r = CP.ep_guardar({"item_ml": "mla111222333", "sku": "SIMPLE", "nota": "plancha"})
    assert r["costo_usd"] == 7.0 and r["aviso"] is None
    r2 = CP.ep_guardar({"item_ml": "MLA111222333", "sku": "SINCOSTO"})                                  # actualiza, no duplica
    assert r2["id"] == r["id"] and r2["costo_usd"] is None and "no corrige nada" in r2["aviso"]
    lista = CP.ep_listar()["mapeo"]
    assert len(lista) == 1 and lista[0]["sku"] == "SINCOSTO" and lista[0]["aviso"]
    CP.ep_borrar(r["id"])
    assert CP.ep_listar()["mapeo"] == []


# ── diagnóstico ──
def test_titulo_de_permalink():
    assert CP.titulo_de_permalink(PERM) == "plancha de pelo profesional" and CP.titulo_de_permalink(None) == ""


def test_concluir_por_que_llega_vacio():
    sin_variante = CP.concluir("", [{"variant": None}], {})
    assert any("NO está vinculada" in x for x in sin_variante)
    sin_sku = CP.concluir("", [{"variant": {"sku": "", "product": {"sku": None}}}], {})
    assert any("sin SKU" in x for x in sin_sku)
    en_ml = CP.concluir("", [{"variant": None}], {"orden_ml": {"items": [{"sku": "ABC"}]}, "publicacion": {"variantes": []}})
    assert any("ML SÍ tiene el SKU en la orden (ABC" in x for x in en_ml)
    var = CP.concluir("", [{"variant": None}], {"publicacion": {"sku_publicacion": None, "variantes": [{"sku": "A"}, {"sku": "B"}]}})
    assert any("2 SKU distintos" in x for x in var) and any("GET /items" in x for x in var)
    perdido = CP.concluir("", [{"variant": {"sku": "Z", "product": {}}}], {})
    assert any("lo perdió al ingerir" in x for x in perdido)
    assert any("tampoco tiene SKU" in x for x in CP.concluir("", [{"variant": None}], {"orden_ml": {"items": [{"sku": None}]}}))


def test_leer_ml_solo_hace_gets():
    llamadas = []

    def ml_get(url, cuenta):
        llamadas.append(url)
        if "/orders/" in url:
            return {"order_items": [{"quantity": 2, "item": {"id": "MLA1", "title": "Plancha", "variation_id": 55, "seller_sku": "SIMPLE", "variation_attributes": []}}]}
        return {"title": "Plancha", "variations": [{"id": 55, "seller_custom_field": "SIMPLE", "attribute_combinations": [{"name": "Color", "value_name": "Rojo"}]}]}
    r = CP.leer_ml(ml_get, "IT", "2000001", "MLA1")
    assert r["orden_ml"]["items"][0]["sku"] == "SIMPLE" and r["publicacion"]["variantes"][0]["sku"] == "SIMPLE" and r["publicacion"]["variantes"][0]["atributos"] == ["Color: Rojo"]
    assert all(u.startswith("https://api.mercadolibre.com/") for u in llamadas)


def test_diagnostico_de_una_orden_de_la_publicacion(datos, monkeypatch):
    orden = {"customOrderId": "1", "ownerData": {"ownerId": "2000001"}, "orderLists": [{"quantity": 2, "variant": None, "listing": {"ownerId": "MLA111222333"}}]}
    monkeypatch.setattr(CP, "_linea_ecom", lambda cliente, numero, dia: orden)
    monkeypatch.setattr(CP, "_campos_del_item_en_ecom", lambda cliente: ["quantity", "subtotal"])
    r = CP.diagnosticar_publicacion(datos, "MLA111222333", object(), lambda url, cuenta: {"order_items": [{"item": {"id": "MLA111222333", "seller_sku": "SIMPLE"}}]} if "/orders/" in url else {"title": "x"})
    assert r["orden_muestra"] == "1" and r["ecom"]["lineas"][0]["variant"] is None and r["campos_que_ecom_ofrece_en_la_linea"] == ["quantity", "subtotal"]
    assert any("NO está vinculada" in x for x in r["conclusion"]) and any("SÍ tiene el SKU" in x for x in r["conclusion"])
    assert CP.diagnosticar_publicacion(datos, "MLA0000000", object(), None)["error"]


# ── unidades leídas de Ecom (solo lectura) ──
def _datos_sin_unidades(db):
    db.add_all([_v("3", unidades=None), _v("C1", unidades=None, item="MLA1"), _v("C2", unidades=None, item="MLA3")])
    db.add_all([PublicacionSku(item_ml="MLA111222333", variacion_id="", sku="SIMPLE"), PublicacionSku(item_ml="MLA1", variacion_id="", sku="SIMPLE"), PublicacionSku(item_ml="MLA2", variacion_id="", sku="OTRO")])
    db.commit()


LINEAS = {"3": [{"cantidad": 3, "sku": None, "item_ml": "MLA111222333"}],
          "C1": [{"cantidad": 2, "sku": None, "item_ml": "MLA1"}, {"cantidad": 1, "sku": None, "item_ml": "MLA2"}],          # carrito con las dos publicaciones mapeadas
          "C2": [{"cantidad": 1, "sku": None, "item_ml": "MLA3"}, {"cantidad": 1, "sku": "OTRO", "item_ml": "MLA4"}]}         # carrito con una línea sin SKU ni mapeo


def test_unidades_de_ecom_corrigen_la_unitaria_y_el_carrito_resuelto_y_dejan_a_mano_el_dudoso(db_session):
    _datos_sin_unidades(db_session)
    r = C.simular(db_session, _cat(), None, D(0), LINEAS)
    p = {x["numero_orden"]: x for x in r["corregir"]}
    assert p["3"]["unidades"] == 3 and p["3"]["costo_nuevo"] == 21.0 and p["3"]["unidades_de_ecom"] and p["3"]["regla"] == "mapeo_publicacion"
    assert p["C1"]["costo_nuevo"] == 2 * 7 + 1 * 9 and p["C1"]["regla"] == "carrito_por_linea" and len(p["C1"]["lineas"]) == 2
    m = {x["numero_orden"]: x for x in r["a_mano"]}
    assert "C2" in m and "MLA3" in m["C2"]["motivo"] and "sin SKU ni mapeo" in m["C2"]["motivo"]
    sin = C.simular(db_session, _cat(), None, D(0))                                  # sin leer Ecom: queda como antes
    assert not [x for x in sin["corregir"] if x["numero_orden"] == "3"] and "3" in {x["numero_orden"] for x in sin["sin_cantidad_guardada"]}


def test_aplicar_guarda_las_unidades_en_el_erp_con_auditoria(db_session):
    _datos_sin_unidades(db_session)
    plan = C.simular(db_session, _cat(), None, D(0), LINEAS)
    lote = C.preparar_lote(db_session, plan["corregir"])
    db_session.commit()

    @contextmanager
    def f():
        yield db_session
    C.aplicar_tanda(f, None, lote, 10, lambda db: D(0))
    v = db_session.query(VentaEcom).filter_by(numero_orden="3").one()
    assert v.unidades == 3 and v.costo_sin_iva == D(21) and db_session.query(VentaEcom).filter_by(numero_orden="C1").one().unidades == 3
    a = db_session.query(CorreccionCostoCero).filter_by(numero_orden="3").one()
    assert a.estado == "completa" and a.valores_erp_viejos["unidades"] is None and a.valores_erp_viejos["costo_sin_iva"] is not None


def test_lineas_de_ordenes_pagina_por_dia_y_reintenta_con_el_huso():
    from rentabilidad.unidades_ecom import lineas_de_ordenes
    llamadas = []

    def pagina(cliente, tab, dia, pg, sel):
        llamadas.append((tab, str(dia), pg))
        if tab == "closed" and pg == 1 and str(dia) == "2026-12-10":
            return [{"customOrderId": "A", "orderLists": [{"quantity": 2, "variant": {"sku": "S"}, "listing": {"ownerId": "MLA1"}}]}]
        if tab == "closed" and pg == 1 and str(dia) == "2026-12-11":
            return [{"customOrderId": "B", "orderLists": [{"quantity": "4", "variant": None, "listing": {"ownerId": "MLA2"}}]}]
        return []
    r = lineas_de_ordenes(None, {"A": date(2026, 12, 10), "B": date(2026, 12, 10), "Z": date(2026, 12, 10)}, pagina)
    assert r["A"] == [{"cantidad": 2, "sku": "S", "item_ml": "MLA1"}] and r["B"][0]["cantidad"] == 4 and "Z" not in r


def test_costo_manual_por_orden_tiene_prioridad_corrige_con_el_total_y_se_gestiona_por_endpoints(db_session, monkeypatch):
    """Combo 1459397: el costo cargado a mano (total USD) corrige la orden aunque no haya SKU, mapeo ni unidades, y se aplica con el Simular/Aplicar de costo 0."""
    from rentabilidad.models import CostoManualOrden

    @contextmanager
    def ses():
        yield db_session
    monkeypatch.setattr(CP, "sesion", ses)
    db_session.add_all([_v("1459397", "", item=None, unidades=None), _v("5", "SIMPLE", item="MLA5", unidades=1)])
    db_session.commit()
    sin = C.simular(db_session, _cat(), None, D(0))
    assert next(p for p in sin["a_mano"] if p["numero_orden"] == "1459397")                              # sin costo manual: queda a mano
    r = CP.ep_costo_manual_guardar({"numero_orden": "1459397", "costo_usd": "32,55", "nota": "KL116COMBOGAMERRGB 8,34 + MONI-OFFICE-21.5IFHD 24,21"})
    assert r["costo_usd"] == 32.55 and r["aviso"] is None
    res = C.simular(db_session, _cat(), None, D(0))
    p = next(x for x in res["corregir"] if x["numero_orden"] == "1459397")
    assert p["regla"] == "costo_manual_orden" and p["costo_nuevo"] == 32.55 and p["costo_manual"] is True and "KL116COMBOGAMERRGB" in p["motivo"] and p["rentabilidad_nueva"] is not None
    assert "1459397" not in {x["numero_orden"] for x in res["a_mano"]}
    lista = CP.ep_costo_manual_listar()["costos"]
    assert lista[0]["numero_orden"] == "1459397" and lista[0]["costo_en_erp"] == 0.0 and lista[0]["en_erp"] is True
    with pytest.raises(HTTPException) as e:
        CP.ep_costo_manual_guardar({"numero_orden": "1", "costo_usd": "0"})
    assert e.value.status_code == 422
    CP.ep_costo_manual_borrar("1459397")
    assert db_session.query(CostoManualOrden).count() == 0
