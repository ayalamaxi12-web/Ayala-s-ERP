"""Envíos reales de ML guardados en la base: incremental, retomable, motivos separados, reintento de lo que falló, sin pisarse con otra corrida. SQLite en memoria y ML simulado:
sin red. Todo es SOLO LECTURA sobre ML."""
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import ml_envios as E
from ml_full import MLCuotaAgotada, MLSinAcceso
from rentabilidad.db import Base
from rentabilidad.models import MlEnvioCorrida, MlEnvioCuenta, MlEnvioItem, RmlCorrida

AHORA = datetime(2026, 12, 10, 12, 0)


@pytest.fixture
def sf():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng, tables=[t.__table__ for t in (MlEnvioItem, MlEnvioCuenta, MlEnvioCorrida, RmlCorrida)])
    Sesion = sessionmaker(bind=eng, future=True, expire_on_commit=False)

    @contextmanager
    def sesion():
        db = Sesion()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    return sesion


class ML:
    """Cliente simulado: `ordenes` = {cuenta: [orden]}, `envios` = {shipping_id: respuesta | Exception}. Cuenta los pedidos."""

    def __init__(self, ordenes, envios):
        self.ordenes, self.envios, self.pedidos = ordenes, envios, []
        self._get = self._fake

    def _token(self, cuenta):
        return "T"

    def _fake(self, url, params, headers):
        self.pedidos.append((url.rsplit("/", 1)[-1], dict(params)))
        if url.endswith("/orders/search"):
            cuenta = "IT" if params["seller"] == E.SELLERS["IT"] else "MT"
            d0, d1 = params["order.date_closed.from"], params["order.date_closed.to"]
            res = [o for o in self.ordenes.get(cuenta, []) if d0 <= o["date_closed"] <= d1]
            return {"paging": {"total": len(res)}, "results": res[params["offset"]:params["offset"] + params["limit"]]}
        sid = url.rsplit("/", 1)[-1]
        r = self.envios[sid]
        if isinstance(r, Exception):
            raise r
        return r


def orden(oid, item, dias_atras, shipping, pack=None):
    f = (AHORA - timedelta(days=dias_atras)).strftime("%Y-%m-%dT%H:%M:%S.000-00:00")
    return {"id": oid, "date_closed": f, "shipping": {"id": shipping} if shipping else {}, "pack_id": pack, "order_items": [{"item": {"id": item}}]}


LIBRE = {"lead_time": {"cost_type": "free", "list_cost": 8890}}
COMPRADOR = {"lead_time": {"cost_type": "charged", "list_cost": 5000}}


def correr(sf, ml, ahora=AHORA, **kw):
    return E.correr("manual", sf, ml=ml, ahora_fn=lambda: ahora, cuentas=("IT",), **kw)


def filas(sf):
    with sf() as db:
        return {r.item_id: r for r in db.execute(select(MlEnvioItem)).scalars()}


def test_primera_corrida_baja_60_dias_y_guarda_el_costo_en_la_base(sf):
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1"), orden(2, "MLA2", 20, "S2"), orden(3, "MLA3", 59, "S3")]}, {"S1": LIBRE, "S2": COMPRADOR, "S3": LIBRE})
    r = correr(sf, ml)
    assert r["estado"] == "completa" and r["nuevas"] == 3 and r["envios"] == 3
    f = filas(sf)
    assert f["MLA1"].estado == "ok" and float(f["MLA1"].costo_envio) == 8890.0 and f["MLA1"].cost_type == "free"
    assert float(f["MLA2"].costo_envio) == 0.0 and f["MLA2"].cost_type == "charged"        # lo pagó el comprador: 0, igual que antes


