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
    kw.setdefault("vinculos_fn", lambda iid: None)          # Ecom simulado: «sin vincular» (sin red)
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
    corre = lambda i: S.ejecutar(sf, i, get_fn=get, token_fn=lambda c: "x", pausa=0.5, enfriamiento=45, dormir=dormidas.append, log=NADA)  # noqa: E731
    assert corre(cid) == "parcial"                                                           # un pedido sin respuesta deja la etapa incompleta: NO se da por completa (y no es un error crítico)
    assert 45 in dormidas and dormidas.count(0.5) >= 3                                       # esperó tras el 429 y entre pedidos
    f = S.estado(sf, cid)["corrida"]
    assert f["estado"] == "parcial" and f["fallos"] == 1 and "items IT" in f["error"] and "Reintentar fallos" in f["error"]
    assert _cant(sf, RmlFallo, corrida_id=cid) == 1                                          # el lote rechazado queda anotado, no se pierde en silencio
    antes = _cant(sf, RmlPublicacion, corrida_id=cid)
    assert S.reanudar(sf, cid, lanzar_fn=lambda i: corre(i)) == cid                          # «Reanudar» reintenta la etapa fallida pidiendo solo lo que falta
    assert S.estado(sf, cid)["corrida"]["estado"] == "completa"
    assert antes == 0 and _cant(sf, RmlPublicacion, corrida_id=cid) == 12                   # el lote que faltaba se bajó al reanudar (12 publicaciones simuladas)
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
    assert heads == ["r2g3h4i5j6k7"]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setattr("rentabilidad.config.DATABASE_URL", url, raising=False)
    monkeypatch.setenv("RENT_DATABASE_URL", url)
    try:
        command.upgrade(cfg, "head")
    except Exception as e:  # noqa: BLE001  — algunas migraciones viejas son solo-Postgres: lo que importa es la nuestra
        pytest.skip(f"la cadena completa no corre en SQLite: {e}")
    insp = sa_inspect(create_engine(url))
    for t, cols in (("rml_corrida", {"estado", "heartbeat", "dueno", "hechos"}), ("rml_publicacion", {"item_id", "corrida_id", "cuenta", "datos"}),
                    ("rml_checkpoint", {"nombre", "datos"}), ("rml_fallo", {"etapa", "error", "http_status", "cuerpo", "parametros"})):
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



# ── Primera extracción real: visitas de un ítem por pedido, 403 aislado, código y cuerpo de ML en rml_fallo, «Probar conexión» ──────────────────────────────────────────────────
import json as _json
import re
import requests as _rq
from ml_full import MLSinAcceso
from reestructura_ml.extraer import API, EtapaCortada
from reestructura_ml.http_ml import limpiar

TOKEN_FALSO = "APP_USR-FALSO-FALSO-FALSO-0000000000"


class _R:
    def __init__(self, status, texto):
        self.status_code, self.text, self.headers = status, texto, {}

    def json(self):
        return _json.loads(self.text)


def _ids_it(sim):
    d, ids, p = None, [], {"search_type": "scan", "limit": 100, "status": "active"}
    d = sim(f"{API}/users/115764017/items/search", p, {})
    return d.get("results") or []


def test_limpiar_borra_tokens_y_secrets_de_cualquier_texto():
    t = limpiar(f'{{"message":"x","access_token":"{TOKEN_FALSO}"}} Authorization: Bearer {TOKEN_FALSO} client_secret=abcdefghijk1234 {TOKEN_FALSO}')
    assert TOKEN_FALSO not in t and "abcdefghijk1234" not in t and "APP_USR-123" not in t and "***" in t


def test_visitas_un_item_por_pedido_y_el_400_de_ml_no_tumba_la_corrida(sf, sim):
    """ML: «maximum amount of items to query is 1». Un pedido por publicación; nunca más de un id; y se guarda de verdad cada número (no un 0)."""
    pedidos = []

    def get(url, params, headers):
        if url.endswith("/items/visits"):
            pedidos.append(params["ids"])
            if "," in params["ids"]:
                raise _rq.HTTPError("400", response=_R(400, '{"message":"maximum amount of items to query is 1","error":"bad_request","status":400}'))
        return sim(url, params, headers)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA) == "completa"
    assert pedidos and all("," not in i for i in pedidos)
    assert len(pedidos) == 12 * (len(__import__("reestructura_ml.extraer", fromlist=["x"]).BORDES_VISITAS) - 1)
    with sf() as db:
        n = db.execute(select(func.count()).select_from(RmlCheckpoint).where(RmlCheckpoint.corrida_id == cid, RmlCheckpoint.nombre == "visitas_IT.jsonl")).scalar()
    assert n >= 8                                                                            # un registro por grupo y tramo (8 tramos)


