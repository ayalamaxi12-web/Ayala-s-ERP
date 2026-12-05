"""Etapa 1 de «Reestructura ML» como módulo del ERP: extracción en segundo plano guardada en la base, reanudable, con ritmo limitado y permisos por sesión.
SQLite en memoria y la API de ML simulada: sin red ni Postgres. Todo es SOLO LECTURA sobre ML."""
from contextlib import contextmanager
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import main
import usuarios_erp as UE
from ml_full import MLCuotaAgotada
from rentabilidad import db as rdb
from rentabilidad.db import Base
from rentabilidad.models import RmlCheckpoint, RmlCorrida, RmlFallo, RmlPublicacion, UsuarioErp
from reestructura_ml import servicio as S
from reestructura_ml.analizar import cargar
from reestructura_ml.db_almacen import AlmacenDB
from reestructura_ml.demo import HOY, MLSimulado
from reestructura_ml.extraer import Almacen, Extractor

TC_FN = lambda: {"tc": 1500, "source": "simulado", "fecha": datetime(2026, 12, 1, 9, 0)}  # noqa: E731
NADA = lambda *_: None  # noqa: E731


@pytest.fixture
def sf():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng, tables=[t.__table__ for t in (RmlCorrida, RmlPublicacion, RmlCheckpoint, RmlFallo, UsuarioErp)])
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


@pytest.fixture(scope="module")
def sim():
    return MLSimulado(n_por_cuenta=12, semilla=5)


def _correr(sf, sim, cid, **kw):
    kw.setdefault("pausa", 0)
    kw.setdefault("enfriamiento", 0)
    return S.ejecutar(sf, cid, get_fn=sim, token_fn=lambda c: "x", tc_fn=TC_FN, ecom_fn=lambda: {"costos": {}}, log=NADA, **kw)


def _nueva(sf, **kw):
    return S.crear(sf, "maxx", hoy=HOY, **kw)


def _cant(sf, modelo, **filtro):
    with sf() as db:
        q = select(func.count()).select_from(modelo)
        for k, v in filtro.items():
            q = q.where(getattr(modelo, k) == v)
        return db.execute(q).scalar()


# ── extracción en la base ─────────────────────────────────────────────────
def test_extrae_a_la_base_y_el_analisis_lee_lo_mismo_que_con_archivos(sf, sim, tmp_path):
    cid = _nueva(sf)
    assert _correr(sf, sim, cid) == "completa"
    e = S.estado(sf, cid)["corrida"]
    assert e["estado"] == "completa" and e["terminado"] and e["error"] == "" and set(e["publicaciones"]) == {"IT", "MT"}
    alm_archivos = Almacen(str(tmp_path / "crudo"))
    Extractor(alm_archivos, get_fn=sim, token_fn=lambda c: "x", hoy=HOY, log=NADA, tc_fn=TC_FN).todo()
    a, b = cargar(alm_archivos), cargar(AlmacenDB(sf, cid))
    assert {c: set(v) for c, v in a["items"].items()} == {c: set(v) for c, v in b["items"].items()}
    assert a["ventas"] == b["ventas"] and a["visitas"] == b["visitas"] and a["categorias"] == b["categorias"] and a["reputacion"] == b["reputacion"]
    assert AlmacenDB(sf, cid).leer_json("ecom_catalogo.json") == {"costos": {}}          # el paso de Ecom usa la integración del ERP, no CSV


def test_unica_corrida_en_curso(sf):
    _nueva(sf)
    with pytest.raises(S.Ocupado):
        _nueva(sf)


def test_publicacion_clave_unica_por_item_y_se_actualiza(sf, sim):
    c1 = _nueva(sf)
    _correr(sf, sim, c1)
    n = _cant(sf, RmlPublicacion)
    c2 = _nueva(sf)
    assert _correr(sf, sim, c2) == "completa"
    assert _cant(sf, RmlPublicacion) == n                                                  # misma publicación = misma fila (upsert por id de ML)
    assert _cant(sf, RmlPublicacion, corrida_id=c2) == n                                   # y quedó apuntando a la última corrida