def test_incremental_la_segunda_corrida_solo_pide_lo_nuevo(sf):
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1")]}, {"S1": LIBRE, "S9": LIBRE})
    correr(sf, ml)
    n1 = len(ml.pedidos)
    ml.ordenes["IT"].append(orden(9, "MLA9", 0.5, "S9"))
    ml.pedidos.clear()
    r = correr(sf, ml, AHORA + timedelta(days=1))
    shipments = [p for p in ml.pedidos if p[1] == {}]
    assert r["estado"] == "completa" and len(shipments) == 1 and shipments[0][0] == "S9"      # S1 no se vuelve a pedir
    ordenes_desde = {p[1]["order.date_closed.from"] for p in ml.pedidos if "seller" in p[1]}
    assert min(ordenes_desde) > (AHORA - timedelta(days=5)).strftime("%Y-%m-%d")                # no vuelve a barrer los 60 días
    assert n1 > len(ml.pedidos) and set(filas(sf)) == {"MLA1", "MLA9"}


def test_ventana_movil_descarta_lo_que_salio_de_los_60_dias(sf):
    ml = ML({"IT": [orden(1, "MLA1", 59, "S1")]}, {"S1": LIBRE})
    correr(sf, ml)
    r = correr(sf, ml, AHORA + timedelta(days=3))
    assert r["descartadas"] == 1 and filas(sf) == {}


def test_retomable_un_corte_a_mitad_sigue_desde_el_ultimo_tramo_guardado(sf):
    ordenes = [orden(1, "MLA1", 50, "S1"), orden(2, "MLA2", 30, "S2"), orden(3, "MLA3", 2, "S3")]
    ml = ML({"IT": ordenes}, {"S1": LIBRE, "S2": LIBRE, "S3": LIBRE})
    real = ml._fake
    estado = {"cortar": True}

    def get(url, params, headers):
        if estado["cortar"] and url.endswith("/orders/search") and params["order.date_closed.from"] > (AHORA - timedelta(days=30)).strftime("%Y-%m-%d"):
            raise requests.ConnectionError("se cortó")
        return real(url, params, headers)
    ml._get = get
    r = correr(sf, ml)
    assert r["estado"] == "parcial" and r["falla_ordenes"] == ["IT: conexion"]
    avance = filas(sf)
    assert "MLA1" in avance and "MLA3" not in avance
    with sf() as db:
        assert db.get(MlEnvioCuenta, "IT").desde_ok is not None and "conexion" in db.get(MlEnvioCuenta, "IT").ultimo_error
    estado["cortar"] = False
    ml.pedidos.clear()
    r2 = correr(sf, ml, AHORA + timedelta(hours=1))
    assert r2["estado"] == "completa" and set(filas(sf)) == {"MLA1", "MLA2", "MLA3"}
    desde = [p[1]["order.date_closed.from"] for p in ml.pedidos if "seller" in p[1]]
    assert min(desde) > (AHORA - timedelta(days=50)).strftime("%Y-%m-%d")                      # no repitió lo ya bajado


def test_motivos_separados_sin_shipping_falla_y_sin_venta(sf):
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1"), orden(2, "MLA2", 4, None, pack="P1"), orden(3, "MLA3", 5, "S3"), orden(4, "MLA4", 6, "S4")]},
            {"S1": LIBRE, "S3": MLSinAcceso("https://api.mercadolibre.com/shipments/3"), "S4": MLCuotaAgotada(429)})
    r = correr(sf, ml)
    f = filas(sf)
    assert f["MLA2"].estado == "sin_shipping" and f["MLA2"].pack_id == "P1"
    assert f["MLA3"].estado == "falla" and f["MLA3"].error_codigo == "403"
    assert f["MLA4"].estado == "falla" and f["MLA4"].error_codigo == "429"
    assert r["estado"] == "parcial"
    c = E.clasificar(["MLA1", "MLA2", "MLA3", "MLA4", "MLA5"], sf)
    assert c == {"con_envio": 1, "sin_venta": 1, "sin_shipping": 1, "fallo": {"403": 1, "429": 1}, "pendiente": 0}   # MLA5 nunca vendió


