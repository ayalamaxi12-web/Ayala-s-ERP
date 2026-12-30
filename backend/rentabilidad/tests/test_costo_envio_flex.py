"""Costo Envio de ventas Flex (self_service): ingesta (regla + respaldo) y corrección del historial (simulación sin escribir, aplicación con auditoría, exclusión mutua)."""
import re
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest

from rentabilidad import correccion_costo_cero as CC
from rentabilidad import correccion_costo_envio_flex as F
from rentabilidad import ingesta_ecom_api as I
from rentabilidad.export_ventas_ecom import COLUMNAS
from rentabilidad.models import CorreccionCostoEnvio, VentaEcom
from rentabilidad.persistencia import recalcular_venta_ecom
from rentabilidad.rechequeo_ecom import HojaSheet

D = Decimal


def _orden(list_cost, cost=0, cargo_envio=None):
    pagos = []
    if cargo_envio is not None:
        pagos = [{"details": {"charges_details": [{"type": "shipping", "accounts": {"from": "collector"}, "amounts": {"original": cargo_envio, "refunded": 0}}]}}]
    return {"shipping": {"listCost": list_cost, "cost": cost}, "payments": pagos}


# ── ingesta ──
def test_flex_da_cero_en_todas_las_ramas():
    assert I._costo_envio_ml_detalle(_orden(6291), False, True) == (D(0), "flex_self_service")                    # MP no cobró y no es Full (listCost − cost)
    assert I._costo_envio_ml_detalle(_orden(6291, cargo_envio=6291), False, True)[0] == D(0)                       # aunque MP trajera un cargo
    assert I._costo_envio_ml_detalle(_orden(6291), True, True)[0] == D(0)


def test_cross_docking_y_fulfillment_siguen_con_cargo_real():
    assert I._costo_envio_ml_detalle(_orden(0, 5000, cargo_envio=11748.89), False, False) == (D("11748.89") - D(5000), "cargo_mp")
    assert I._costo_envio_ml_detalle(_orden(4491), False, False) == (D(4491), "listcost_menos_cost")               # no es Flex: se mantiene (cross_docking sin cargo en MP)
    assert I._costo_envio_ml_detalle(_orden(9000), True, False) == (D(0), "full")


def test_respaldo_por_monto_exacto_solo_si_no_se_sabe_el_tipo():
    for m in (4491, 6291, 8091, 8990):
        assert I._costo_envio_ml_detalle(_orden(m), False, None) == (D(0), "flex_por_monto_exacto")
    assert I._costo_envio_ml_detalle(_orden(5000), False, None) == (D(5000), "listcost_menos_cost")                # otro monto: no se toca
    assert I._costo_envio_ml_detalle(_orden(6291), False, False)[0] == D(6291)                                      # tipo conocido y NO Flex: el monto no alcanza
    assert I._costo_envio_ml_detalle(_orden(10782, 4491), False, None) == (D(0), "flex_por_monto_exacto")


def test_wrapper_y_cuenta_de_reglas_en_la_fila():
    assert I._costo_envio_mercadolibre(_orden(6291), False, True) == D(0)
    assert I._costo_envio_mercadolibre(_orden(6291), False) == D(0)       # sin tipo → respaldo
    reglas: dict = {}
    orden = {"id": "9", "customOrderId": "1", "created": "2026-12-01 10:00:00", "owner": next(iter(I._OWNERS_MERCADOLIBRE)), "paymentStatus": "x", "shipping": {"listCost": 6291, "cost": 0},
             "payments": [], "orderLists": [{"quantity": 1, "subtotal": 100, "subtotalSinImpuestos": 82, "variant": {"sku": "A", "cost": 5, "product": {"sku": "A"}}, "listing": {}}]}
    f = I._fila_desde_orden(orden, D(1500), {}, {}, frozenset(), {"9"}, reglas)
    assert f.costo_envio == D(0) and reglas == {"flex_self_service": 1}
    f2 = I._fila_desde_orden(orden, D(1500), {}, {}, frozenset(), set(), {})
    assert f2.costo_envio == D(6291)


def test_ids_flex_usa_el_mismo_filtro_que_full(monkeypatch):
    pedidos = []

    class Cli:
        def graphql(self, q, v):
            pedidos.append(v.get("filters"))
            return {"orders": {"find": {"pageInfo": {"count": 1}, "data": [{"id": "77"}] if v["page"] == 1 else []}}}
    assert I.ids_flex(Cli(), date(2026, 12, 1), date(2026, 12, 2), 30) == {"77"}
    assert all(p == [{"filter": "logistic_type", "values": ["self_service"]}] for p in pedidos)