# ── reanudación ───────────────────────────────────────────────────────────
class _Corte:
    """Simula que el proceso muere (deploy) tras N pedidos: BaseException, así nada lo atrapa como un error de ML."""
    def __init__(self, sim, n):
        self.sim, self.n, self.llamadas = sim, n, 0

    def __call__(self, url, params, headers):
        self.llamadas += 1
        if self.n is not None and self.llamadas > self.n:
            raise KeyboardInterrupt("deploy")
        return self.sim(url, params, headers)


def test_reanuda_tras_reinicio_sin_repetir_y_sin_duplicar(sf, sim):
    base = _nueva(sf)
    ref = _Corte(sim, None)
    _correr(sf, ref, base)
    total_pedidos = ref.llamadas
    n_pub = _cant(sf, RmlPublicacion)

    sf2 = sf
    with sf2() as db:   # base limpia para la corrida cortada
        for m in (RmlPublicacion, RmlCheckpoint, RmlFallo, RmlCorrida):
            db.query(m).delete()
    cid = _nueva(sf)
    corte = _Corte(sim, total_pedidos // 2)
    with pytest.raises(KeyboardInterrupt):
        S.ejecutar(sf, cid, get_fn=corte, token_fn=lambda c: "x", pausa=0, enfriamiento=0, tc_fn=TC_FN, ecom_fn=lambda: {}, log=NADA, reloj=lambda: 1000.0)
    assert S.estado(sf, cid)["corrida"]["estado"] == "en_curso"                            # quedó a medias, con lo ya bajado en la base
    bajado = _cant(sf, RmlPublicacion) + _cant(sf, RmlCheckpoint)
    assert bajado > 0
    # el vigilante de la instancia nueva: mientras el latido es fresco NO la toma; vencido, sí
    lanzadas = []
    assert S.retomar_vencidas(sf, lanzadas.append, ahora=1000.0 + S.VENCE_SEG - 5) == [] and lanzadas == []
    assert S.retomar_vencidas(sf, lanzadas.append, ahora=1000.0 + S.VENCE_SEG + 5) == [cid] and lanzadas == [cid]
    resto = _Corte(sim, None)
    assert S.ejecutar(sf, cid, get_fn=resto, token_fn=lambda c: "x", pausa=0, enfriamiento=0, tc_fn=TC_FN, ecom_fn=lambda: {}, log=NADA, reloj=lambda: 5000.0) == "completa"
    assert resto.llamadas < total_pedidos                                                  # no repitió lo que ya estaba
    assert _cant(sf, RmlPublicacion) == n_pub                                              # y no duplicó publicaciones


def test_otra_instancia_no_pisa_y_la_que_pierde_la_corrida_se_corta(sf, sim):
    cid = _nueva(sf)
    assert S.reclamar(sf, cid, ahora=100, yo="A")
    assert not S.reclamar(sf, cid, ahora=110, yo="B")                                       # A tiene el latido fresco
    assert S.reclamar(sf, cid, ahora=100 + S.VENCE_SEG + 1, yo="B")                         # A murió: B la toma
    t = [100.0]
    res = S.ejecutar(sf, cid, get_fn=sim, token_fn=lambda c: "x", pausa=0, enfriamiento=0, tc_fn=TC_FN, ecom_fn=lambda: {}, log=NADA, yo="A", reloj=lambda: t[0])
    assert res == "interrumpida"                                                            # A (zombi) no puede avanzar una corrida que ya es de B
    assert _cant(sf, RmlPublicacion) == 0


def test_boton_reanudar_toma_la_corrida_en_error_y_cancelar_la_corta(sf, sim):
    cid = _nueva(sf)

    def get_roto(url, params, headers):
        raise RuntimeError("ML caído")
    assert S.ejecutar(sf, cid, get_fn=get_roto, token_fn=lambda c: "x", pausa=0, enfriamiento=0, tc_fn=TC_FN, log=NADA) == "error"
    e = S.estado(sf, cid)["corrida"]
    assert e["estado"] == "error" and "ML caído" in e["error"]
    lanzadas = []
    assert S.reanudar(sf, lanzar_fn=lanzadas.append) == cid and lanzadas == [cid]
    assert S.estado(sf, cid)["corrida"]["estado"] == "en_curso"
    assert S.cancelar(sf) and S.estado(sf, cid)["corrida"]["estado"] == "cancelada"
    with pytest.raises(S.NoEncontrada):
        S.reanudar(sf)


# ── ritmo ─────────────────────────────────────────────────────────────────
def test_pausa_entre_pedidos_y_enfriamiento_ante_429_sin_perder_el_lote(sf, sim):
    cid = _nueva(sf, pasos=("items",), cuentas=("IT",))
    dormidas, estado = [], {"fallar": 1}

    def get(url, params, headers):
        if url.endswith("/items") and estado["fallar"]:
            estado["fallar"] -= 1
            raise MLCuotaAgotada("429 tras reintentos")
        return sim(url, params, headers)
    assert S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0.5, enfriamiento=45, dormir=dormidas.append, log=NADA) == "completa"
    assert 45 in dormidas and dormidas.count(0.5) >= 3                                       # esperó tras el 429 y entre pedidos
    f = S.estado(sf, cid)["corrida"]
    assert f["fallos"] == 1                                                                  # el lote rechazado queda anotado, no se pierde en silencio
    assert _cant(sf, RmlFallo, corrida_id=cid) == 1
    assert S.PAUSA_EXTRACCION_SEG >= 0.3 and S.ENFRIAMIENTO_429_SEG >= 30                   # valores de producción: más lentos que ml_full (0.15 s)


