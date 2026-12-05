"""Tests de `ml_auth.py`: el refresh token rotado de ML se guarda en la base (una fila por cuenta) y se comparte entre procesos. Sin red ni Postgres real:
SQLite en memoria y `requests.post` simulado. El bloqueo de fila (`FOR UPDATE`) lo ejecuta solo Postgres; acá se prueba la lógica que depende de él
(releer ya con el bloqueo y NO gastar el refresh token si otro proceso renovó) simulando dos procesos con la caché propia vacía."""
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import main
import ml_auth
from rentabilidad import db as rdb
from rentabilidad.db import Base
from rentabilidad.models import MlTokenCuenta

IT, MT = ml_auth.SELLERS["IT"], ml_auth.SELLERS["MT"]


class _Resp:
    def __init__(self, status, cuerpo):
        self.status_code, self._c = status, cuerpo

    def json(self):
        return self._c


@pytest.fixture
def base(monkeypatch):
    motor = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(motor, tables=[MlTokenCuenta.__table__])
    fabrica = sessionmaker(bind=motor, future=True, expire_on_commit=False)

    from contextlib import contextmanager

    @contextmanager
    def sesion():
        s = fabrica()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr(rdb, "sesion", sesion)
    return sesion


@pytest.fixture(autouse=True)
def entorno(monkeypatch):
    monkeypatch.setenv("ML_REFRESH_TOKEN", "semilla-IT")
    monkeypatch.setenv("ML_REFRESH_TOKEN_2", "semilla-MT")
    monkeypatch.setattr(ml_auth, "APP_ID", "app")
    monkeypatch.setattr(ml_auth, "CLIENT_SECRET", "secreto")
    for c in ml_auth._CACHES.values():
        c.update(token="", expiry=0)


@pytest.fixture
def ml(monkeypatch):
    """ML simulado: cada refresh_token se puede usar UNA vez y entrega uno nuevo (rotación real)."""
    estado = {"validos": {"semilla-IT": "IT", "semilla-MT": "MT"}, "llamadas": [], "n": 0}

    def post(url, data=None, timeout=None):
        estado["llamadas"].append(dict(data))
        if data["grant_type"] == "refresh_token":
            cuenta = estado["validos"].pop(data["refresh_token"], None)
            if cuenta is None:
                return _Resp(400, {"error": "invalid_grant", "message": "Error validating grant"})
            estado["n"] += 1
            nuevo = f"refresh-{cuenta}-{estado['n']}"
            estado["validos"][nuevo] = cuenta
            return _Resp(200, {"access_token": f"acceso-{cuenta}-{estado['n']}", "refresh_token": nuevo, "expires_in": 21600})
        return _Resp(200, {"access_token": "acceso-nuevo", "refresh_token": "refresh-nuevo", "expires_in": 21600, "user_id": estado.get("user_id", int(IT))})

    monkeypatch.setattr(ml_auth.requests, "post", post)
    return estado


def _fila(base, cuenta):
    with base() as db:
        return db.execute(select(MlTokenCuenta).where(MlTokenCuenta.cuenta == cuenta)).scalar_one()


def _borrar_cache():
    for c in ml_auth._CACHES.values():
        c.update(token="", expiry=0)


def test_la_variable_solo_siembra_y_el_token_rotado_queda_en_la_base(base, ml):
    assert ml_auth.get_ml_token() == "acceso-IT-1"
    fila = _fila(base, "IT")
    assert fila.refresh_token == "refresh-IT-1" and fila.origen == "renovacion"
    assert ml["llamadas"][0]["refresh_token"] == "semilla-IT"


def test_otro_proceso_con_el_access_token_vigente_no_gasta_el_refresh_token(base, ml):
    ml_auth.get_ml_token()
    _borrar_cache()                          # = el Cron arranca, o el backend se reinició: su memoria está vacía
    assert ml_auth.get_ml_token() == "acceso-IT-1"
    assert len(ml["llamadas"]) == 1          # no volvió a llamar a ML


