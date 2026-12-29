"""El ÷ 1,21 de comisión y envío es solo de Mercado Libre IT / MT; Frávega y el resto como trae Ecom; corrección de las filas de Frávega ya escritas sin IVA."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest

from rentabilidad import correccion_cargos_fravega as F
from rentabilidad import correccion_costo_cero as CC
from rentabilidad import correccion_iva_cargos as V
from rentabilidad.calculators import LineaEcomInput, RentabilidadEcomCalculator, canal_divide_cargos, criterio_sin_iva
from rentabilidad.export_ventas_ecom import COLUMNAS, _fila
from rentabilidad.models import CorreccionIvaCargos, VentaEcom
from rentabilidad.persistencia import recalcular_venta_ecom
from rentabilidad.rechequeo_ecom import HojaSheet

D = Decimal
ANTES, DESDE = date(2026, 11, 10), date(2026, 12, 19)
IT, MT = "GLOBALELECTRONICSGROUP", "GLOBALELECTRONICSARG"


def test_divide_ml_it_mt_web_y_mercadoecomsa_pero_no_fravega():
    assert canal_divide_cargos("Mercadolibre Carrito", IT) and canal_divide_cargos("Mercadolibre", MT)
    assert canal_divide_cargos("Mercadolibre", "") and canal_divide_cargos(None, None)          # ML sin usuario = ML; sin datos = regla por fecha de siempre
    assert not canal_divide_cargos("Fravega", "FRAVEGA") and not canal_divide_cargos("Frávega", None)
    assert canal_divide_cargos("Mercadolibre", "MERCADOECOMSA") and canal_divide_cargos("Woocommerce", None) and canal_divide_cargos("Web", None)   # cargos de MP con IVA (Maxx, 29/12)
    assert canal_divide_cargos("Woocommerce", "Global WEB") and not canal_divide_cargos("Fravega", "Global WEB")
    assert not any(canal_divide_cargos(c, None) for c in ("Megatone", "OnCity", "mp_external_reference"))
    assert criterio_sin_iva(DESDE, None, "Fravega", None) is False and criterio_sin_iva(DESDE, None, "Mercadolibre", IT) is True
    assert criterio_sin_iva(ANTES, None, "Mercadolibre", IT) is False and criterio_sin_iva(ANTES, True, "Fravega", None) is True     # la marca manda


def test_el_motor_no_divide_frabega_pero_si_ml(db_session):
    calc = RentabilidadEcomCalculator(db_session)

    def neto(canal, usuario):
        return calc.calcular(LineaEcomInput(numero_orden="1", costo_sin_iva=D(10), comision_venta=D(121000), costo_envio=D(0), precio_sin_iva=D(1000000), precio_final=D(1210000), tc=D(1500),
                                            fecha=DESDE, canal=canal, usuario=usuario)).neto
    assert neto("Mercadolibre", IT) - neto("Fravega", None) == D(121000) - D(121000) / D("1.21")        # ML divide: neto mayor en la comisión ÷ 1,21; Frávega queda como trae Ecom


def _v(o, canal="Fravega", usuario="", dia=DESDE, **kw):
    base = dict(periodo="2026-12", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(10), comision_venta=D(202239.74), costo_envio=D(30000), precio_final=D(1210000),
                precio_sin_iva=D(1000000), tc=D(1500), unidades=1, usuario_integracion=usuario, canal_de_venta=canal, origen_comision="API", estado_pago="Cobrado")
    base.update(kw)
    return VentaEcom(**base)


def _guardar_como_antes(db, v, sin_iva: bool):
    """Calcula y guarda la venta con el criterio que tenía el motor viejo (por fecha, sin mirar el canal)."""
    r = RentabilidadEcomCalculator(db).calcular(LineaEcomInput(numero_orden=v.numero_orden, costo_sin_iva=v.costo_sin_iva, comision_venta=v.comision_venta, costo_envio=v.costo_envio, precio_sin_iva=v.precio_sin_iva,
                                                               precio_final=v.precio_final, tc=v.tc, fecha=v.fecha_creacion_venta, cargos_sin_iva=sin_iva))
    v.imp_cheque, v.iibb, v.neto, v.costo_total, v.rentabilidad, v.rentabilidad_usd, v.facturacion_usd, v.pct_rentabilidad = (r.imp_cheque, r.iibb, r.neto, r.costo_total, r.rentabilidad, r.rentabilidad_usd, r.facturacion_usd, r.pct_rentabilidad)


@pytest.fixture()
def datos(db_session):
    vs = [_v("F1"), _v("F2", dia=date(2026, 11, 20)), _v("F3", excluido=True, estado_pago="Reembolsado"), _v("F4"), _v("F5"), _v("ML1", "Mercadolibre", IT), _v("W1", "Web", "WEB"), _v("E1", "Mercadolibre", "MERCADOECOMSA"),
          _v("F0", dia=ANTES)]
    db_session.add_all(vs)
    db_session.commit()
    for v in vs:
        _guardar_como_antes(db_session, v, v.fecha_creacion_venta >= date(2026, 11, 18))              # todo desde el 18/11 quedó escrito ÷ 1,21
    f4 = next(v for v in vs if v.numero_orden == "F4")
    _guardar_como_antes(db_session, f4, False)                                                         # F4: cargada antes del deploy (neto con IVA)
    f5 = next(v for v in vs if v.numero_orden == "F5")
    f5.neto = f5.neto + D(777)                                                                         # F5: otra diferencia (no coincide)
    db_session.commit()
    return db_session


def test_simular_abre_por_canal_y_cuenta_y_no_escribe(datos):
    antes = {v.numero_orden: (v.neto, v.cargos_sin_iva) for v in datos.query(VentaEcom).all()}
    r = F.simular(datos)
    datos.rollback()
    m = r["resumen"]
    c = {p["numero_orden"]: p for p in r["corregir"]}
    assert set(c) == {"F1", "F2", "F3", "F4"} and c["F1"]["categoria"] == "fravega_a_corregir" and c["F4"]["categoria"] == "fravega_solo_marca" and c["F4"]["rentabilidad_que_sobraba"] == 0
    assert [p["numero_orden"] for p in r["no_coincide"]] == ["F5"]
    esperado = float(D(202239.74) - D(202239.74) / D("1.21") + D(30000) - D(30000) / D("1.21"))
    assert abs(c["F1"]["rentabilidad_que_sobraba"] - round(esperado, 2)) < 0.02
    assert m["a_corregir_importes"] == 3 and m["solo_marca"] == 1 and m["excluidas_no_cuentan"] == 1                    # F1, F2, F3 con importes; F3 excluida: se lista pero no suma
    assert abs(m["rentabilidad_que_sobraba"] - 2 * round(esperado, 2)) < 0.05 and "Fravega · otra" in m["por_canal_y_cuenta"]
    assert m["cuenta_otra"]["de_ellas_fravega"] == 6 and m["cuenta_otra"]["filas"] == 8          # F0..F5 + Web + MERCADOECOMSA (todo menos ML IT)
    assert m["canales_por_verificar"] == {}                                                                                 # Web y MERCADOECOMSA ya dividen (cargos de MP con IVA)
    assert "ML1" not in c and antes == {v.numero_orden: (v.neto, v.cargos_sin_iva) for v in datos.query(VentaEcom).all()}


def test_aplicar_solo_baja_los_cargos_y_guarda_el_valor_anterior(datos):
    r = F.simular(datos)
    v1 = datos.query(VentaEcom).filter_by(numero_orden="F1").one()
    viejo = {k: getattr(v1, k) for k in ("imp_cheque", "iibb", "costo_total", "neto", "rentabilidad")}
    lote = F.preparar_lote(datos, r["corregir"])
    datos.commit()
    rr = F.aplicar_tanda(_factory(datos), None, lote, 100, lambda db: D("149.12"))
    assert rr["procesadas"] == 4
    v1 = datos.query(VentaEcom).filter_by(numero_orden="F1").one()
    d = F.delta_division(v1)
    assert v1.cargos_sin_iva is False and v1.neto == viejo["neto"] - d and v1.rentabilidad == viejo["rentabilidad"] - d
    assert (v1.imp_cheque, v1.iibb, v1.costo_total) == (viejo["imp_cheque"], viejo["iibb"], viejo["costo_total"])        # no se toca nada más
    recalc = RentabilidadEcomCalculator(datos).calcular(LineaEcomInput(numero_orden="F1", costo_sin_iva=v1.costo_sin_iva, comision_venta=v1.comision_venta, costo_envio=v1.costo_envio,
                                                                       precio_sin_iva=v1.precio_sin_iva, precio_final=v1.precio_final, tc=v1.tc, fecha=v1.fecha_creacion_venta, canal="Fravega"))
    assert abs(recalc.neto - v1.neto) < D("0.01") and abs(recalc.pct_rentabilidad - v1.pct_rentabilidad) < D("0.000001")   # coincide con lo que da el motor consciente del canal
    f4 = datos.query(VentaEcom).filter_by(numero_orden="F4").one()
    assert f4.cargos_sin_iva is False                                                                                    # solo marca
    a = {x.numero_orden: x for x in datos.query(CorreccionIvaCargos).all()}
    assert a["F1"].estado == "completa" and a["F1"].categoria == "fravega_a_corregir" and a["F1"].valores_erp_viejos["neto"] is not None and "F5" not in a
    assert datos.query(VentaEcom).filter_by(numero_orden="F5").one().cargos_sin_iva is None                              # «no coincide» no se aplica
    assert F.simular(datos)["resumen"]["se_corrigen"] == 0                                                                # idempotente
    assert datos.query(VentaEcom).filter_by(numero_orden="ML1").one().cargos_sin_iva is None                              # ML intacto


def _factory(db):
    @contextmanager
    def f():
        yield db
    return f


def test_el_sheet_recibe_solo_columnas_de_cargos_y_el_criterio_dice_sin_dividir(datos):
    r = F.simular(datos)
    cab = [t for t, _ in COLUMNAS] + ["Acreditacion MP"]
    i = {t: n for n, t in enumerate(cab)}

    class WS:
        title = "R"
        filas = [[""] * len(cab)]
        escrituras = []

        def row_values(self, n):
            return list(cab)

        def col_values(self, k, value_render_option=None):
            return [cab[k - 1]] + [f[k - 1] for f in self.filas]

        def batch_get(self, rangos, value_render_option=None):
            return [[list(self.filas[0])]]

        def batch_update(self, datos_, value_input_option=None):
            from gspread.utils import a1_to_rowcol
            for d in datos_:
                r_, c1 = a1_to_rowcol(d["range"].split(":")[0])
                for k, v in enumerate(d["values"][0]):
                    self.filas[0][c1 - 1 + k] = v
            self.escrituras.append(1)
    WS.filas[0][i["Numero Orden"]], WS.filas[0][i["Acreditacion MP"]], WS.filas[0][i["imp ch"]] = "F1", "NO TOCAR", 777
    hoja = HojaSheet(WS())
    lote = F.preparar_lote(datos, [p for p in r["corregir"] if p["numero_orden"] == "F1"])
    datos.commit()
    F.aplicar_tanda(_factory(datos), hoja, lote, 10, lambda db: D("149.12"))
    f = WS.filas[0]
    assert f[i["Acreditacion MP"]] == "NO TOCAR" and f[i["imp ch"]] == 777 and f[i["Criterio de cargos"]].startswith("como trae Ecom (sin dividir")
    assert abs(float(f[i["Comision Venta SIN IVA"]]) - 202239.74) < 0.01                                                  # 202.239,74 (no 167.140,28)


def test_la_reexpresion_de_iva_no_toca_frabega(datos):
    r = V.simular(datos)
    assert not {p["numero_orden"] for p in r["corregir"]} & {"F0", "F1", "F2", "F3", "F4", "F5"} and r["resumen"]["no_es_ml_it_mt_no_se_toca"] >= 6       # Frávega no se reexpresa


def test_exclusion_mutua(monkeypatch):
    monkeypatch.setitem(F._estado, "corriendo", True)
    assert CC.corriendo() and any("Frávega" in b for b in CC.bloqueos()) and not any("Frávega" in b for b in F.bloqueos())
    assert any("Frávega" in b for b in V.bloqueos())