def test_progreso_consultable(sf, sim):
    cid = _nueva(sf)
    vistos = []
    base = sim

    def get(url, params, headers):
        e = S.estado(sf, cid)["corrida"]
        vistos.append((e["etapa"], e["cuenta_actual"]))
        return base(url, params, headers)
    _correr(sf, get, cid, reloj=iter(range(0, 10**7, 3)).__next__)                           # el reloj avanza: el progreso se escribe seguido
    etapas = {e for e, _ in vistos}
    assert {"items", "ventas", "visitas"} <= etapas and {"IT", "MT"} <= {c for _, c in vistos}


# ── permisos por sesión ───────────────────────────────────────────────────
@pytest.fixture
def cliente(sf, monkeypatch):
    monkeypatch.setenv("ERP_SESSION_SECRET", "secreto-de-prueba")
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    monkeypatch.setattr(rdb, "sesion", sf)
    UE._FALLOS.clear()
    UE.crear(sf, "maxx", "Maxx", "ClaveSegura99", [], rol="admin")
    UE.crear(sf, "natalia", "Natalia", "ClaveSegura99", ["reestructura-ml"])
    UE.crear(sf, "otro", "Otro", "ClaveSegura99", ["full-ml"])
    lanzadas = []
    monkeypatch.setattr(S, "lanzar", lambda cid, **kw: lanzadas.append(cid))

    def h(u):
        t = UE.login(sf, u, "ClaveSegura99")["token"]
        return {"Authorization": f"Bearer {t}", "X-ERP-Key": "k-prueba"}
    c = TestClient(main.app)
    return c, h, lanzadas


def test_modulo_registrado_en_usuarios():
    assert "reestructura-ml" in UE.IDS_MODULOS


