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


def _hoja_con(filas):
    """Sheet con varias filas: [(numero, neto, rentabilidad)]."""
    cab = [t for t, _ in COLUMNAS]
    i = {t: n for n, t in enumerate(cab)}
    out = []
    for numero, neto, rent in filas:
        f = [""] * len(cab)
        f[i["Numero Orden"]], f[i["Canal De Venta"]], f[i["Comision Venta"]], f[i["Costo Envio"]], f[i["Neto"]], f[i["Rentabilidad"]], f[i["Criterio de cargos"]] = numero, "Fravega", 100, 100, neto, rent, "como trae Ecom"
        out.append(f)
    ws = WS(cab, out)
    return HojaSheet(ws), ws, i


def test_la_rentabilidad_baja_mas_que_el_neto_solo_si_el_costo_del_sheet_no_es_el_del_erp(db_session):
    """Rentabilidad = Neto − Costo Total: la diferencia «otros» sale de filas cuyo Sheet usó otro costo (acá: costo 0 en el Sheet, 789 hoy en el ERP; y otra con el mismo costo)."""
    db_session.add_all([_venta("A", date(2026, 12, 10), orden_ext="vA", neto=D(0), rentabilidad=D(-789), costo_total=D(789)), _venta("B", date(2026, 12, 11), orden_ext="vB", neto=D(560000), rentabilidad=D(500000), costo_total=D(60000))])
    db_session.commit()
    hoja, ws, i = _hoja_con([("A", 0, 0), ("B", 400000, 340000)])                  # A: Sheet con costo 0 · B: Sheet con costo 60.000 (igual al ERP)
    r = F.simular(db_session, hoja, costo_operacion=D("149.12"))
    por = {p["numero_orden"]: p for p in r["plan"]}
    assert por["A"]["diferencia_neto"] == 0 or "Neto" not in por["A"]["columnas"]
    assert por["A"]["diferencia_otros"] == -789.0 and por["A"]["costo_total_sheet"] == 0.0 and "costo 0" in por["A"]["causa_otros"]
    assert por["B"]["diferencia_otros"] == 0.0 and por["B"]["costo_total_sheet"] == 60000.0 and por["B"]["diferencia_rentabilidad"] == por["B"]["diferencia_neto"] == 160000.0
    o = r["desglose"]["otros_efectos"]
    assert o["filas_con_diferencia"] == 1 and o["diferencia_total"] == -789.0 and [m["numero_orden"] for m in o["mayores"]] == ["A"] and r["resumen"]["diferencia_otros"] == -789.0


def test_estimadas_con_la_quincena_cargada_y_sin_liquidar_por_mes_y_estado(db_session):
    hoy = date(2026, 12, 29)
    est = "estimado por promedio"
    db_session.add_all([_venta("E1", date(2026, 9, 5), orden_ext="vE1", fuente_cargos=est, origen_comision="ESTIMADO_FRAVEGA"), _venta("E2", date(2026, 10, 20), orden_ext="vE2", fuente_cargos=est, origen_comision="ESTIMADO_FRAVEGA"),
                        _venta("L1", date(2026, 9, 6), orden_ext="vL1"), _venta("R", date(2026, 9, 7), orden_ext="vR", fuente_cargos=est, estado_pago="Reembolsado", estado_venta="Cancelada")])
    db_session.add_all([LiquidacionFravega(orden="vL1", valor_sku=D(1), comision=D(1), fee_logistico=D(1), liquidacion_desde=date(2026, 9, 1), liquidacion_hasta=date(2026, 9, 15), archivo="x")])
    db_session.commit()
    hoja, _, _ = _hoja("zzz")
    r = F.simular(db_session, hoja, costo_operacion=D("149.12"))
    e = r["desglose"]["estimadas_con_quincena_cargada"]
    assert sorted(x["numero_orden"] for x in e["lista"]) == ["E1", "R"] and e["total"] == 2 and e["por_mes"]["2026-09"]["ordenes"] == 2        # E2 (octubre): su quincena no está cargada
    assert e["quincenas_cargadas"] == ["01/09/2026–15/09/2026"] and "Reembolsado / Cancelada" in e["por_estado_pago_y_venta"]
    sl = F.sin_liquidar(db_session, 20, hoy)
    d = F._desglose(db_session, [], [], sl)["sin_liquidar"]
    assert d["total"] == len(sl) == 3 and d["por_mes"]["2026-09"]["ordenes"] == 2 and d["por_mes"]["2026-10"]["ordenes"] == 1 and d["por_estado_pago_y_venta"]["Reembolsado / Cancelada"]["ordenes"] == 1


def test_csv_del_plan_trae_todas_las_filas_con_la_fuente(db_session):
    db_session.add_all([_venta("1464180", date(2026, 12, 10), orden_ext="v1"), _venta("2", date(2026, 12, 11), orden_ext="v2", fuente_cargos="estimado por promedio")])
    db_session.commit()
    hoja, _, _ = _hoja_con([("1464180", 1, 1), ("2", 1, 1)])
    r = F.simular(db_session, hoja, costo_operacion=D("149.12"))
    filas = F.csv_de(r).strip().splitlines()
    assert len(filas) == 1 + len(r["plan"]) == 3 and filas[0].split(";")[:6] == ["numero_orden", "orden_externa", "fecha", "mes", "cuenta", "fuente"] and "estimado por promedio" in filas[2]
    assert F.csv_de(r, "estimadas").startswith("numero_orden;") and F.csv_de(r, "sin_liquidar").startswith("numero_orden;")
