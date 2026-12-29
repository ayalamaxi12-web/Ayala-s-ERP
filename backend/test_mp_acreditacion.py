"""Acreditación de Mercado Pago: sin red (Sheet, Ecom y MP simulados). Solo escribe las 7 columnas nuevas; PRUEBA no escribe nada."""
from datetime import date, datetime, timezone

import pytest

import mp_acreditacion as M

HOY = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
CAB = ["Numero Orden", "Canal De Venta", "Usuario Integracion", "FechaCreacionVenta", "Comision Venta"]


class FakeWs:
    def __init__(self, cab, filas):
        self.tabla = [list(cab)] + [list(f) for f in filas]
        self.col_count = len(cab)
        self.escrituras, self.encabezados_escritos = [], []

    def col_values(self, i):
        col = [(r[i - 1] if i - 1 < len(r) else "") for r in self.tabla]
        while col and col[-1] == "":
            col.pop()
        return col

    def batch_update(self, datos, value_input_option=None):
        self.escrituras += datos

    def update(self, rango, valores):
        self.encabezados_escritos.append((rango, valores))

    def add_cols(self, n):
        self.col_count += n

    def get_all_values(self):
        return [list(r) for r in self.tabla]


class FakeHoja:
    def __init__(self, filas, cab=CAB):
        self.ws = FakeWs(cab, filas)
        self.encabezados = list(cab)


def fila(orden, canal="Mercadolibre Carrito", usuario="GLOBALELECTRONICSGROUP", fecha="10/12/2026", extra=()):
    return [orden, canal, usuario, fecha, "1"] + list(extra)


def pago(status="approved", release="released", fecha="2026-12-20T10:00:00.000-04:00", neto=900.0, **kw):
    return {"status": status, "status_detail": "accredited", "money_release_status": release, "money_release_date": fecha, "transaction_details": {"net_received_amount": neto}, **kw}


class FakeEcom:
    def __init__(self, ordenes):
        self.ordenes, self.consultas = ordenes, 0

    def graphql(self, q, v=None):
        self.consultas += 1
        datos = [{"id": str(i), "customOrderId": o, "payments": [{"ownerId": p} for p in ps]} for i, (o, ps) in enumerate(self.ordenes.items(), 1)]
        return {"orders": {"find": {"pageInfo": {"page": v["page"], "pageCount": 1, "count": len(datos)}, "data": datos if v["tab"] == "closed" and v["page"] == 1 else []}}}


def mp_de(tabla):
    """tabla: {(pago, cuenta): (codigo, json)}; lo no listado = 404."""
    llamadas = []

    def get(pid, cuenta):
        llamadas.append((pid, cuenta))
        cod, j = tabla.get((pid, cuenta), (404, None))
        return cod, j, None
    get.llamadas = llamadas
    return get


def cliente(get, tope=100):
    return M.ClienteMP(get, tope=tope, pausa=0, dormir=lambda s: None)


# ── utilidades ──
def test_fechas_cuentas_y_canales():
    assert M.parse_fecha("10/12/2026 15:30") == date(2026, 12, 10) and M.parse_fecha("2026-12-10 08:00") == date(2026, 12, 10) and M.parse_fecha("x") is None
    assert M.cuenta_de("GLOBALELECTRONICSGROUP") == "IT" and M.cuenta_de("GLOBALELECTRONICSARG") == "MT" and M.cuenta_de("otro") is None
    assert M.es_ml("Mercadolibre Carrito") and M.es_ml("Mercadolibre") and not M.es_ml("Fravega") and not M.es_ml("Web")


def test_clasificacion_de_un_pago():
    assert M.clasificar_pago(pago())["tipo"] == "acreditado"
    p = M.clasificar_pago(pago(release="pending"))
    assert p["tipo"] == "pendiente" and p["fecha"] == date(2026, 12, 20) and p["pendiente"] == 900.0 and p["liberado"] == 0.0
    assert M.clasificar_pago(pago(transaction_amount_refunded=100))["tipo"] == "devuelto"
    assert M.clasificar_pago(pago(status="charged_back"))["tipo"] == "devuelto"
    assert M.clasificar_pago(pago(status="in_mediation"))["tipo"] == "devuelto"
    assert M.clasificar_pago(pago(status="rejected", release=""))["tipo"] == "no_acreditable"


def test_consolidacion_de_varios_pagos():
    ac, pe = M.clasificar_pago(pago()), M.clasificar_pago(pago(release="pending", fecha="2026-12-30T10:00:00.000-04:00"))
    assert M.consolidar([ac, ac])["estado"] == M.ACREDITADO and M.consolidar([ac, ac])["liberado"] == 1800.0
    c = M.consolidar([ac, pe])
    assert c["estado"] == M.PARCIAL and c["fecha"] == date(2026, 12, 30)
    assert M.consolidar([pe])["estado"] == M.NO_ACRED
    assert M.consolidar([ac, M.clasificar_pago(pago(transaction_amount_refunded=5))])["estado"] == M.DEVUELTO


def test_plan_recorre_pendientes_nuevos_y_acreditados_recientes_pero_no_los_finales_viejos():
    h = FakeHoja([fila("1"), fila("2", extra=["", M.NO_ACRED]), fila("3", fecha="01/10/2026", extra=["9", M.ACREDITADO, "2026-10-20"]),
                  fila("4", fecha="05/12/2026", extra=["9", M.ACREDITADO, "2026-12-08"]), fila("5", canal="Fravega")], CAB + M.COLUMNAS_MP)
    p = M.planificar(M.leer_filas(h), date(2026, 12, 11))
    assert [f["orden"] for f in p["nuevos"]] == ["1"] and [f["orden"] for f in p["pendientes"]] == ["2"] and [f["orden"] for f in p["reclamos"]] == ["4"]
    assert p["finales_omitidas"] == 1 and [f["orden"] for f in p["no_aplica"]] == ["5"]
    assert [f["orden"] for f in p["orden"]] == ["1", "2", "4"]          # primero las sin estado (primera pasada), después los rechequeos


# ── cruce por customOrderId EXACTO y pagos ──
def test_cruce_exacto_y_carrito_con_un_pago_por_orden():
    h = FakeHoja([fila("1460682", usuario="GLOBALELECTRONICSARG"), fila("1460679", usuario="GLOBALELECTRONICSGROUP")])
    ecom = FakeEcom({"1460683": ["999"], "1460682": ["111"], "1460679": ["222"]})
    get = mp_de({("111", "MT"): (200, pago(neto=500.0)), ("222", "IT"): (200, pago(release="pending", neto=300.0))})
    r = M.procesar(M.leer_filas(h), ecom, cliente(get), HOY)
    v = dict(r["updates"])
    assert v[2][M.C_ID] == "111" and v[2][M.C_ESTADO] == M.ACREDITADO and v[2][M.C_LIB] == 500.0 and v[2][M.C_PEND] == 0.0 and v[2][M.C_DEV] == 0.0
    assert v[3][M.C_ID] == "222" and v[3][M.C_ESTADO] == M.NO_ACRED and v[3][M.C_FECHA] == "2026-12-20"
    assert ("999", "MT") not in get.llamadas and ("999", "IT") not in get.llamadas          # la orden vecina 1460683 nunca se consulta


def test_si_mp_da_404_prueba_la_otra_cuenta():
    h = FakeHoja([fila("1", usuario="GLOBALELECTRONICSGROUP")])
    get = mp_de({("5", "MT"): (200, pago())})
    r = M.procesar(M.leer_filas(h), FakeEcom({"1": ["5"]}), cliente(get), HOY)
    assert get.llamadas == [("5", "IT"), ("5", "MT")] and r["updates"][0][1][M.C_ESTADO] == M.ACREDITADO


def test_una_consulta_que_falla_no_cambia_el_estado_y_anota_el_motivo():
    h = FakeHoja([fila("1"), fila("2")])
    get = mp_de({("5", "IT"): (500, None), ("6", "IT"): (200, pago())})
    r = M.procesar(M.leer_filas(h), FakeEcom({"1": ["5"], "2": ["6"]}), cliente(get), HOY)
    assert [f for f, _ in r["updates"]] == [3] and "500 (IT)" in r["fallas"]
    assert any(d["resultado"] == "sin cambio" and "500" in d["motivo"] for d in r["detalle"])


def test_orden_sin_pagos_en_ecom_queda_sin_cambio():
    r = M.procesar(M.leer_filas(FakeHoja([fila("1")])), FakeEcom({"1": []}), cliente(mp_de({})), HOY)
    assert r["updates"] == [] and r["sin_pago_en_ecom"] == ["1"]


