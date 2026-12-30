"""Censo por tipo logístico: solo lectura, en tandas, sin repetir lo ya consultado."""
from datetime import date

import ml_censo_envio as K
import ml_costo_envio as C
import mp_acreditacion as MA
from test_ml_costo_envio import COLS_E, IT, MT, fila_e
from test_mp_acreditacion import FakeHoja, cliente, mp_de
from test_ml_costo_envio import mp_pago


def filas(especs):
    return [fila_e(o, "Prioritario a domicilio", usuario=u, costo=c, ids=pid) for o, u, c, pid in especs]


ESPECS = [("1", IT, 8091, "10"), ("2", IT, 8091, "20"), ("3", IT, 6291, "30"), ("4", MT, 4491, "40"), ("5", IT, 8990, "50"), ("6", IT, 0, "60"), ("7", IT, 8091, "")]


def montar():
    h = FakeHoja(filas(ESPECS), COLS_E)
    tabla = {(p, cu): (200, mp_pago(1000, order_id=int(p))) for p, cu in (("10", "IT"), ("20", "IT"), ("30", "IT"), ("40", "MT"), ("50", "IT"))}
    return C.leer_ventas(h), tabla


def ml_de(llamadas, tipos):
    def get(url, cuenta):
        llamadas.append(url)
        if "/orders/" in url:
            n = int(url.rsplit("/", 1)[1])
            return {"shipping": {"id": 900 if n in (10, 20) else n * 100}}            # las órdenes 10 y 20 comparten el envío 900
        sid = int(url.rsplit("/", 1)[1])
        return {"logistic_type": tipos.get(sid, "cross_docking"), "logistic": {"mode": "me2"}}
    return get


def test_censo_por_cuenta_tipo_y_escalera_con_un_solo_pedido_por_envio():
    fs, tabla = montar()
    ll = []
    c = K._vacio()
    r = K.tanda(fs, c, cliente(mp_de(tabla)), ml_de(ll, {900: "self_service", 5000: "self_service"}), n=50)
    assert r["candidatas"] == 6 and r["resueltas"] == 5 and r["sin_resolver_por_motivo"] == {"sin Id Pago MP en el Sheet (todavía no acreditada)": 1} and r["completo"] is True
    it = r["por_cuenta_y_tipo"]["IT"]
    assert it["self_service / me2"] == {"filas": 3, "suma_costo_envio": 8091 * 2 + 8990, "self_service": 3} and it["cross_docking / me2"]["filas"] == 1
    assert r["por_cuenta_y_tipo"]["MT"]["cross_docking / me2"]["suma_costo_envio"] == 4491 and r["totales_por_cuenta"]["IT"]["self_service_filas"] == 3
    assert r["escalera_4491_6291_8091"]["filas"] == 4 and r["escalera_4491_6291_8091"]["self_service"] == 2          # 8091×2 son Flex, 6291 y 4491 no
    assert r["valores_100_por_ciento_self_service"] == [] and r["por_valor_de_costo_envio"]["8091"]["pct_self_service"] == 100.0
    assert sum(1 for u in ll if "/shipments/900" in u) == 1                                                       # el envío compartido se pide una vez


def test_valores_100_flex_con_cinco_filas_o_mas():
    espec = [(str(i), IT, 8990, str(i + 100)) for i in range(5)]
    h = FakeHoja(filas(espec), COLS_E)
    tabla = {(str(i + 100), "IT"): (200, mp_pago(1, order_id=i + 1)) for i in range(5)}
    r = K.tanda(C.leer_ventas(h), K._vacio(), cliente(mp_de(tabla)), lambda u, cu: {"shipping": {"id": 7}} if "/orders/" in u else {"logistic_type": "self_service", "logistic": {"mode": "me2"}}, n=50)
    assert r["valores_100_por_ciento_self_service"] == ["8990"]


def test_en_tandas_retoma_sin_repetir_y_respeta_el_tope():
    fs, tabla = montar()
    ll, guardados = [], []
    c = K._vacio()
    r1 = K.tanda(fs, c, cliente(mp_de(tabla)), ml_de(ll, {}), n=2, guardar_fn=lambda x: guardados.append(len(x["res"])))
    assert r1["tanda"]["filas_procesadas"] == 2 and r1["completo"] is False and r1["tanda"]["corte"].startswith("tanda de 2")
    antes = len(ll)
    r2 = K.tanda(fs, c, cliente(mp_de(tabla)), ml_de(ll, {}), n=50)
    assert r2["completo"] is True and r2["resueltas"] == 5 and guardados[-1] == 2
    assert not any(u.endswith("/orders/10") for u in ll[antes:])                                                  # lo de la tanda 1 no se vuelve a pedir
    r3 = K.tanda(fs, c, cliente(mp_de(tabla)), ml_de(ll, {}), n=50)
    assert r3["tanda"]["filas_procesadas"] == 0 and len(ll) == antes + (len(ll) - antes)
    n_total = len(ll)
    K.tanda(fs, c, cliente(mp_de(tabla)), ml_de(ll, {}), n=50)
    assert len(ll) == n_total


