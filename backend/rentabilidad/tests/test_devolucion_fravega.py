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


# ── 2026-12-30: candidatas con liquidación neta 0, conciliación del cruce, ids de la liquidación sin venta ──
def _vta(o, ext, fecha=date(2026, 9, 10), precio=1000, canal="Fravega", **kw):
    base = dict(periodo="2026-09", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=fecha, costo_sin_iva=Decimal(10), comision_venta=Decimal(256), costo_envio=Decimal(4609), precio_final=Decimal(precio),
                precio_sin_iva=Decimal(precio) / Decimal("1.21"), tc=Decimal(1500), unidades=1, usuario_integracion="GLOBALELECTRONICSGROUP", canal_de_venta=canal, origen_comision="ESTIMADO_FRAVEGA", estado_pago="Cobrado",
                orden_externa=ext)
    base.update(kw)
    return VentaEcom(**base)


def _liq(orden, valor, desde=date(2026, 9, 1), hasta=date(2026, 9, 15)):
    from rentabilidad.models import LiquidacionFravega
    return LiquidacionFravega(orden=orden, valor_sku=Decimal(valor), comision=Decimal(1), fee_logistico=Decimal(1), liquidacion_desde=desde, liquidacion_hasta=hasta, archivo="x")


def test_conciliacion_explica_la_diferencia_exacta_de_30000(db_session):
    db_session.add_all([_vta("A", "vAfrvg-01", precio=1000), _vta("B", "vBfrvg-01", precio=2000), _vta("C", "vCfrvg-01", precio=5000)])
    db_session.commit()
    filas = [{"orden": "A", "canal": "Fravega", "fecha": date(2026, 9, 10), "precio": 1000, "estado_pago": "Cobrado", "estado_venta": ""}, {"orden": "B", "canal": "Fravega", "fecha": date(2026, 9, 10), "precio": 1970, "estado_pago": "", "estado_venta": ""},
             {"orden": "C", "canal": "Fravega", "fecha": date(2026, 9, 10), "precio": 5000, "estado_pago": "", "estado_venta": ""}]
    r = D.cruce_liquidacion(db_session, date(2026, 9, 1), date(2026, 9, 30), filas)["conciliacion_erp_vs_sheet"]
    assert r["diferencia"] == 30.0 and r["sin_explicar"] == 0 and [x["numero_orden"] for x in r["importe_distinto"]] == ["B"] and r["importe_distinto"][0]["diferencia"] == 30.0
    filas.append({**filas[0]})                                                                      # una orden repetida en el Sheet también explica plata
    r = D.cruce_liquidacion(db_session, date(2026, 9, 1), date(2026, 9, 30), filas)["conciliacion_erp_vs_sheet"]
    assert r["repetidas_en_el_sheet"][0]["numero_orden"] == "A" and r["sin_explicar"] == 0


def test_buscar_ids_de_la_liquidacion_sin_venta(db_session):
    db_session.add_all([_vta("X1", None, precio=1700), _vta("X2", "v95510549-02", precio=999)])
    db_session.add_all([_liq("v95510549frvg-01", 1500), _liq("v95511280frvg-01", 1700), _liq("v95512416frvg-01", 4321)])
    db_session.commit()
    r = D.buscar_ids_liquidacion(db_session, ["v95510549", "v95511280", "v95512416"])
    por = {x["id"]: x for x in r["resultado"]}
    assert por["v95510549"]["coincidencias_por_texto"][0]["numero_orden"] == "X2" and "otro id" in por["v95510549"]["conclusion"]
    assert por["v95511280"]["candidatas_por_importe_sin_id"][0]["numero_orden"] == "X1" and "SIN id" in por["v95511280"]["conclusion"]
    assert "no está en el ERP" in por["v95512416"]["conclusion"] and r["resumen"] == {"con_otro_id": 1, "posible_sin_id": 1, "no_estan_en_el_erp": 1, "neto_total": 7521.0}


def test_lineas_guardadas_muestra_las_filas_que_forman_el_neto_de_cada_orden(db_session):
    db_session.add_all([_vta("1430014", "v95000001frvg-01"), _vta("1424849", "v95000002frvg-01")])
    db_session.add_all([_liq("v95000001frvg-01", 1000, date(2026, 9, 1), date(2026, 9, 15)), _liq("v95000001frvg-01", -1000, date(2026, 9, 16), date(2026, 9, 30)), _liq("v95000002frvg-01", 0)])
    db_session.commit()
    r = D.lineas_guardadas(db_session, ["1430014", "1424849", "999999"])["ordenes"]
    a, b, c = r
    assert a["valor_sku_neto_total"] == 0 and len(a["lineas"]) == 2 and "suma de las quincenas" in a["lo_que_la_deja_en_cero"] and a["lineas"][0]["quincena"] == "01/09/2026–15/09/2026"
    assert "una sola quincena" in b["lo_que_la_deja_en_cero"] and c["numero_orden"] is None and "no hay filas" in c["lo_que_la_deja_en_cero"]
    assert db_session.query(VentaEcom).filter_by(numero_orden="1430014").one().excluido is False