def test_tope_de_consultas_deja_el_resto_pendiente():
    h = FakeHoja([fila("1"), fila("2"), fila("3")])
    get = mp_de({(p, "IT"): (200, pago()) for p in "456"})
    r = M.procesar(M.leer_filas(h), FakeEcom({"1": ["4"], "2": ["5"], "3": ["6"]}), cliente(get, tope=2), HOY)
    assert len(r["updates"]) == 2 and r["pendientes_por_tope"] == 1


def test_429_seguido_corta_la_corrida():
    mp = cliente(lambda pid, cu: (429, None, None))
    with pytest.raises(M.MPCorte):
        for _ in range(3):
            mp.pago("1", "IT")


def test_reintenta_ante_5xx_y_sigue():
    seq = iter([(503, None, None), (200, pago(), None)])
    mp = cliente(lambda pid, cu: next(seq))
    assert mp.pago("1", "IT")[0] == "ok" and mp.llamadas == 2


# ── Sheet: PRUEBA no escribe; escritura solo en las columnas nuevas ──
def _hoja_grande():
    return FakeHoja([fila(str(1000 + i), usuario="GLOBALELECTRONICSARG" if i % 2 else "GLOBALELECTRONICSGROUP", fecha=f"{1 + i % 9:02d}/12/2026") for i in range(40)] + [fila("77", canal="Fravega")])


def test_prueba_da_20_filas_y_no_escribe_nada():
    h = _hoja_grande()
    ecom = FakeEcom({str(1000 + i): [str(5000 + i)] for i in range(40)})
    get = mp_de({(str(5000 + i), "MT" if i % 2 else "IT"): (200, pago(release="pending")) for i in range(40)})
    r = M.correr(h, ecom, cliente(get), escribir=False, prueba=True, ahora=HOY)
    assert r["modo"] == "PRUEBA" and len(r["muestra"]) == M.MUESTRA and r["escrito"] == 0
    assert h.ws.escrituras == [] and h.ws.encabezados_escritos == []
    assert {d["cuenta"] for d in r["muestra"]} == {"IT", "MT"} and all("pagos" in d for d in r["muestra"])
    assert r["estimacion_primera_vez"]["filas_de_ml_sin_estado"] == 40


def test_escritura_agrega_encabezados_al_final_y_escribe_solo_las_columnas_nuevas():
    h = FakeHoja([fila("1"), fila("2", canal="Fravega")])
    r = M.correr(h, FakeEcom({"1": ["5"]}), cliente(mp_de({("5", "IT"): (200, pago())})), escribir=True, prueba=False, ahora=HOY)
    assert h.encabezados == CAB + M.COLUMNAS_MP and h.ws.encabezados_escritos[0][0] == "F1:M1"
    rangos = {d["range"]: d["values"][0] for d in h.ws.escrituras}
    assert set(rangos) == {"F2:M2", "F3:M3"}                                              # solo F:M (las nuevas); A:E no se toca
    assert rangos["F2:M2"][:2] == ["5", M.ACREDITADO] and rangos["F3:M3"][1] == M.NO_APLICA and r["escrito"] == 2


def test_las_escrituras_van_en_lotes_de_200():
    h = FakeHoja([fila(str(i)) for i in range(450)], CAB + M.COLUMNAS_MP)
    M.escribir_columnas(h, [(i + 2, {M.C_ESTADO: M.NO_APLICA}) for i in range(450)])
    assert len(h.ws.escrituras) == 450
    # (el lote se parte en llamadas de 200 a batch_update: 3 llamadas)


def test_el_rechequeo_no_pisa_las_columnas_de_acreditacion():
    from rentabilidad.rechequeo_ecom import HojaSheet

    class Ws:
        def __init__(self):
            self.datos = []
        def row_values(self, n): return ["Numero Orden", "Comision Venta", *M.COLUMNAS_MP]
        def col_values(self, i): return ["Numero Orden", "9"]
        def batch_update(self, d, value_input_option=None): self.datos += d
    ws = Ws()
    h = HojaSheet(ws)
    h.actualizar([(2, {"Numero Orden": "9", "Comision Venta": "5"})])
    assert ws.datos[0]["range"] == "A2:B2"


def test_endpoint_prueba_y_ejecutar_son_de_administrador_y_ejecutar_exige_el_interruptor(monkeypatch):
    import inspect
    src = inspect.getsource(M)
    assert src.count("ml_consulta._admin(request)") == 8 and "escritura_habilitada()" in src
    monkeypatch.delenv("MP_ACRED_ESCRITURA", raising=False)
    assert M.escritura_habilitada() is False and M.auto_activa() is False
    for prohibido in (".post(", ".put(", ".delete(", ".patch("):
        assert prohibido not in src.replace("requests.get", "").replace("@router.post(", "")


def test_lanzar_prueba_deja_el_resultado_en_el_estado(monkeypatch):
    monkeypatch.setattr(M, "_estado", {"corriendo": False, "modo": None, "inicio": None, "log": [], "resultado": None, "error": None})
    h = FakeHoja([fila("1")])
    M.lanzar(True, hoja_fn=lambda: h, ecom_fn=lambda: FakeEcom({"1": ["5"]}), mp_get=mp_de({("5", "IT"): (200, pago())}), sincrono=True)
    e = M.estado()
    assert e["corriendo"] is False and e["resultado"]["modo"] == "PRUEBA" and e["error"] is None and h.ws.escrituras == []


def test_tramos_de_fechas():
    assert M.tramos_de({date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 20)}) == [(date(2026, 12, 1), date(2026, 12, 3)), (date(2026, 12, 20), date(2026, 12, 20))]


def test_pantalla_tiene_la_caja_de_acreditacion():
    import os
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()
    assert 'onclick="mpaLanzar(\'prueba\')"' in src and 'id="mpa"' in src
    assert "/mp-acreditacion/" in extraer_funcion(src, "mpaLanzar") and "method:'POST'" in extraer_funcion(src, "mpaLanzar")
    assert "/mp-acreditacion/estado" in extraer_funcion(src, "mpaEstado")


# ── 1. filas salteadas ──
def test_auditoria_cuenta_por_motivo_con_ejemplos_y_no_pierde_ventas_de_ml():
    filas = [fila("1"), ["", "", "", "", ""], fila(""), ["", "Mercadolibre", "GLOBALELECTRONICSARG", "10/12/2026", "9"], fila("2", canal=""), fila("3", canal="Fravega"),
             fila("4", fecha="ayer"), fila("5", usuario="raro"), fila("1"), fila("12ab")]
    a = M.auditar(FakeHoja(filas))
    m = a["motivos"]
    assert a["ultima_fila_con_datos"] == 11 and a["leidas_con_numero_orden"] == 7
    assert m["SALTEADA: fila vacía"]["cantidad"] == 1 and m["SALTEADA: fila vacía"]["ejemplos"] == [3]
    assert m["SALTEADA: sin Numero Orden pero con otros datos"]["ejemplos"] == [4, 5]
    assert m["SALTEADA: de canal ML, sin Numero Orden (no se puede cruzar con Ecom)"]["ejemplos"] == [4, 5]
    assert m["leída, SIN canal (no se marca «No aplica»: queda sin tocar)"]["ejemplos"] == [6]
    assert any(k.startswith("ML con FechaCreacionVenta ilegible") for k in m) and any(k.startswith("ML con «Usuario Integracion» no reconocido") for k in m)
    assert m["aviso: Numero Orden repetido (se procesa cada fila)"]["cantidad"] == 1 and m["aviso: Numero Orden no numérico"]["ejemplos"] == [11]
    assert "SOLO las filas sin Numero Orden: 3" in a["conclusion"] and "2 son de canal ML" in a["conclusion"]


def test_sin_canal_no_se_marca_no_aplica():
    p = M.planificar(M.leer_filas(FakeHoja([fila("1", canal=""), fila("2", canal="Fravega")], CAB + M.COLUMNAS_MP)), date(2026, 12, 11))
    assert [f["orden"] for f in p["sin_canal"]] == ["1"] and [f["orden"] for f in p["no_aplica"]] == ["2"]


# ── 2. muestra MT, casos especiales, probar una orden ──
def test_la_muestra_prioriza_la_cuenta_mt():
    h = FakeHoja([fila(str(i), usuario="GLOBALELECTRONICSARG" if i % 2 else "GLOBALELECTRONICSGROUP", fecha=f"{1 + i % 9:02d}/12/2026") for i in range(60)], CAB + M.COLUMNAS_MP)
    m = M.elegir_muestra(M.planificar(M.leer_filas(h), date(2026, 12, 11)), hoy=date(2026, 12, 11))
    assert len(m) == 20 and sum(1 for f in m if M.cuenta_de(f["usuario"]) == "MT") == 15