def test_permisos_admin_inicia_modulo_ve_y_el_resto_no(cliente):
    c, h, lanzadas = cliente
    assert c.get("/reestructura-ml/estado").status_code == 401                              # sin sesión
    assert c.get("/reestructura-ml/estado", headers=h("otro")).status_code == 403           # sesión sin el módulo tildado
    assert c.get("/reestructura-ml/estado", headers=h("natalia")).json() == {"corrida": None}
    assert c.post("/reestructura-ml/extraccion/iniciar", headers=h("natalia")).status_code == 403     # ver sí, iniciar no
    assert c.post("/reestructura-ml/extraccion/iniciar", headers=h("otro")).status_code == 403
    assert c.post("/reestructura-ml/extraccion/iniciar", headers={k: v for k, v in h("maxx").items() if k != "X-ERP-Key"}).status_code in (401, 403)
    r = c.post("/reestructura-ml/extraccion/iniciar", headers=h("maxx"), json={})
    assert r.status_code == 200 and lanzadas == [r.json()["corrida"]]
    assert c.post("/reestructura-ml/extraccion/iniciar", headers=h("maxx")).status_code == 409        # ya hay una en curso
    e = c.get("/reestructura-ml/estado", headers=h("natalia")).json()["corrida"]
    assert e["estado"] == "en_curso" and e["iniciado_por"] == "maxx"                        # el usuario de la sesión, no uno que se mande
    assert c.post("/reestructura-ml/extraccion/reanudar", headers=h("natalia")).status_code == 403
    assert c.post("/reestructura-ml/extraccion/reanudar", headers=h("maxx")).status_code == 200
    assert c.post("/reestructura-ml/extraccion/cancelar", headers=h("natalia")).status_code == 403
    assert c.post("/reestructura-ml/extraccion/cancelar", headers=h("maxx")).json() == {"ok": True}


# ── no toca nada que ya estaba ────────────────────────────────────────────
def test_extraccion_es_solo_lectura_y_no_toca_ml_auth():
    import inspect
    import re
    import reestructura_ml.servicio as sv, reestructura_ml.extraer as ex, reestructura_ml.db_almacen as da
    fuente = inspect.getsource(sv) + inspect.getsource(ex) + inspect.getsource(da)
    assert not re.search(r"requests\.(post|put|patch|delete)|grant_type|refresh_token", fuente)
    import subprocess, os
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert subprocess.run(["git", "diff", "--quiet", "origin/main", "--", "backend/ml_auth.py"], cwd=raiz).returncode == 0


