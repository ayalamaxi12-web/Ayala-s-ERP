"""Corrección de órdenes con costo 0 (probable SKU madre): regla segura, simulación sin escrituras, aplicación por tandas con auditoría, exclusión mutua."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest

from rentabilidad import correccion_costo_cero as C
from rentabilidad.costos_ecom import CatalogoCostos
from rentabilidad.export_ventas_ecom import COLUMNAS
from rentabilidad.models import CorreccionCostoCero, VentaEcom
from rentabilidad.rechequeo_ecom import HojaSheet

D = Decimal


def _cat():
    return CatalogoCostos(
        costos={"MAD-A1": D(10), "MAD-A2": D(10), "MAD-B1": D(10), "MAD-B2": D(12), "SIMPLE": D(7), "MAD-C1": D(10)},
        sin_costo={"SINCOSTO"}, hijas={"MAD-A": ["MAD-A1", "MAD-A2"], "MAD-B": ["MAD-B1", "MAD-B2"], "MAD-C": ["MAD-C1", "MAD-C2"]}, ambiguos={"MAD-D": [D(5), D(6)]})


def _venta(orden, sku, unidades=2, item_ml=None, costo=0, **kw):
    base = dict(periodo="2026-12", numero_orden=orden, skus_vendidos=sku, fecha_creacion_venta=date(2026, 12, 10), costo_sin_iva=D(costo), comision_venta=D(1000), costo_envio=D(0),
                precio_final=D(121000), precio_sin_iva=D(100000), tc=D(1500), unidades=unidades, item_ml=item_ml, canal_de_venta="Mercadolibre", usuario_integracion="GLOBALELECTRONICSARG", origen_comision="API")
    base.update(kw)
    return VentaEcom(**base)


@pytest.fixture()
def datos(db_session):
    db_session.add_all([
        _venta("1", "MAD-A"),                      # madre con variantes iguales → corrige (10 × 2 = 20)
        _venta("2", "MAD-B"),                      # variantes distintas → a mano
        _venta("3", ""),                           # vacío sin publicación → a mano
        _venta("4", "", item_ml="MLA1"),           # vacío, publicación vendida siempre con SIMPLE → corrige (7 × 2)
        _venta("5", "NOEXISTE"),                   # no existe → a mano
        _venta("6", "MAD-C"),                      # una variante sin costo → a mano
        _venta("7", "MAD-A", costo=20, neto=D(50), rentabilidad=D(5)),   # ya tiene costo: no se toca
        _venta("8", "SIMPLE,MAD-A"),               # varias líneas → a mano
        _venta("9", "MAD-A", excluido=True),       # excluida: no se toca
        _venta("10", "MAD-A", unidades=None),      # sin cantidad → a mano
        _venta("S1", "SIMPLE", item_ml="MLA1", costo=7, neto=D(1), rentabilidad=D(1)),
        _venta("S2", "SIMPLE", item_ml="MLA1", costo=7, neto=D(1), rentabilidad=D(1)),
    ])
    db_session.commit()
    return db_session


class WS:
    def __init__(self, cab, filas):
        self.title, self.cab, self.filas, self.escrituras = "Rentabilidad", cab, filas, []

    def row_values(self, n):
        return list(self.cab)

    def col_values(self, i, value_render_option=None):
        return [self.cab[i - 1]] + [f[i - 1] if i - 1 < len(f) else "" for f in self.filas]

    def batch_get(self, rangos, value_render_option=None):
        from gspread.utils import a1_to_rowcol
        out = []
        for r in rangos:
            fila = a1_to_rowcol(r.split(":")[0])[0]
            out.append([list(self.filas[fila - 2])])
        return out

    def batch_update(self, datos, value_input_option=None):
        from gspread.utils import a1_to_rowcol
        for d in datos:
            a, b = d["range"].split(":")
            (r, c1), (_, c2) = a1_to_rowcol(a), a1_to_rowcol(b)
            for k, v in enumerate(d["values"][0]):
                self.filas[r - 2][c1 - 1 + k] = v
            self.escrituras.append(d["range"])


def _hoja(ordenes):
    cab = [t for t, _ in COLUMNAS] + ["Acreditacion MP"]
    i = {t: n for n, t in enumerate(cab)}
    filas = []
    for o in ordenes:
        f = [""] * len(cab)
        f[i["Numero Orden"]], f[i["Costo Sin Iva"]], f[i["Rentabilidad"]], f[i["Acreditacion MP"]] = o, 0, 99999, "NO TOCAR"
        filas.append(f)
    return HojaSheet(WS(cab, filas)), i


def _plan(db):
    return C.simular(db, _cat(), None, D(0))


def test_regla_madre_con_variantes_iguales_y_resto_a_mano(datos):
    r = _plan(datos)
    corr = {p["numero_orden"]: p for p in r["corregir"]}
    mano = {p["numero_orden"]: p for p in r["a_mano"]}
    assert set(corr) == {"1", "4"} and corr["1"]["costo_nuevo"] == 20.0 and corr["4"]["costo_nuevo"] == 14.0 and corr["4"]["categoria"] == "b_sku_vacio"
    assert set(mano) == {"2", "3", "5", "6", "8", "10"}
    assert "costos distintos" in mano["2"]["motivo"] and "SKU vacío" in mano["3"]["motivo"] and "no figura" in mano["5"]["motivo"] and "sin costo" in mano["6"]["motivo"]
    assert "7" not in corr | mano and "9" not in corr | mano                 # ya corregida (con costo) y excluida: ni aparecen
    assert r["resumen"]["se_corrigen"] == 2 and r["resumen"]["quedan_a_mano"] == 6 and r["resumen"]["excluidas_no_se_tocan"] == 1
    assert corr["1"]["rentabilidad_nueva"] < 100000 and corr["1"]["impacto_rentabilidad"] != 0 and "SE CORRIGEN" in r["informe"] and "REVISAR A MANO" in r["informe"]


def test_vacio_con_publicacion_ambigua_no_se_resuelve(datos):
    datos.add_all([_venta("S3", "MAD-A1", item_ml="MLA1", costo=10, neto=D(1), rentabilidad=D(1)), _venta("S4", "MAD-A2", item_ml="MLA1", costo=10, neto=D(1), rentabilidad=D(1))])
    datos.commit()
    mano = {p["numero_orden"]: p for p in _plan(datos)["a_mano"]}
    assert "4" in mano and "ya se vendió con SKU distintos" in mano["4"]["motivo"]


def test_simulacion_no_escribe_nada(datos):
    antes = {v.numero_orden: (v.costo_sin_iva, v.neto) for v in datos.query(VentaEcom).all()}
    _plan(datos)
    datos.rollback()
    assert antes == {v.numero_orden: (v.costo_sin_iva, v.neto) for v in datos.query(VentaEcom).all()}
    assert datos.query(CorreccionCostoCero).count() == 0


def _factory(db):
    @contextmanager
    def f():
        yield db
    return f


def test_aplicar_erp_y_sheet_audita_y_no_repite(datos):
    plan = _plan(datos)
    hoja, i = _hoja(["1", "4", "77"])
    lote = C.preparar_lote(datos, plan["corregir"])
    datos.commit()
    r = C.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))
    assert r["procesadas"] == 2
    v1 = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    assert v1.costo_sin_iva == D(20) and v1.neto is not None and v1.rentabilidad is not None and v1.pct_rentabilidad is not None
    ws = hoja.ws
    f1 = ws.filas[0]
    assert f1[i["Costo Sin Iva"]] == 20 or str(f1[i["Costo Sin Iva"]]) in ("20", "20.000000") or D(str(f1[i["Costo Sin Iva"]])) == 20
    assert f1[i["Acreditacion MP"]] == "NO TOCAR" and f1[i["Numero Orden"]] == "1"          # no toca otras columnas
    assert ws.filas[2][i["Costo Sin Iva"]] == 0 and ws.filas[2][i["Rentabilidad"]] == 99999    # otra orden: intacta
    aud = {a.numero_orden: a for a in datos.query(CorreccionCostoCero).all()}
    assert aud["1"].estado == "completa" and aud["1"].sheet_estado == "escrita" and aud["1"].valores_erp_viejos["costo_sin_iva"] is not None
    assert aud["1"].valores_sheet_viejos["2"]["Costo Sin Iva"] == 0 and aud["1"].valores_sheet_viejos["2"]["Rentabilidad"] == 99999
    # reanudar / segunda simulación: lo corregido no se vuelve a tocar
    assert "1" not in {p["numero_orden"] for p in _plan(datos)["corregir"]}
    escrituras = len(ws.escrituras)
    assert C.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))["procesadas"] == 0 and len(ws.escrituras) == escrituras


def test_orden_que_ya_tiene_costo_se_omite(datos):
    plan = _plan(datos)
    lote = C.preparar_lote(datos, plan["corregir"])
    v = datos.query(VentaEcom).filter_by(numero_orden="1").one()
    v.costo_sin_iva = D(5)                                    # alguien la corrigió a mano entre la simulación y la aplicación
    datos.commit()
    C.aplicar_tanda(_factory(datos), None, lote, 10, lambda db: D(0))
    a = datos.query(CorreccionCostoCero).filter_by(numero_orden="1").one()
    assert a.estado == "omitida" and datos.query(VentaEcom).filter_by(numero_orden="1").one().costo_sin_iva == D(5)


def test_fila_corrida_en_el_sheet_no_se_pisa(datos):
    plan = _plan(datos)
    hoja, i = _hoja(["1"])
    lote = C.preparar_lote(datos, plan["corregir"])
    datos.commit()
    hoja.ws.filas[0][i["Numero Orden"]] = "999"                # el Sheet cambió después de leerlo
    C.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D(0))
    assert hoja.ws.escrituras == [] and datos.query(CorreccionCostoCero).filter_by(numero_orden="1").one().estado == "error"


def test_exclusion_mutua(monkeypatch):
    import mp_acreditacion as MA
    import ml_censo_envio
    monkeypatch.setitem(MA._estado, "corriendo", True)
    assert any("acreditación" in b for b in C.bloqueos())
    monkeypatch.setitem(MA._estado, "corriendo", False)
    monkeypatch.setattr(ml_censo_envio, "corriendo", lambda: True)
    assert any("censo" in b for b in C.bloqueos())
    monkeypatch.setattr(ml_censo_envio, "corriendo", lambda: False)
    assert any("Agregar" in b for b in C.bloqueos(lambda: True)) and C.bloqueos() == []
    # y al revés: con la corrección corriendo, ni la acreditación ni el censo ni el «Agregar» arrancan
    monkeypatch.setitem(C._estado, "corriendo", True)
    assert MA.lanzar(True)["status"] == "bloqueada_por_censo"
    assert ml_censo_envio.lanzar(sincrono=True)["status"] == "bloqueada_por_acreditacion"
    assert C.correr_lote("x", lambda: None)["status"] == "ya_corriendo"


def test_correr_lote_bloqueado_y_frenar(datos, monkeypatch):
    import mp_acreditacion as MA
    monkeypatch.setitem(MA._estado, "corriendo", True)
    r = C.correr_lote("x", lambda: None, db_factory=_factory(datos), sincrono=True)
    assert r["status"] == "bloqueada" and not C.corriendo()
    monkeypatch.setitem(MA._estado, "corriendo", False)
    plan = _plan(datos)
    lote = C.preparar_lote(datos, plan["corregir"])
    datos.commit()
    C.correr_lote(lote, lambda: None, db_factory=_factory(datos), costo_operacion_fn=lambda db: D(0), sincrono=True, pausa=0)
    e = C.estado(_factory(datos))
    assert e["termino"] == "completo" and e["conteo"].get("completa") == 2 and not e["corriendo"]
    assert C.frenar()["status"] == "no_corre"