# ── historial ──
def _v(o, envio, neto=D(1000), dia=date(2026, 12, 10), usuario="GLOBALELECTRONICSGROUP", **kw):
    base = dict(periodo="2026-12", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(10), comision_venta=D(1000), costo_envio=D(envio), precio_final=D(121000),
                precio_sin_iva=D(100000), tc=D(1500), unidades=1, usuario_integracion=usuario, canal_de_venta="Mercadolibre", origen_comision="API", neto=neto)
    base.update(kw)
    return VentaEcom(**base)


CENSO = {"res": {"1": "s1", "2": "s2", "3": "s3", "4": "s4", "1460157": "s1", "5": "s5", "7": "s1"},
         "envios": {"s1": ["self_service", "me2"], "s2": ["self_service", "me2"], "s3": ["cross_docking", "me2"], "s4": ["self_service", "me2"], "s5": ["self_service", "me2"]}, "sin": {"9": "x"}}


@pytest.fixture()
def datos(db_session):
    db_session.add_all([_v("1", 6291), _v("2", 4491, usuario="GLOBALELECTRONICSARG", dia=date(2026, 11, 25)), _v("3", 5000), _v("4", 8091, neto=None), _v("6", 6291),
                        _v("1460157", 6291), _v("5", 0), _v("7", 6291, excluido=True)])
    db_session.commit()
    for v in db_session.query(VentaEcom).all():
        if v.neto is not None:
            recalcular_venta_ecom(db_session, v)
    db_session.commit()
    return db_session


def test_simulacion_filas_cuentas_y_no_escribe(datos):
    antes = {v.numero_orden: (v.costo_envio, v.neto) for v in datos.query(VentaEcom).all()}
    r = F.simular(datos, CENSO, {"1", "2"})
    datos.rollback()
    assert [p["numero_orden"] for p in r["corregir"]] == ["2", "1"] or {p["numero_orden"] for p in r["corregir"]} == {"1", "2"}
    assert {p["numero_orden"] for p in r["a_mano"]} == {"4"}                                       # sin neto
    assert [p["numero_orden"] for p in r["recalcular_desde_ecom"]] == ["1460157"]                  # aparte, no aplica
    assert r["resumen"]["por_cuenta"]["IT"]["filas"] == 1 and r["resumen"]["por_cuenta"]["MT"]["filas"] == 1
    assert set(r["resumen"]["por_mes"]) == {"2026-11", "2026-12"} and r["resumen"]["impacto_total_rentabilidad"] > 0
    p = next(x for x in r["corregir"] if x["numero_orden"] == "1")
    assert p["costo_envio_nuevo"] == 0 and p["neto_nuevo"] > p["neto_viejo"] and "RECALCULAR DESDE ECOM" in r["informe"]
    assert antes == {v.numero_orden: (v.costo_envio, v.neto) for v in datos.query(VentaEcom).all()}
    assert datos.query(CorreccionCostoEnvio).count() == 0


def test_simular_desde_limita_el_plan_a_la_cola_nueva(datos):
    r = F.simular(datos, CENSO, {"1", "2"}, desde=date(2026, 12, 1))
    datos.rollback()
    assert {p["numero_orden"] for p in r["corregir"]} == {"1"}                       # la «2» es de noviembre: queda afuera
    assert {p["numero_orden"] for p in F.simular(datos, CENSO, None, desde=date(2026, 12, 11))["corregir"]} == set()


def test_recalculo_solo_cambia_columnas_que_dependen_del_envio(datos):
    v = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    viejo = {k: getattr(v, k) for k in F.CAMPOS_ERP}
    v.costo_envio = D(0)
    recalcular_venta_ecom(datos, v)
    for k in ("imp_cheque", "iibb", "costo_total"):
        assert getattr(v, k) == viejo[k], k
    assert v.neto > viejo["neto"] and v.rentabilidad > viejo["rentabilidad"] and v.pct_rentabilidad > viejo["pct_rentabilidad"]
    assert set(F.COLUMNAS_ENVIO) <= {t for t, _ in COLUMNAS}