def test_migracion_crea_las_tablas_y_el_modelo_coincide(tmp_path, monkeypatch):
    """Alembic de punta a punta sobre SQLite: las 4 tablas nuevas existen y la migración encadena con la anterior."""
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect as sa_inspect
    cfg = Config(str(main.__file__).replace("main.py", "rentabilidad/alembic.ini"))
    cfg.set_main_option("script_location", str(main.__file__).replace("main.py", "rentabilidad/migrations"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert heads == ["o9d0e1f2a3b4"]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setattr("rentabilidad.config.DATABASE_URL", url, raising=False)
    monkeypatch.setenv("RENT_DATABASE_URL", url)
    try:
        command.upgrade(cfg, "head")
    except Exception as e:  # noqa: BLE001  — algunas migraciones viejas son solo-Postgres: lo que importa es la nuestra
        pytest.skip(f"la cadena completa no corre en SQLite: {e}")
    insp = sa_inspect(create_engine(url))
    for t, cols in (("rml_corrida", {"estado", "heartbeat", "dueno", "hechos"}), ("rml_publicacion", {"item_id", "corrida_id", "cuenta", "datos"}),
                    ("rml_checkpoint", {"nombre", "datos"}), ("rml_fallo", {"etapa", "error"})):
        assert cols <= {c["name"] for c in insp.get_columns(t)}


# ── sesión del panel: mismo token y mismo header que el resto de las pantallas ─────────────────
def test_admin_con_sesion_valida_lee_el_estado_y_sin_sesion_recibe_sesion_vencida(cliente, sf):
    c, h, _ = cliente
    ok = c.get("/reestructura-ml/estado", headers=h("maxx"))
    assert ok.status_code == 200 and ok.json() == {"corrida": None}
    solo_bearer = {"Authorization": h("maxx")["Authorization"]}                       # el GET no exige X-ERP-Key: alcanza con la sesión, igual que /auth/yo
    assert c.get("/reestructura-ml/estado", headers=solo_bearer).status_code == 200
    esperado = c.get("/auth/yo")                                                       # sin sesión: el mismo rechazo que el resto del ERP
    for hdr in ({"Authorization": "Bearer basura.firma"}, {"Authorization": "Bearer a.b"}):    # token que llegó pero no vale = sesión vencida (igual que /auth/yo)
        r = c.get("/reestructura-ml/estado", headers=hdr)
        assert r.status_code == 401 and r.json()["detail"] == "La sesión venció: ingresá de nuevo." and c.get("/auth/yo", headers=hdr).json() == r.json()
    for hdr in ({}, {"Authorization": "Bearer "}, {"Authorization": "Basic abc"}):             # no llegó el Bearer: el mensaje lo dice (así se distingue en la pestaña Red)
        r = c.get("/reestructura-ml/estado", headers=hdr)
        assert r.status_code == 401 and r.json()["detail"].startswith("Falta la sesión") and esperado.status_code == 401
    assert c.get("/auth/yo", headers=solo_bearer).json()["usuario"] == "maxx"          # y el token que /auth/yo acepta es el que acepta el panel


def test_el_panel_manda_la_sesion_con_el_fetch_global_como_las_otras_pantallas():
    import os
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "index.html"), encoding="utf-8").read()
    i = src.index("async function rmlLlamar")
    f = src[i:src.index("\n", i)]
    assert "await fetch(" in f and "Authorization" not in f and "X-ERP-Key" not in f          # el Bearer y la clave los agregan los wrappers globales de fetch (igual que authLlamar)
    assert "const _f=window.fetch.bind(window);window.fetch=function(input,init){try{if(SESION&&SESION.token)" in src


# ── ERP abierto (producción hoy: /auth/estado → login_requerido false, sin usuarios, el front no manda Authorization) ──
@pytest.fixture
def abierto(sf, monkeypatch):
    monkeypatch.setenv("ERP_SESSION_SECRET", "secreto-de-prueba")
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    monkeypatch.delenv("ERP_ADMIN_USER", raising=False)
    monkeypatch.delenv("ERP_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(rdb, "sesion", sf)
    lanzadas = []
    monkeypatch.setattr(S, "lanzar", lambda cid, **kw: lanzadas.append(cid))
    return TestClient(main.app), lanzadas


HEADERS_PRODUCCION = {"X-Erp-Key": "k-prueba", "Content-Type": "application/json"}     # lo que muestra la pestaña Red: clave y content-type, SIN Authorization


def test_erp_abierto_se_puede_leer_iniciar_reanudar_y_cancelar_solo_con_x_erp_key_y_queda_sin_login(abierto):
    c, lanzadas = abierto
    assert c.get("/auth/estado").json() == {"login_requerido": False}
    assert c.get("/auth/yo").status_code == 401                                          # como en producción: /auth/yo no tiene a quién identificar
    r = c.get("/reestructura-ml/estado", headers=HEADERS_PRODUCCION)                     # esto devolvía 401 «La sesión venció» (el bug de producción)
    assert r.status_code == 200 and r.json() == {"corrida": None}
    assert c.post("/reestructura-ml/extraccion/iniciar", headers={"Content-Type": "application/json"}, json={}).status_code == 401   # los POST siguen exigiendo X-ERP-Key
    r = c.post("/reestructura-ml/extraccion/iniciar", headers=HEADERS_PRODUCCION, json={})
    assert r.status_code == 200 and lanzadas == [r.json()["corrida"]]
    e = c.get("/reestructura-ml/estado", headers=HEADERS_PRODUCCION).json()["corrida"]
    assert e["estado"] == "en_curso" and e["iniciado_por"] == "sin login"               # en el historial: «sin login»
    assert c.post("/reestructura-ml/extraccion/iniciar", headers=HEADERS_PRODUCCION, json={}).status_code == 409
    assert c.post("/reestructura-ml/extraccion/cancelar", headers=HEADERS_PRODUCCION).json() == {"ok": True}
    assert c.post("/reestructura-ml/extraccion/reanudar", headers=HEADERS_PRODUCCION).status_code == 404     # cancelada: no hay nada que reanudar


def _cant_corridas(c):
    return 0 if c.get("/reestructura-ml/estado").json()["corrida"] is None else 1


def test_con_usuarios_sin_authorization_dice_falta_la_sesion_y_con_token_malo_sesion_vencida(cliente):
    c, h, _ = cliente
    sin = {k: v for k, v in h("natalia").items() if k != "Authorization"}
    r = c.get("/reestructura-ml/estado", headers=sin)
    assert r.status_code == 401 and r.json()["detail"].startswith("Falta la sesión")
    r = c.get("/reestructura-ml/estado", headers={**sin, "Authorization": "Bearer x.y"})
    assert r.status_code == 401 and r.json()["detail"] == "La sesión venció: ingresá de nuevo."


def test_el_panel_espera_creciente_y_no_reintenta_un_401_mas_de_una_vez():
    import os
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "index.html"), encoding="utf-8").read()
    assert "const RML_ESPERAS=[3000,6000,12000,30000]" in src
    i = src.index("async function rmlRefrescar")
    f = src[i:src.index("async function rmlAccion")]
    assert "e.status===401&&++RML.n401>1" in f and "RML_ESPERAS[Math.min(RML.fallos-1" in f and "classList.contains('active'))return" in f