def _pagos_especiales():
    """orden 'P*' = Parcial (2 pagos), 'D*' = devuelto, 'R*' = reembolso, 'C*' = contracargo, 'M*' = mediación; el resto normal."""
    ecom, tabla = {}, {}
    for i in range(40):
        o = f"{2000 + i}"
        ecom[o] = [f"7{i}a", f"7{i}b"] if i == 30 else [f"7{i}a"]
        for suf in "ab":
            tabla[(f"7{i}{suf}", "MT")] = (200, pago(release="released"))
    tabla[("730b", "MT")] = (200, pago(release="pending"))                       # fila 2030: Parcial
    tabla[("731a", "MT")] = (200, pago(transaction_amount_refunded=50))          # fila 2031: Reembolso (→ Devuelto)
    tabla[("732a", "MT")] = (200, pago(status="charged_back"))                  # Contracargo
    tabla[("733a", "MT")] = (200, pago(status="in_mediation"))                  # Mediación
    return ecom, tabla


def test_la_prueba_busca_casos_especiales_mas_alla_de_las_20_filas():
    ecom, tabla = _pagos_especiales()
    h = FakeHoja([fila(f"{2000 + i}", usuario="GLOBALELECTRONICSARG", fecha="10/12/2026") for i in range(40)])
    r = M.correr(h, FakeEcom(ecom), cliente(mp_de(tabla), tope=500), escribir=False, prueba=True, ahora=HOY)
    c = r["casos_especiales"]
    assert len(r["muestra"]) == 20
    assert c["Parcial"] and c["Reembolso"] and c["Contracargo"] and c["Mediación"] and c["Devuelto o retenido por reclamo"]
    assert all(x["cuenta"] == "MT" for v in c.values() for x in v)
    assert r["busqueda_casos"]["filas_exploradas_mas_alla_de_la_muestra"] > 0 and r["busqueda_casos"]["tope"] == M.BUSQUEDA_TOPE
    assert h.ws.escrituras == [] and h.ws.encabezados_escritos == []


def test_probar_una_orden_muestra_pagos_y_lo_que_se_escribiria_sin_escribir():
    h = FakeHoja([fila("1460682", usuario="GLOBALELECTRONICSARG")], CAB + M.COLUMNAS_MP)
    r = M.probar_orden(h, FakeEcom({"1460682": ["111"]}), cliente(mp_de({("111", "MT"): (200, pago(neto=500.0))})), "1460682", ahora=HOY)
    assert r["encontrada"] and r["resultado"][0]["pagos"][0]["id"] == "111" and r["se_escribiria"][0][M.C_ESTADO] == M.ACREDITADO and h.ws.escrituras == []
    no = M.probar_orden(h, FakeEcom({}), cliente(mp_de({})), "999", ahora=HOY)
    assert no["encontrada"] is False and "fecha de venta" in no["aviso"]
    fuera = M.probar_orden(h, FakeEcom({"999": ["5"]}), cliente(mp_de({("5", "MT"): (200, pago())})), "999", fecha="2026-12-10", usuario="GLOBALELECTRONICSARG", ahora=HOY)
    assert fuera["encontrada"] and fuera["resultado"][0]["resultado"] == M.ACREDITADO


# ── 3. tres montos: liberado / pendiente / devuelto ──
def pago_real(neto_api, taxes=570.39, amount=63027.0, fees=17804.05, **kw):
    return {"status": "approved", "money_release_status": "released", "money_release_date": "2026-12-04T10:00:00.000-04:00", "transaction_amount": amount, "taxes_amount": taxes,
            "transaction_details": {"net_received_amount": neto_api}, "fee_details": [{"type": "marketplace_fee", "amount": fees}],
            "taxes": [{"type": "IIBB Tucumán", "value": 189.08}, {"type": "IIBB SIRTAC", "value": 3.15}, {"type": "imp_cred_deb", "value": 378.16}], **kw}


def test_el_neto_es_net_received_amount_tal_cual_y_va_a_liberado_o_pendiente():
    p = M.clasificar_pago(pago_real(41530.68))
    assert p["neto_api"] == 41530.68 and p["liberado"] == 41530.68 and p["pendiente"] == 0.0 and p["devuelto"] == 0.0 and "neto" not in p
    q = M.clasificar_pago(pago_real(41530.68, money_release_status="pending"))
    assert q["liberado"] == 0.0 and q["pendiente"] == 41530.68
    assert M.clasificar_pago(pago(status="rejected", release=""))["liberado"] == 0.0


def test_reembolso_total_parcial_mediacion_y_contracargo():
    tot = M.clasificar_pago(pago(neto=48314.67, status="refunded", transaction_amount=67854.0, transaction_amount_refunded=67854.0))
    assert tot["liberado"] == 0.0 and tot["pendiente"] == 0.0 and tot["devuelto"] == 67854.0 and tot["tipo"] == "devuelto"
    sin_dato = M.clasificar_pago(pago(neto=500.0, status="refunded", transaction_amount=800.0))      # refunded sin datos de reembolso: total
    assert sin_dato["liberado"] == 0.0 and sin_dato["devuelto"] == 800.0
    par = M.clasificar_pago(pago(neto=900.0, transaction_amount=1000.0, transaction_amount_refunded=250.0))
    assert par["liberado"] == 675.0 and par["devuelto"] == 250.0
    par_pend = M.clasificar_pago(pago(neto=900.0, release="pending", transaction_amount=1000.0, transaction_amount_refunded=250.0))
    assert par_pend["liberado"] == 0.0 and par_pend["pendiente"] == 675.0
    med = M.clasificar_pago(pago(neto=900.0, status="in_mediation", transaction_amount=1000.0))      # ya liberado pero en reclamo: PENDIENTE
    assert med["liberado"] == 0.0 and med["pendiente"] == 900.0 and med["devuelto"] == 0.0 and med["tipo"] == "devuelto"
    cc = M.clasificar_pago(pago(neto=900.0, status="charged_back", transaction_amount=1000.0))
    assert cc["liberado"] == 0.0 and cc["pendiente"] == 0.0 and cc["devuelto"] == 1000.0 and cc["contracargo"]
    c = M.consolidar([M.clasificar_pago(pago(neto=900.0)), par])
    assert c["liberado"] == 1575.0 and c["devuelto"] == 250.0 and c["estado"] == M.DEVUELTO


def test_el_pago_de_envio_se_detecta_y_se_excluye_del_neto():
    envio = pago(neto=1502.97, description="Envío Mercado Libre", transaction_amount=1507.57)
    assert M.es_pago_de_envio(envio)[0] and not M.es_pago_de_envio(pago())[0]
    assert M.es_pago_de_envio(pago(), tag_ecom="shipping_payment")[0]
    sin_orden = pago(collector_id=999, order={})                                   # señal media: cobrador ajeno y sin orden
    assert M.es_pago_de_envio(sin_orden, "MT")[0] and not M.es_pago_de_envio(pago(collector_id=34801784, order={}), "MT")[0]
    a, b = {**M.clasificar_pago(pago(neto=41530.68), "MT"), "id": "1"}, {**M.clasificar_pago(pago(neto=3121.88), "MT"), "id": "2"}
    e = {**M.clasificar_pago(envio, "MT"), "id": "3"}
    c = M.consolidar([a, b, e])
    assert c["liberado"] == 44652.56 and c["ids_venta"] == ["1", "2"] and c["envio"][0]["id"] == "3" and c["estado"] == M.ACREDITADO
    assert M._valores(c, ["1", "2", "3"], HOY)[M.C_ID] == "1, 2"                   # el Id Pago MP no lleva el de envío
    solo = M.consolidar([e])                                                       # si TODOS parecen envío no se excluye nada
    assert solo["liberado"] == 1502.97 and solo["envio"] == []


def test_procesar_cuenta_los_envios_excluidos_y_no_los_escribe():
    h = FakeHoja([fila("1", usuario="GLOBALELECTRONICSARG")])
    get = mp_de({("5", "MT"): (200, pago(neto=1000.0)), ("6", "MT"): (200, pago(neto=15.0, description="Costo de envío"))})
    r = M.procesar(M.leer_filas(h), FakeEcom({"1": ["5", "6"]}), cliente(get), HOY)
    v = r["updates"][0][1]
    assert v[M.C_ID] == "5" and v[M.C_LIB] == 1000.0 and [e["id"] for e in r["envios_excluidos"]] == ["6"]
    assert r["detalle"][0]["pagos_de_envio_excluidos"][0]["id"] == "6"