class WS:
    def __init__(self, cab, filas):
        self.title, self.cab, self.filas, self.escrituras = "Rentabilidad", cab, filas, []

    def row_values(self, n):
        return list(self.cab)

    def col_values(self, i, value_render_option=None):
        return [self.cab[i - 1]] + [f[i - 1] if i - 1 < len(f) else "" for f in self.filas]

    def batch_get(self, rangos, value_render_option=None):
        from gspread.utils import a1_to_rowcol
        return [[list(self.filas[a1_to_rowcol(r.split(":")[0])[0] - 2])] for r in rangos]

    def batch_update(self, datos, value_input_option=None):
        from gspread.utils import a1_to_rowcol
        for d in datos:
            a, _ = d["range"].split(":")
            r, c1 = a1_to_rowcol(a)
            for k, v in enumerate(d["values"][0]):
                self.filas[r - 2][c1 - 1 + k] = v
            self.escrituras.append(d["range"])


def _hoja(ordenes):
    cab = [t for t, _ in COLUMNAS] + ["Acreditacion MP"]
    i = {t: n for n, t in enumerate(cab)}
    filas = []
    for o in ordenes:
        f = [""] * len(cab)
        f[i["Numero Orden"]], f[i["Costo Envio"]], f[i["Rentabilidad"]], f[i["Acreditacion MP"]], f[i["imp ch"]] = o, 6291, 1, "NO TOCAR", 777
        filas.append(f)
    return HojaSheet(WS(cab, filas)), i


def _factory(db):
    @contextmanager
    def f():
        yield db
    return f


def test_aplicar_erp_y_sheet_con_auditoria_y_sin_repetir(datos):
    plan = F.simular(datos, CENSO, {"1", "2"})
    hoja, i = _hoja(["1", "99"])
    lote = F.preparar_lote(datos, plan["corregir"] + plan["recalcular_desde_ecom"])
    datos.commit()
    assert datos.query(CorreccionCostoEnvio).count() == 2                                            # 1460157 nunca entra al lote
    r = F.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))
    assert r["procesadas"] == 2
    v1 = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    assert v1.costo_envio == 0 and v1.neto is not None
    assert datos.query(VentaEcom).filter_by(numero_orden="1460157").one().costo_envio == 6291          # sin confirmar: no se toca
    ws = hoja.ws
    f = ws.filas[0]
    assert float(f[i["Costo Envio"]] or 0) == 0 and f[i["Costo Envio"]] != 6291
    assert f[i["Acreditacion MP"]] == "NO TOCAR" and f[i["imp ch"]] == 777 and f[i["Numero Orden"]] == "1"     # solo columnas del envío
    assert ws.filas[1][i["Costo Envio"]] == 6291                                                         # otra orden intacta
    a = {x.numero_orden: x for x in datos.query(CorreccionCostoEnvio).all()}
    assert a["1"].estado == "completa" and a["1"].costo_envio_viejo == 6291 and a["1"].valores_sheet_viejos["2"]["Costo Envio"] == 6291 and a["1"].valores_erp_viejos["costo_envio"] is not None
    assert a["2"].sheet_estado == "no_esta_en_el_sheet" and a["2"].estado == "completa"
    n = len(ws.escrituras)
    assert F.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))["procesadas"] == 0 and len(ws.escrituras) == n
    assert "1" not in {p["numero_orden"] for p in F.simular(datos, CENSO, None)["corregir"]}


def test_fila_corrida_no_se_pisa(datos):
    plan = F.simular(datos, CENSO, {"1"})
    hoja, i = _hoja(["1"])
    lote = F.preparar_lote(datos, plan["corregir"])
    datos.commit()
    hoja.ws.filas[0][i["Numero Orden"]] = "999"
    F.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))
    assert hoja.ws.escrituras == [] and datos.query(CorreccionCostoEnvio).filter_by(numero_orden="1").one().estado == "error"


