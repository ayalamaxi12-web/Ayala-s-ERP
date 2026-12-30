"""Ventas con un Costo Envio exacto (\$8.990) y lo que el censo sabe de cada una."""


def test_ventas_con_envio_8990_dice_que_sabe_el_censo(db_session):
    from datetime import date
    from decimal import Decimal as D
    import ml_censo_envio as K
    from rentabilidad.models import VentaEcom

    def v(o, envio, fecha=date(2026, 10, 3)):
        return VentaEcom(periodo="2026-10", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=fecha, costo_sin_iva=D(10), comision_venta=D(1), costo_envio=D(envio), precio_final=D(1000), precio_sin_iva=D(800), tc=D(1500),
                         unidades=1, usuario_integracion="GLOBALELECTRONICSGROUP", canal_de_venta="Mercadolibre", origen_comision="API", estado_pago="Cobrado")
    db_session.add_all([v("1", 8990), v("2", 8091), v("3", 8990, date(2026, 8, 1))])
    db_session.commit()
    c = K._vacio()
    c["res"], c["envios"] = {"1": "S1"}, {"S1": ["cross_docking", "me2"]}
    r = K.ventas_con_envio(db_session, c, 8990.0, date(2026, 9, 1))
    assert r["cantidad"] == 1 and r["filas"][0]["numero_orden"] == "1" and r["filas"][0]["tipo_logistico"] == "cross_docking / me2" and r["filas"][0]["cuenta"] == "IT" and "escalera" in r["por_que"]
