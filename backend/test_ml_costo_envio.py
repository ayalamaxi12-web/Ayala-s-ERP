"""Costo Envio ↔ pagos de envío de MP ↔ costo real de ML: sin red, solo lectura."""
import inspect
from datetime import date, datetime, timezone

import pytest

import ml_costo_envio as C
import mp_acreditacion as MA
from test_mp_acreditacion import CAB, FakeHoja, cliente, mp_de

HOY = date(2026, 12, 21)
IT, MT = "GLOBALELECTRONICSGROUP", "GLOBALELECTRONICSARG"
COLS = CAB + ["Costo Envio", "Precio Final"] + MA.COLUMNAS_MP          # Numero Orden, Canal, Usuario, Fecha, Comision, Costo Envio, Precio Final, 8 de acreditación


def fila(orden, usuario=IT, costo=6291, fecha="15/12/2026", ids="", estado="Acreditado", precio=100000):
    return [orden, "Mercadolibre", usuario, fecha, "1", costo, precio, ids, estado, "", "", "", "", "", ""]


class Ecom2:
    """orders.find con shipping{listCost cost shippingTag} y payments{ownerId transactionAmount}."""
    def __init__(self, ordenes):
        self.ordenes, self.consultas = ordenes, []

    def graphql(self, q, v=None):
        self.consultas.append(q)
        data = [{"id": str(i), "customOrderId": o, "shipping": {"listCost": e["list"], "cost": e["cost"], "shippingTag": None}, "payments": [{"ownerId": p, "transactionAmount": m} for p, m in e["pagos"]]}
                for i, (o, e) in enumerate(self.ordenes.items(), 1)]
        return {"orders": {"find": {"pageInfo": {"page": v["page"], "pageCount": 1}, "data": data if v["tab"] == "closed" and v["page"] == 1 else []}}}


def mp_pago(bruto, desc="Venta", order_id=111, neto=None, **kw):
    return {"status": "approved", "transaction_amount": bruto, "description": desc, "operation_type": "regular_payment", "order": {"id": order_id, "type": "mercadolibre"}, "collector_id": 1,
            "transaction_details": {"net_received_amount": neto if neto is not None else bruto}, **kw}


def test_numeros_de_celda_en_formatos_del_sheet():
    assert C.num_es(6291) == 6291.0 and C.num_es("6.291") == 6291.0 and C.num_es("$ 6.291,50") == 6291.5 and C.num_es("8091") == 8091.0 and C.num_es("") is None and C.num_es("x") is None


def test_poblacion_por_cuenta_y_valor_y_escalera():
    h = FakeHoja([fila("1", IT, 8091), fila("2", IT, 8091, estado=""), fila("3", MT, 6291), fila("4", MT, 4491), fila("5", MT, 0), fila("6", "MERCADOECOMSA", 6291), fila("7", IT, 1234.5)], COLS)
    p = C.poblacion(C.leer_ventas(h))
    assert p["por_cuenta"]["IT"]["valores"]["8091"] == {"filas": 2, "con_acreditacion": 1, "sin_acreditacion": 1}
    assert p["por_cuenta"]["MT"]["con_costo_envio"] == 2 and p["por_cuenta"]["otra/no vinculada"]["ventas_ml"] == 1
    assert p["escalera_4491_6291_8091"]["filas"] == 5 and p["escalera_4491_6291_8091"]["por_valor"] == {"4491": 1, "6291": 2, "8091": 2}
    assert p["escalera_4491_6291_8091"]["suma_costo_envio_con_iva"] == 8091 * 2 + 6291 * 2 + 4491


def test_la_muestra_reparte_entre_cuenta_y_valor_y_aparte_los_ceros():
    h = FakeHoja([fila(str(i), IT if i % 2 else MT, 8091 if i % 3 else 6291, ids="9") for i in range(1, 31)] + [fila("c1", IT, 0, ids="9"), fila("c2", MT, 0, ids="9")], COLS)
    con, z = C.elegir_muestra(C.leer_ventas(h), 8, 2, date(2026, 12, 1))
    assert len(con) == 8 and {(f["cuenta"], f["costo"]) for f in con} >= {("IT", 8091.0), ("MT", 6291.0)} and sorted(f["orden"] for f in z) == ["c1", "c2"]