def test_la_segunda_renovacion_usa_el_refresh_guardado_y_no_la_variable(base, ml):
    ml_auth.get_ml_token()
    fila_vencida = _fila(base, "IT")
    with base() as db:
        db.get(MlTokenCuenta, "IT").expira_en = int(time.time()) - 10
    _borrar_cache()
    assert ml_auth.get_ml_token() == "acceso-IT-2"
    assert ml["llamadas"][1]["refresh_token"] == fila_vencida.refresh_token == "refresh-IT-1"


def test_las_dos_cuentas_son_independientes(base, ml):
    assert ml_auth.get_ml_token() == "acceso-IT-1"
    assert ml_auth.get_ml_token_2() == "acceso-MT-2"
    assert _fila(base, "MT").refresh_token == "refresh-MT-2"


def test_si_ml_rechaza_queda_el_error_y_no_se_golpea_en_cada_request(base, ml):
    ml["validos"].clear()                    # el refresh token ya está muerto (invalid_grant)
    assert ml_auth.get_ml_token() == ""
    assert "invalid_grant" in _fila(base, "IT").ultimo_error
    ml_auth.get_ml_token()
    ml_auth.get_ml_token()
    assert len(ml["llamadas"]) == 1          # dentro del REINTENTO_ERROR_SEG no vuelve a preguntar
    est = {e["cuenta"]: e for e in ml_auth.estado()}
    assert est["IT"]["requiere_reautorizar"] is True


def test_estado_no_incluye_tokens(base, ml):
    ml_auth.get_ml_token()
    assert "token" not in str(ml_auth.estado()).replace("requiere_reautorizar", "")
    assert "refresh-IT-1" not in str(ml_auth.estado()) and "acceso-IT-1" not in str(ml_auth.estado())


def test_reautorizar_reemplaza_el_par_y_limpia_el_error(base, ml):
    ml["validos"].clear()
    ml_auth.get_ml_token()                   # deja el error guardado
    cuenta = ml_auth.guardar_autorizacion({"user_id": int(IT), "access_token": "A1", "refresh_token": "R1", "expires_in": 21600})
    assert cuenta == "IT"
    fila = _fila(base, "IT")
    assert (fila.refresh_token, fila.access_token, fila.ultimo_error, fila.origen) == ("R1", "A1", "", "reautorizacion")
    assert ml_auth.get_ml_token() == "A1"
    _borrar_cache()
    assert ml_auth.get_ml_token() == "A1"    # otro proceso lo lee de la base


def test_reautorizar_una_cuenta_ajena_no_toca_nada(base, ml):
    with pytest.raises(ValueError):
        ml_auth.guardar_autorizacion({"user_id": 999, "access_token": "A", "refresh_token": "R", "expires_in": 1})
    with base() as db:
        assert db.execute(select(MlTokenCuenta)).first() is None


def test_sin_tabla_usa_el_modo_en_memoria(monkeypatch, ml):
    motor = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True)   # sin crear la tabla
    fabrica = sessionmaker(bind=motor, future=True, expire_on_commit=False)
    from contextlib import contextmanager

    @contextmanager
    def sesion():
        s = fabrica()
        try:
            yield s
            s.commit()
        finally:
            s.close()

    monkeypatch.setattr(rdb, "sesion", sesion)
    assert ml_auth.get_ml_token() == "acceso-IT-1"
    import os
    assert os.environ["ML_REFRESH_TOKEN"] == "refresh-IT-1"   # el comportamiento de antes


def test_con_la_base_caida_no_se_rota_el_token_por_afuera(monkeypatch, ml):
    from contextlib import contextmanager

    @contextmanager
    def sesion():
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        yield

    monkeypatch.setattr(rdb, "sesion", sesion)
    assert ml_auth.get_ml_token() == ""
    assert ml["llamadas"] == []              # no se gastó el refresh token


# ── Endpoints ──

@pytest.fixture
def cliente():
    return TestClient(main.app, raise_server_exceptions=False)


def test_exchange_guarda_y_no_devuelve_tokens(base, ml, cliente):
    r = cliente.post("/ml/exchange", json={"code": "TG-1"})
    assert r.status_code == 200 and r.json() == {"ok": True, "cuenta": "IT", "seller_id": IT}
    assert "nuevo" not in r.text
    assert _fila(base, "IT").refresh_token == "refresh-nuevo"