def test_lo_que_fallo_se_reintenta_en_la_corrida_siguiente_y_no_se_da_por_resuelto(sf):
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1")]}, {"S1": requests.Timeout("lento")})
    correr(sf, ml)
    assert filas(sf)["MLA1"].estado == "falla" and filas(sf)["MLA1"].error_codigo == "timeout" and filas(sf)["MLA1"].intentos == 1
    ml.envios["S1"] = LIBRE
    r = correr(sf, ml, AHORA + timedelta(days=1))
    f = filas(sf)["MLA1"]
    assert f.estado == "ok" and f.error_codigo == "" and f.intentos == 2 and r["estado"] == "completa"


def test_un_envio_ya_resuelto_no_se_vuelve_a_pedir_aunque_la_publicacion_reaparezca(sf):
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1")]}, {"S1": LIBRE})
    correr(sf, ml)
    ml.pedidos.clear()
    correr(sf, ml, AHORA + timedelta(days=1))                        # el solape de 2 días vuelve a leer la misma orden
    assert [p for p in ml.pedidos if p[1] == {}] == []


def test_varias_publicaciones_del_mismo_envio_piden_una_sola_vez(sf):
    o = orden(1, "MLA1", 3, "S1")
    o["order_items"].append({"item": {"id": "MLA2"}})
    ml = ML({"IT": [o]}, {"S1": LIBRE})
    correr(sf, ml)
    assert len([p for p in ml.pedidos if p[1] == {}]) == 1 and filas(sf)["MLA2"].estado == "ok"


def test_tres_429_seguidos_cortan_la_etapa_y_queda_pendiente(sf):
    ordenes = [orden(i, f"MLA{i}", 3, f"S{i}") for i in range(1, 8)]
    ml = ML({"IT": ordenes}, {f"S{i}": MLCuotaAgotada(429) for i in range(1, 8)})
    r = correr(sf, ml)
    assert r["envios"] == 3 and r["pendientes_por_tope"] == 4 and r["estado"] == "parcial"
    estados = sorted(x.estado for x in filas(sf).values())
    assert estados == ["falla"] * 3 + ["pendiente"] * 4


def test_no_corre_si_hay_una_extraccion_de_reestructura_en_curso(sf):
    with sf() as db:
        db.add(RmlCorrida(estado="en_curso"))
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1")]}, {"S1": LIBRE})
    r = correr(sf, ml)
    assert r["estado"] == "omitida" and ml.pedidos == []


def test_una_sola_corrida_a_la_vez_y_la_vencida_se_retoma(sf):
    with sf() as db:
        db.add(MlEnvioCorrida(estado="en_curso", dueno="otra", heartbeat=1000, creado=AHORA))
    ml = ML({"IT": []}, {})
    assert correr(sf, ml, reloj=lambda: 1050.0)["estado"] == "ocupada"                      # latido fresco: la otra sigue viva
    assert correr(sf, ml, reloj=lambda: 5000.0)["estado"] == "completa"                      # latido vencido: se toma y se sigue
    with sf() as db:
        assert {c.estado for c in db.execute(select(MlEnvioCorrida)).scalars()} == {"interrumpida", "completa"}


def test_estado_verde_aviso_y_rojo(sf):
    ahora = datetime(2026, 12, 10, 15, 0)
    assert E.estado(sf, ahora)["nivel"] == "nunca"
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1"), orden(2, "MLA2", 4, None)]}, {"S1": LIBRE})
    correr(sf, ml, ahora)
    e = E.estado(sf, ahora + timedelta(hours=1))
    assert e["nivel"] == "ok" and e["con_envio"] == 1 and e["sin_dato"]["sin_shipping"] == 1
    assert e["mensaje"] == "Envíos reales actualizados el 10/12 12:00 · 1 publicaciones con envío real, 1 sin dato"
    r = E.estado(sf, ahora + timedelta(hours=60))
    assert r["nivel"] == "error" and "hace 60 horas" in r["mensaje"]
    with sf() as db:
        db.add(MlEnvioCorrida(estado="error", creado=ahora + timedelta(hours=2), terminado=ahora + timedelta(hours=2), error="403: sin permiso"))
    r = E.estado(sf, ahora + timedelta(hours=3))
    assert r["nivel"] == "error" and "falló" in r["mensaje"] and "403: sin permiso" in r["mensaje"]