def _armar():
    h = FakeHoja([fila("1", MT, 6291, ids="11"), fila("2", MT, 6291, ids="21"), fila("3", IT, 8091, ids="31"), fila("4", IT, 8091, ids="41"), fila("5", MT, 0, ids="51"), fila("6", MT, 0, ids="61")], COLS)
    ecom = Ecom2({"1": {"list": 6291, "cost": 0, "pagos": [("11", 5000), ("12", 6291)]}, "2": {"list": 6291, "cost": 0, "pagos": [("21", 5000)]},
                  "3": {"list": 8091, "cost": 0, "pagos": [("31", 90000), ("32", 8091)]}, "4": {"list": 8091, "cost": 0, "pagos": [("41", 70000), ("42", 7000)]},
                  "5": {"list": 0, "cost": 0, "pagos": [("51", 80000), ("52", 1507.57)]}, "6": {"list": 0, "cost": 0, "pagos": [("61", 80000)]}})
    envio = lambda b: mp_pago(b, "marketplace_shipment", order_id=48724545420)  # noqa: E731
    get = mp_de({("11", "MT"): (200, mp_pago(5000)), ("12", "MT"): (200, envio(6291.0)), ("21", "MT"): (200, mp_pago(5000)),
                 ("31", "IT"): (200, mp_pago(90000)), ("32", "IT"): (200, envio(8091.0)), ("41", "IT"): (200, mp_pago(70000)), ("42", "IT"): (200, envio(7000.0)),
                 ("51", "MT"): (200, mp_pago(80000)), ("52", "MT"): (200, envio(1507.57)), ("61", "MT"): (200, mp_pago(80000))})
    return h, ecom, get


def test_cruce_por_cuenta_y_valor_coincide_sin_pago_otro_monto_y_al_reves():
    h, ecom, get = _armar()
    r = C.cruce(C.leer_ventas(h), ecom, cliente(get), muestra=10, ceros=5, desde=date(2026, 12, 1), hoy=HOY)
    mt = r["por_cuenta_y_valor"]["MT"]["6291"]
    assert (mt["examinadas"], mt["con_pago_de_envio"], mt["coincide_monto"], mt["sin_pago_de_envio"]) == (2, 1, 1, 1)
    it = r["por_cuenta_y_valor"]["IT"]["8091"]
    assert (it["examinadas"], it["coincide_monto"], it["pago_de_envio_de_otro_monto"]) == (2, 1, 1)
    assert r["costo_envio_cero"]["examinadas"] == 2 and r["costo_envio_cero"]["con_pago_de_envio"] == 1 and r["costo_envio_cero"]["sin_pago_de_envio"] == 1       # «al revés»
    assert {k: v for k, v in r["resumen_muestra"].items() if k not in ("sin_dato_por_motivo", "descartes", "ecom")} == {"examinadas": 4, "con_pago_de_envio": 3, "coincide_monto": 2, "pago_de_envio_de_otro_monto": 1, "sin_pago_de_envio": 1, "sin_dato": 0}
    assert r["listcost_y_cost_de_ecom_por_valor"]["6291"] == {"listCost=6291.0 cost=0.0": 2} and r["descripciones_de_los_pagos_vistos"]["marketplace_shipment"] == 4
    assert r["propuesta"]["estado"].startswith("solo propuesta") and r["poblacion"]["escalera_4491_6291_8091"]["filas"] == 4
    assert h.ws.escrituras == [] and h.ws.encabezados_escritos == []


def test_los_pagos_chicos_que_no_son_envio_se_listan():
    h, ecom, _ = _armar()
    get = mp_de({("11", "MT"): (200, mp_pago(5000)), ("12", "MT"): (200, mp_pago(699.0, "Bonificación", order_id=1))})
    r = C.cruce(C.leer_ventas(FakeHoja([fila("1", MT, 6291, ids="11")], COLS)), Ecom2({"1": {"list": 6291, "cost": 0, "pagos": [("11", 5000), ("12", 699)]}}), cliente(get), muestra=5, ceros=0,
                desde=date(2026, 12, 1), hoy=HOY)
    assert [c["bruto"] for c in r["pagos_chicos_que_no_son_envio"]] == [699.0] and r["por_cuenta_y_valor"]["MT"]["6291"]["sin_pago_de_envio"] == 1