def test_exchange_rechaza_una_cuenta_que_no_es_del_erp(base, ml, cliente):
    ml["user_id"] = 12345
    r = cliente.post("/ml/exchange", json={"code": "TG-1"})
    assert r.status_code == 400 and "nuevo" not in r.text


def test_exchange_con_codigo_vencido(base, ml, cliente, monkeypatch):
    monkeypatch.setattr(ml_auth.requests, "post", lambda *a, **k: _Resp(400, {"error": "invalid_grant"}))
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: _Resp(400, {"error": "invalid_grant"}))
    r = cliente.post("/ml/exchange", json={"code": "viejo"})
    assert r.status_code == 400 and "pedí uno nuevo" in r.json()["detail"]


def test_auth_estado_exige_clave(cliente, monkeypatch):
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    assert cliente.get("/ml/auth/estado").status_code == 401
    assert cliente.get("/ml/auth/estado", headers={"X-ERP-Key": "k-prueba"}).status_code == 200


def test_login_redirige_a_ml(cliente, monkeypatch):
    monkeypatch.setattr(main, "APP_ID", "app123")
    r = cliente.get("/ml/auth/login", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"].startswith("https://auth.mercadolibre.com.ar/authorization?") and "client_id=app123" in r.headers["location"]


# ── GET /ml/auth/token-lectura (solo lectura, con clave) ──

def test_token_lectura_exige_clave_y_valida_la_cuenta(base, ml, cliente, monkeypatch):
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    assert cliente.get("/ml/auth/token-lectura?cuenta=IT").status_code == 401
    h = {"X-ERP-Key": "k-prueba"}
    assert cliente.get("/ml/auth/token-lectura?cuenta=XX", headers=h).status_code == 400
    assert cliente.get("/ml/auth/token-lectura", headers=h).status_code == 422


def test_token_lectura_devuelve_solo_el_access_token_y_los_segundos(base, ml, cliente, monkeypatch):
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    r = cliente.get("/ml/auth/token-lectura?cuenta=it", headers={"X-ERP-Key": "k-prueba"})
    j = r.json()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert set(j) == {"cuenta", "seller_id", "access_token", "expira_en_seg"} and j["cuenta"] == "IT" and j["seller_id"] == IT
    assert j["access_token"] == "acceso-IT-1" and 21000 < j["expira_en_seg"] <= 21600
    assert "refresh" not in r.text and "semilla" not in r.text            # el refresh token nunca sale
    assert len(ml["llamadas"]) == 1                                       # una sola llamada a ML (la renovación inicial)
    ml_auth.token_lectura("IT")
    assert len(ml["llamadas"]) == 1                                       # con tiempo de sobra no vuelve a renovar


def test_token_lectura_renueva_si_quedan_menos_de_10_minutos(base, ml):
    assert ml_auth.token_lectura("IT")[0] == "acceso-IT-1"
    with base() as db:
        db.get(MlTokenCuenta, "IT").expira_en = int(time.time()) + 100    # le quedan ~7 min reales (la fila guarda el vencimiento menos 5 min de margen)
    _borrar_cache()
    tok, seg = ml_auth.token_lectura("IT")
    assert tok == "acceso-IT-2" and seg > 21000
    assert ml["llamadas"][1]["refresh_token"] == "refresh-IT-1"            # usó el refresh guardado en la base (lógica del ERP)
    assert _fila(base, "IT").refresh_token == "refresh-IT-2"


def test_token_lectura_no_gasta_el_refresh_si_otro_proceso_ya_renovo(base, ml):
    ml_auth.token_lectura("IT")
    _borrar_cache()
    assert ml_auth.token_lectura("IT")[0] == "acceso-IT-1" and len(ml["llamadas"]) == 1


def test_token_lectura_sin_access_vigente_da_503_sin_secretos(base, ml, cliente, monkeypatch):
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    ml["validos"].clear()
    r = cliente.get("/ml/auth/token-lectura?cuenta=MT", headers={"X-ERP-Key": "k-prueba"})
    assert r.status_code == 503 and "reautorizar" in r.json()["detail"] and "semilla" not in r.text