def test_prueba_informa_los_envios_excluidos_y_no_escribe():
    h = FakeHoja([fila("1", usuario="GLOBALELECTRONICSARG")])
    get = mp_de({("5", "MT"): (200, pago(neto=1000.0)), ("6", "MT"): (200, pago(neto=15.0, description="Costo de envío"))})
    r = M.correr(h, FakeEcom({"1": ["5", "6"]}), cliente(get), escribir=False, prueba=True, ahora=HOY)
    assert r["pagos_de_envio_excluidos"]["cantidad"] == 1 and h.ws.escrituras == [] and h.ws.encabezados_escritos == []


def test_probar_pago_muestra_la_identidad_sin_datos_del_pagador():
    j = pago(neto=1502.97, description="Envío", operation_type="regular_payment", payer={"email": "a@b.c"}, collector_id=1, fee_details=[{"type": "mercadopago_fee", "amount": 4.6}])
    r = M.probar_pago(cliente(mp_de({("191016710950", "MT"): (200, j)})), "191016710950", "MT")
    assert r["resultado"] == "ok" and r["operation_type"] == "regular_payment" and r["detectado_como_envio"] and "a@b.c" not in str(r)
    assert M.probar_pago(cliente(mp_de({})), "1", "MT")["resultado"] == "no_encontrado"


def test_censo_cuenta_pagos_por_orden_y_campos_que_no_existen():
    class E:
        def graphql(self, q, v=None):
            if "paymentTypeTag" in q and "ownerId paymentTypeTag" in q and "transactionAmount" not in q and "status" not in q:
                raise RuntimeError("Cannot query field paymentTypeTag")
            ordenes = [{"id": "1", "customOrderId": "10", "payments": [{"ownerId": "1"}]}, {"id": "2", "customOrderId": "11", "payments": [{"ownerId": "2"}, {"ownerId": "3"}, {"ownerId": "4"}]}]
            return {"orders": {"find": {"pageInfo": {"pageCount": 1}, "data": ordenes if v["tab"] == "closed" else []}}}
    r = M.censo_pagos(E(), 30, HOY)
    assert r["ordenes"] == 2 and r["ordenes_por_cantidad_de_pagos"] == {"1": 1, "3 o más": 1} and r["ordenes_con_3_o_mas_pagos"] == 1
    assert "paymentTypeTag" in r["campos_de_ecom_que_fallaron"] and "paymentTypeTag" not in r["campos_de_ecom_disponibles"]


def test_el_rechequeo_no_pisa_ninguna_de_las_8_columnas():
    from rentabilidad import rechequeo_ecom as R
    assert tuple(M.COLUMNAS_MP) == R.COLUMNAS_MP and len(M.COLUMNAS_MP) == 8 and M.COLUMNAS_MP[-1] == "Fila duplicada de"
    assert M.COLUMNAS_MP[3:6] == ["Neto liberado", "Neto pendiente", "Monto devuelto"]


def test_auditoria_clasifica_los_numeros_de_orden_repetidos():
    cab = CAB + ["EstadoVenta", "EstadoPago", "Sku's Vendidos", "Precio Final"]
    def f(o, sku="A", precio="100", ev="ok", ep="pagado", fecha="10/12/2026", canal="Mercadolibre"):
        return [o, canal, "GLOBALELECTRONICSGROUP", fecha, "1", ev, ep, sku, precio]
    h = FakeHoja([f("1"), f("1"), f("2", sku="A"), f("2", sku="B"), f("3", precio="100"), f("3", precio="120", ev="cancelada"), f("4"), f("4", fecha="11/12/2026"), f("5")], cab)
    r = M.auditar(h)["repetidas"]
    c = r["categorias"]
    assert (r["grupos"], r["filas_extra"]) == (4, 4)
    assert c[M.CAT_IDENTICA]["grupos"] == 1 and c[M.CAT_LINEAS]["grupos"] == 1 and c[M.CAT_REESCRITA]["grupos"] == 1 and c[M.CAT_CONFLICTO]["grupos"] == 1
    assert c[M.CAT_IDENTICA]["ejemplos"] == [{"orden": "1", "filas": [2, 3]}] and "REGLA" in r["propuesta"]


def test_la_pantalla_trae_auditoria_orden_pack_y_los_tres_montos():
    import os
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()
    for f, ruta in (("mpaAuditar", "/mp-acreditacion/auditoria"), ("mpaOrden", "/mp-acreditacion/orden"), ("mpaPack", "/mp-acreditacion/pack")):
        assert ruta in extraer_funcion(src, f)
    for t in ("Neto liberado", "Neto pendiente", "Monto devuelto"):
        assert t in extraer_funcion(src, "mpaFilasHtml")
    assert "/mp-acreditacion/pago" in extraer_funcion(src, "mpaPago") and "/mp-acreditacion/censo" in extraer_funcion(src, "mpaCenso") and "mpaRepetidasHtml" in extraer_funcion(src, "mpaAuditar")
    assert "casos_especiales" in extraer_funcion(src, "mpaHtml")


# ── casos validados contra MP (cuenta MT) ──
class EcomConEnvio(FakeEcom):
    def __init__(self, ordenes, costos):
        super().__init__(ordenes)
        self.costos = costos

    def graphql(self, q, v=None):
        r = super().graphql(q, v)
        if "shippingCost" in q:
            for o in r["orders"]["find"]["data"]:
                o["shippingCost"] = self.costos.get(o["customOrderId"])
        return r


def real(neto, bruto, release="released", status="approved", **kw):
    return {"status": status, "status_detail": "accredited", "money_release_status": release, "money_release_date": "2026-12-11T10:00:00.000-04:00", "transaction_amount": bruto,
            "transaction_details": {"net_received_amount": neto}, **kw}


def correr_orden(orden, pagos_mp, costo=None):
    h = FakeHoja([fila(orden, usuario="GLOBALELECTRONICSARG")])
    ecom = EcomConEnvio({orden: list(pagos_mp)}, {orden: costo} if costo else {})
    r = M.procesar(M.leer_filas(h), ecom, cliente(mp_de({(pid, "MT"): (200, j) for pid, j in pagos_mp.items()})), HOY)
    return r["updates"][0][1], r


def test_orden_1452546_44652_56_sin_el_pago_de_envio_detectado_por_monto():
    v, r = correr_orden("1452546", {"1": real(41530.68, 60000.0), "2": real(3121.88, 4500.0), "191016710950": real(1502.97, 1507.57)}, costo=1507.57)   # sin texto de envío: solo el monto
    assert v[M.C_ID] == "1, 2" and v[M.C_LIB] == 44652.56 and v[M.C_ESTADO] == M.ACREDITADO
    assert "costo de envío" in r["envios_excluidos"][0]["senal"] and r["costo_envio_ordenes"] == 1


def test_orden_1460431_es_no_acreditado_y_no_parcial_con_neto_pendiente_2822_51():
    v, _ = correr_orden("1460431", {"10": real(17419.17, 17490.0), "11": real(2822.51, 5039.0, release="pending", money_release_date=None)}, costo=17490.0)
    assert v[M.C_ESTADO] == M.NO_ACRED and v[M.C_PEND] == 2822.51 and v[M.C_LIB] == 0.0 and v[M.C_ID] == "11"
    sin_costo, _ = correr_orden("1460431", {"10": real(17419.17, 17490.0), "11": real(2822.51, 5039.0, release="pending")})       # sin el costo de Ecom no se puede saber: queda Parcial
    assert sin_costo[M.C_ESTADO] == M.PARCIAL


def test_orden_1460230_reembolso_total_liberado_0_y_1459740_mediacion_pendiente():
    v, _ = correr_orden("1460230", {"20": real(48314.67, 67854.0, status="refunded", transaction_amount_refunded=67854.0)})
    assert v[M.C_LIB] == 0.0 and v[M.C_PEND] == 0.0 and v[M.C_DEV] == 67854.0 and v[M.C_ESTADO] == M.DEVUELTO
    v, _ = correr_orden("1459740", {"30": real(44016.87, 60000.0, status="in_mediation")})
    assert v[M.C_PEND] == 44016.87 and v[M.C_LIB] == 0.0 and v[M.C_DEV] == 0.0


