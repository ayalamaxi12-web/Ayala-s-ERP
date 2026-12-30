"""Criterio de IVA: marca por venta, reexpresión del histórico (simular/aplicar con auditoría), desglose de neto por orden y leyenda del Sheet."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest

from rentabilidad import correccion_costo_cero as CC
from rentabilidad import correccion_costo_envio_flex as F
from rentabilidad import correccion_iva_cargos as V
from rentabilidad import desglose_neto as DN
from rentabilidad import leyenda_sheet as LS
from rentabilidad.calculators import CORTE_CARGOS_SIN_IVA, LineaEcomInput, RentabilidadEcomCalculator, criterio_sin_iva
from rentabilidad.export_ventas_ecom import COLUMNAS, _fila
from rentabilidad.models import CorreccionIvaCargos, ParametroTasa, VentaEcom
from rentabilidad.persistencia import recalcular_venta_ecom
from rentabilidad.rechequeo_ecom import HojaSheet

D = Decimal
ANTES, DESDE = date(2026, 11, 10), date(2026, 11, 25)


def _v(o, dia, envio=6000, com=10000, usuario="GLOBALELECTRONICSGROUP", **kw):
    base = dict(periodo="2026-11", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(10), comision_venta=D(com), costo_envio=D(envio), precio_final=D(121000),
                precio_sin_iva=D(100000), tc=D(1500), unidades=1, usuario_integracion=usuario, canal_de_venta="Mercadolibre", origen_comision="API", estado_pago="Cobrado")
    base.update(kw)
    return VentaEcom(**base)


@pytest.fixture()
def datos(db_session):
    db_session.add_all([_v("1", ANTES), _v("2", ANTES, usuario="GLOBALELECTRONICSARG"), _v("3", DESDE), _v("4", DESDE), _v("5", ANTES, excluido=True, estado_pago="Reembolsado"), _v("6", ANTES, costo_sin_iva=D(0))])
    db_session.commit()
    ParametroTasa  # (los parámetros de tasas los siembra conftest)
    # 1,2,5,6 se guardan con el criterio de su fecha (anterior al corte → con IVA); 3 y 4 son desde el corte: la 4 se cargó con el cálculo VIEJO (neto con IVA), la 3 con el nuevo
    for v in db_session.query(VentaEcom).all():
        recalcular_venta_ecom(db_session, v)
    v4 = db_session.query(VentaEcom).filter_by(numero_orden="4").one()
    r = RentabilidadEcomCalculator(db_session).calcular(LineaEcomInput(numero_orden="4", costo_sin_iva=v4.costo_sin_iva, comision_venta=v4.comision_venta, costo_envio=v4.costo_envio,
                                                                       precio_sin_iva=v4.precio_sin_iva, precio_final=v4.precio_final, tc=v4.tc, fecha=ANTES))
    v4.neto, v4.rentabilidad = r.neto, r.rentabilidad
    db_session.commit()
    return db_session


# ── motor y marca ──
def test_la_marca_manda_sobre_la_fecha():
    assert criterio_sin_iva(ANTES, None) is False and criterio_sin_iva(DESDE, None) is True and criterio_sin_iva(ANTES, True) is True and criterio_sin_iva(None, None) is False


def test_motor_con_marca_divide_comision_y_envio_y_no_toca_cheque_ni_op(db_session):
    c = RentabilidadEcomCalculator(db_session)
    kw = dict(numero_orden="x", costo_sin_iva=D(10), comision_venta=D(12100), costo_envio=D(6050), precio_sin_iva=D(100000), precio_final=D(121000), tc=D(1500), fecha=ANTES)
    viejo, nuevo = c.calcular(LineaEcomInput(**kw)), c.calcular(LineaEcomInput(**kw, cargos_sin_iva=True))
    assert nuevo.comision_neta == D(10000) and nuevo.envio_neto == D(5000) and viejo.comision_neta == D(12100)
    assert nuevo.neto - viejo.neto == (D(12100) + D(6050)) - (D(10000) + D(5000))
    assert nuevo.imp_cheque == viejo.imp_cheque == D(121000) * D("0.012") and nuevo.iibb == viejo.iibb and nuevo.costo_operacion == viejo.costo_operacion
    assert c.calcular(LineaEcomInput(**{**kw, "fecha": DESDE})).neto == nuevo.neto


def test_export_usa_la_marca_y_lo_dice_en_criterio(datos):
    v = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    assert _fila(v, D(0))["Criterio de cargos"].startswith("como trae Ecom") and _fila(v, D(0))["Comision Venta SIN IVA"] == 10000.0
    v.cargos_sin_iva = True
    recalcular_venta_ecom(datos, v)
    f = _fila(v, D(0))
    assert f["Comision Venta SIN IVA"] == round(10000 / 1.21, 2) and "reexpresada" in f["Criterio de cargos"]


# ── simulación ──
def test_simular_categorias_impacto_por_causa_y_no_escribe(datos):
    antes = {v.numero_orden: (v.neto, v.cargos_sin_iva) for v in datos.query(VentaEcom).all()}
    r = V.simular(datos, {"1", "3"})
    datos.rollback()
    cat = {p["numero_orden"]: p["categoria"] for p in r["corregir"]}
    assert cat == {"1": "anterior_al_corte", "2": "anterior_al_corte", "4": "desde_el_corte_no_coincide", "5": "anterior_al_corte", "6": "anterior_al_corte"}      # la 3 ya está consistente
    p1 = next(p for p in r["corregir"] if p["numero_orden"] == "1")
    assert p1["por_comision"] == round(10000 - 10000 / 1.21, 2) and p1["por_envio"] == round(6000 - 6000 / 1.21, 2) and abs(p1["otros_efectos"]) < 0.02
    assert abs(p1["impacto_rentabilidad"] - (p1["por_comision"] + p1["por_envio"])) < 0.02
    p4 = next(p for p in r["corregir"] if p["numero_orden"] == "4")
    assert p4["por_comision"] == 0 and p4["otros_efectos"] > 0                                   # desde el corte con neto viejo: todo es «otros efectos» (arrastre del criterio)
    res = r["resumen"]
    assert res["se_reexpresan"] == 5 and res["ya_consistentes"] == 1 and res["excluidas_no_cuentan"] == 1 and res["desde_el_corte_no_coincide"] == 1
    assert set(res["por_cuenta"]) == {"IT", "MT"} and set(res["por_mes"]) == {"2026-11"} and "IT · 2026-11" in res["por_cuenta_y_mes"]
    assert next(p for p in r["corregir"] if p["numero_orden"] == "5")["excluido"] and res["impacto_total_rentabilidad"] == round(sum(p["impacto_rentabilidad"] for p in r["corregir"] if not p["excluido"]), 2)
    assert "REEXPRESIÓN" in r["informe"] and "NO cambian" in r["informe"] and "otros efectos" in r["informe"]
    assert antes == {v.numero_orden: (v.neto, v.cargos_sin_iva) for v in datos.query(VentaEcom).all()} and datos.query(CorreccionIvaCargos).count() == 0
    assert next(p for p in r["corregir"] if p["numero_orden"] == "1")["en_sheet"] is True and next(p for p in r["corregir"] if p["numero_orden"] == "2")["en_sheet"] is False


# ── aplicación ──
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
        f[i["Numero Orden"]], f[i["Neto"]], f[i["Acreditacion MP"]], f[i["imp ch"]], f[i["Comision Venta"]], f[i["Precio Final"]] = o, 1, "NO TOCAR", 777, 10000, 121000
        filas.append(f)
    return HojaSheet(WS(cab, filas)), i


def _factory(db):
    @contextmanager
    def f():
        yield db
    return f


def test_aplicar_marca_recalcula_audita_y_escribe_solo_columnas_de_cargos(datos):
    plan = V.simular(datos, {"1"})
    hoja, i = _hoja(["1", "99"])
    lote = V.preparar_lote(datos, plan["corregir"])
    datos.commit()
    assert datos.query(CorreccionIvaCargos).count() == 5
    assert V.aplicar_tanda(_factory(datos), hoja, lote, 50, lambda db: D(0))["procesadas"] == 5
    v1 = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    assert v1.cargos_sin_iva is True and v1.comision_venta == 10000 and v1.costo_envio == 6000                      # los montos de Ecom no se tocan
    f = hoja.ws.filas[0]
    assert f[i["Acreditacion MP"]] == "NO TOCAR" and f[i["imp ch"]] == 777 and f[i["Comision Venta"]] == 10000 and f[i["Precio Final"]] == 121000 and f[i["Numero Orden"]] == "1"   # sin tocar lo demás
    assert f[i["Comision Venta SIN IVA"]] == round(10000 / 1.21, 2) and "reexpresada" in f[i["Criterio de cargos"]] and f[i["Neto"]] != 1
    assert hoja.ws.filas[1][i["Neto"]] == "" or hoja.ws.filas[1][i["Neto"]] != f[i["Neto"]]                        # la «99» (otra orden) intacta
    a = {x.numero_orden: x for x in datos.query(CorreccionIvaCargos).all()}
    assert a["1"].estado == "completa" and a["1"].valores_erp_viejos["neto"] is not None and a["1"].valores_erp_viejos["cargos_sin_iva"] is None and a["1"].valores_sheet_viejos["2"]["Neto"] == 1
    assert a["2"].sheet_estado == "no_esta_en_el_sheet" and a["2"].estado == "completa" and a["6"].estado == "completa"
    n = len(hoja.ws.escrituras)
    assert V.aplicar_tanda(_factory(datos), hoja, lote, 50, lambda db: D(0))["procesadas"] == 0 and len(hoja.ws.escrituras) == n
    r2 = V.simular(datos, None)
    assert r2["resumen"]["se_reexpresan"] == 0 and r2["resumen"]["ya_consistentes"] == 6                               # idempotente: todo consistente


def test_fila_corrida_en_el_sheet_no_se_pisa(datos):
    hoja, i = _hoja(["1"])
    lote = V.preparar_lote(datos, V.simular(datos, {"1"})["corregir"])
    datos.commit()
    hoja.ws.filas[0][i["Numero Orden"]] = "999"
    V.aplicar_tanda(_factory(datos), hoja, lote, 50, lambda db: D(0))
    assert hoja.ws.escrituras == [] and datos.query(CorreccionIvaCargos).filter_by(numero_orden="1").one().estado == "error"


def test_exclusion_mutua_entre_las_herramientas_del_historial(monkeypatch):
    import ml_censo_envio
    import mp_acreditacion as MA
    assert V.bloqueos() == [] and F.bloqueos() == []
    monkeypatch.setitem(MA._estado, "corriendo", True)
    assert any("acreditación" in b for b in V.bloqueos())
    monkeypatch.setitem(MA._estado, "corriendo", False)
    monkeypatch.setattr(ml_censo_envio, "corriendo", lambda: True)
    assert any("censo" in b for b in V.bloqueos())
    monkeypatch.setattr(ml_censo_envio, "corriendo", lambda: False)
    assert any("Agregar" in b for b in V.bloqueos(lambda: True))
    monkeypatch.setitem(CC._estado, "corriendo", True)
    assert any("costo 0" in b for b in V.bloqueos()) and V.correr_lote("x", lambda: None)["status"] == "bloqueada"
    monkeypatch.setitem(CC._estado, "corriendo", False)
    monkeypatch.setitem(F._estado, "corriendo", True)                                       # Flex corriendo → IVA no arranca (y viceversa)
    assert any("Flex" in b for b in V.bloqueos()) and V.correr_lote("x", lambda: None)["status"] == "bloqueada"
    monkeypatch.setitem(F._estado, "corriendo", False)
    monkeypatch.setitem(V._estado, "corriendo", True)
    assert any("reexpresión" in b for b in CC.bloqueos()) and any("reexpresión" in b for b in F.bloqueos()) and CC.corriendo()
    assert F.correr_lote("x", lambda: None)["status"] == "bloqueada" and MA.lanzar(True)["status"] == "bloqueada_por_censo"
    assert V.bloqueos() == []                                                                 # a sí misma no se bloquea


# ── Flex: desglose de las que no se corrigen y separación del impacto ──
def test_flex_informa_las_descartadas_y_separa_el_efecto_del_envio(datos):
    datos.add(_v("7", DESDE, envio=0))
    datos.add(_v("8", ANTES, excluido=True, estado_pago="En Mediación"))
    datos.commit()
    censo = {"res": {o: f"s{o}" for o in ("1", "4", "5", "7", "8", "9")}, "envios": {f"s{o}": ["self_service", "me2"] for o in ("1", "4", "5", "7", "8", "9")}, "sin": {}}
    r = F.simular(datos, censo, {"1"})
    res = r["resumen"]
    assert {p["numero_orden"] for p in r["corregir"]} == {"1", "4"} and res["self_service_sin_fila_en_el_erp"] == 1                  # la 9 no existe en el ERP
    assert res["descartadas"]["ya_en_0"]["ordenes"] == 1 and res["descartadas"]["excluida: Reembolsado"]["ordenes"] == 1 and res["descartadas"]["excluida: En Mediación"]["ordenes"] == 1
    p1 = next(p for p in r["corregir"] if p["numero_orden"] == "1")
    assert p1["impacto_por_envio"] == 6000.0 and abs(p1["impacto_otros_efectos"]) < 0.02                                             # anterior al corte, consistente: 1:1
    p4 = next(p for p in r["corregir"] if p["numero_orden"] == "4")
    assert p4["impacto_por_envio"] == round(6000 / 1.21, 2) and p4["impacto_otros_efectos"] > 0                                      # fila cargada con el criterio viejo: arrastra el efecto de la comisión
    assert res["no_estan_en_el_sheet"] == 1 and "OTROS efectos" in r["informe"] and "sin fila en el ERP: 1" in r["informe"]


# ── desglose por orden ──
def test_desglose_columnas_criterio_costo_cero_y_comparacion_con_sheet(datos):
    censo = {"res": {"1": "s1"}, "envios": {"s1": ["cross_docking", "me2"]}}
    sheet = {"1": {"Neto": 1, "Rentabilidad": 5, "Comision Venta": 10000, "Costo Envio": 6000, "Precio SIN IVA": 100000, "Precio Final": 121000}, "3": {}}
    r = DN.desglosar(datos, date(2026, 11, 1), date(2026, 11, 30), censo, sheet)
    por = {d["orden"]: d for d in r["_todas"]}
    d1 = por["1"]
    assert d1["alicuota_pct"] == 21.0 and d1["comision_con_iva"] == 10000 and d1["comision_sin_iva"] == 10000 and d1["criterio_cargos"].startswith("como trae") and d1["tipo_logistico"] == "cross_docking"
    assert d1["base_cheque"].startswith("precio final") and d1["imp_cheque"] == round(121000 * 0.012, 2) and d1["dif_neto"] == 0 and d1["en_sheet"] and d1["dif_vs_sheet"] and "Neto: Sheet 1.0" in d1["detalle_dif_sheet"]
    d3 = por["3"]
    assert d3["comision_sin_iva"] == round(10000 / 1.21, 2) and d3["criterio_cargos"] == "sin IVA (÷ 1,21)" and d3["tipo_logistico"] == "sin dato" and d3["en_sheet"] and abs(d3["dif_neto"]) < 0.01
    assert por["6"]["costo_cero"] is True and por["5"]["excluida"] is True and por["2"]["en_sheet"] is False
    assert r["resumen"]["costo_cero"] == 1 and r["resumen"]["excluidas"] == 1 and r["resumen"]["no_estan_en_el_sheet"] == 4 and r["resumen"]["con_criterio_viejo"] >= 2
    assert "retenciones_informadas" in DN.CSV_COLUMNAS
    csv_ = DN.a_csv(r["_todas"])
    assert csv_.splitlines()[0].lstrip("\ufeff").startswith("orden;fecha") and len(csv_.splitlines()) == 7
    solo = DN.desglosar(datos, date(2026, 11, 1), date(2026, 11, 30), censo, sheet, solo_diferencias=True)
    assert "6" in {d["orden"] for d in solo["_todas"]} and "3" not in {d["orden"] for d in solo["_todas"]}
    assert DN.desglosar(datos, date(2026, 11, 1), date(2026, 11, 30), None, None, cuenta="MT")["resumen"]["ordenes"] == 1


def test_desglose_es_solo_lectura_en_el_codigo():
    import inspect
    src = inspect.getsource(DN)
    assert ".add(" not in src and ".delete(" not in src and ".commit(" not in src and "batch_update" not in src and "update_cell" not in src


# ── leyenda del Sheet ──
def test_toda_columna_del_reporte_tiene_leyenda():
    faltan = [t for t, _ in COLUMNAS if t not in LS.LEYENDA]
    assert faltan == [] and set(LS.LEYENDA) == {t for t, _ in COLUMNAS}


def test_leyenda_documenta_decisiones_y_pendientes():
    assert "P-02" in LS.LEYENDA["IVA A Favor"][3] and "Vacía A PROPÓSITO" in LS.LEYENDA["IVA A Favor"][3]
    assert "PENDIENTE" in LS.LEYENDA["Comision Venta"][3] and "PENDIENTE" in LS.LEYENDA["Costo Envio"][3] and "Ecom trae" in LS.LEYENDA["Comision Venta"][3]
    assert "Leandro" in LS.LEYENDA["imp ch"][3] and "CON IVA" in LS.LEYENDA["imp ch"][0].upper() and "tal cual" in LS.LEYENDA["Costo por Operacion Ecom"][3]
    assert any("Leandro" in t for t in LS.PENDIENTES) and any("149,12" in t for t in LS.PENDIENTES)


def test_planear_y_filas_en_el_orden_real_de_la_hoja():
    hoja, _ = _hoja([])
    hoja.encabezados[:] = hoja.encabezados + ["Columna Rara"]
    p = LS.planear(hoja)
    assert p["columnas_sin_leyenda"] == ["Acreditacion MP", "Columna Rara"] and p["columnas_de_la_leyenda_que_la_hoja_no_tiene"] == []
    rows = LS.filas_leyenda(["A", "Neto", "Numero Orden"])
    assert rows[0] == list(LS.CAB) and rows[1][:2] == ["Neto", "B"] and rows[2][:2] == ["Numero Orden", "C"] and LS.letra(27) == "AA" and LS.nota_de("Neto").startswith(LS.MARCA)


class FakeSheetApi:
    def __init__(self, notas):
        self.pedidos, self.hojas, self.notas = [], {}, notas

    def worksheet(self, nombre):
        if nombre not in self.hojas:
            raise Exception("WorksheetNotFound")
        return self.hojas[nombre]

    def add_worksheet(self, title, rows, cols):
        self.hojas[title] = type("W", (), {"cleared": 0, "datos": None, "clear": lambda s: setattr(s, "cleared", 1), "update": lambda s, values, range_name, value_input_option: setattr(s, "datos", values)})()
        return self.hojas[title]

    def fetch_sheet_metadata(self, params):
        return {"sheets": [{"properties": {"sheetId": 7}, "data": [{"rowData": [{"values": [{"note": self.notas.get(i)} if self.notas.get(i) else {} for i in range(1, 60)]}]}]}]}

    def batch_update(self, body):
        self.pedidos += body["requests"]


def test_aplicar_leyenda_solo_notas_y_pestana_sin_pisar_notas_ajenas():
    hoja, i = _hoja(["1"])
    api = FakeSheetApi({1: "nota de Maxx", 2: LS.MARCA + "vieja"})
    hoja.ws.spreadsheet, hoja.ws.id = api, 7
    r = LS.aplicar(hoja)
    assert r["pestana_creada"] and r["filas_escritas"] > 40 and r["notas_ajenas_no_pisadas"] == [hoja.encabezados[0]] and r["notas_puestas"] == len(LS.planear(hoja)["columnas_con_nota"]) - 1
    assert all(set(p["updateCells"]["fields"].split(",")) == {"note"} for p in api.pedidos)                      # solo notas: ningún valor ni encabezado
    assert all(p["updateCells"]["range"]["startRowIndex"] == 0 and p["updateCells"]["range"]["sheetId"] == 7 for p in api.pedidos) and hoja.ws.escrituras == []
    assert api.hojas[LS.PESTANA].datos[0] == list(LS.CAB)
    assert LS.aplicar(hoja)["pestana_creada"] is False                                                           # idempotente


def test_simular_y_aplicar_por_mes_tocan_solo_ese_mes(db_session):
    """Septiembre, octubre y noviembre, cada uno con su Simular y su Aplicar: el plan de un mes no incluye ventas de otro."""
    db_session.add_all([_v("S1", date(2026, 9, 10), periodo="2026-09"), _v("S2", date(2026, 9, 20), periodo="2026-09"), _v("O1", date(2026, 10, 5), periodo="2026-10"), _v("N1", date(2026, 11, 3), periodo="2026-11")])
    db_session.commit()
    for v in db_session.query(VentaEcom).all():
        recalcular_venta_ecom(db_session, v)
    todo = V.simular(db_session, None)
    sep, octu = V.simular(db_session, None, solo_mes="2026-09"), V.simular(db_session, None, "2026-10")
    assert {p["numero_orden"] for p in todo["corregir"]} == {"S1", "S2", "O1", "N1"} and todo["mes"] is None
    assert {p["numero_orden"] for p in sep["corregir"]} == {"S1", "S2"} and sep["mes"] == "2026-09" and set(sep["resumen"]["por_mes"]) == {"2026-09"}
    assert {p["numero_orden"] for p in octu["corregir"]} == {"O1"} and "solamente" in V.informe(octu)
    lote = V.preparar_lote(db_session, sep["corregir"])
    db_session.commit()
    V.aplicar_tanda(_factory(db_session), None, lote, 100, lambda db: D("149.12"))
    est = {v.numero_orden: v.cargos_sin_iva for v in db_session.query(VentaEcom).all()}
    assert est["S1"] is True and est["S2"] is True and not est["O1"] and not est["N1"]
    assert {p["numero_orden"] for p in V.simular(db_session, None, solo_mes="2026-09")["corregir"]} == set()             # septiembre ya quedó consistente
    assert {p["numero_orden"] for p in V.simular(db_session, None, "2026-10")["corregir"]} == {"O1"}