def test_tope_de_consultas_corta_y_lo_informa():
    h, ecom, get = _armar()
    r = C.cruce(C.leer_ventas(h), ecom, cliente(get, tope=3), muestra=10, ceros=5, desde=date(2026, 12, 1), hoy=HOY)
    assert r["corte"] and "tope de 3 consultas" in r["corte"] and r["llamadas_mp"] <= 3 + 1


def test_detalle_de_orden_compara_sheet_listcost_y_costo_real_de_ml():
    h = FakeHoja([fila("1458151", MT, 6291, ids="900", precio=384488.80)], COLS)
    ecom = Ecom2({"1458151": {"list": 6990, "cost": 699, "pagos": [("900", 384488.80)]}})
    get = mp_de({("900", "MT"): (200, mp_pago(384488.80, order_id=2000019979108442, neto=282964.52))})
    llamadas = []

    def ml(url, cuenta):
        llamadas.append(url)
        if url.endswith("/costs"):
            return {"gross_amount": 6990, "receiver": {"cost": 0}, "senders": [{"cost": 0, "compensation": 699, "discounts": [{"type": "loyal", "rate": 0.1, "promoted_amount": 699}]}]}
        if "/shipments/" in url:
            return {"logistic_type": "cross_docking", "shipping_option": {"list_cost": 6990, "cost": 0, "name": "Prioritario a domicilio"}, "status": "delivered"}
        return {"shipping": {"id": 48724545420}, "pack_id": None}
    r = C.detalle_orden(C.leer_ventas(h), ["1458151", "999"], ecom, cliente(get), ml)
    o = r["ordenes"][0]
    assert o["costo_envio_en_el_sheet"] == 6291 and o["ecom"]["listCost"] == 6990 and o["ecom"]["listCost_menos_cost"] == 6291 and o["pagos_de_envio"] == []
    assert o["ml"]["shipment_id"] == 48724545420 and o["comparacion"]["costo_real_al_vendedor_ml"] == 0 and o["comparacion"]["bonificacion_ml"] == 699
    assert o["comparacion"]["el_sheet_coincide_con_el_costo_real_de_ml"] is False and o["comparacion"]["gross_amount_ml"] == 6990
    assert r["ordenes"][1]["aviso"] and len(llamadas) == 3 and all("api.mercadolibre.com" in u for u in llamadas)


def test_detalle_de_orden_de_cuenta_no_vinculada_no_consulta_ml_ni_mp():
    h = FakeHoja([fila("1", "MERCADOECOMSA", 6291)], COLS)
    g = mp_de({})
    r = C.detalle_orden(C.leer_ventas(h), ["1"], Ecom2({"1": {"list": 1, "cost": 0, "pagos": [("5", 1)]}}), cliente(g), lambda u, c: pytest.fail("no debe llamar a ML"))
    assert "no vinculada" in r["ordenes"][0]["aviso"] and g.llamadas == []


def test_solo_lectura_y_solo_administrador():
    src = inspect.getsource(C)
    assert src.count("ml_consulta._admin(request)") == 3 and "X-ERP-Key" not in src and "x-erp-key" not in src.lower()
    for prohibido in (".batch_update(", ".update(", ".append_row", ".append_rows", "requests.post", "requests.put", "requests.delete", "requests.patch", "add_rows", ".clear("):
        assert prohibido not in src.replace("_estado.update(", "").replace("out.update(", ""), prohibido
    assert "access_token" not in src and "refresh_token" not in src