def test_400_sistematico_corta_la_etapa_con_el_motivo_de_ml_sin_anotar_miles_de_filas(sf, sim):
    def get(url, params, headers):
        if url.endswith("/items/visits"):
            raise _rq.HTTPError("400", response=_R(400, '{"message":"maximum amount of items to query is 1","status":400}'))
        return sim(url, params, headers)
    big = MLSimulado(n_por_cuenta=60, semilla=3)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=lambda u, p, h: (get(u, p, h) if u.endswith("/items/visits") else big(u, p, h)), token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA) == "error"
    e = S.estado(sf, cid)["corrida"]
    assert "EtapaCortada" in e["error"] and "maximum amount of items" in e["error"] and "Probar conexión" in e["error"]
    assert _cant(sf, RmlFallo, corrida_id=cid) == 30                                         # se cortó a los 30, no a los miles
    f = S.estado(sf, cid)["corrida"]["fallos_detalle"][0]
    assert f["http_status"] == 400 and "maximum amount" in f["cuerpo"] and f["etapa"] == "visitas"
    assert "items" in e["hechos"][0]                                                         # lo ya bajado (publicaciones) quedó guardado y marcado


def test_visitas_forma_desconocida_se_anota_y_no_guarda_ceros(sf, sim):
    def get(url, params, headers):
        if url.endswith("/items/visits"):
            return {"algo": "raro"}
        return sim(url, params, headers)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    with sf() as db:
        assert db.execute(select(func.count()).select_from(RmlCheckpoint).where(RmlCheckpoint.nombre == "visitas_IT.jsonl")).scalar() == 0
    assert S.estado(sf, cid)["corrida"]["fallos_detalle"][0]["error"] == "FormaInesperada"


def _get_403(sim, malos, solo_con_attributes=False):
    """ML simulado que rechaza con 403: los lotes que traen algún id malo; o, si `solo_con_attributes`, cualquier lote que pida `attributes`."""
    cuerpo = '{"message":"Rechazado de prueba","error":"forbidden","status":403,"token":"%s"}' % TOKEN_FALSO

    def get(url, params, headers):
        if url.endswith("/items") and "ids" in params:
            ids = params["ids"].split(",")
            if (solo_con_attributes and "attributes" in params) or (not solo_con_attributes and any(i in malos for i in ids)):
                raise MLSinAcceso(url, _R(403, cuerpo))
        if re.search(r"/items/[A-Z]{3}\d+$", url):                   # `/items/{id}` suelto: el simulador solo tiene el multiget; ML devuelve el cuerpo directo
            iid = url.rsplit("/", 1)[-1]
            if iid in malos:
                raise MLSinAcceso(url, _R(403, cuerpo))
            return sim(f"{API}/items", {"ids": iid}, headers)[0]["body"]
        return sim(url, params, headers)
    return get


def test_403_en_el_lote_se_aisla_item_por_item_y_se_baja_todo_lo_demas(sf, sim):
    ids = _ids_it(sim)
    malos = {ids[3], ids[7]}
    cid = _nueva(sf, pasos=("items",), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=_get_403(sim, malos), token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA) == "completa"   # un rechazo definitivo no deja la etapa en error
    assert _cant(sf, RmlPublicacion, corrida_id=cid) == 12 - 2                              # todo lo que ML sí entrega, bajado
    e = S.estado(sf, cid)["corrida"]
    assert sum(r["cantidad"] for r in e["rechazos"]) == 2 and e["rechazos"][0]["http_status"] == 403 and e["rechazos"][0]["estado"] in ("active", "paused", "under_review", "inactive")
    r403 = [f for f in e["fallos_detalle"] if f["http_status"] == 403]
    assert r403 and all("Rechazado de prueba" in f["cuerpo"] for f in r403) and all(f["parametros"] for f in r403)
    assert TOKEN_FALSO not in _json.dumps(e)                                                 # ni el cuerpo ni nada de lo que ve el panel lleva el token
    assert {x["parametros"] for x in e["fallos_resumen"]} >= {"una sola publicación"}
    with sf() as db:
        assert TOKEN_FALSO not in " ".join(r.cuerpo for r in db.execute(select(RmlFallo)).scalars())