def test_exclusion_mutua_con_todas_las_herramientas(monkeypatch):
    import ml_censo_envio
    import mp_acreditacion as MA
    monkeypatch.setitem(MA._estado, "corriendo", True)
    assert any("acreditación" in b for b in F.bloqueos())
    monkeypatch.setitem(MA._estado, "corriendo", False)
    monkeypatch.setattr(ml_censo_envio, "corriendo", lambda: True)
    assert any("censo" in b for b in F.bloqueos())
    monkeypatch.setattr(ml_censo_envio, "corriendo", lambda: False)
    assert any("Agregar" in b for b in F.bloqueos(lambda: True)) and F.bloqueos() == []
    monkeypatch.setitem(CC._estado, "corriendo", True)                                  # costo 0 corriendo → Flex no arranca
    assert any("costo 0" in b for b in F.bloqueos())
    assert F.correr_lote("x", lambda: None)["status"] == "bloqueada"
    monkeypatch.setitem(CC._estado, "corriendo", False)
    monkeypatch.setitem(F._estado, "corriendo", True)                                   # Flex corriendo → nadie más arranca
    assert any("Flex" in b for b in CC.bloqueos()) and CC.corriendo() and F.correr_lote("x", lambda: None)["status"] == "ya_corriendo"
    assert MA.lanzar(True)["status"] == "bloqueada_por_censo"
    assert ml_censo_envio.lanzar(sincrono=True)["status"] == "bloqueada_por_acreditacion"


def test_correr_lote_completo_y_frenar(datos):
    plan = F.simular(datos, CENSO, None)
    lote = F.preparar_lote(datos, plan["corregir"])
    datos.commit()
    F.correr_lote(lote, lambda: None, db_factory=_factory(datos), costo_operacion_fn=lambda db: D(0), sincrono=True, pausa=0)
    e = F.estado(_factory(datos))
    assert e["termino"] == "completo" and e["conteo"].get("completa") == 2 and not e["corriendo"] and F.frenar()["status"] == "no_corre"


def test_solo_lectura_en_la_simulacion():
    src = open(F.__file__, encoding="utf-8").read()
    sim = src[src.index("def simular("):src.index("def _p(")]
    assert not re.search(r"\.(add|delete|commit|flush)\(", sim) and "requests" not in src


def test_erp_en_0_y_sheet_pendiente_se_separa_se_aplica_solo_al_sheet_y_lista_candidatas(datos):
    """«ya_en_0» miraba solo el ERP: si el Sheet todavía trae el envío, la fila cuenta como a corregir EN EL SHEET (sin tocar el ERP), con el valor anterior en la auditoría."""
    datos.add_all([_v("8", 0, usuario="MERCADOECOMSA"), _v("9", 0), _v("10", 8091, usuario="MERCADOECOMSA")])           # 8: ERP 0 fuera del censo, Sheet 8091 · 9: ERP 0 y Sheet 0 · 10: ERP aún con envío exacto, fuera del censo
    datos.commit()
    for v in datos.query(VentaEcom).filter(VentaEcom.numero_orden.in_(["8", "9", "10"])).all():
        recalcular_venta_ecom(datos, v)
    datos.commit()
    hoja, i = _hoja(["5", "8", "9"])
    hoja.ws.filas[1][i["Costo Envio"]] = 8091
    hoja.ws.filas[2][i["Costo Envio"]] = 0
    ws_antes = [list(f) for f in hoja.ws.filas]
    r = F.simular(datos, CENSO, set(hoja.numeros), None, F.leer_celdas(hoja))
    assert {p["numero_orden"] for p in r["sheet_pendiente"]} == {"5", "8"} and hoja.ws.filas == ws_antes
    assert r["resumen"]["ya_en_0_en_erp_pendiente_en_el_sheet"] == 2 and r["resumen"]["sheet_pendiente_fuera_del_censo"] == 1 and "9" not in {p["numero_orden"] for p in r["sheet_pendiente"]}
    sp, cp = r["resumen"]["sheet_pendiente_por"], r["resumen"]["candidatas_por_monto_por"]           # tablas por cuenta y por mes también para lo pendiente y lo que está fuera del censo (solo informe)
    assert sum(v["filas"] for v in sp["por_cuenta"].values()) == 2 and sum(v["filas"] for v in sp["por_mes"].values()) == 2 and sum(v["filas"] for v in sp["por_cuenta_y_mes"].values()) == 2
    assert round(sum(v["costo_envio"] for v in sp["por_cuenta"].values()), 2) == r["resumen"]["sheet_pendiente_envio"]
    assert sum(v["filas"] for v in cp["por_cuenta"].values()) == r["resumen"]["candidatas_por_monto_fuera_del_censo"] == 2
    assert "PENDIENTES EN EL SHEET" in r["informe"] and "FUERA DEL CENSO CON MONTO DE FLEX" in r["informe"]
    assert {p["numero_orden"] for p in r["candidatas_por_monto_fuera_del_censo"]} == {"6", "10"} and "10" not in {p["numero_orden"] for p in r["corregir"]}
    lote = F.preparar_lote(datos, r["corregir"] + r["sheet_pendiente"])
    erp_antes = {v.numero_orden: (v.costo_envio, v.neto, v.rentabilidad) for v in datos.query(VentaEcom).all()}
    F.aplicar_tanda(_factory(datos), hoja, lote, 100, lambda db: D(0))
    assert {v.numero_orden: (v.costo_envio, v.neto, v.rentabilidad) for v in datos.query(VentaEcom).all() if v.numero_orden in ("5", "8")} == {k: erp_antes[k] for k in ("5", "8")}     # el ERP no cambia
    assert float(hoja.ws.filas[0][i["Costo Envio"]] or 0) == 0 and float(hoja.ws.filas[1][i["Costo Envio"]] or 0) == 0
    a = {x.numero_orden: x for x in datos.query(CorreccionCostoEnvio).filter_by(lote=lote)}
    assert a["8"].estado == "completa" and a["8"].valores_sheet_viejos["3"]["Costo Envio"] == 8091 and a["8"].detalle == {"tipo": "sheet_pendiente"}