def test_tope_de_ml_corta_la_tanda_y_un_error_no_se_guarda_como_resuelto():
    fs, tabla = montar()
    r = K.tanda(fs, K._vacio(), cliente(mp_de(tabla)), ml_de([], {}), n=50, tope_ml=4)
    assert r["tanda"]["corte"].startswith("tope de consultas") and r["completo"] is False

    def falla(url, cuenta):
        raise TimeoutError("x")
    c = K._vacio()
    r = K.tanda(fs, c, cliente(mp_de(tabla)), falla, n=50)
    assert r["resueltas"] == 0 and r["tanda"]["errores_transitorios"] == {"TimeoutError": 5} and c["res"] == {}      # se reintenta en la próxima tanda


def test_solo_lectura_y_persistencia_en_ml_foto(monkeypatch):
    import inspect
    src = inspect.getsource(K)
    assert ".update(" not in src and "batch_update" not in src and "append_row" not in src and "requests.post" not in src
    fs, tabla = montar()
    h = FakeHoja(filas(ESPECS), COLS_E)
    K._estado["corriendo"] = False
    guardados = []
    monkeypatch.setattr(K, "guardar", lambda c: guardados.append(dict(c)) or True)
    monkeypatch.setattr(K, "cargar", K._vacio)
    K.lanzar(50, hoja_fn=lambda: h, mp_get=mp_de(tabla), ml_fn=lambda: ml_de([], {}), sincrono=True, pausa=0)
    assert K._estado["error"] is None and K._estado["resultado"]["resueltas"] == 5 and guardados and h.ws.escrituras == [] and h.ws.encabezados_escritos == []


def _correr(monkeypatch, n, ml, tabla=None, **kw):
    fs, tabla0 = montar()
    h = FakeHoja(filas(ESPECS), COLS_E)
    K._estado["corriendo"] = False
    K._parar.clear()
    mem = {"c": K._vacio()}
    monkeypatch.setattr(K, "guardar", lambda c: mem.update(c=c) or True)
    monkeypatch.setattr(K, "cargar", lambda: mem["c"])
    r = K.lanzar(n, hoja_fn=lambda: h, mp_get=mp_de(tabla or tabla0), ml_fn=lambda: ml, sincrono=True, pausa=0, **kw)
    return r, mem


def test_encadena_tandas_solo_hasta_censo_completo_con_progreso(monkeypatch):
    ll = []
    _correr(monkeypatch, 2, ml_de(ll, {}))
    e = K.estado()
    assert e["termino"] == "completo" and e["corriendo"] is False and e["error"] is None
    assert e["progreso"] == {"resueltas": 5, "sin_resolver": 1, "total": 6} and e["resultado"]["completo"] is True
    assert sum(1 for x in e["log"] if x.startswith("Tanda ")) >= 3 and e["log"][-1] == "Censo completo."          # 6 filas, de a 2


def test_el_boton_frenar_corta_y_deja_lo_resuelto_guardado(monkeypatch):
    ll = []
    base = ml_de(ll, {})

    def ml(url, cuenta):
        if len(ll) >= 3:
            K.frenar()
        return base(url, cuenta)
    _, mem = _correr(monkeypatch, 50, ml)
    e = K.estado()
    assert e["termino"] == "frenado" and e["resultado"]["completo"] is False and 0 < len(mem["c"]["res"]) < 5
    assert K.frenar()["status"] == "no_corre"


def test_no_arranca_con_una_acreditacion_corriendo_y_la_acreditacion_no_arranca_con_el_censo(monkeypatch):
    MA._estado["corriendo"] = True
    try:
        r = K.lanzar(10, hoja_fn=lambda: None, sincrono=True)
        assert r["status"] == "bloqueada_por_acreditacion" and "acreditación" in r["motivo"] and K._estado["corriendo"] is False
    finally:
        MA._estado["corriendo"] = False
    K._estado["corriendo"] = True
    try:
        r = MA.lanzar(True, hoja_fn=lambda: None, sincrono=True)
        assert r["status"] == "bloqueada_por_censo" and MA._estado["corriendo"] is False
        import pytest
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as ex:
            MA._o_409(r)
        assert ex.value.status_code == 409
    finally:
        K._estado["corriendo"] = False


def test_si_ml_sigue_con_429_o_no_hay_progreso_se_frena_en_vez_de_insistir(monkeypatch):
    def falla(url, cuenta):
        raise TimeoutError("x")
    _correr(monkeypatch, 50, falla)
    e = K.estado()
    assert e["termino"] == "cortado" and "sin resolver ninguna fila" in e["error"]