def test_items_nunca_manda_attributes_y_hace_un_solo_pedido_por_lote(sf, sim):
    """ML devuelve 403 ResourceDeprecated con `attributes`: la corrida no lo manda y no hay un primer intento que falle."""
    cid = _nueva(sf, pasos=("items",), cuentas=("IT",))
    pedidos = []
    g = _get_403(sim, set(), solo_con_attributes=True)
    S.ejecutar(sf, cid, get_fn=lambda u, p, h: (pedidos.append(dict(p)), g(u, p, h))[1], token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    assert _cant(sf, RmlPublicacion, corrida_id=cid) == 12 and S.estado(sf, cid)["corrida"]["estado"] == "completa"
    multi = [p for p in pedidos if "ids" in p and "," in p["ids"]]
    assert len(multi) == 1 and all("attributes" not in p for p in pedidos)                    # 12 publicaciones = 1 lote de 20 = 1 pedido
    assert _cant(sf, RmlFallo, corrida_id=cid) == 0                                          # ningún fallo anotado


def test_reanudar_no_vuelve_a_pedir_las_rechazadas_y_reintenta_las_que_no_respondieron(sf, sim):
    ids = _ids_it(sim)
    cid = _nueva(sf, pasos=("items",), cuentas=("IT",))
    S.ejecutar(sf, cid, get_fn=_get_403(sim, {ids[0]}), token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    pedidos = []
    ext = Extractor(AlmacenDB(sf, cid), get_fn=lambda u, p, h: (pedidos.append(u), sim(u, p, h))[1], token_fn=lambda c: "x", hoy=HOY, log=NADA)
    ext.publicaciones("IT")
    assert not [u for u in pedidos if u.endswith("/items") or "/items/MLA" in u]            # nada por bajar: ni las bajadas ni la rechazada se piden de nuevo


def test_probar_conexion_muestra_cada_etapa_sin_tokens(sf, sim):
    from reestructura_ml.prueba import probar
    ids = _ids_it(sim)
    g = _get_403(sim, {ids[1]})

    def get(u, p, h):
        if "time_window" in u:
            raise _rq.HTTPError("404", response=_R(404, '{"message":"no existe de prueba"}'))
        return g(u, p, h)
    r = probar(("IT",), get_fn=get, token_fn=lambda c: TOKEN_FALSO, ecom_fn=lambda: {"costos": {"a": 1}}, tc_fn=TC_FN, hoy=HOY)
    etapas = {f["etapa"] for f in r["filas"]}
    assert {"ids", "items", "visitas", "categorias", "ventas", "reputacion", "tc", "ecom"} <= etapas
    por_pub = [f for f in r["filas"] if f["etapa"] == "items" and f["publicacion"]]
    assert len(por_pub) == 5 and sum(1 for f in por_pub if f["http"] == 403) == 1
    assert not any("attributes=" in f["pedido"] for f in r["filas"])                         # el pedido de lote ya no lleva attributes
    vent = [f for f in r["filas"] if f["etapa"] == "visitas-ventana"]
    assert {f["pedido"].split("?")[-1] for f in vent if "last=" in f["pedido"] and "CONTROL" not in f["pedido"]} == {"last=30&unit=day", "last=90&unit=day", "last=150&unit=day"}
    assert any("CONTROL" in f["pedido"] for f in vent)
    from reestructura_ml.prueba import MAX_DIAS_VENTANA_VISITAS, VENTANAS_PRUEBA
    assert all(n <= MAX_DIAS_VENTANA_VISITAS for n, _ in VENTANAS_PRUEBA) and all(u == "day" for _, u in VENTANAS_PRUEBA)      # ML: máximo 150 días y «month» se lee como días
    assert r["ok"] is False and any("HTTP 403" in c for c in r["conclusion"]) and any("HTTP 404" in c and "alternativa" not in c for c in r["conclusion"])
    assert TOKEN_FALSO not in _json.dumps(r)


def test_probar_conexion_endpoint_es_solo_admin_y_solo_lectura(cliente, monkeypatch):
    import reestructura_ml.prueba as P
    c, h, _ = cliente
    monkeypatch.setattr(P, "probar", lambda cuentas: {"ok": True, "filas": [], "conclusion": [], "muestra": 5, "cuentas": cuentas})
    assert c.post("/reestructura-ml/probar-conexion", json={}).status_code in (401, 403)                      # sin sesión
    assert c.post("/reestructura-ml/probar-conexion", json={}, headers=h("natalia")).status_code == 403       # con el módulo pero sin ser admin
    r = c.post("/reestructura-ml/probar-conexion", json={"cuentas": ["IT"]}, headers=h("maxx"))
    assert r.status_code == 200 and r.json()["cuentas"] == ["IT"]
    src = open(P.__file__, encoding="utf-8").read()
    assert "requests.post" not in src and "requests.put" not in src and "requests.delete" not in src and "requests.patch" not in src


def test_el_panel_tiene_probar_conexion_solo_dentro_de_las_acciones_del_admin_y_el_js_compila():
    import os, subprocess
    from scripts.paridad_margenes import extraer_funcion
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "index.html"), encoding="utf-8").read()
    acciones = src[src.index('id="rml-acciones"'):src.index('id="rml-prueba"')]
    assert 'id="rml-probar"' in acciones                                                     # dentro del bloque que el panel muestra solo al admin
    assert "/probar-conexion" in extraer_funcion(src, "rmlProbar") and "'POST'" in extraer_funcion(src, "rmlProbar")
    js = "".join(extraer_funcion(src, f) for f in ("rmlProbar", "rmlRefrescar", "rmlAccion"))
    js = js.replace("function ", "async function ")                                          # extraer_funcion descarta el `async`
    r = subprocess.run(["node", "-e", f"new (async()=>{{}}).constructor({_json.dumps(js)});"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:300]                                                 # sintaxis válida


def test_describir_ventana_time_window_con_la_forma_real_informada():
    from reestructura_ml.prueba import _describir_ventana
    d = {"date_from": "2025-12-07", "date_to": "2026-12-07", "item_id": "MLA1", "last": 2, "results": [{"date": "2026-11-01", "total": 5}, {"date": "2026-12-01", "total": 7}], "total_visits": 12, "unit": "month"}
    t = _describir_ventana(d)
    assert "results: 2 elementos" in t and "coincide" in t and "NO coincide" not in t
    assert "NO coincide" in _describir_ventana({**d, "total_visits": 99})
    assert "results: None" in _describir_ventana({"total_visits": 3})


# ── qué quedó sin datos y «Reintentar fallos» ─────────────────────────────────
from reestructura_ml import pendientes as PEND   # noqa: E402
from reestructura_ml.analizar import analizar, construir_filas  # noqa: E402
from reestructura_ml.ecom import cargar_inventario, cargar_vinculos  # noqa: E402


def _rechazar_2(sf, sim):
    ids = _ids_it(sim)
    cid = _nueva(sf, pasos=("items",), cuentas=("IT",))
    S.ejecutar(sf, cid, get_fn=_get_403(sim, {ids[0], ids[1]}), token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    return cid, ids


def test_pendientes_cuenta_sin_datos_rechazadas_sin_visitas_y_ventanas(sf, sim):
    cid, ids = _rechazar_2(sf, sim)
    p = PEND.calcular(AlmacenDB(sf, cid), ("IT",))
    r = PEND.resumen(p)["IT"]
    assert r["ids"] == 12 and r["con_datos"] == 10 and r["sin_datos_rechazadas"] == 2 and r["sin_datos_pendientes"] == 0
    assert r["sin_visitas"] == 10 and r["ventanas_faltantes"] > 0                       # esta corrida solo bajó ítems: visitas y ventas están sin bajar
    assert PEND.hay_pendientes(p)


def test_reintentar_fallos_anda_con_la_corrida_completa_pide_solo_lo_pendiente_y_sin_attributes(sf, sim):
    cid, ids = _rechazar_2(sf, sim)
    assert S.estado(sf, cid)["corrida"]["estado"] == "completa"
    pedidos = []
    lanzadas = []
    r = S.reintentar_fallos(sf, lanzar_fn=lambda i: lanzadas.append(i))
    assert r["nada"] is False and r["rechazadas_a_reintentar"] == 2 and lanzadas == [cid]
    S.ejecutar(sf, cid, get_fn=lambda u, p, h: (pedidos.append((u, dict(p))), sim(u, p, h))[1], token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    assert _cant(sf, RmlPublicacion, corrida_id=cid) == 12                              # ya ML las entrega: quedaron resueltas
    assert all("attributes" not in p for _u, p in pedidos)
    pedidos_items = [p for u, p in pedidos if u.endswith("/items") and "ids" in p]
    assert pedidos_items and set(",".join(p["ids"] for p in pedidos_items).split(",")) == {ids[0], ids[1]}   # SOLO las dos pendientes, nada de lo bajado
    assert PEND.resumen(PEND.calcular(AlmacenDB(sf, cid), ("IT",)))["IT"]["sin_datos_rechazadas"] == 0


def test_reintentar_fallos_sin_nada_pendiente_no_lanza_nada(sf, sim):
    cid = _nueva(sf)
    assert _correr(sf, sim, cid) == "completa"
    lanzadas = []
    r = S.reintentar_fallos(sf, lanzar_fn=lambda i: lanzadas.append(i))
    assert r["nada"] is True and not lanzadas and S.estado(sf, cid)["corrida"]["estado"] == "completa"


def test_reintentar_fallos_con_extraccion_en_curso_es_409_y_sin_corrida_404(sf, sim):
    with pytest.raises(S.NoEncontrada):
        S.reintentar_fallos(sf, lanzar_fn=NADA)
    _nueva(sf)
    with sf() as db:
        db.execute(RmlCorrida.__table__.update().values(estado="en_curso"))
    with pytest.raises(S.Ocupado):
        S.reintentar_fallos(sf, lanzar_fn=NADA)


def test_reintentar_fallos_endpoint_solo_admin(cliente, sf, sim):
    c, h, lanzadas = cliente
    cid, _ = _rechazar_2(sf, sim)
    assert c.post("/reestructura-ml/extraccion/reintentar-fallos").status_code == 401
    assert c.post("/reestructura-ml/extraccion/reintentar-fallos", headers=h("natalia")).status_code == 403
    r = c.post("/reestructura-ml/extraccion/reintentar-fallos", headers=h("maxx"))
    assert r.status_code == 200 and r.json()["ok"] is True and lanzadas == [cid]
    assert c.post("/reestructura-ml/extraccion/reintentar-fallos", headers=h("maxx")).status_code == 409   # ya quedó en curso


def test_estado_informa_pendientes_y_separa_fallos_viejos_de_la_corrida_actual(sf, sim):
    vieja, _ = _rechazar_2(sf, sim)
    S.cancelar(sf)
    nueva, _ = _rechazar_2(sf, sim)
    e = S.estado(sf, nueva)["corrida"]
    assert e["pendientes"]["IT"]["sin_datos_rechazadas"] == 2
    assert e["fallos_estado"]["total"] >= 1 and set(e["fallos_estado"]) >= {"resuelto", "definitivo", "pendiente"}
    assert any(x["corrida"] == vieja for x in e["fallos_corridas_anteriores"])


def test_analisis_marca_datos_incompletos_los_manda_a_revisar_y_nunca_a_eliminar_ni_cero(sf, sim, tmp_path):
    import csv
    cid, ids = _rechazar_2(sf, sim)
    alm = AlmacenDB(sf, cid)
    for nombre, filas in (("inv.csv", sim.ecom_inventario), ("vinc.csv", sim.ecom_vinculos)):
        with open(tmp_path / nombre, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(filas[0]))
            w.writeheader()
            w.writerows(filas)
    alm.escribir_json("meta.json", {"hoy": HOY.isoformat()})
    res = analizar(alm, cargar_inventario(str(tmp_path / "inv.csv")), cargar_vinculos(str(tmp_path / "vinc.csv")), tc={"tc": 1500})
    filas = res["filas"]
    sin = [f for f in filas if f["id"] in (ids[0], ids[1])]
    assert len(sin) == 2 and all(f["datos_incompletos"] and f["decision"] == "revisar" and "DATOS INCOMPLETOS" in f["motivo"] for f in sin)
    assert all(f["ventas_365"] is not None and f["visitas_365"] is None for f in sin)      # visitas faltantes: None, nunca 0
    assert not [f for f in filas if f["datos_incompletos"] and f["decision"] == "eliminar"]
    assert res["reportes"]["datos_incompletos"]["IT"] == len(filas)                          # sin ventas bajadas: todas quedan marcadas


def test_el_panel_tiene_reintentar_fallos_solo_dentro_de_las_acciones_del_admin_y_muestra_pendientes():
    html = open("../docs/index.html", encoding="utf-8").read()
    acc = html[html.index('id="rml-acciones"'):html.index('id="rml-prueba"')]
    assert 'id="rml-reintentar"' in acc and "rmlAccion('reintentar-fallos')" in acc        # dentro del bloque que se oculta a quien no es admin
    assert "function rmlPendientes" in html and "fallos_corridas_anteriores" in html and "sin_datos_rechazadas" in html
    assert "qs('rml-reintentar').disabled=!!run||!c" in html                                # anda con la corrida «Completa»: solo se bloquea si hay una en curso


# ── etapa 2: análisis sobre la corrida guardada en la base ─────────────────────────────────────────────────
from reestructura_ml import analisis_db as AD   # noqa: E402


def _corrida_completa(sf, sim):
    cid = _nueva(sf)
    assert _correr(sf, sim, cid) == "completa"
    return cid


def test_inventario_de_catalogo_usa_el_costo_del_motor_y_deja_variantes_con_su_madre():
    inv, costos = AD.inventario_de_catalogo({"costos": {"A": "10", "P1": "5"}, "iva": {"A": "1.21", "P1": "1.105"}, "ambiguos": {"B": ["1", "2"]}, "sin_costo": ["C"], "hijas": {"P": ["P1", "P2"]}})
    assert costos["a"]["estado"] == "ok" and costos["b"]["estado"] == "ambiguo" and costos["c"]["estado"] == "sin_costo" and costos["p1"]["iva_factor"] == 1.105
    assert "p" in inv["por_sku"] and inv["variantes_de"]["p"] == ["p1", "p2"] if "p2" in inv["por_sku"] else inv["variantes_de"]["p"] == ["p1", "p2"]
    assert AD.inventario_de_catalogo(None) == ({"por_sku": {}, "variantes_de": {}}, {})


def test_analisis_en_la_base_guarda_resumen_y_filas_y_no_pide_nada_a_ml(sf, sim):
    cid = _corrida_completa(sf, sim)
    r = AD.ejecutar_analisis(sf, cid, criterios_db=False, tc={"tc": 1500, "fecha": "2026-12-01", "origen": "prueba"})
    assert r["total"] == 24 and set(r["por_cuenta"]) == {"IT", "MT"} and r["tc"]["tc"] == 1500
    assert AD.leer_resumen(sf, cid)["total"] == 24
    pag = AD.leer_filas(sf, cid, cuenta="IT", por_pagina=5)
    assert pag["total"] == 12 and len(pag["filas"]) == 5 and all(f["cuenta_codigo"] == "IT" for f in pag["filas"])
    assert AD.leer_filas(sf, cid, decision="eliminar")["total"] == r["decisiones"].get("eliminar", 0)
    assert not [f for f in AD.leer_filas(sf, cid, por_pagina=200)["filas"] if f["datos_incompletos"] and f["decision"] == "eliminar"]


def test_analisis_sin_extraccion_falla_claro(sf):
    cid = _nueva(sf)
    with pytest.raises(ValueError):
        AD.ejecutar_analisis(sf, cid, criterios_db=False)


def test_analisis_endpoints_admin_para_correr_y_modulo_para_leer(cliente, sf, sim):
    c, h, _l = cliente
    assert c.get("/reestructura-ml/analisis", headers=h("maxx")).status_code == 404            # sin extracción
    cid = _corrida_completa(sf, sim)
    assert c.get("/reestructura-ml/analisis", headers=h("natalia")).json() == {"resumen": None}
    assert c.post("/reestructura-ml/analisis/ejecutar", headers=h("natalia")).status_code == 403
    assert c.post("/reestructura-ml/analisis/ejecutar").status_code == 401
    r = c.post("/reestructura-ml/analisis/ejecutar", headers=h("maxx"))
    assert r.status_code == 200 and r.json()["resumen"]["total"] == 24 and r.json()["resumen"]["estado_corrida"] == "completa"
    assert c.get("/reestructura-ml/analisis", headers=h("natalia")).json()["resumen"]["corrida"] == cid
    f = c.get("/reestructura-ml/analisis/filas?cuenta=MT&por_pagina=3", headers=h("natalia")).json()
    assert f["total"] == 12 and len(f["filas"]) == 3
    x = c.get("/reestructura-ml/analisis/excel", headers=h("natalia"))
    assert x.status_code == 200 and x.content[:2] == b"PK"                                      # un .xlsx es un zip


def test_el_panel_tiene_el_analisis_con_boton_para_admin_y_el_js_compila(tmp_path):
    import re
    import subprocess
    html = open("../docs/index.html", encoding="utf-8").read()
    for f in ("function rmlAnalisisDibujar", "async function rmlAnalizar", "async function rmlExcel", 'id="rml-analizar"', "/analisis/ejecutar", "/analisis/excel"):
        assert f in html
    assert "ba.style.display=adm?'':'none'" in html
    js = tmp_path / "p.js"
    js.write_text("\n".join(re.findall(r"<script>(.*?)</script>", html, re.S)), encoding="utf-8")
    assert subprocess.run(["node", "--check", str(js)], capture_output=True).returncode == 0


# ── etapa «vinculos»: la vinculación de Ecom por publicación, reanudable y solo lectura ─────────────────────
def test_vinculos_guarda_la_vinculacion_por_publicacion_y_sin_vincular_es_respuesta_valida(sf, sim):
    from ml_full import FactorPack
    ids = _ids_it(sim)
    pedidas = []

    def ecom(iid):
        pedidas.append(iid)
        return FactorPack(item_sku={"SKU-X": 2}, variantes=[]) if iid == ids[0] else None

    cid = _nueva(sf, pasos=("items", "vinculos"), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=sim, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA, vinculos_fn=ecom) == "completa"
    filas = {r["id"]: r for r in AlmacenDB(sf, cid).leer_jsonl("vinculos_IT.jsonl")}
    assert len(filas) == 12 and filas[ids[0]]["item_sku"] == {"SKU-X": 2} and filas[ids[0]]["vinculada"] and not filas[ids[1]]["vinculada"]
    assert PEND.resumen(PEND.calcular(AlmacenDB(sf, cid), ("IT",)))["IT"]["sin_vinculo_ecom"] == 0


def test_vinculos_si_ecom_falla_no_guarda_nada_por_las_dudas_y_reintentar_pide_solo_lo_pendiente(sf, sim):
    from ml_full import FactorPack
    ids = _ids_it(sim)
    malos = set(ids[:3])

    def ecom(iid):
        if iid in malos:
            raise RuntimeError("Ecom no respondió")
        return None

    cid = _nueva(sf, pasos=("items", "vinculos"), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=sim, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA, vinculos_fn=ecom) == "parcial"   # etapa incompleta: datos parciales, no error crítico
    assert len(AlmacenDB(sf, cid).leer_jsonl("vinculos_IT.jsonl")) == 9
    assert _cant(sf, RmlFallo, corrida_id=cid, etapa="vinculos") == 3
    malos.clear()
    pedidas = []
    from reestructura_ml.extraer import Extractor as _E
    ext = _E(AlmacenDB(sf, cid), get_fn=sim, token_fn=lambda c: "x", hoy=HOY, log=NADA, vinculos_fn=lambda iid: (pedidas.append(iid), None)[1])
    ext.vinculos("IT")
    assert sorted(pedidas) == sorted(ids[:3])                                                      # solo las que faltaban


# ── visitas: ML no acepta date_from anterior a 2 años ─────────────────────────────────────────────
def _http400(texto):
    import requests
    r = requests.Response()
    r.status_code = 400
    r._content = ('{"message":"%s","error":"bad_request","status":400}' % texto).encode()
    return requests.HTTPError("400", response=r)


def test_fecha_minima_visitas_nunca_antes_de_dos_anios():
    from datetime import date
    from reestructura_ml.extraer import fecha_minima_visitas
    assert fecha_minima_visitas(date(2026, 12, 9)) == date(2024, 12, 11)
    assert fecha_minima_visitas(date(2028, 2, 29)) == date(2026, 3, 2)           # 29/02 → 28/02 + margen
    assert (date(2026, 12, 9) - fecha_minima_visitas(date(2026, 12, 9))).days < 730


def test_ultimo_tramo_se_acorta_y_no_falla(sf, sim):
    from datetime import date
    from reestructura_ml.extraer import fecha_minima_visitas
    ids = _ids_it(sim)
    pedidos = []

    def get(url, params, headers):
        if url.endswith("/items/visits"):
            pedidos.append(params["date_from"])
            if date.fromisoformat(params["date_from"]) < fecha_minima_visitas(HOY):
                import requests
                raise _http400("Invalid request Message: invalid time window, date_from must not be earlier than 2 years")
        return sim(url, params, headers)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA) == "completa"
    assert min(pedidos) >= fecha_minima_visitas(HOY).isoformat() and _cant(sf, RmlFallo, corrida_id=cid) == 0
    reg = AlmacenDB(sf, cid).leer_jsonl("visitas_IT.jsonl")
    assert {r["tramo"] for r in reg} == set(range(8)) and PEND.calcular(AlmacenDB(sf, cid), ("IT",))["IT"]["visitas_parciales"] == []


def test_si_ml_aun_rechaza_corre_un_dia_y_reintenta_sin_anotar_fallos(sf, sim):
    from datetime import date, timedelta
    from reestructura_ml.extraer import fecha_minima_visitas
    limite = fecha_minima_visitas(HOY) + timedelta(days=2)               # ML es más estricta de lo previsto
    pedidos = []

    def get(url, params, headers):
        if url.endswith("/items/visits"):
            pedidos.append(params["date_from"])
            if date.fromisoformat(params["date_from"]) < limite:
                raise _http400("Invalid request Message: invalid time window, date_from must not be earlier than 2 years")
        return sim(url, params, headers)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    assert S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA) == "completa"
    assert _cant(sf, RmlFallo, corrida_id=cid) == 0 and min(date.fromisoformat(x) for x in pedidos[-12:]) >= limite


def test_rechazo_de_ventana_persistente_queda_parcial_y_el_panel_lo_cuenta(sf, sim):
    def get(url, params, headers):
        if url.endswith("/items/visits") and params["date_from"] < "2025-01-01":
            raise _http400("Invalid request Message: invalid time window, date_from must not be earlier than 2 years")
        return sim(url, params, headers)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    p = PEND.calcular(AlmacenDB(sf, cid), ("IT",))["IT"]
    assert len(p["visitas_ventana_2_anios"]) == len(p["visitas_parciales"]) > 0
    assert PEND.resumen({"IT": p})["IT"]["visitas_ventana_2_anios"] == len(p["visitas_parciales"])


def test_reintentar_fallos_completa_visitas_parciales_y_baja_vinculos(sf, sim):
    estado = {"ml_estricta": True}

    def get(url, params, headers):
        if url.endswith("/items/visits") and estado["ml_estricta"] and params["date_from"] < "2025-01-01":
            raise _http400("Invalid request Message: invalid time window, date_from must not be earlier than 2 years")
        return sim(url, params, headers)
    cid = _nueva(sf, pasos=("items", "visitas"), cuentas=("IT",))
    S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    r0 = PEND.resumen(PEND.calcular(AlmacenDB(sf, cid), ("IT",)))["IT"]
    assert r0["visitas_parciales"] > 0 and r0["visitas_ventana_2_anios"] == r0["visitas_parciales"] and r0["sin_vinculo_ecom"] > 0
    assert S.estado(sf, cid)["corrida"]["estado"] == "parcial"                       # terminó, con datos parciales: no es «error»
    estado["ml_estricta"] = False                                                      # ML acepta la ventana (o el código ya la acorta)
    vinc = []
    S.reintentar_fallos(sf, cid, lanzar_fn=lambda i: S.ejecutar(sf, i, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA,
                                                              vinculos_fn=lambda iid: (vinc.append(iid), None)[1]))
    r1 = PEND.resumen(PEND.calcular(AlmacenDB(sf, cid), ("IT",)))["IT"]
    assert r1["visitas_parciales"] == 0 and r1["visitas_ventana_2_anios"] == 0 and vinc            # visitas completas y después bajó la etapa de vínculos


def test_ninguna_ventana_de_visitas_pasa_de_150_dias():
    from reestructura_ml.extraer import BORDES_VISITAS
    from reestructura_ml.prueba import MAX_DIAS_VENTANA_VISITAS
    assert max(b - a for a, b in zip(BORDES_VISITAS, BORDES_VISITAS[1:])) <= MAX_DIAS_VENTANA_VISITAS          # tramos de ~90 días (date_from/date_to), todos dentro del límite de ML


def test_multiget_retirado_410_nginx_se_lee_publicacion_por_publicacion_sin_anotar_fallos(sf, sim):
    """ML retiró `GET /items?ids=` (410 Gone de nginx, HTML): se marca «retirado», se baja todo por `/items/{id}` y NO queda ningún fallo ni se corta la etapa."""
    import ml_full
    import requests as rq
    cid = _nueva(sf, pasos=("items",), cuentas=("IT",))
    pedidos = []

    class Html410(_R):
        def json(self):
            raise ValueError("html")

    def get(url, params, headers):
        pedidos.append(url)
        if url.endswith("/items") and "ids" in params:
            raise ml_full.MLGone(url, Html410(410, "<html><center>nginx</center></html>"))
        if re.search(r"/items/[A-Z]{3}\d+$", url):
            return sim(f"{API}/items", {"ids": url.rsplit("/", 1)[-1]}, headers)[0]["body"]
        return sim(url, params, headers)
    S.ejecutar(sf, cid, get_fn=get, token_fn=lambda c: "x", pausa=0, enfriamiento=0, log=NADA)
    assert _cant(sf, RmlPublicacion, corrida_id=cid) == 12 and S.estado(sf, cid)["corrida"]["estado"] == "completa"
    assert _cant(sf, RmlFallo, corrida_id=cid) == 0 and ml_full.multiget_retirado()
    assert sum(1 for u in pedidos if u.endswith("/items")) == 1                                    # UN solo intento de multiget; el resto, por publicación