def test_incluir_suma_las_recalcular_confirmadas(datos):
    r = F.simular(datos, CENSO, None, None, None, frozenset({"1460157"}))
    assert "1460157" in {p["numero_orden"] for p in r["corregir"]} and not r["recalcular_desde_ecom"]


def test_septiembre_en_el_censo_como_self_service_se_corrige_igual_que_octubre_a_diciembre(datos):
    """El plan no filtra por mes: una venta de septiembre que el censo marca self_service entra en «se corrigen» (y en el Aplicar) como cualquier otra."""
    datos.add_all([_v("S1", 8091, dia=date(2026, 9, 12), periodo="2026-09")])
    datos.commit()
    censo = {**CENSO, "res": {**CENSO["res"], "S1": "sS"}, "envios": {**CENSO["envios"], "sS": ["self_service", "me2"]}}
    r = F.simular(datos, censo, None, None, None)
    assert "S1" in {p["numero_orden"] for p in r["corregir"]} and "S1" not in {p["numero_orden"] for p in r["candidatas_por_monto_fuera_del_censo"]}


def test_fuera_del_censo_dice_por_que_y_separa_las_que_el_censo_vio_como_otro_tipo(datos):
    datos.add_all([_v("C1", 8091, usuario="MERCADOECOMSA"), _v("C2", 6291, dia=date(2026, 10, 5)), _v("C3", 4491, dia=date(2026, 10, 6)), _v("C4", 8091, dia=date(2026, 11, 3)), _v("C5", 6291, dia=date(2026, 12, 1))])
    datos.commit()
    censo = {**CENSO, "res": {**CENSO["res"], "C3": "sX"}, "envios": {**CENSO["envios"], "sX": ["xd_drop_off", "me2"]}, "sin": {**CENSO["sin"], "C4": "sin Id Pago MP en el Sheet (todavía no acreditada)"}}
    hoja, i = _hoja(["C2", "C3", "C4", "C5"])
    hoja.ws.filas[0][i["Costo Envio"]] = 0                                 # C2: en el Sheet con envío 0
    r = F.simular(datos, censo, set(hoja.numeros), None, F.leer_celdas(hoja))
    por = {p["numero_orden"]: p["motivo_fuera_del_censo"] for p in r["candidatas_por_monto_fuera_del_censo"]}
    assert "no está en el Sheet" in por["C1"] or "cuenta no vinculada" in por["C1"]
    assert "Costo Envio 0" in por["C2"] and "sin Id Pago MP" in por["C4"] and "todavía sin consultar" in por["C5"]
    assert "C3" not in por and [p["numero_orden"] for p in r["en_censo_otro_tipo"]] == ["C3"] and r["en_censo_otro_tipo"][0]["tipo_logistico"] == "xd_drop_off / me2"
    assert r["resumen"]["en_censo_otro_tipo"] == 1 and sum(v["filas"] for v in r["resumen"]["candidatas_por_motivo"].values()) == len(por)
    assert "En el censo como OTRO tipo logístico" in r["informe"]