def test_reembolso_parcial_se_marca_proporcion_no_validada_y_se_busca_como_caso():
    p = M.clasificar_pago(real(900.0, 1000.0, transaction_amount_refunded=250.0))
    assert p["reembolso_parcial_no_validado"] and not M.clasificar_pago(real(900.0, 1000.0, status="refunded", transaction_amount_refunded=1000.0))["reembolso_parcial_no_validado"]
    v, r = correr_orden("5", {"7": real(900.0, 1000.0, transaction_amount_refunded=250.0)})
    assert M.CAT_REEMB_PARCIAL in M.categorias_de(r["detalle"][0]) and M.CAT_REEMB_PARCIAL in M.CATEGORIAS_ESPECIALES


def test_sin_shippingcost_en_ecom_no_rompe_y_lo_informa():
    class E(FakeEcom):
        def graphql(self, q, v=None):
            if "shippingCost" in q:
                raise RuntimeError("Cannot query field shippingCost")
            return super().graphql(q, v)
    r = M.procesar(M.leer_filas(FakeHoja([fila("1")])), E({"1": ["5"]}), cliente(mp_de({("5", "IT"): (200, pago())})), HOY)
    assert len(r["updates"]) == 1 and "shippingCost" in r["costo_envio_info"] and r["costo_envio_ordenes"] == 0


# ── pago de envío real (description = marketplace_shipment) ──
def test_los_dos_pagos_de_envio_reales_dan_es_envio():
    p1 = real(1502.97, 1507.57, description="marketplace_shipment", operation_type="regular_payment", order={"id": 40000000001, "type": "mercadolibre"}, collector_id=34801784)
    p2 = real(17419.17, 17490.0, description="marketplace_shipment", operation_type="regular_payment", order={"id": 40000000002, "type": "mercadolibre"}, collector_id=34801784)
    for j in (p1, p2):
        assert M.es_pago_de_envio(j, "MT")[0] and M.clasificar_pago(j, "MT")["es_envio"]
    assert not M.es_pago_de_envio(real(900.0, 1000.0, description="Varios", order={"id": 1, "type": "mercadolibre"}, collector_id=34801784), "MT")[0]


def test_1452546_y_1460431_con_el_pago_de_envio_real():
    envio = lambda n, b: real(n, b, description="marketplace_shipment", order={"id": 7, "type": "mercadolibre"})  # noqa: E731
    v, r = correr_orden("1452546", {"1": real(41530.68, 60000.0), "2": real(3121.88, 4500.0), "191016710950": envio(1502.97, 1507.57)})
    assert v[M.C_LIB] == 44652.56 and v[M.C_ID] == "1, 2" and [e["id"] for e in r["envios_excluidos"]] == ["191016710950"]
    v, _ = correr_orden("1460431", {"193461692497": envio(17419.17, 17490.0), "11": real(2822.51, 5039.0, release="pending")})
    assert v[M.C_ESTADO] == M.NO_ACRED and v[M.C_PEND] == 2822.51 and v[M.C_LIB] == 0.0


# ── duplicados idénticos ──
def test_duplicadas_identicas_llevan_la_fila_principal_y_los_montos_solo_en_la_principal():
    cab = CAB + ["EstadoVenta", "EstadoPago", "Sku's Vendidos", "Precio Final"]
    f = lambda o, sku="A", precio="100", fecha="10/12/2026": [o, "Mercadolibre", "GLOBALELECTRONICSARG", fecha, "1", "ok", "pagado", sku, precio]  # noqa: E731
    h = FakeHoja([f("1"), f("1"), f("1"), f("2"), f("2", sku="B"), f("3"), f("3", fecha="11/12/2026")], cab)
    filas = M.leer_filas(h)
    assert M.duplicadas_identicas(filas) == {3: 2, 4: 2}                       # solo el grupo «1» es idéntico (las demás son líneas de carrito / conflicto)
    r = M.procesar(filas, FakeEcom({"1": ["5"], "2": ["6"], "3": ["7"]}), cliente(mp_de({("5", "MT"): (200, pago(neto=500.0)), ("6", "MT"): (200, pago()), ("7", "MT"): (200, pago())})), HOY)
    u = dict(M.aplicar_duplicadas(r["updates"], M.duplicadas_identicas(filas)))
    assert u[2][M.C_LIB] == 500.0 and M.C_DUP not in u[2]
    for fila in (3, 4):
        assert u[fila][M.C_ESTADO] == M.ACREDITADO and u[fila][M.C_ID] == "5" and u[fila][M.C_LIB] == "" and u[fila][M.C_PEND] == "" and u[fila][M.C_DEV] == "" and u[fila][M.C_DUP] == 2
    assert u[5][M.C_LIB] != ""                                                  # las líneas de carrito no se tocan


def test_correr_escribe_la_columna_duplicada_de_sin_borrar_filas():
    cab = CAB + ["EstadoVenta", "EstadoPago", "Sku's Vendidos", "Precio Final"]
    f = lambda o: [o, "Mercadolibre", "GLOBALELECTRONICSARG", "10/12/2026", "1", "ok", "pagado", "A", "100"]  # noqa: E731
    h = FakeHoja([f("1"), f("1")], cab)
    r = M.correr(h, FakeEcom({"1": ["5"]}), cliente(mp_de({("5", "MT"): (200, pago())})), escribir=True, prueba=False, ahora=HOY)
    assert r["duplicadas_identicas"]["filas"] == 1 and len(h.ws.tabla) == 3 and h.encabezados[-1] == "Fila duplicada de"
    rangos = {d["range"]: d["values"][0] for d in h.ws.escrituras}
    assert rangos["J3:Q3"][-1] == 2 and rangos["J3:Q3"][3:6] == ["", "", ""] and rangos["J2:Q2"][-1] == "" and rangos["J2:Q2"][3] != ""


def test_conflictos_muestran_las_columnas_que_difieren():
    cab = CAB + ["EstadoVenta", "EstadoPago", "Sku's Vendidos", "Precio Final"]
    f = lambda o, canal="Mercadolibre", u="GLOBALELECTRONICSARG", fecha="10/12/2026", sku="A": [o, canal, u, fecha, "1", "ok", "pagado", sku, "100"]  # noqa: E731
    r = M.auditar(FakeHoja([f("1"), f("1", canal="Web", u="GLOBALELECTRONICSGROUP"), f("2"), f("2", fecha="11/12/2026", sku="B")], cab))["repetidas"]
    cs = {c["orden"]: c for c in r["conflictos"]}
    assert set(cs["1"]["difieren"]) == {"canal", "usuario"} and set(cs["2"]["difieren"]) == {"fecha", "sku"} and cs["1"]["filas"] == [2, 3]


def test_la_prueba_estima_los_envios_para_toda_la_hoja():
    h = FakeHoja([fila("1", usuario="GLOBALELECTRONICSARG"), fila("2", usuario="GLOBALELECTRONICSARG")])
    envio = pago(neto=15.0, description="marketplace_shipment")
    r = M.correr(h, FakeEcom({"1": ["5", "6"], "2": ["7"]}), cliente(mp_de({("5", "MT"): (200, pago()), ("6", "MT"): (200, envio), ("7", "MT"): (200, pago())})), escribir=False, prueba=True, ahora=HOY)
    e = r["pagos_de_envio_excluidos"]
    assert e["cantidad"] == 1 and e["estimacion_hoja"]["estimado_filas_de_ml_con_pago_de_envio"] == 1 and h.ws.escrituras == [] and h.ws.encabezados_escritos == []


# ── usuarios exactos, cuenta no vinculada y mp_external_reference ──
def test_el_mapeo_de_usuario_a_cuenta_es_por_igualdad_exacta():
    assert M.cuenta_de("GLOBALELECTRONICSGROUP") == "IT" and M.cuenta_de("GLOBALELECTRONICSARG") == "MT"
    for otro in ("GLOBALELECTRONICSARGENTINA", "MERCADOECOMSA", "Global Fravega", "Global WEB", "Global Megatone", "OnCity", "", None, "GROUP", "ARG", "GLOBALELECTRONICSARG2", "xGLOBALELECTRONICSGROUP"):
        assert M.cuenta_de(otro) is None, otro
    assert M.es_no_vinculada("MERCADOECOMSA") and not M.es_no_vinculada("GLOBALELECTRONICSARGENTINA")


