from datetime import date

from rentabilidad import envios_ecom as E


def test_ids_de_ml_de_ownerdata_mlshipping_y_mlorder():
    assert E._ids({"id": "e1", "ownerData": {"id": "777", "mlOrderId": "555", "packId": "9"}}) == {"envio": "777", "orden_ml": "555", "pack": "9", "ecom_id": "e1"}
    assert E._ids({"id": "e2", "ownerData": {"id": "555", "mlShippingId": "777", "packId": None}}) == {"envio": "777", "orden_ml": "555", "pack": None, "ecom_id": "e2"}
    assert E._ids({"id": "e3", "ownerData": None})["envio"] is None


def test_envios_de_ordenes_pagina_por_dia_y_reintenta_con_el_huso():
    pedidas = {"A": date(2026, 9, 3), "B": date(2026, 9, 4)}
    visto = []

    def pagina(cliente, tab, dia, pg, seleccion):
        visto.append((tab, dia, pg))
        datos = {(date(2026, 9, 3), "closed", 1): [{"id": "ea", "customOrderId": "A", "ownerData": {"id": "10", "mlOrderId": "1"}}],
                 (date(2026, 9, 5), "active", 1): [{"id": "eb", "customOrderId": "B", "ownerData": {"id": "20", "mlOrderId": "2"}}]}         # B aparece el día siguiente (huso horario)
        return datos.get((dia, tab, pg), [])
    r = E.envios_de_ordenes(None, pedidas, pagina)
    assert r["A"]["envio"] == "10" and r["B"]["envio"] == "20"


def test_flex_de_ordenes_usa_el_filtro_de_ecom():
    pedidas = {"M1": date(2026, 9, 3), "M2": date(2026, 9, 4), "M3": date(2026, 9, 5)}
    pagina = lambda cli, tab, dia, pg, sel: {(date(2026, 9, 3), "closed", 1): [{"id": "e1", "customOrderId": "M1"}], (date(2026, 9, 4), "closed", 1): [{"id": "e2", "customOrderId": "M2"}]}.get((dia, tab, pg), [])
    r = E.flex_de_ordenes(None, pedidas, pagina, ids_flex_fn=lambda d, h: {"e1"})
    assert r["M1"] == {"ecom_id": "e1", "flex": True} and r["M2"]["flex"] is False and r["M3"] == {"ecom_id": None, "flex": None}
