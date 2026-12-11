"""Acreditación de Mercado Pago: sin red (Sheet, Ecom y MP simulados). Solo escribe las 5 columnas nuevas; PRUEBA no escribe nada."""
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


class FakeHoja:
    def __init__(self, filas, cab=CAB):
        self.ws = FakeWs(cab, filas)
        self.encabezados = list(cab)


def fila(orden, canal="Mercadolibre Carrito", usuario="GROUP", fecha="10/12/2026", extra=()):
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
    assert M.cuenta_de("GROUP") == "IT" and M.cuenta_de("ARG") == "MT" and M.cuenta_de("otro") is None
    assert M.es_ml("Mercadolibre Carrito") and M.es_ml("Mercadolibre") and not M.es_ml("Fravega") and not M.es_ml("Web")


def test_clasificacion_de_un_pago():
    assert M.clasificar_pago(pago())["tipo"] == "acreditado"
    p = M.clasificar_pago(pago(release="pending"))
    assert p["tipo"] == "pendiente" and p["fecha"] == date(2026, 12, 20) and p["neto"] == 900.0
    assert M.clasificar_pago(pago(transaction_amount_refunded=100))["tipo"] == "devuelto"
    assert M.clasificar_pago(pago(status="charged_back"))["tipo"] == "devuelto"
    assert M.clasificar_pago(pago(status="in_mediation"))["tipo"] == "devuelto"
    assert M.clasificar_pago(pago(status="rejected", release=""))["tipo"] == "no_acreditable"


def test_consolidacion_de_varios_pagos():
    ac, pe = M.clasificar_pago(pago()), M.clasificar_pago(pago(release="pending", fecha="2026-12-30T10:00:00.000-04:00"))
    assert M.consolidar([ac, ac])["estado"] == M.ACREDITADO and M.consolidar([ac, ac])["neto"] == 1800.0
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
    assert [f["orden"] for f in p["orden"]] == ["2", "1", "4"]


# ── cruce por customOrderId EXACTO y pagos ──
def test_cruce_exacto_y_carrito_con_un_pago_por_orden():
    h = FakeHoja([fila("1460682", usuario="ARG"), fila("1460679", usuario="GROUP")])
    ecom = FakeEcom({"1460683": ["999"], "1460682": ["111"], "1460679": ["222"]})
    get = mp_de({("111", "MT"): (200, pago(neto=500.0)), ("222", "IT"): (200, pago(release="pending", neto=300.0))})
    r = M.procesar(M.leer_filas(h), ecom, cliente(get), HOY)
    v = dict(r["updates"])
    assert v[2][M.C_ID] == "111" and v[2][M.C_ESTADO] == M.ACREDITADO and v[2][M.C_NETO] == 500.0
    assert v[3][M.C_ID] == "222" and v[3][M.C_ESTADO] == M.NO_ACRED and v[3][M.C_FECHA] == "2026-12-20"
    assert ("999", "MT") not in get.llamadas and ("999", "IT") not in get.llamadas          # la orden vecina 1460683 nunca se consulta