def test_la_corrida_en_segundo_plano_deja_el_resultado_y_no_escribe(monkeypatch):
    monkeypatch.setattr(C, "_estado", {"corriendo": False, "inicio": None, "log": [], "resultado": None, "error": None})
    h, ecom, get = _armar()
    C.lanzar(10, 5, date(2026, 12, 1), hoja_fn=lambda: h, ecom_fn=lambda: ecom, mp_get=get, sincrono=True)
    e = C.estado()
    assert e["corriendo"] is False and e["error"] is None and e["resultado"]["resumen_muestra"]["examinadas"] == 4 and h.ws.escrituras == []


def test_la_pantalla_trae_los_botones_de_costo_de_envio():
    import os
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()
    assert "/ml-costo-envio/orden" in extraer_funcion(src, "cenvOrden") and "/ml-costo-envio/cruce" in extraer_funcion(src, "cenvCruce") and "/ml-costo-envio/estado" in extraer_funcion(src, "cenvEstado")


class FakeHojaSerial(FakeHoja):
    """Como el Sheet real leído sin formato: la fecha llega como número de serie y no como texto."""
    def __init__(self, filas, cols):
        super().__init__(filas, cols)
        orig = self.ws.col_values

        def col_values(i, value_render_option=None):
            v = orig(i)
            if value_render_option == "UNFORMATTED_VALUE" and self.encabezados[i - 1] == "FechaCreacionVenta":
                return [v[0]] + [46000.52 for _ in v[1:]]
            return v
        self.ws.col_values = col_values


def test_la_fecha_leida_sin_formato_como_numero_de_serie_se_entiende():
    assert C.fecha_de_celda(46371.5) == date(2026, 12, 15) and C.fecha_de_celda("46371") == date(2026, 12, 15) and C.fecha_de_celda("15/12/2026 10:30") == date(2026, 12, 15)
    assert C.fecha_de_celda("") is None and C.fecha_de_celda("abc") is None


def test_leer_ventas_toma_la_fecha_como_texto_aunque_el_sheet_tenga_formato_de_fecha():
    h = FakeHojaSerial([fila("1458151", MT, 6291, fecha="15/12/2026")], COLS)
    f = C.leer_ventas(h)[0]
    assert f["fecha"] == date(2026, 12, 15) and f["costo"] == 6291


def test_detalle_busca_en_los_dias_vecinos_y_explica_cada_motivo():
    class EcomDia(Ecom2):
        """La orden figura en Ecom un día después del que dice el Sheet (corte de día distinto)."""
        def graphql(self, q, v=None):
            self.consultas.append((v["start"], v["end"]))
            from datetime import datetime as dt
            dia = dt.fromtimestamp(v["start"], MA._AR).date()
            if dia != date(2026, 12, 16):
                return {"orders": {"find": {"pageInfo": {"page": 1, "pageCount": 1}, "data": []}}}
            return super().graphql(q, v)
    h = FakeHoja([fila("1458151", MT, 6291, ids="900", fecha="15/12/2026"), fila("777", MT, 6291, ids="901", fecha="15/12/2026"), fila("888", MT, 6291, ids="902", fecha="")], COLS)
    ecom = EcomDia({"1458151": {"list": 6990, "cost": 699, "pagos": [("900", 100)]}})
    get = mp_de({("900", "MT"): (200, mp_pago(100, order_id=5))})
    r = C.detalle_orden(C.leer_ventas(h), ["1458151", "777", "888"], ecom, cliente(get), lambda u, c: {"shipping": {"id": 1}} if "/orders/" in u else {})
    o1, o2, o3 = r["ordenes"]
    assert o1["ecom"]["listCost"] == 6990 and o1["motivo_ecom"] is None and o1["pagos_mp"]            # hallada en el día vecino
    assert "orden no hallada en Ecom" in o2["motivo_ecom"] and "2026-12-15" in o2["motivo_ecom"] and "2026-12-14" in o2["motivo_ecom"] and o2["ml"]["motivo"]
    assert "FechaCreacionVenta" in o3["motivo_ecom"] and o3["ecom"]["motivo"] == o3["motivo_ecom"]


