"""Frávega: el Sheet refleja lo mismo que el ERP usó para el Neto (M «Comision Venta», O «Costo Envio», Neto, …), con la fuente en «Criterio de cargos», valores anteriores en la auditoría y aviso de +20 días sin liquidar."""
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal

from rentabilidad import fravega_sync_sheet as F
from rentabilidad.export_ventas_ecom import COLUMNAS
from rentabilidad.models import CorreccionIvaCargos, LiquidacionFravega, VentaEcom
from rentabilidad.rechequeo_ecom import HojaSheet
from rentabilidad.tests.test_cierre_erp_sheet import WS

D = Decimal


def _venta(o, fecha, canal="Fravega", orden_ext=None, **kw):
    base = dict(periodo="2026-12", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=fecha, costo_sin_iva=D(10), comision_venta=D("249639.68"), costo_envio=D("15539"), precio_final=D(1000000),
                precio_sin_iva=D(826446), tc=D(1500), unidades=1, usuario_integracion="GLOBALELECTRONICSGROUP", canal_de_venta=canal, origen_comision="LIQUIDACION_FRAVEGA", neto=D("560000"),
                rentabilidad=D("500000"), estado_pago="Cobrado", excluido=False, orden_externa=orden_ext, fuente_cargos="liquidación real (quincena 01/12–15/12/2026)")
    base.update(kw)
    return VentaEcom(**base)


def _hoja(numero="1464180"):
    cab = [t for t, _ in COLUMNAS]
    i = {t: n for n, t in enumerate(cab)}
    f = [""] * len(cab)
    f[i["Numero Orden"]], f[i["Canal De Venta"]], f[i["Comision Venta"]], f[i["Costo Envio"]], f[i["Neto"]], f[i["Criterio de cargos"]] = numero, "Fravega", 202239.74, 4609, 560000, "como trae Ecom"
    ws = WS(cab, [f])
    return HojaSheet(ws), ws, i


def _factory(db):
    @contextmanager
    def f():
        yield db
    return f


def test_simular_no_escribe_y_aplicar_pone_en_M_y_O_lo_que_uso_el_neto_con_la_fuente_y_guarda_lo_anterior(db_session):
    db_session.add(_venta("1464180", date(2026, 12, 10), orden_ext="v1frvg-01"))
    db_session.commit()
    hoja, ws, i = _hoja()
    r = F.simular(db_session, hoja, costo_operacion=D("149.12"))
    assert not ws.escrituras and r["resumen"]["a_sincronizar"] == 1
    p = r["plan"][0]
    assert {"Comision Venta", "Costo Envio", "Criterio de cargos"} <= set(p["columnas"]) and p["fuente"].startswith("liquidación real (quincena 01/12–15/12/2026)")
    assert p["diferencia_comision"] == 47399.94 and p["diferencia_envio"] == 10930.0
    lote = F.preparar_lote(db_session, r["plan"])
    F.aplicar_tanda(_factory(db_session), hoja, lote, 100, lambda db: D("149.12"))
    fila = ws.filas[0]
    assert fila[i["Comision Venta"]] == 249639.68 and fila[i["Costo Envio"]] == 15539 and str(fila[i["Criterio de cargos"]]).startswith("liquidación real")
    c = db_session.query(CorreccionIvaCargos).filter_by(lote=lote).one()
    assert c.estado == "completa" and c.valores_sheet_viejos["2"]["Comision Venta"] == 202239.74 and c.valores_sheet_viejos["2"]["Costo Envio"] == 4609 and c.detalle["diferencia_comision"] == 47399.94
    # ya coincide: una segunda simulación no encuentra nada
    assert F.simular(db_session, hoja, costo_operacion=D("149.12"))["resumen"]["a_sincronizar"] == 0


def test_ignora_otros_canales_y_excluidas(db_session):
    db_session.add_all([_venta("1464180", date(2026, 12, 10), canal="Mercadolibre"), _venta("2", date(2026, 12, 10), excluido=True)])
    db_session.commit()
    hoja, _, _ = _hoja()
    assert F.simular(db_session, hoja, costo_operacion=D("149.12"))["resumen"]["ventas_de_fravega"] == 0


def test_aviso_de_mas_de_20_dias_sin_liquidar(db_session):
    hoy = date(2026, 12, 29)
    db_session.add_all([_venta("1", hoy - timedelta(days=25), orden_ext="vAfrvg-01"), _venta("2", hoy - timedelta(days=25), orden_ext="vBfrvg-01"), _venta("3", hoy - timedelta(days=5), orden_ext="vCfrvg-01"),
                        _venta("4", hoy - timedelta(days=30), orden_ext="vDfrvg-01", excluido=True)])
    db_session.add(LiquidacionFravega(orden="vBfrvg-01", valor_sku=D(1), comision=D(1), fee_logistico=D(1), liquidacion_desde=date(2026, 12, 1), liquidacion_hasta=date(2026, 12, 15), archivo="x"))
    db_session.commit()
    r = F.sin_liquidar(db_session, 20, hoy)
    assert [x["numero_orden"] for x in r] == ["1"] and r[0]["dias"] == 25