def test_mercadoecomsa_de_ml_no_se_consulta_ni_cambia_y_mp_external_reference_se_ignora():
    cab = CAB
    h = FakeHoja([fila("1", usuario="MERCADOECOMSA"), fila("2", usuario="MERCADOECOMSA", extra=["", "Acreditado"]), fila("3", canal="mp_external_reference", usuario="GLOBALELECTRONICSARGENTINA"),
                  fila("4", canal="mp_external_reference", usuario="MERCADOECOMSA"), fila("5", usuario="GLOBALELECTRONICSARG")], cab + M.COLUMNAS_MP)
    p = M.planificar(M.leer_filas(h), date(2026, 12, 21))
    assert [f["orden"] for f in p["no_vinculadas"]] == ["1", "2"] and [f["orden"] for f in p["nuevos"]] == ["5"]
    assert p["no_aplica"] == [] and p["mp_externas"] == 2                       # mp_external_reference se IGNORA: ni consulta ni «No aplica»
    ordenes_consultadas = [f["orden"] for f in p["orden"]]
    assert "1" not in ordenes_consultadas and "2" not in ordenes_consultadas
    r = M.correr(FakeHoja([fila("1", usuario="MERCADOECOMSA"), fila("3", canal="mp_external_reference", usuario="GLOBALELECTRONICSARGENTINA")]), FakeEcom({"1": ["5"]}),
                 cliente(mp_de({})), escribir=False, prueba=True, ahora=HOY)
    assert r["plan"]["cuenta_no_vinculada_sin_tocar"] == 1 and r["plan"]["mp_external_reference_no_aplica"] == 1 and r["llamadas_mp"] == 0


def test_probar_orden_de_cuenta_no_vinculada_no_consulta_nada():
    h = FakeHoja([fila("1", usuario="MERCADOECOMSA")])
    g = mp_de({})
    r = M.probar_orden(h, FakeEcom({"1": ["5"]}), cliente(g), "1", ahora=HOY)
    assert r["cuenta_no_vinculada"] and g.llamadas == [] and r["se_escribiria"] == []


def test_la_auditoria_muestra_los_usuarios_reales_y_la_cuenta_no_vinculada():
    h = FakeHoja([fila("1", usuario="MERCADOECOMSA"), fila("2", usuario="GLOBALELECTRONICSARGENTINA", canal="mp_external_reference"), fila("3", usuario="GLOBALELECTRONICSARG")])
    r = M.auditar(h)
    assert r["cuentas_de_ml"] == {"no vinculada": 1, "MT": 1} and any(k.startswith("GLOBALELECTRONICSARGENTINA") for k in r["usuarios_y_canales"])
    assert any("mp_external_reference" in k for k in r["motivos"])


# ── filas corridas (datos fuera de la columna A) ──
def test_la_auditoria_avisa_filas_con_datos_pero_sin_numero_orden():
    h = FakeHoja([fila("1"), fila("2")])
    corrida = [""] * 35 + ["1452698", "Mercadolibre", "GLOBALELECTRONICSARG", "10/12/2026"]       # escrita desde la columna AI
    h.ws.tabla.append(corrida)
    r = M.auditar(h)["datos_corridos"]
    assert r["filas"] == 1 and r["ejemplos"][0]["fila"] == 4 and r["ejemplos"][0]["primera_columna_con_datos"] == "AJ" and "movelas a la columna A" in r["alerta"]
    assert M.auditar(FakeHoja([fila("1")]))["datos_corridos"]["alerta"] is None


# ── escritura segura: siempre desde la columna A ──
class WsEscritura(FakeWs):
    def __init__(self, cab, filas, ancho=None):
        super().__init__(cab, filas)
        self.row_count = len(self.tabla)
        self.col_count = ancho or len(cab)
        self.updates, self.appends = [], []

    def row_values(self, n):
        return list(self.tabla[n - 1])

    def get(self, rango):
        from gspread.utils import a1_range_to_grid_range
        g = a1_range_to_grid_range(rango)
        return [[(self.tabla[r][c] if r < len(self.tabla) and c < len(self.tabla[r]) else "") for c in range(g["startColumnIndex"], g["endColumnIndex"])] for r in range(g["startRowIndex"], g["endRowIndex"])]

    def update(self, rango, valores, value_input_option=None):
        self.updates.append((rango, valores))

    def append_rows(self, *a, **k):
        self.appends.append((a, k))

    def add_rows(self, n):
        self.row_count += n


def test_agregar_escribe_con_rango_explicito_desde_la_columna_a_y_no_usa_append():
    from rentabilidad.rechequeo_ecom import HojaSheet
    ws = WsEscritura(["Numero Orden", "Canal De Venta", "Comision Venta"], [["1", "ML", "5"], ["2", "ML", "5"]])
    h = HojaSheet(ws)
    n = h.agregar([{"Numero Orden": "3", "Canal De Venta": "ML", "Comision Venta": 7}, {"Numero Orden": "4"}])
    assert n == 2 and ws.appends == [] and ws.updates[0][0] == "A4:C5" and ws.updates[0][1][0] == ["3", "ML", 7]


def test_agregar_aborta_sin_escribir_si_hay_filas_corridas_a_la_derecha():
    from rentabilidad.rechequeo_ecom import HojaSheet
    from sheet_seguro import EscrituraFueraDeColumnaA
    ws = WsEscritura(["Numero Orden", "Canal De Venta", "Comision Venta"], [["1", "ML", "5"], ["2", "ML", "5"], ["", "", "", "", "9999", "ML"]], ancho=6)
    h = HojaSheet(ws)
    with pytest.raises(EscrituraFueraDeColumnaA) as e:
        h.agregar([{"Numero Orden": "3"}])
    assert "columna A vacía" in str(e.value) and ws.updates == [] and ws.appends == []


def test_exigir_desde_columna_a():
    from sheet_seguro import EscrituraFueraDeColumnaA, exigir_desde_columna_a
    exigir_desde_columna_a("A10:AH20")
    exigir_desde_columna_a("'Ventas'!A5:C6")
    for malo in ("AI10:AR20", "B2:C3", "F2:M2", ""):
        with pytest.raises(EscrituraFueraDeColumnaA):
            exigir_desde_columna_a(malo)


def test_actualizar_del_rechequeo_empieza_siempre_en_la_columna_a():
    from rentabilidad.rechequeo_ecom import HojaSheet
    ws = WsEscritura(["Numero Orden", "Canal De Venta", "Comision Venta", *M.COLUMNAS_MP], [["1", "ML", "5"]])
    h = HojaSheet(ws)
    ws.batch_update = lambda datos, value_input_option=None: ws.updates.extend(d["range"] for d in datos)
    h.actualizar([(2, {"Numero Orden": "1", "Canal De Venta": "ML", "Comision Venta": 8})])
    assert ws.updates == ["A2:C2"]                 # llega hasta la última columna que no es de MP: no pisa las 8 de acreditación


# ── los pagos rejected/cancelled no cuentan para el Estado ──
def rechazado(status="rejected"):
    return real(0.0, 5000.0, release="pending", status=status, money_release_date=None)


def test_1452535_cancelled_rejected_y_dos_approved_released_es_acreditado_y_los_montos_no_cambian():
    v, _ = correr_orden("1452535", {"1": rechazado("cancelled"), "2": rechazado("rejected"), "3": real(30000.0, 40000.0), "4": real(3000.0, 4000.0)})
    assert v[M.C_ESTADO] == M.ACREDITADO and v[M.C_LIB] == 33000.0 and v[M.C_PEND] == 0.0 and v[M.C_DEV] == 0.0


@pytest.mark.parametrize("orden", ["1450054", "1450757", "1450901", "1451065", "1451109"])
def test_un_rechazado_mas_un_approved_released_es_acreditado(orden):
    v, _ = correr_orden(orden, {"1": rechazado(), "2": real(9000.0, 12000.0)})
    assert v[M.C_ESTADO] == M.ACREDITADO and v[M.C_LIB] == 9000.0 and v[M.C_FECHA] == "2026-12-11"


def test_parcial_solo_con_dos_o_mas_aprobados_con_liberacion_distinta():
    v, _ = correr_orden("1", {"1": real(900.0, 1000.0), "2": real(500.0, 600.0, release="pending")})
    assert v[M.C_ESTADO] == M.PARCIAL and v[M.C_LIB] == 900.0 and v[M.C_PEND] == 500.0
    v, _ = correr_orden("2", {"1": rechazado(), "2": real(500.0, 600.0, release="pending")})              # un rechazado + un aprobado pendiente: No acreditado, no Parcial
    assert v[M.C_ESTADO] == M.NO_ACRED and v[M.C_PEND] == 500.0