def test_estado_aviso_si_hay_envios_que_fallaron(sf):
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1")]}, {"S1": MLSinAcceso("https://api.mercadolibre.com/shipments/1")})
    correr(sf, ml)
    e = E.estado(sf, AHORA + timedelta(hours=1))
    assert e["nivel"] == "aviso" and e["sin_dato"]["codigos"] == {"403": 1}


def test_programador_toca_una_vez_por_dia_de_madrugada(monkeypatch):
    monkeypatch.delenv("ENVIOS_AUTO_HORA", raising=False)
    ok_ayer = datetime(2026, 12, 9, 6, 10)                               # 03:10 hora Argentina
    assert E.toca_correr(datetime(2026, 12, 10, 5, 0), ok_ayer, None, False) is False         # 02:00 AR: todavía no es la hora
    assert E.toca_correr(datetime(2026, 12, 10, 6, 5), ok_ayer, None, False) is True          # 03:05 AR
    assert E.toca_correr(datetime(2026, 12, 10, 6, 5), datetime(2026, 12, 10, 6, 3), None, False) is False   # ya corrió hoy
    assert E.toca_correr(datetime(2026, 12, 10, 18, 0), ok_ayer, None, False) is True         # el servicio estaba apagado: corre apenas vuelve
    assert E.toca_correr(datetime(2026, 12, 10, 6, 5), ok_ayer, None, True) is False          # ya hay una corriendo
    assert E.toca_correr(datetime(2026, 12, 10, 6, 20), ok_ayer, datetime(2026, 12, 10, 6, 10), False) is False   # falló hace 10 min: espera 30
    assert E.toca_correr(datetime(2026, 12, 10, 6, 5), None, None, False) is True             # nunca corrió: la primera vez baja los 60 días


def test_costo_envio_real_item_lee_de_la_base_sin_pedir_a_ml(sf, monkeypatch):
    import ml_ofertas
    monkeypatch.setattr(ml_ofertas, "_ultima_venta_cache", {})
    ml = ML({"IT": [orden(1, "MLA1", 3, "S1"), orden(2, "MLA2", 3, "S2")]}, {"S1": LIBRE, "S2": MLSinAcceso("https://api.mercadolibre.com/shipments/2")})
    correr(sf, ml)
    monkeypatch.setattr(E, "_sf", lambda: sf)

    class Sin:
        def _get(self, *a, **k):
            raise AssertionError("no debe pedir a ML")

        def _token(self, c):
            return "T"
    r = ml_ofertas.costo_envio_real_item(Sin(), "MLA1", "IT")
    assert r["costo_envio_real"] == 8890.0 and r["cost_type"] == "free"
    assert ml_ofertas.costo_envio_real_item(Sin(), "MLA9", "IT") is None                    # sin venta en 60 días


def test_solo_lectura_y_sin_tokens():
    import inspect
    import re
    fuente = inspect.getsource(E)
    assert not re.search(r"requests\.(post|put|patch|delete)|grant_type|refresh_token|\.put\(|\.post\(", fuente)
    assert "token_de" not in fuente.replace("from ml_auth import SELLERS", "")                  # los tokens los maneja el cliente compartido: acá no se copian


def test_migracion_encadena_con_la_anterior(tmp_path, monkeypatch):
    import main
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect as sa_inspect
    cfg = Config(str(main.__file__).replace("main.py", "rentabilidad/alembic.ini"))
    cfg.set_main_option("script_location", str(main.__file__).replace("main.py", "rentabilidad/migrations"))
    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setattr("rentabilidad.config.DATABASE_URL", url, raising=False)
    monkeypatch.setenv("RENT_DATABASE_URL", url)
    command.upgrade(cfg, "head")
    eng = create_engine(url)
    assert {"ml_envio_item", "ml_envio_cuenta", "ml_envio_corrida"} <= set(sa_inspect(eng).get_table_names())
