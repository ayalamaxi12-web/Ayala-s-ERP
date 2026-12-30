"""Estado de pago cambiado en Ecom después de ingresar: simulación solo lectura, aplicar solo ERP con valor anterior, revertir."""
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from rentabilidad import estado_pago_ecom as E
from rentabilidad.cierre_erp_sheet import motivo_erp
from rentabilidad.models import MotivoExclusion, OrdenEstadoPagoEcom, VentaEcom

D = Decimal


class Lector:
    def __init__(self, tabs, ubicadas=None):
        self.tabs, self.ubicadas = tabs, ubicadas or {}

    def estados_de_pago(self):
        return {"p1": "Cobrado", "p2": "Reembolsado", "p3": "Cancelado", "p4": "Cobro Parcial"}

    def tab(self, tab, desde, hasta, log=None):
        return self.tabs.get(tab, [])

    def ubicar(self, numero, dia):
        return self.ubicadas.get(numero)


def _v(o, dia=date(2026, 9, 5), estado="Cobrado", usuario="GLOBALELECTRONICSGROUP", **kw):
    base = dict(periodo=dia.strftime("%Y-%m"), numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(0), comision_venta=D(1000), costo_envio=D(0), precio_final=D(121000),
                precio_sin_iva=D(100000), tc=D(1500), unidades=1, usuario_integracion=usuario, canal_de_venta="Mercadolibre", origen_comision="API", estado_pago=estado, rentabilidad=D(5000), neto=D(1))
    base.update(kw)
    return VentaEcom(**base)


TABS = {"closed": [{"customOrderId": "1438200", "paymentStatus": "p2"}, {"customOrderId": "10", "paymentStatus": "p1"}, {"customOrderId": "11", "paymentStatus": "p4"}],
        "active": [{"customOrderId": "12", "paymentStatus": "p3"}, {"customOrderId": "77", "paymentStatus": "p2"}, {"customOrderId": "9999", "paymentStatus": "p2"}]}


@pytest.fixture()
def datos(db_session):
    db_session.add_all([_v("1438200"), _v("10"), _v("11"), _v("12", usuario="GLOBALELECTRONICSARG", dia=date(2026, 10, 3)), _v("77", excluido=True, motivo_exclusion=MotivoExclusion.MANUAL)])
    db_session.commit()
    return db_session


def test_simular_detecta_las_cobradas_que_ecom_ya_reembolso_o_cancelo_sin_escribir(datos):
    antes = {(v.numero_orden, v.estado_pago, v.excluido) for v in datos.query(VentaEcom).all()}
    r = E.simular(datos, Lector(TABS), date(2026, 8, 1), date(2026, 12, 30))
    assert {p["numero_orden"]: p["estado_pago_ecom"] for p in r["a_actualizar"]} == {"1438200": "Reembolsado", "12": "Cancelado"}      # 10 y 11 siguen cobradas; 77 ya excluida; 9999 no está en el ERP
    m = r["resumen"]
    assert m["a_actualizar"] == 2 and m["sin_cambio"] == 2 and m["facturacion_que_sale"] == 242000.0 and set(m["por_estado"]) == {"Reembolsado", "Cancelado"} and m["por_cuenta"]["MT"]["ordenes"] == 1
    assert "1438200" in r["informe"] and {(v.numero_orden, v.estado_pago, v.excluido) for v in datos.query(VentaEcom).all()} == antes


def test_simular_consulta_puntual_y_las_eliminadas_no_se_tratan_aca(datos):
    ub = {"1438200": {"tab": "closed", "paymentStatus": "p2", "status": "closed"}, "10": {"tab": "trash", "paymentStatus": "p2", "status": "x"}}
    r = E.simular(datos, Lector({}, ub), date(2026, 8, 1), date(2026, 12, 30), ["1438200", "10", "555"])
    assert [p["numero_orden"] for p in r["a_actualizar"]] == ["1438200"]
    det = {c["numero_orden"]: c["detalle"] for c in r["consultadas"]}
    assert "Reembolsado" in det["1438200"] and "Eliminadas en Ecom" in det["10"] and "no está en el ERP" in det["555"]


def test_aplicar_guarda_el_valor_anterior_excluye_con_motivo_visible_y_revertir_lo_deshace(datos):
    plan = E.simular(datos, Lector(TABS), date(2026, 8, 1), date(2026, 12, 30))["a_actualizar"]
    r = E.aplicar(datos, plan)
    datos.commit()
    assert sorted(r["actualizadas"]) == ["12", "1438200"]
    v = datos.query(VentaEcom).filter_by(numero_orden="1438200").one()
    assert v.estado_pago == "Reembolsado" and v.excluido and v.motivo_exclusion == MotivoExclusion.ESTADO_PAGO and motivo_erp(v) == "Reembolsado"          # el motivo se ve y el cierre lo lee
    a = datos.query(OrdenEstadoPagoEcom).filter_by(numero_orden="1438200").one()
    assert a.estado == "aplicada" and a.estado_pago_anterior == "Cobrado" and a.estado_pago_nuevo == "Reembolsado" and a.ventas_afectadas["ventas"][0]["excluido"] is False
    assert E.aplicar(datos, plan)["actualizadas"] == []                                                                                         # ya excluidas: no se repite
    E.revertir(datos, "1438200")
    datos.commit()
    v = datos.query(VentaEcom).filter_by(numero_orden="1438200").one()
    assert v.estado_pago == "Cobrado" and not v.excluido and v.motivo_exclusion is None and datos.query(OrdenEstadoPagoEcom).filter_by(numero_orden="1438200").one().estado == "revertida"
    assert datos.query(VentaEcom).filter_by(numero_orden="12").one().excluido
    with pytest.raises(HTTPException):
        E.revertir(datos, "1438200")