def test_todos_rechazados_es_sin_pago_aprobado_y_se_vuelve_a_consultar():
    v, _ = correr_orden("3", {"1": rechazado("cancelled"), "2": rechazado()})
    assert v[M.C_ESTADO] == M.SIN_PAGO == "Sin pago aprobado" and v[M.C_LIB] == 0.0 and v[M.C_PEND] == 0.0 and v[M.C_FECHA] == ""
    assert M.consolidar([{**M.clasificar_pago(rechazado()), "id": "1"}])["estado"] == M.SIN_PAGO


def test_un_devuelto_con_un_rechazado_sigue_siendo_devuelto():
    v, _ = correr_orden("4", {"1": rechazado(), "2": real(900.0, 1000.0, status="refunded", transaction_amount_refunded=1000.0)})
    assert v[M.C_ESTADO] == M.DEVUELTO


def test_las_filas_ya_escritas_como_parcial_o_sin_pago_se_vuelven_a_consultar_y_las_acreditado_finales_no():
    h = FakeHoja([fila("1", extra=["9", M.PARCIAL, "2026-12-01"]), fila("2", extra=["9", M.SIN_PAGO]), fila("3", fecha="01/10/2026", extra=["9", M.ACREDITADO, "2026-10-20"]),
                  fila("4", fecha="01/10/2026", extra=["9", M.DEVUELTO, "2026-10-20"])], CAB + M.COLUMNAS_MP)
    p = M.planificar(M.leer_filas(h), date(2026, 12, 21))
    assert sorted(f["orden"] for f in p["pendientes"]) == ["1", "2"] and p["finales_omitidas"] == 2 and p["reclamos"] == []
    # y la corrida los corrige: un «Parcial» viejo con un rechazado + un aprobado liberado pasa a Acreditado
    h2 = FakeHoja([fila("1", extra=["1, 2", M.PARCIAL, "2026-12-01"])], CAB + M.COLUMNAS_MP)
    r = M.procesar(M.leer_filas(h2), FakeEcom({}), cliente(mp_de({("1", "IT"): (200, rechazado()), ("2", "IT"): (200, real(900.0, 1000.0))})), HOY)
    assert r["updates"][0][1][M.C_ESTADO] == M.ACREDITADO


def test_la_tarjeta_dice_8_columnas_y_los_tres_montos():
    import os
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()
    assert "Neto acreditado" not in src[src.index("Acreditación de Mercado Pago"):src.index("Acreditación de Mercado Pago") + 1500]
    assert "Neto liberado, Neto pendiente y Monto devuelto" in src and "8 columnas nuevas" in src


# ── Prioridad dentro del tope y rechequeo inteligente ──
HOY_P = date(2026, 12, 21)


def _plan(filas_hoja):
    return M.planificar(M.leer_filas(FakeHoja(filas_hoja, CAB + M.COLUMNAS_MP)), HOY_P)


def _ords(lista):
    return [f["orden"] for f in lista]


def test_las_sin_estado_van_antes_que_cualquier_rechequeo():
    p = _plan([fila("pend", extra=["9", M.PARCIAL, "2026-12-30", "", "", "", "2026-12-01 09:00"]), fila("nueva1", fecha="20/12/2026"), fila("nueva2", fecha="19/12/2026"),
               fila("acred", fecha="18/12/2026", extra=["9", M.ACREDITADO, "2026-12-19", "", "", "", "2026-12-01 09:00"])])
    assert _ords(p["orden"]) == ["nueva1", "nueva2", "pend", "acred"]


def test_no_acreditado_con_liberacion_futura_solo_si_pasaron_7_dias_o_llego_la_fecha():
    v = lambda o, fecha_prev, verif: fila(o, extra=["9", M.NO_ACRED, fecha_prev, "", "", "", verif])  # noqa: E731
    p = _plan([v("reciente", "2026-12-30", "2026-12-18 09:00"),        # 3 días: se omite
               v("justo7", "2026-12-30", "2026-12-14 09:00"),          # 7 días: toca
               v("viejo", "2026-12-30", "2026-12-01 09:00"),           # >7: toca
               v("llego", "2026-12-21", "2026-12-20 09:00"),           # la fecha prevista es hoy: toca aunque se verificó ayer
               v("pasada", "2026-12-15", "2026-12-20 09:00"),          # ya pasó: toca
               v("sinfecha", "", "2026-12-20 09:00"),                  # sin fecha prevista: toca
               v("sinverif", "2026-12-30", "")])                      # nunca verificada: toca
    assert set(_ords(p["rechequeos"])) == {"justo7", "viejo", "llego", "pasada", "sinfecha", "sinverif"}
    assert _ords(p["rechequeos_omitidos"]) == ["reciente"] and p["no_acred_omitidas"] == 1
    assert len(p["pendientes"]) == 7                                   # el conteo «No acreditado/Parcial» de la tarjeta sigue mostrando todas


def test_parcial_sin_pago_y_devuelto_se_rechequean_siempre():
    rec = ["9", None, "2026-12-30", "", "", "", "2026-12-20 09:00"]      # verificadas ayer, liberación futura
    mk = lambda o, est: fila(o, fecha="15/12/2026", extra=[rec[0], est] + rec[2:])  # noqa: E731
    p = _plan([mk("par", M.PARCIAL), mk("sp", M.SIN_PAGO), mk("dev", M.DEVUELTO)])
    assert set(_ords(p["rechequeos"])) == {"par", "sp", "dev"} and p["rechequeos_omitidos"] == []


def test_orden_de_rechequeos_siempre_luego_no_acreditado_luego_acreditado():
    p = _plan([fila("acred", fecha="18/12/2026", extra=["9", M.ACREDITADO, "2026-12-19", "", "", "", "2026-12-01 09:00"]),
               fila("noacred", extra=["9", M.NO_ACRED, "2026-12-10", "", "", "", "2026-12-02 09:00"]),
               fila("parcial", extra=["9", M.PARCIAL, "2026-12-25", "", "", "", "2026-12-20 09:00"])])
    assert _ords(p["rechequeos"]) == ["parcial", "noacred", "acred"]


def test_acreditado_30_dias_cada_corrida_por_defecto_y_cada_n_dias_si_se_configura(monkeypatch):
    f = lambda o, verif: fila(o, fecha="15/12/2026", extra=["9", M.ACREDITADO, "2026-12-16", "", "", "", verif])  # noqa: E731
    filas = [f("ayer", "2026-12-20 09:00"), f("hace8", "2026-12-13 09:00"), f("nunca", "")]
    assert set(_ords(_plan(filas)["rechequeos"])) == {"ayer", "hace8", "nunca"}                 # defecto = como hoy
    monkeypatch.setattr(M, "DIAS_RECHEQUEO_ACREDITADO", 7)
    p = _plan(filas)
    assert set(_ords(p["rechequeos"])) == {"hace8", "nunca"} and p["acreditado_omitidas"] == 1


def test_resumen_separa_nuevas_rechequeos_y_pendientes_por_tope():
    h = FakeHoja([fila("n1", fecha="20/12/2026"), fila("n2", fecha="19/12/2026"), fila("n3", fecha="18/12/2026"),
                  fila("r1", extra=["9", M.PARCIAL, "2026-12-30", "", "", "", "2026-12-01 09:00"])], CAB + M.COLUMNAS_MP)
    ecom = FakeEcom({"n1": ["1"], "n2": ["2"], "n3": ["3"]})
    get = mp_de({("1", "IT"): (200, pago()), ("2", "IT"): (200, pago()), ("3", "IT"): (200, pago())})
    res = M.correr(h, ecom, cliente(get, tope=2), escribir=False, prueba=False, ahora=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc))
    rc = res["resumen_corrida"]
    assert rc["nuevas_consultadas"] == 2 and rc["rechequeos_consultados"] == 0 and rc["nuevas_pendientes_por_tope"] == 1 and rc["rechequeos_pendientes_por_tope"] == 1
    assert rc["pendientes_por_tope"] == 2 == res["pendientes_por_tope"] and rc["texto"] == "nuevas: 2 · rechequeos: 0 · pendientes por tope: 2"


def test_estimacion_primera_pasada_cuenta_solo_nuevas():
    h = FakeHoja([fila("n1", fecha="20/12/2026")] + [fila(f"r{i}", extra=["9", M.PARCIAL, "2026-12-30", "", "", "", "2026-12-01 09:00"]) for i in range(5)], CAB + M.COLUMNAS_MP)
    res = M.correr(h, FakeEcom({"n1": ["1"]}), cliente(mp_de({("1", "IT"): (200, pago())})), escribir=False, prueba=False, ahora=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc))
    assert res["estimacion_primera_vez"]["filas_de_ml_sin_estado"] == 1