def test_el_cruce_con_fechas_serie_examina_ventas_y_explica_los_descartes():
    h = FakeHojaSerial([fila("1", MT, 6291, ids="900", fecha="15/12/2026"), fila("2", IT, 0, ids="901", fecha="15/12/2026"), fila("3", IT, 8091, ids="", fecha="15/12/2026")], COLS)
    ecom = Ecom2({"1": {"list": 6990, "cost": 699, "pagos": [("900", 1)]}, "2": {"list": 0, "cost": 0, "pagos": [("901", 1)]}})
    get = mp_de({("900", "MT"): (200, mp_pago(1)), ("901", "IT"): (200, mp_pago(1))})
    res = C.cruce(C.leer_ventas(h), ecom, cliente(get), 10, 10, date(2026, 12, 1), hoy=HOY)
    assert res["muestra"]["con_costo_envio"] == 1 and res["resumen_muestra"]["examinadas"] == 1
    d = res["muestra"]["descartes"]
    assert res["resumen_muestra"]["descartes"] == d and "sin_dato_por_motivo" in res["resumen_muestra"]
    assert d["sin_ids_de_pago"] == 1 and d["candidatas_a_la_muestra"] == 2 and res["ecom_busqueda"]["ordenes_halladas"] == 2


COLS_E = COLS + ["Entrega/Envio"]


def fila_e(orden, entrega, **kw):
    return fila(orden, **kw) + [entrega]


def ml_flex_y_cargo(url, cuenta):
    """ML simulado: la orden 111 es Flex (no cobra, bonifica 899); la 222 es a cargo del vendedor (cobra 9.590)."""
    if "/orders/" in url:
        return {"shipping": {"id": int(url.rsplit("/", 1)[1]) * 10}}
    sid = int(url.split("/shipments/")[1].split("/")[0])
    if url.endswith("/costs"):
        return {"gross_amount": 8990, "senders": [{"cost": 0, "compensation": 899}]} if sid == 1110 else {"gross_amount": 9590, "senders": [{"cost": 9590, "compensation": 0}]}
    return {"logistic_type": "self_service" if sid == 1110 else "cross_docking", "logistic": {"mode": "me2"}, "shipping_option": {"list_cost": 8091, "cost": 0, "name": "x"}, "status": "delivered"}


def test_cruce_agrupa_por_tipo_logistico_y_propone_la_regla():
    h = FakeHoja([fila_e("1", "Prioritario a domicilio", costo=8091, ids="900"), fila_e("2", "Estándar a domicilio", costo=8091, ids="901"), fila_e("3", "Prioritario a domicilio", costo=0, ids="902"),
                  fila_e("4", "Prioritario a domicilio", costo=8091, ids="903", usuario=MT)], COLS_E)
    ecom = Ecom2({"1": {"list": 8091, "cost": 0, "pagos": [("900", 1)]}, "2": {"list": 8091, "cost": 0, "pagos": [("901", 1)]}, "3": {"list": 0, "cost": 0, "pagos": [("902", 1)]},
                  "4": {"list": 8091, "cost": 0, "pagos": [("903", 1)]}})
    get = mp_de({("900", "IT"): (200, mp_pago(1000, order_id=111, neto=900)), ("901", "IT"): (200, mp_pago(1000, order_id=222)), ("902", "IT"): (200, mp_pago(1000, order_id=111)),
                 ("903", "MT"): (200, mp_pago(1000, order_id=111))})
    res = C.cruce(C.leer_ventas(h), ecom, cliente(get), 10, 10, date(2026, 12, 1), hoy=HOY, ml_get=ml_flex_y_cargo)
    t = res["por_tipo_logistico"]["por_cuenta"]
    fx = t["IT"]["self_service / me2"]
    assert (fx["ventas"], fx["con_costo_envio_sheet"], fx["suma_costo_envio_sheet"], fx["suma_costo_real_vendedor_ml"], fx["suma_bonificacion_ml"], fx["sheet_cobra_y_ml_no"]) == (2, 1, 8091.0, 0.0, 1798.0, 1)
    assert fx["bonificaciones_vistas"] == {"899": 2}
    cd = t["IT"]["cross_docking / me2"]
    assert (cd["ventas"], cd["suma_costo_real_vendedor_ml"], cd["sheet_cobra_y_ml_no"], cd["sheet_mayor_que_lo_real"]) == (1, 9590.0, 0, 0)
    assert t["MT"]["self_service / me2"]["ventas"] == 1 and res["por_tipo_logistico"]["llamadas_ml"] == 12
    # población y cambios por cuenta (solo del Sheet): Prioritario con costo > 0 pasaría a 0
    pe = res["poblacion"]["por_entrega_del_sheet"]["IT"]["Prioritario a domicilio"]
    assert (pe["filas"], pe["con_costo_envio"], pe["con_costo_cero"], pe["en_la_escalera"]) == (2, 1, 1, 1)
    cam = res["propuesta"]["filas_que_cambiarian_por_cuenta"]
    assert cam["IT"]["flex_por_etiqueta_pasan_a_cero"] == {"filas": 1, "suma_que_se_quita": 8091.0, "de_las_cuales_en_la_escalera": 1} and cam["IT"]["otros_con_costo_a_verificar_contra_el_costo_real"]["filas"] == 1
    assert cam["MT"]["flex_por_etiqueta_pasan_a_cero"]["filas"] == 1 and res["propuesta"]["regla_propuesta"][0].startswith("1. Envío Flex")