def test_septiembre_solo_en_el_erp_se_corrige_solo_el_erp_y_las_del_sheet_en_0_no_escriben_el_sheet(datos):
    """A1/A2: una venta de septiembre que NO está en el Sheet (censada por el ERP+Ecom+ML) se corrige solo en el ERP; una con Costo Envio 0 en el Sheet y envío en el ERP, también, sin escribir el Sheet."""
    datos.add_all([_v("S1", 8091, dia=date(2026, 9, 12), periodo="2026-09"), _v("O1", 6291, dia=date(2026, 10, 7), usuario="GLOBALELECTRONICSARG")])
    datos.commit()
    censo = {**CENSO, "res": {**CENSO["res"], "S1": "sS", "O1": "sO"}, "envios": {**CENSO["envios"], "sS": ["self_service", "me2"], "sO": ["self_service", "me2"]}}
    hoja, i = _hoja(["O1"])
    hoja.ws.filas[0][i["Costo Envio"]] = 0
    r = F.simular(datos, censo, set(hoja.numeros), None, F.leer_celdas(hoja))
    por = {p["numero_orden"]: p for p in r["corregir"]}
    assert por["S1"]["en_sheet"] is False and por["S1"]["solo_erp"] is False and por["O1"]["solo_erp"] is True
    m = r["resumen"]
    assert m["se_corrigen_solo_erp"] == 1 and m["se_corrigen_solo_erp_envio"] == 6291.0 and m["se_corrigen_y_no_estan_en_el_sheet_por_mes"].get("2026-09") == 1 and "SOLO en el ERP" in r["informe"]
    lote = F.preparar_lote(datos, [por["S1"], por["O1"]])
    datos.commit()
    escrituras = len(hoja.ws.escrituras)
    F.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))
    a = {x.numero_orden: x for x in datos.query(CorreccionCostoEnvio).all()}
    assert a["S1"].estado == "completa" and a["S1"].sheet_estado == "no_esta_en_el_sheet" and a["O1"].estado == "completa" and a["O1"].sheet_estado == "ya_en_0_en_el_sheet"
    assert datos.query(VentaEcom).filter_by(numero_orden="S1").one().costo_envio == 0 and datos.query(VentaEcom).filter_by(numero_orden="O1").one().costo_envio == 0
    assert len(hoja.ws.escrituras) == escrituras                                                                     # el Sheet no se tocó


def test_mercadoecomsa_confirmada_por_ecom_se_incluye_sola_y_se_muestra_aparte(datos):
    datos.add_all([_v("M1", 8091, usuario="MERCADOECOMSA", dia=date(2026, 9, 3), periodo="2026-09"), _v("M2", 6291, usuario="MERCADOECOMSA", dia=date(2026, 9, 4), periodo="2026-09")])
    datos.commit()
    censo = {**CENSO, "ecom_flex": {"M1": True, "M2": False}}
    r = F.simular(datos, censo, {"1"}, None, None)
    por = {p["numero_orden"]: p for p in r["corregir"]}
    assert "M1" in por and por["M1"]["confirmada_por_ecom"] is True and "M2" not in por and por["1"]["confirmada_por_ecom"] is False       # sin ?incluir_ecom=1
    assert [p["numero_orden"] for p in r["confirmadas_por_ecom"]] == ["M1"] and r["resumen"]["confirmadas_por_ecom"] == 1 and r["resumen"]["confirmadas_por_ecom_envio"] == 8091.0
    assert "Confirmadas por Ecom como Flex" in r["informe"] and por["M1"]["en_sheet"] is False
    motivos = {p["numero_orden"]: p["motivo_fuera_del_censo"] for p in r["candidatas_por_monto_fuera_del_censo"]}
    assert "NO es self_service" in motivos["M2"] and "M1" not in motivos
    lote = F.preparar_lote(datos, [por["M1"]])
    datos.commit()
    hoja, _ = _hoja(["1"])
    escrituras = len(hoja.ws.escrituras)
    F.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))
    assert datos.query(VentaEcom).filter_by(numero_orden="M1").one().costo_envio == 0 and len(hoja.ws.escrituras) == escrituras               # solo ERP: no está en el Sheet


def test_las_recalcular_desde_ecom_dicen_que_regla_les_toca_hoy(datos):
    r = F.simular(datos, CENSO, None)
    x = r["recalcular_desde_ecom"][0]
    assert x["numero_orden"] == "1460157" and x["regla_hoy"].startswith("self_service") and x["tipo_logistico_censo"] == "self_service / me2"