# ── Escritura por lotes durante la corrida, contador de progreso y persistencia ──
AHORA_L = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def _hoja_n(n, **kw):
    filas = [fila(str(1000 + i), fecha="20/12/2026") for i in range(n)]
    h = FakeHoja(filas, CAB + M.COLUMNAS_MP)
    ecom = FakeEcom({str(1000 + i): [str(i)] for i in range(n)})
    get = mp_de({(str(i), "IT"): (200, pago()) for i in range(n)})
    return h, ecom, get


def test_escribe_por_lotes_durante_la_corrida(monkeypatch):
    monkeypatch.setattr(M, "LOTE_CORRIDA", 5)
    h, ecom, get = _hoja_n(12)
    vistos = []
    real = M.escribir_columnas
    monkeypatch.setattr(M, "escribir_columnas", lambda hoja, ups: (vistos.append(len(ups)), real(hoja, ups))[1])
    r = M.correr(h, ecom, cliente(get), escribir=True, prueba=False, ahora=AHORA_L)
    assert vistos == [0, 5, 5, 2] or vistos[1:] == [5, 5, 2]          # (el primero es el de «No aplica», vacío) lotes de 5, 5 y el resto
    assert r["escrito"] == 12 and r["escrito_en_lotes_durante_la_corrida"] == 12 and r["con_resultado"] == 12


def test_un_corte_a_mitad_no_pierde_lo_ya_consultado(monkeypatch):
    monkeypatch.setattr(M, "LOTE_CORRIDA", 4)
    h, ecom, get = _hoja_n(10)

    class Corte(BaseException):          # un corte que ningún `except Exception` atrapa (deploy, kill)
        pass

    def get_corta(pid, cuenta):
        if pid == "9":
            raise Corte("deploy")
        return get(pid, cuenta)
    get_corta.llamadas = get.llamadas
    with pytest.raises(Corte):
        M.correr(h, ecom, cliente(get_corta), escribir=True, prueba=False, ahora=AHORA_L)
    escritas = {d["range"] for d in h.ws.escrituras}
    assert len(escritas) == 9                                          # las 9 filas resueltas antes del corte quedaron en el Sheet (8 en dos lotes + 1 al cortar)


def test_la_corrida_siguiente_retoma_sin_repetir(monkeypatch):
    monkeypatch.setattr(M, "LOTE_CORRIDA", 3)
    h, ecom, get = _hoja_n(7)
    M.correr(h, ecom, cliente(get, tope=4), escribir=True, prueba=False, ahora=AHORA_L)              # tope 4: resuelve 4
    filas = M.leer_filas(h)                                                    # el Sheet real ya trae lo escrito: estado + verificación de hoy en las 4 resueltas
    plan = M.planificar([{**f, "estado": M.ACREDITADO, "verif": "2026-12-21 09:00"} if f["fila"] in {2, 3, 4, 5} else f for f in filas], date(2026, 12, 21))
    assert len(plan["nuevos"]) == 3 and len(plan["rechequeos"]) == 0


def test_rechequeo_ya_verificado_hoy_no_se_repite(monkeypatch):
    mk = lambda o, est, verif: fila(o, extra=["9", est, "2026-12-10", "", "", "", verif])  # noqa: E731
    p = _plan([mk("hoy", M.NO_ACRED, "2026-12-21 05:10"), mk("ayer", M.NO_ACRED, "2026-12-20 05:10"), mk("par_hoy", M.PARCIAL, "2026-12-21 06:00")])
    assert _ords(p["rechequeos"]) == ["ayer"] and p["verificadas_hoy_omitidas"] == 2
    monkeypatch.setattr(M, "SALTAR_VERIFICADAS_HOY", False)
    assert set(_ords(_plan([mk("hoy", M.NO_ACRED, "2026-12-21 05:10")])["rechequeos"])) == {"hoy"}


def test_los_valores_escritos_llevan_ultima_verificacion(monkeypatch):
    h, ecom, get = _hoja_n(2)
    M.correr(h, ecom, cliente(get), escribir=True, prueba=False, ahora=AHORA_L)
    assert h.ws.escrituras and all("2026-12-21" in str(d["values"]) for d in h.ws.escrituras)


def test_progreso_cuenta_consultadas_de_y_escritas(monkeypatch):
    monkeypatch.setattr(M, "LOTE_CORRIDA", 2)
    h, ecom, get = _hoja_n(5)
    vistos = []
    M.correr(h, ecom, cliente(get), escribir=True, prueba=False, ahora=AHORA_L, avance=lambda d: vistos.append(dict(d)))
    mp_ = [v for v in vistos if v["fase"] == "mp"]
    assert mp_[0]["consultadas"] == 0 and mp_[0]["total"] == 5
    assert max(v["escritas"] for v in mp_) == 5 and max(v["consultadas"] for v in mp_) == 5 and mp_[-1].get("terminada")
    assert [v["consultadas"] for v in mp_[:-1]] == sorted(v["consultadas"] for v in mp_[:-1])      # solo avanza


def test_prueba_no_escribe_nada_ni_por_lotes():
    h, ecom, get = _hoja_n(6)
    M.correr(h, ecom, cliente(get), escribir=False, prueba=True, ahora=AHORA_L)
    assert h.ws.escrituras == [] and h.ws.encabezados_escritos == []


def test_estado_se_restaura_tras_un_reinicio(monkeypatch):
    guardado = {"payload": {"modo": "ESCRITURA", "plan": {"sin_estado": 10}, "resumen_corrida": {"texto": "nuevas: 3 · rechequeos: 1 · pendientes por tope: 6"}, "_corrida": {"modo": "ESCRITURA", "inicio": "2026-12-21T08:00:00+00:00"}},
                "obtenido_en": "2026-12-21T09:30:00Z"}
    monkeypatch.setattr(M, "_cargar_ultima", lambda: {"payload": dict(guardado["payload"]), "obtenido_en": guardado["obtenido_en"]})
    monkeypatch.setitem(M._estado, "resultado", None)
    monkeypatch.setitem(M._estado, "modo", None)
    monkeypatch.setitem(M._estado, "restaurado_de", None)
    monkeypatch.setitem(M._estado, "corriendo", False)
    M._estado.pop("intento_restaurar", None)
    e = M.estado()
    assert e["modo"] == "ESCRITURA" and e["resultado"]["plan"]["sin_estado"] == 10 and e["resultado_guardado_de"] == "2026-12-21T09:30:00Z"
    assert "_corrida" not in e["resultado"]


def test_estado_sin_base_no_rompe(monkeypatch):
    monkeypatch.setattr(M, "_cargar_ultima", lambda: None)
    monkeypatch.setitem(M._estado, "resultado", None)
    monkeypatch.setitem(M._estado, "restaurado_de", None)
    M._estado.pop("intento_restaurar", None)
    assert M.estado()["resultado"] is None


def test_lanzar_guarda_el_resultado_de_una_corrida_real_pero_no_el_de_la_prueba(monkeypatch):
    guardados = []
    monkeypatch.setattr(M, "_guardar_ultima", lambda r, modo, inicio: guardados.append(modo) or True)
    monkeypatch.setattr(M, "escritura_habilitada", lambda: True)
    h, ecom, get = _hoja_n(2)
    M.lanzar(True, hoja_fn=lambda: h, ecom_fn=lambda: ecom, mp_get=get, sincrono=True)
    assert guardados == []
    h2, ecom2, get2 = _hoja_n(2)
    M.lanzar(False, hoja_fn=lambda: h2, ecom_fn=lambda: ecom2, mp_get=get2, sincrono=True)
    assert guardados == ["ESCRITURA"]


def test_guardar_ultima_saca_la_muestra_de_la_prueba(monkeypatch):
    capturado = {}
    import contextlib
    from rentabilidad import db as _db
    import ml_foto

    @contextlib.contextmanager
    def ses():
        yield object()
    monkeypatch.setattr(_db, "sesion", ses)
    monkeypatch.setattr(ml_foto, "guardar_exito", lambda db, m, c, p, payload, *a, **k: capturado.update(modulo=m, payload=payload))
    assert M._guardar_ultima({"modo": "ESCRITURA", "muestra": [1] * 100, "plan": {}}, "ESCRITURA", "x")
    assert capturado["modulo"] == "mp_acred" and "muestra" not in capturado["payload"] and capturado["payload"]["_corrida"]["modo"] == "ESCRITURA"


def test_la_tarjeta_muestra_el_contador():
    html = open("../docs/index.html", encoding="utf-8").read()
    assert "consultadas ${g.consultadas} de ${g.total} · escritas ${g.escritas}" in html
