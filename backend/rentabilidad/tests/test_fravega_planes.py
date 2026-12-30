"""Frávega: la estimación usa la ÚLTIMA orden liquidada del SKU por fecha de compra (no el promedio), la tabla de planes con vigencia tiene prioridad, la fuente queda en «Criterio de cargos» y el reporte
de estimación contra real avisa del cambio de plan."""
from datetime import date
from decimal import Decimal

from rentabilidad import fravega_planes as P
from rentabilidad.models import LiquidacionFravega, VentaEcom
from rentabilidad.persistencia import estimar_fravega
from rentabilidad.tests.test_fravega import _fila_fravega, _guardar, _venta


def _liquidar(db, orden, comision, fee="6000", desde=date(2026, 12, 1), hasta=date(2026, 12, 15)):
    db.add(LiquidacionFravega(orden=orden, valor_sku=Decimal("1"), comision=Decimal(comision), fee_logistico=Decimal(fee), liquidacion_desde=desde, liquidacion_hasta=hasta, archivo="x"))
    db.flush()
    db.info.pop("_historico_fravega", None)


def _dos(db):
    """SKU-A: 10/12 al 25,6 % ($25.600 sobre $100.000), 20/12 al 31,6 %; se carga primero la más nueva (el orden de carga no debe importar)."""
    _guardar(db, _fila_fravega(numero_orden="2", orden_externa="v2frvg-01", skus_vendidos="SKU-A", precio_final=Decimal("100000"), precio_sin_iva=Decimal("82644.63"), fecha_creacion=date(2026, 12, 20)),
             periodo="2026-12-20_2026-12-20")
    _guardar(db, _fila_fravega(numero_orden="1", orden_externa="v1frvg-01", skus_vendidos="SKU-A", precio_final=Decimal("100000"), precio_sin_iva=Decimal("82644.63"), fecha_creacion=date(2026, 12, 10)),
             periodo="2026-12-10_2026-12-10")
    _liquidar(db, "v2frvg-01", "31600", "7000")
    _liquidar(db, "v1frvg-01", "25600", "6000")
    from rentabilidad.persistencia import ResultadoLiquidacionFravega, _reaplicar_ventas
    _reaplicar_ventas(db, ["v1frvg-01", "v2frvg-01"], ResultadoLiquidacionFravega())
    db.info.pop("_historico_fravega", None)


def test_la_estimacion_usa_la_ultima_liquidada_por_fecha_de_compra_y_no_el_promedio(db_session):
    _dos(db_session)
    c, fee, origen = estimar_fravega(db_session, "sku-a", Decimal("50000"))
    assert c == Decimal("50000") * Decimal("0.316") and fee == Decimal("7000") and origen.startswith("última orden liquidada")


def test_la_tabla_de_planes_manda_y_respeta_la_vigencia(db_session):
    _dos(db_session)
    P.guardar_plan(db_session, "sku-a", date(2026, 12, 25), 10.6, nota="plan 6 cuotas")
    P.guardar_plan(db_session, "sku-a", date(2026, 12, 1), "16,6")
    antes = estimar_fravega(db_session, "SKU-A", Decimal("100000"), date(2026, 12, 24))
    despues = estimar_fravega(db_session, "SKU-A", Decimal("100000"), date(2026, 12, 26))
    assert antes[0] == Decimal("100000") * Decimal("0.316") and despues[0] == Decimal("100000") * Decimal("0.256") and despues[2].startswith("tabla de planes del SKU (desde 25/12/2026)")
    assert antes[1] == Decimal("7000")                                     # sin fee en la tabla: el de la última liquidada del SKU


def test_la_fuente_queda_en_la_venta_estimada_y_en_la_liquidada(db_session):
    _dos(db_session)
    _guardar(db_session, _fila_fravega(numero_orden="3", orden_externa="v3frvg-01", skus_vendidos="SKU-A", fecha_creacion=date(2026, 12, 28)), periodo="2026-12-28_2026-12-28")
    assert _venta(db_session, "3").fuente_cargos == "última liquidada del SKU"
    assert _venta(db_session, "2").fuente_cargos.startswith("liquidación real (quincena 01/12–15/12/2026)")
    _guardar(db_session, _fila_fravega(numero_orden="4", orden_externa="v4frvg-01", skus_vendidos="SKU-NUEVO", fecha_creacion=date(2026, 12, 28)), periodo="2026-12-28_2026-12-28")
    assert "promedio" in _venta(db_session, "4").fuente_cargos or "por defecto" in _venta(db_session, "4").fuente_cargos


def test_reporte_estimacion_y_alerta_de_cambio_de_plan(db_session):
    _dos(db_session)
    r = P.reporte_estimacion(db_session)
    assert r["alertas_cambio_de_plan"][0]["sku"] == "SKU-A" and r["alertas_cambio_de_plan"][0]["cambios"][0]["porcentaje_anterior"] == 25.6 and r["alertas_cambio_de_plan"][0]["cambios"][0]["porcentaje_nuevo"] == 31.6
    assert r["resumen"]["ordenes"] == 2 and r["por_sku"][0]["sku"] == "SKU-A"


def test_fee_por_sku_lista_las_que_se_apartan(db_session):
    _dos(db_session)
    r = P.fee_por_sku(db_session)
    assert r["skus_con_fee_variable"] == 1 and r["skus"][0]["valores"] == {"6000.00": 1, "7000.00": 1}


def test_no_recalculadas_lista_cada_venta_con_su_motivo(db_session):
    from datetime import date
    from decimal import Decimal
    from rentabilidad import fravega_planes as P
    from rentabilidad.models import VentaEcom
    from rentabilidad.persistencia import ResultadoLiquidacionFravega

    def v(o, ext, **kw):
        return VentaEcom(periodo="2026-09", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=date(2026, 9, 10), costo_sin_iva=Decimal(1), comision_venta=Decimal(1), costo_envio=Decimal(1), precio_final=Decimal(100),
                         precio_sin_iva=Decimal(80), tc=Decimal(1500), unidades=1, usuario_integracion="X", canal_de_venta="Fravega", origen_comision="ESTIMADO_FRAVEGA", orden_externa=ext, **kw)
    a, b, c = v("1", "v1frvg-01"), v("2", "v2frvg-01"), v("3", None)
    r = ResultadoLiquidacionFravega()
    r.ventas_actualizadas.append("1")
    r.canceladas_observadas.append("2")
    out = P.no_recalculadas([a, b, c], r)
    assert [x["numero_orden"] for x in out] == ["2", "3"] and "neta 0" in out[0]["motivo"] and "no tiene id de Frávega" in out[1]["motivo"] and out[0]["en_alcance_desde_septiembre"] is True