def test_cruce_sin_ml_get_no_consulta_ml():
    h = FakeHoja([fila_e("1", "Prioritario a domicilio", ids="900")], COLS_E)
    res = C.cruce(C.leer_ventas(h), Ecom2({"1": {"list": 1, "cost": 0, "pagos": [("900", 1)]}}), cliente(mp_de({("900", "IT"): (200, mp_pago(1))})), 5, 5, date(2026, 12, 1), hoy=HOY)
    assert "por_tipo_logistico" not in res


def test_el_detalle_muestra_el_tipo_logistico_y_avisa_si_el_sheet_tiene_el_listcost_con_cost_mayor_a_cero():
    h = FakeHoja([fila_e("1460157", "Prioritario a domicilio", usuario=IT, costo=8091, ids="900")], COLS_E)
    ecom = Ecom2({"1460157": {"list": 8091, "cost": 2000, "pagos": [("900", 1)]}})
    get = mp_de({("900", "IT"): (200, mp_pago(1000, order_id=111))})
    r = C.detalle_orden(C.leer_ventas(h), ["1460157"], ecom, cliente(get), ml_flex_y_cargo)["ordenes"][0]["regla"]
    assert r["tipo_logistico_ml"] == "self_service / me2" and r["es_flex"] is True and r["propuesta_costo_envio"] == 0.0 and r["entrega_en_el_sheet"] == "Prioritario a domicilio"
    assert r["regla_vigente_listCost_menos_cost_con_datos_de_hoy"] == 6091 and r["el_sheet_coincide_con_la_regla_vigente"] is False and "listCost completo" in r["aviso"]


def test_la_regla_vigente_resta_lo_que_pago_el_comprador_listcost_menos_cost():
    """1460157/1460159/1460160: si el comprador pagó parte del envío (Shipping.cost > 0) el Costo Envio es listCost − cost, nunca el listCost completo (con o sin cargo de envío en MP). Con tipo logístico conocido NO Flex (`es_flex=False`): el monto 8091 solo se anula si el tipo es self_service o se desconoce (ver test_costo_envio_flex)."""
    from rentabilidad.ingesta_ecom_api import _costo_envio_mercadolibre as regla
    assert regla({"shipping": {"listCost": 8091, "cost": 2000}, "payments": [{"details": None}]}, False, False) == 6091
    assert regla({"shipping": {"listCost": "8091.00", "cost": "2000.00"}, "payments": []}, False, False) == 6091
    cargo = {"details": {"charges_details": [{"type": "shipping", "accounts": {"from": "collector"}, "amounts": {"original": 8091, "refunded": 0}}]}}
    assert regla({"shipping": {"listCost": 8091, "cost": 2000}, "payments": [cargo]}, False, False) == 6091
    assert regla({"shipping": {"listCost": 8091, "cost": 0}, "payments": []}, False, False) == 8091 and regla({"shipping": {"listCost": 8091, "cost": 9000}, "payments": []}, False, False) == 0
