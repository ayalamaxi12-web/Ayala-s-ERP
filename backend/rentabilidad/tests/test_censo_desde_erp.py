import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def test_censo_desde_el_erp_resuelve_septiembre_con_el_envio_de_ecom_y_el_tipo_de_ml(db_session):
    IT, MT = 'GLOBALELECTRONICSGROUP', 'GLOBALELECTRONICSARG'
    import ml_censo_envio as K
    from datetime import date
    return _censo_erp(db_session, K, IT, MT, date)


def _censo_erp(db_session, K, IT, MT, date):
    """A1: ventas que solo están en el ERP (no en el Sheet): Ecom da el envío de ML, ML el tipo logístico; un envío ya consultado no se repite; sin envío en Ecom queda «sin resolver» con motivo."""
    from decimal import Decimal as D
    from rentabilidad.models import VentaEcom

    def v(o, costo, usuario, dia, canal="Mercadolibre", **kw):
        return VentaEcom(periodo=dia.strftime("%Y-%m"), numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(10), comision_venta=D(1), costo_envio=D(costo), precio_final=D(1000), precio_sin_iva=D(800),
                         tc=D(1500), unidades=1, usuario_integracion=usuario, canal_de_venta=canal, origen_comision="API", **kw)
    db_session.add_all([v("S1", 8091, IT, date(2026, 9, 3)), v("S2", 4491, MT, date(2026, 9, 4)), v("S3", 6291, IT, date(2026, 9, 5)), v("S4", 8090, IT, date(2026, 9, 5)), v("S5", 8091, "MERCADOECOMSA", date(2026, 9, 5)),
                        v("S6", 8091, IT, date(2026, 9, 6), canal="Web"), v("S7", 8091, IT, date(2026, 9, 7), excluido=True)])
    db_session.commit()
    cands = K.candidatas_erp(db_session)
    assert [f["orden"] for f in cands] == ["S1", "S2", "S3"]                                      # solo ML IT/MT, en la escalera y que el ERP cuenta
    pedidos, ll = [], []
    envios = lambda ped: (pedidos.append(dict(ped)) or {"S1": {"envio": "500"}, "S2": {"envio": "500"}})            # S1 y S2 comparten envío; Ecom no trae el de S3
    tipos = {500: "self_service"}
    c = K._vacio()

    def ml(url, cuenta):
        ll.append((url, cuenta))
        return {"logistic_type": tipos.get(int(url.rsplit("/", 1)[1]), "cross_docking"), "logistic": {"mode": "me2"}}
    r = K.tanda_erp(cands, c, ml, envios, n=50)
    assert c["res"] == {"S1": "500", "S2": "500"} and c["envios"]["500"][0] == "self_service" and c["sin"] == {"S3": K.MOTIVO_SIN_ENVIO_ECOM}
    assert len(ll) == 1 and ll[0][1] == "IT"                                                        # un envío = una consulta a ML, con el token de la primera cuenta
    assert r["resumen"] if False else r["resueltas"] == 2 and r["sin_resolver_detalle"][0]["orden"] == "S3" and r["sin_resolver_detalle"][0]["motivo"] == K.MOTIVO_SIN_ENVIO_ECOM
    assert K.tanda_erp(cands, c, ml, envios, n=50)["tanda"]["filas_procesadas"] == 0 and len(pedidos) == 1        # lo resuelto no se vuelve a pedir
    tope = K.tanda_erp([f for f in cands[:2]], K._vacio(), ml, envios, n=50, tope_ml=0)
    assert tope["tanda"]["corte"] == "tope de consultas de la tanda (ML)"

