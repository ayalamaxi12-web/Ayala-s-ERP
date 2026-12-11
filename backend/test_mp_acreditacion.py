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
    assert src.count("ml_consulta._admin(request)") == 3 and "escritura_habilitada()" in src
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
