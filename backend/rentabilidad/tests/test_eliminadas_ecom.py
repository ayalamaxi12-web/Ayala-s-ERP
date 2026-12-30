"""Órdenes eliminadas en Ecom (tab trash) que siguen en el ERP: simulación solo lectura, aplicar solo ERP con auditoría, revertir."""
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from rentabilidad import eliminadas_ecom as E
from rentabilidad.models import MotivoExclusion, OrdenEliminadaEcom, VentaEcom

D = Decimal


class Lector:
    """Ecom simulado: papelera del rango, ubicación puntual por orden y tabla de estados de pago."""
    def __init__(self, papelera, ubicadas=None):
        self.papelera, self.ubicadas, self.pedidos = papelera, ubicadas or {}, []

    def estados_de_pago(self):
        return {"p1": "Cobrado", "p2": "Reembolsado"}

    def tab(self, tab, desde, hasta, log=None):
        assert tab == "trash"
        return self.papelera

    def ubicar(self, numero, dia):
        self.pedidos.append(numero)
        return self.ubicadas.get(numero)


def _v(o, dia=date(2026, 9, 5), estado="Cobrado", usuario="GLOBALELECTRONICSGROUP", precio=121000, **kw):
    base = dict(periodo=dia.strftime("%Y-%m"), numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(0), comision_venta=D(1000), costo_envio=D(0), precio_final=D(precio),
                precio_sin_iva=D(100000), tc=D(1500), unidades=1, usuario_integracion=usuario, canal_de_venta="Mercadolibre", origen_comision="API", estado_pago=estado, rentabilidad=D(5000), neto=D(1))
    base.update(kw)
    return VentaEcom(**base)


@pytest.fixture()
def datos(db_session):
    db_session.add_all([_v("1434565"), _v("1452119", dia=date(2026, 10, 2), usuario="GLOBALELECTRONICSARG"), _v("1438200", dia=date(2026, 9, 8)), _v("77", excluido=True, motivo_exclusion=MotivoExclusion.ESTADO_PAGO, estado="Reembolsado"), _v("88")])
    db_session.commit()
    return db_session


PAPELERA = [{"customOrderId": "1434565", "paymentStatus": "p1"}, {"customOrderId": "1452119", "paymentStatus": "p1"}, {"customOrderId": "77", "paymentStatus": "p2"}, {"customOrderId": "9999", "paymentStatus": "p1"}]
UBICADAS = {"1438200": {"tab": "closed", "paymentStatus": "p2", "status": "closed"}, "1434565": {"tab": "trash", "paymentStatus": "p1", "status": "x"}}


def test_simular_detecta_eliminadas_en_el_erp_solo_en_el_sheet_y_estado_distinto_sin_escribir(datos):
    antes = {(v.numero_orden, v.excluido) for v in datos.query(VentaEcom).all()}
    r = E.simular(datos, Lector(PAPELERA, UBICADAS), date(2026, 8, 1), date(2026, 12, 30), {"1434565", "9999", "88"})
    assert {p["numero_orden"] for p in r["a_excluir"]} == {"1434565", "1452119"} and [p["numero_orden"] for p in r["ya_excluidas"]] == ["77"]
    assert [p["numero_orden"] for p in r["solo_en_sheet"]] == ["9999"]                                                   # en la papelera y en el Sheet, no en el ERP
    assert [c["numero_orden"] for c in r["estado_distinto_en_ecom"]] == ["1438200"] and r["estado_distinto_en_ecom"][0]["estado_pago_ecom"] == "Reembolsado"
    m = r["resumen"]
    assert m["a_excluir"] == 2 and m["facturacion_que_sale"] == 242000.0 and m["por_cuenta"]["IT"]["ordenes"] == 1 and m["por_cuenta"]["MT"]["ordenes"] == 1 and set(m["por_mes"]) == {"2026-09", "2026-10"}
    assert "Eliminada" in r["informe"] or "ELIMINADAS" in r["informe"]
    assert {(v.numero_orden, v.excluido) for v in datos.query(VentaEcom).all()} == antes                                   # no escribió nada


def test_aplicar_excluye_con_motivo_audita_y_revertir_deja_todo_como_estaba(datos):
    r = E.simular(datos, Lector(PAPELERA, UBICADAS), date(2026, 8, 1), date(2026, 12, 30), None)
    assert r["sheet_leido"] is False
    out = E.aplicar(datos, r["a_excluir"])
    datos.commit()
    assert sorted(out["excluidas"]) == ["1434565", "1452119"]
    v = datos.query(VentaEcom).filter_by(numero_orden="1434565").one()
    assert v.excluido is True and v.motivo_exclusion == MotivoExclusion.ELIMINADA_ECOM
    assert datos.query(OrdenEliminadaEcom).count() == 2
    assert E.aplicar(datos, r["a_excluir"])["excluidas"] == []                                                            # no se repite: ya no hay ventas vivas
    from rentabilidad.cierre_erp_sheet import motivo_erp
    assert motivo_erp(v) == "Eliminada en Ecom"                                                                          # el cierre la marca en el Sheet con ese texto
    E.revertir(datos, "1434565")
    datos.commit()
    v = datos.query(VentaEcom).filter_by(numero_orden="1434565").one()
    assert v.excluido is False and v.motivo_exclusion is None
    with pytest.raises(HTTPException):
        E.revertir(datos, "1434565")


def test_orden_que_no_esta_en_el_erp_no_se_busca_y_la_simulacion_lo_dice(datos):
    r = E.simular(datos, Lector([], {}), date(2026, 8, 1), date(2026, 12, 30), None, ordenes=["123456789"])
    assert r["consultadas"][0]["en_erp"] is False and "no está en el ERP" in r["consultadas"][0]["detalle"] and r["resumen"]["a_excluir"] == 0