def test_una_fila_sin_id_de_pago_se_reintenta_cuando_ya_esta_acreditada():
    """Antes quedaba para siempre «sin Id Pago MP» aunque después se acreditara: ahora, con el Id en el Sheet, la tanda siguiente la resuelve."""
    sin = C.leer_ventas(FakeHoja([fila_e("1", "x", usuario=IT, costo=8091, ids="")], COLS_E))
    c = K._vacio()
    ml = lambda u, cu: {"shipping": {"id": 5}} if "/orders/" in u else {"logistic_type": "self_service", "logistic": {"mode": "me2"}}
    r1 = K.tanda(sin, c, cliente(mp_de({})), ml, n=50)
    assert r1["sin_resolver_por_motivo"] == {K.MOTIVO_SIN_ID: 1} and r1["resueltas"] == 0
    con = C.leer_ventas(FakeHoja([fila_e("1", "x", usuario=IT, costo=8091, ids="10")], COLS_E))
    r2 = K.tanda(con, c, cliente(mp_de({("10", "IT"): (200, mp_pago(1000, order_id=1))})), ml, n=50)
    assert r2["resueltas"] == 1 and r2["sin_resolver_por_motivo"] == {} and "1" not in c["sin"]


def test_escalera_por_mes_para_ver_si_septiembre_es_todo_self_service():
    espec = [("1", IT, 8091, "10", "05/09/2026"), ("2", MT, 4491, "20", "20/09/2026"), ("3", IT, 6291, "30", "03/10/2026"), ("4", IT, 4491, "", "04/10/2026")]
    h = FakeHoja([fila_e(o, "x", usuario=u, costo=co, ids=i, fecha=f) for o, u, co, i, f in espec], COLS_E)
    tabla = {(p, cu): (200, mp_pago(1000, order_id=int(p))) for p, cu in (("10", "IT"), ("20", "MT"), ("30", "IT"))}
    tipos = {1000: "self_service", 2000: "self_service", 3000: "cross_docking"}
    ml = lambda u, cu: {"shipping": {"id": int(u.rsplit("/", 1)[1]) * 100}} if "/orders/" in u else {"logistic_type": tipos.get(int(u.rsplit("/", 1)[1]), "cross_docking"), "logistic": {"mode": "me2"}}
    r = K.tanda(C.leer_ventas(h), K._vacio(), cliente(mp_de(tabla)), ml, n=50)
    e = r["escalera_por_mes"]
    assert e["2026-09"]["filas"] == 2 and e["2026-09"]["self_service"] == 2 and e["2026-09"]["pct_self_service_de_las_resueltas"] == 100.0
    assert e["2026-10"]["filas"] == 2 and e["2026-10"]["self_service"] == 0 and e["2026-10"]["otros_tipos"] == {"cross_docking": 1} and e["2026-10"]["sin_resolver"] == 1


def test_solo_escalera_limita_el_censo_a_los_montos_de_flex(monkeypatch):
    h = FakeHoja([fila_e("1", "x", usuario=IT, costo=8091, ids="10"), fila_e("2", "x", usuario=IT, costo=8990, ids="20")], COLS_E)
    tabla = {(p, "IT"): (200, mp_pago(1000, order_id=int(p))) for p in ("10", "20")}
    monkeypatch.setattr(K, "guardar", lambda c: True)
    monkeypatch.setattr(K, "cargar", K._vacio)
    ml = lambda u, cu: {"shipping": {"id": 7}} if "/orders/" in u else {"logistic_type": "self_service", "logistic": {"mode": "me2"}}
    K.lanzar(50, hoja_fn=lambda: h, mp_get=mp_de(tabla), ml_fn=lambda: ml, sincrono=True, pausa=0, solo_escalera=True)
    assert K.estado()["resultado"]["candidatas"] == 1


def test_confirmar_por_ecom_guarda_aparte_sin_tocar_el_censo():
    cands = [{"orden": "M1", "cuenta": "MERCADOECOMSA", "costo": 8091.0, "fecha": date(2026, 9, 3)}, {"orden": "M2", "cuenta": "MERCADOECOMSA", "costo": 6291.0, "fecha": date(2026, 9, 4)}, {"orden": "M3", "cuenta": "x", "costo": 4491.0, "fecha": date(2026, 9, 5)}]
    c = K._vacio()
    r = K.confirmar_por_ecom(cands, c, lambda ped: {"M1": {"flex": True}, "M2": {"flex": False}, "M3": {"flex": None}})
    assert c["ecom_flex"] == {"M1": True, "M2": False} and c["res"] == {} and r["flex"] == 1 and r["no_flex"] == 1 and r["sin_ubicar_en_ecom"] == ["M3"]