def test_en_cuanto_hay_usuarios_las_acciones_vuelven_a_requerir_admin_con_sesion(abierto, sf):
    c, lanzadas = abierto
    assert c.post("/reestructura-ml/extraccion/cancelar", headers=HEADERS_PRODUCCION).status_code == 200      # modo abierto
    UE.crear(sf, "maxx", "Maxx", "ClaveSegura99", [], rol="admin")
    UE.crear(sf, "natalia", "Natalia", "ClaveSegura99", ["reestructura-ml"])
    assert c.get("/auth/estado").json() == {"login_requerido": True}
    for ruta in ("iniciar", "reanudar", "cancelar"):                                                          # solo X-ERP-Key ya no alcanza
        r = c.post(f"/reestructura-ml/extraccion/{ruta}", headers=HEADERS_PRODUCCION, json={})
        assert r.status_code == 401 and r.json()["detail"].startswith("Falta la sesión"), ruta
    assert c.get("/reestructura-ml/estado", headers=HEADERS_PRODUCCION).status_code == 401
    tok = lambda u: {**HEADERS_PRODUCCION, "Authorization": "Bearer " + UE.login(sf, u, "ClaveSegura99")["token"]}  # noqa: E731
    assert c.post("/reestructura-ml/extraccion/iniciar", headers=tok("natalia"), json={}).status_code == 403   # usuario común: no
    r = c.post("/reestructura-ml/extraccion/iniciar", headers=tok("maxx"), json={})
    assert r.status_code == 200 and c.get("/reestructura-ml/estado", headers=tok("maxx")).json()["corrida"]["iniciado_por"] == "maxx"


def test_el_panel_muestra_los_botones_sin_sesion_y_con_admin_pero_no_con_usuario_comun():
    import os, subprocess
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "index.html"), encoding="utf-8").read()
    js = "let SESION=null;" + extraer_funcion(src, "rmlEsAdmin") + """
const r=[rmlEsAdmin()];SESION={usuario:{rol:'admin'}};r.push(rmlEsAdmin());SESION={usuario:{rol:'usuario'}};r.push(rmlEsAdmin());console.log(JSON.stringify(r));"""
    assert subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout.strip() == "[true,true,false]"