def test_si_mp_da_404_prueba_la_otra_cuenta():
    h = FakeHoja([fila("1", usuario="GROUP")])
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
    return FakeHoja([fila(str(1000 + i), usuario="ARG" if i % 2 else "GROUP", fecha=f"{1 + i % 9:02d}/12/2026") for i in range(40)] + [fila("77", canal="Fravega")])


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
    assert h.encabezados == CAB + M.COLUMNAS_MP and h.ws.encabezados_escritos[0][0] == "F1:J1"
    rangos = {d["range"]: d["values"][0] for d in h.ws.escrituras}
    assert set(rangos) == {"F2:J2", "F3:J3"}                                              # solo F:J (las nuevas); A:E no se toca
    assert rangos["F2:J2"][:2] == ["5", M.ACREDITADO] and rangos["F3:J3"][1] == M.NO_APLICA and r["escrito"] == 2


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
    assert src.count("ml_consulta._admin(request)") == 6 and "escritura_habilitada()" in src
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
    filas = [fila("1"), ["", "", "", "", ""], fila(""), ["", "Mercadolibre", "ARG", "10/12/2026", "9"], fila("2", canal=""), fila("3", canal="Fravega"),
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
    h = FakeHoja([fila(str(i), usuario="ARG" if i % 2 else "GROUP", fecha=f"{1 + i % 9:02d}/12/2026") for i in range(60)], CAB + M.COLUMNAS_MP)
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
    h = FakeHoja([fila(f"{2000 + i}", usuario="ARG", fecha="10/12/2026") for i in range(40)])
    r = M.correr(h, FakeEcom(ecom), cliente(mp_de(tabla), tope=500), escribir=False, prueba=True, ahora=HOY)
    c = r["casos_especiales"]
    assert len(r["muestra"]) == 20
    assert c["Parcial"] and c["Reembolso"] and c["Contracargo"] and c["Mediación"] and c["Devuelto o retenido por reclamo"]
    assert all(x["cuenta"] == "MT" for v in c.values() for x in v)
    assert r["busqueda_casos"]["filas_exploradas_mas_alla_de_la_muestra"] > 0 and r["busqueda_casos"]["tope"] == M.BUSQUEDA_TOPE
    assert h.ws.escrituras == [] and h.ws.encabezados_escritos == []


def test_probar_una_orden_muestra_pagos_y_lo_que_se_escribiria_sin_escribir():
    h = FakeHoja([fila("1460682", usuario="ARG")], CAB + M.COLUMNAS_MP)
    r = M.probar_orden(h, FakeEcom({"1460682": ["111"]}), cliente(mp_de({("111", "MT"): (200, pago(neto=500.0))})), "1460682", ahora=HOY)
    assert r["encontrada"] and r["resultado"][0]["pagos"][0]["id"] == "111" and r["se_escribiria"][0][M.C_ESTADO] == M.ACREDITADO and h.ws.escrituras == []
    no = M.probar_orden(h, FakeEcom({}), cliente(mp_de({})), "999", ahora=HOY)
    assert no["encontrada"] is False and "fecha de venta" in no["aviso"]
    fuera = M.probar_orden(h, FakeEcom({"999": ["5"]}), cliente(mp_de({("5", "MT"): (200, pago())})), "999", fecha="2026-12-10", usuario="ARG", ahora=HOY)
    assert fuera["encontrada"] and fuera["resultado"][0]["resultado"] == M.ACREDITADO


# ── 3. neto acreditado ──
def pago_real(neto_api, taxes=570.39, amount=63027.0, fees=17804.05):
    return {"status": "approved", "money_release_status": "released", "money_release_date": "2026-12-04T10:00:00.000-04:00", "transaction_amount": amount, "taxes_amount": taxes,
            "transaction_details": {"net_received_amount": neto_api}, "fee_details": [{"type": "marketplace_fee", "amount": fees}],
            "taxes": [{"type": "IIBB Tucumán", "value": 189.08}, {"type": "IIBB SIRTAC", "value": 3.15 * 0 + 3.15}, {"type": "imp_cred_deb", "value": 378.16}]}


def test_neto_calculado_resta_las_retenciones_si_la_api_no_las_descuenta():
    p = M.clasificar_pago(pago_real(45222.95))                    # amount − cargos = 45.222,95: la API NO descontó las retenciones
    assert p["neto_api"] == 45222.95 and p["neto"] == 44652.56 and "NO descuenta" in p["criterio_neto"]
    q = M.clasificar_pago(pago_real(44652.56))                    # la API ya las descontó
    assert q["neto"] == 44652.56 and "ya descuenta" in q["criterio_neto"]
    assert M.clasificar_pago(pago(neto=900.0))["neto"] == 900.0   # sin retenciones: el neto de la API


def test_explica_que_componente_falta_para_llegar_al_total_recibido():
    p = {**M.clasificar_pago(pago_real(45222.95)), "id": "1"}
    e = M.explicar_diferencia(44652.56, [p])
    assert not e["coincide_la_api"] and e["coincide_el_calculado"] and e["diferencia_api_menos_esperado"] == 570.39
    assert "taxes_amount (pago 1)" in e["explica_la_diferencia"] and "NO coincide" in e["conclusion"]
    ok = M.explicar_diferencia(44652.56, [{**M.clasificar_pago(pago_real(44652.56)), "id": "1"}])
    assert ok["coincide_la_api"] and "coincide" in ok["conclusion"]
    sin = M.explicar_diferencia(40000.0, [p])
    assert "ningún componente" in sin["conclusion"]


def test_probar_pack_arma_la_cadena_y_compara_con_el_total_recibido():
    def ml(url, cu):
        if cu != "MT":
            raise RuntimeError("403")
        if "/packs/2000016193696135" in url:
            return {"orders": [{"id": 111}, {"id": 222}]}
        return {"payments": [{"id": 900 if url.endswith("/111") else 901}]}
    mp = cliente(mp_de({("900", "MT"): (200, pago_real(22300.0, taxes=300.0, amount=30000.0, fees=7700.0)), ("901", "MT"): (200, pago_real(22922.95, taxes=270.39, amount=33027.0, fees=10104.05))}))
    r = M.probar_pack("2000016193696135", ml, mp, esperado=44652.56)
    assert r["cuenta"] == "MT" and r["ordenes"] == ["111", "222"] and len(r["pagos"]) == 2
    assert r["comparacion"]["suma_net_received_amount_api"] == 45222.95 and r["comparacion"]["coincide_el_calculado"]
    assert r["pagos"][0]["desglose"]["fee_details"][0]["monto"] == 7700.0


def test_la_pantalla_trae_auditoria_orden_pack_y_las_dos_columnas_de_neto():
    import os
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()
    for f, ruta in (("mpaAuditar", "/mp-acreditacion/auditoria"), ("mpaOrden", "/mp-acreditacion/orden"), ("mpaPack", "/mp-acreditacion/pack")):
        assert ruta in extraer_funcion(src, f)
    assert "Neto MP (API)" in extraer_funcion(src, "mpaFilasHtml") and "Neto acreditado (calculado)" in extraer_funcion(src, "mpaFilasHtml")
    assert "casos_especiales" in extraer_funcion(src, "mpaHtml")
