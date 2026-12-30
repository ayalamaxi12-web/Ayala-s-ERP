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



def _preparar(monkeypatch, db_session):
    """El censo corre contra el ERP de pruebas; lo guardado va a un dict (sin base de fotos)."""
    from datetime import date
    from decimal import Decimal as D
    import ml_censo_envio as K
    from contextlib import contextmanager
    from rentabilidad.models import VentaEcom
    db_session.add(VentaEcom(periodo="2026-09", numero_orden="S1", skus_vendidos="A", fecha_creacion_venta=date(2026, 9, 3), costo_sin_iva=D(10), comision_venta=D(1), costo_envio=D(8091), precio_final=D(1000),
                             precio_sin_iva=D(800), tc=D(1500), unidades=1, usuario_integracion="GLOBALELECTRONICSGROUP", canal_de_venta="Mercadolibre", origen_comision="API"))
    db_session.commit()
    memoria = {"c": K._vacio()}
    monkeypatch.setattr(K, "cargar", lambda: memoria["c"])
    monkeypatch.setattr(K, "guardar", lambda c: memoria.__setitem__("c", c) or True)
    import rentabilidad.db as _db

    @contextmanager
    def sesion():
        yield db_session
    monkeypatch.setattr(_db, "sesion", sesion)
    K._estado.update(corriendo=False)
    return K, memoria


def test_lanzar_desde_erp_sin_el_sheet_ni_envios_fn_no_da_unbound_local_error(monkeypatch, db_session):
    """Regresión de #271: `envios_fn` se reasignaba dentro de `hilo` y el censo cortaba con UnboundLocalError sin leer ninguna orden. Camino exacto: desde_erp=true, sin Sheet y con el lector de Ecom por defecto."""
    K, memoria = _preparar(monkeypatch, db_session)
    import rentabilidad.envios_ecom as EE
    import rentabilidad.ingesta_ecom_api as IA
    monkeypatch.setattr(IA, "EcomApiClient", lambda: object())
    monkeypatch.setattr(EE, "envios_de_ordenes", lambda cli, ped: {"S1": {"envio": "500"}})

    def sheet_prohibido():
        raise AssertionError("desde_erp no debe leer el Sheet")
    ml = lambda url, cuenta: {"logistic_type": "self_service", "logistic": {"mode": "me2"}}
    r = K.lanzar(50, hoja_fn=sheet_prohibido, ml_fn=lambda: ml, sincrono=True, pausa=0, desde_erp=True)
    assert r["status"] == "started"
    e = K.estado()
    assert e["error"] is None and e["termino"] == "completo" and any("leídas del ERP" in t for t in e["log"])
    assert memoria["c"]["res"] == {"S1": "500"} and memoria["c"]["envios"]["500"][0] == "self_service"


def test_confirmacion_por_ecom_corre_en_segundo_plano_con_avance_y_es_reanudable(monkeypatch, db_session):
    from datetime import date
    K, memoria = _preparar(monkeypatch, db_session)
    cands = [{"orden": f"M{i}", "cuenta": "MERCADOECOMSA", "costo": 8091.0, "fecha": date(2026, 9, 1 + i % 20)} for i in range(5)]
    pedidos = []

    def flex(ped):
        pedidos.append(sorted(ped))
        return {o: {"flex": o != "M3"} for o in ped}
    r = K.lanzar_confirmacion(flex_fn=flex, cands_fn=lambda: cands, sincrono=True, lote=2)
    e = K.confirmacion_estado()
    assert r["status"] == "started" and e["termino"] == "completo" and e["error"] is None and not e["corriendo"]
    assert e["progreso"]["confirmadas"] == 5 and len(pedidos) == 3                                   # 5 órdenes en lotes de 2
    assert e["resultado"]["flex"] == 4 and e["resultado"]["no_flex"] == 1 and memoria["c"]["ecom_flex"]["M3"] is False
    K.lanzar_confirmacion(flex_fn=flex, cands_fn=lambda: cands, sincrono=True, lote=2)
    assert len(pedidos) == 3                                                                          # lo ya confirmado no se vuelve a pedir
    K._estado["corriendo"] = True
    try:
        assert K.lanzar_confirmacion(flex_fn=flex, cands_fn=lambda: cands, sincrono=True)["status"] == "bloqueada"
    finally:
        K._estado["corriendo"] = False


def test_progreso_cuenta_solo_las_de_esta_corrida(monkeypatch, db_session):
    """La barra decía «10093 de 856»: el censo guardado trae también las resueltas de corridas anteriores. Ahora cuenta solo las órdenes que esta corrida recorre."""
    K, memoria = _preparar(monkeypatch, db_session)
    import rentabilidad.envios_ecom as EE
    import rentabilidad.ingesta_ecom_api as IA
    memoria["c"]["res"] = {f"viejo{i}": "x" for i in range(500)}                                  # resueltas de antes (Sheet)
    memoria["c"]["sin"] = {"viejoX": "otro"}
    monkeypatch.setattr(IA, "EcomApiClient", lambda: object())
    monkeypatch.setattr(EE, "envios_de_ordenes", lambda cli, ped: {"S1": {"envio": "500"}})
    ml = lambda url, cuenta: {"logistic_type": "self_service", "logistic": {"mode": "me2"}}
    K.lanzar(50, ml_fn=lambda: ml, sincrono=True, pausa=0, desde_erp=True)
    assert K.estado()["progreso"] == {"resueltas": 1, "sin_resolver": 0, "total": 1}


def test_sin_resolver_vs_erp_separa_las_ya_excluidas_de_las_que_siguen_contando(db_session):
    from datetime import date
    from decimal import Decimal as D
    import ml_censo_envio as K
    from rentabilidad.models import MotivoExclusion, VentaEcom

    def v(o, **kw):
        return VentaEcom(periodo="2026-09", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=date(2026, 9, 3), costo_sin_iva=D(10), comision_venta=D(1), costo_envio=D(8091), precio_final=D(1000),
                         precio_sin_iva=D(800), tc=D(1500), unidades=1, usuario_integracion="GLOBALELECTRONICSGROUP", canal_de_venta="Mercadolibre", origen_comision="API", **{"estado_pago": "Cobrado", **kw})
    db_session.add_all([v("A"), v("B", excluido=True, motivo_exclusion=MotivoExclusion.ELIMINADA_ECOM), v("C", excluido=True, motivo_exclusion=MotivoExclusion.ESTADO_PAGO, estado_pago="Reembolsado"), v("D")])
    db_session.commit()
    c = K._vacio()
    c["sin"] = {"A": K.MOTIVO_SIN_ENVIO_ECOM, "B": K.MOTIVO_SIN_ENVIO_ECOM, "C": K.MOTIVO_SIN_ENVIO_ECOM, "D": "otro motivo", "Z": K.MOTIVO_SIN_ENVIO_ECOM}
    c["res"] = {"X": "1"}
    r = K.sin_resolver_vs_erp(db_session, c)
    assert r["total_sin_resolver"] == 4 and r["ya_excluidas_total"] == 2 and set(r["ya_excluidas"]) == {"ELIMINADA_ECOM", "ESTADO_PAGO: Reembolsado"}
    assert [x["numero_orden"] for x in r["siguen_contando"]] == ["A"] and r["siguen_contando_envio"] == 8091.0 and r["no_estan_en_el_erp"] == ["Z"]
    assert K.sin_resolver_vs_erp(db_session, c, None)["total_sin_resolver"] == 5
