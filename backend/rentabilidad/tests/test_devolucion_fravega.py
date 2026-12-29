"""Devoluciones de Frávega: normalización de ids, Simular (no escribe, reporta las que no cruzan), Aplicar (excluye con valor anterior) y no reincorporación al volver a guardar el cierre."""
from datetime import date
from decimal import Decimal

from rentabilidad import devolucion_fravega as D
from rentabilidad.ingesta_ecom import ResultadoIngestaEcom
from rentabilidad.models import DevolucionFravega, MotivoExclusion, VentaEcom
from rentabilidad.persistencia import IvaProvider, guardar_cierre_ecom
from rentabilidad.tests.test_persistencia import _fila_ecom, _sin_clasificar_ecom


def test_ids_se_normalizan_a_la_base():
    assert D.base_de("FVG-V94192919frvg-02") == "v94192919" and D.base_de("v94192919frvg-01") == "v94192919" and D.base_de("13515") is None
    assert D.extraer_ids("v96031982frvg-01; v95943294\nFVG-v96031982frvg-02, 13515") == ["v96031982", "v95943294"]


def _guardar(db, *filas):
    guardar_cierre_ecom(db, "2026-11", ResultadoIngestaEcom(lineas=list(filas), excluidas_por_estado_pago=[], incidencias_costo=[]), IvaProvider(), **_sin_clasificar_ecom())
    db.commit()


def _datos(db):
    _guardar(db, _fila_ecom(numero_orden="1001", canal_de_venta="Fravega", orden_externa="v96031982frvg-01"), _fila_ecom(numero_orden="1002", canal_de_venta="Fravega", orden_externa="v95943294frvg-02"),
             _fila_ecom(numero_orden="1003", canal_de_venta="Fravega", orden_externa="v11111111frvg-01"))


def test_simular_no_escribe_y_reporta_las_que_no_cruzan(db_session):
    _datos(db_session)
    r = D.simular(db_session, ["v96031982frvg-01", "v95943294", "v99999999frvg-01"])
    db_session.rollback()
    assert {p["numero_orden"] for p in r["a_excluir"]} == {"1001", "1002"} and [p["id"] for p in r["no_cruzan"]] == ["v99999999"]
    assert r["resumen"]["ordenes_a_excluir"] == 2 and r["resumen"]["no_cruzan"] == 1 and "csv" not in r
    assert "v99999999" in D.csv_no_cruzan(r)
    assert db_session.query(DevolucionFravega).count() == 0 and not any(v.excluido for v in db_session.query(VentaEcom).all())


def test_aplicar_excluye_guarda_el_anterior_y_no_se_reincorpora(db_session):
    _datos(db_session)
    r = D.aplicar(db_session, ["v96031982", "v99999999"])
    db_session.commit()
    assert r["ordenes_excluidas"] == 1 and r["pendientes_sin_venta"] == 1
    v = db_session.query(VentaEcom).filter_by(numero_orden="1001").one()
    assert v.excluido is True and v.motivo_exclusion == MotivoExclusion.DEVOLUCION_FRAVEGA
    assert db_session.query(VentaEcom).filter_by(numero_orden="1003").one().excluido is False
    d = {x.orden_base: x for x in db_session.query(DevolucionFravega).all()}
    assert d["v96031982"].estado == "aplicada" and d["v96031982"].ventas_afectadas[0]["excluido"] is False and d["v99999999"].estado == "pendiente"
    assert D.aplicar(db_session, ["v96031982"])["ordenes_excluidas"] == 0                   # repetir no duplica
    _guardar(db_session, _fila_ecom(numero_orden="1001", canal_de_venta="Fravega", orden_externa="v96031982frvg-01"))      # se vuelve a guardar el cierre del período
    v = db_session.query(VentaEcom).filter_by(numero_orden="1001").one()
    assert v.excluido is True and v.motivo_exclusion == MotivoExclusion.DEVOLUCION_FRAVEGA


def test_el_cierre_erp_sheet_escribe_el_texto_devolucion_fravega():
    from rentabilidad.cierre_erp_sheet import TEXTO_MOTIVO
    assert TEXTO_MOTIVO["DEVOLUCION_FRAVEGA"] == "Devolución Frávega"


def _liquidar(db, orden, valor="100000"):
    from rentabilidad.models import LiquidacionFravega
    db.add(LiquidacionFravega(orden=orden, valor_sku=Decimal(valor), comision=Decimal("25000"), fee_logistico=Decimal("6000"), liquidacion_desde=date(2026, 12, 1), liquidacion_hasta=date(2026, 12, 15), archivo="x"))
    db.flush()


def test_cruce_separa_canceladas_de_sin_facturar_y_solo_excluye_las_confirmadas(db_session):
    dia = date(2026, 12, 5)
    f = lambda n, ext, **kw: _fila_ecom(numero_orden=n, canal_de_venta="Fravega", orden_externa=ext, fecha_creacion=dia, **kw)
    _guardar(db_session, f("2001", "v10000001frvg-01"), f("2002", "v10000002frvg-01"), f("2003", "v96207736frvg-01"), f("2004", "v10000004frvg-01"))
    _liquidar(db_session, "v10000001frvg-01")
    for v in db_session.query(VentaEcom).filter_by(numero_orden="2002"):
        v.estado_venta = "Cancelada"
    db_session.commit()
    r = D.cruce_liquidacion(db_session, date(2026, 12, 1), date(2026, 12, 15))
    db_session.rollback()
    assert [p["id"] for p in r["canceladas_a_excluir"]] == ["v10000002"]
    assert {p["id"] for p in r["sin_facturar_no_se_toca"]} == {"v96207736", "v10000004"} and r["totales"]["liquidadas_en_erp"] == 1
    out = D.aplicar_canceladas(db_session, ["v10000002", "v96207736frvg-01"], date(2026, 12, 1), date(2026, 12, 15))
    db_session.commit()
    assert out["excluidas"] == 1 and out["rechazadas"] == [{"id": "v96207736", "motivo": "sin facturar (no se toca)"}]
    v = db_session.query(VentaEcom).filter_by(numero_orden="2002").one()
    assert v.excluido and v.motivo_exclusion == MotivoExclusion.CANCELADA_FRAVEGA
    assert not db_session.query(VentaEcom).filter_by(numero_orden="2003").one().excluido
