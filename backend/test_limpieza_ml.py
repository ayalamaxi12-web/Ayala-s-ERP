"""«Limpieza ML» (fase 1): sincronización con el análisis, cola «eliminar seguras», decisiones con historial, reglas de seguridad, permisos y Excel.
SQLite en memoria; no hay red: el módulo no tiene ningún camino hacia Mercado Libre."""
from contextlib import contextmanager
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import main
import usuarios_erp as UE
from limpieza_ml import servicio as L
from reestructura_ml.db_almacen import AlmacenDB
from rentabilidad import db as rdb
from rentabilidad.db import Base
from rentabilidad.models import LmDecision, LmDecisionHist, LmPublicacion, RmlCheckpoint, RmlCorrida, UsuarioErp

CID = "corrida-1"


@pytest.fixture
def sf():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng, tables=[t.__table__ for t in (RmlCorrida, RmlCheckpoint, UsuarioErp, LmPublicacion, LmDecision, LmDecisionHist)])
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
    with sesion() as db:
        db.add(RmlCorrida(id=CID, estado="completa", creado=datetime(2026, 12, 8), hoy="2026-12-08"))
    return sesion


def fila(i, **kw):
    f = {"cuenta_codigo": "IT", "id": f"MLA{i}", "titulo": f"Producto {i}", "estado_ml": "active", "sku": f"SKU{i}", "estado_match": "ok", "categoria": "Cargadores", "precio": 10000.0 + i, "stock": 5,
         "clase": "Muerta", "decision": "eliminar", "motivo": "sin ventas en 365 días", "cuenta_destino": "GROUP", "ventas_90": 0, "ventas_365": 0, "visitas_365": 3, "margen_pct": None, "margen_monto": None,
         "permalink": f"https://articulo.mercadolibre.com.ar/MLA-{i}", "categoria_id": "MLA1", "forma_venta": "Clásica · Propia", "es_full": False, "ventas_monto_365": 0.0, "edad_dias": 500,
         "catalogo_actual": None, "catalogo_destino": None, "catalogo_motivo": "", "gtin": "", "skus_norm": [f"sku{i}"], "fuente_sku": "seller_custom_field", "variantes_sin_resolver": 0, "sku_en_ambas": False,
         "kit": False, "datos_incompletos": ""}
    f.update(kw)
    return f


def cargar(sf, filas):
    AlmacenDB(sf, CID).escribir_json("analisis_filas.json", filas)
    return L.sincronizar(sf, "Maxx")


@pytest.fixture
def datos(sf):
    filas = [fila(1), fila(2, cuenta_codigo="MT", visitas_365=40, edad_dias=900), fila(3, estado_ml="paused", stock=0), fila(4, ventas_90=2, ventas_365=5, decision="mantener", clase="Estable"),
             fila(5, ventas_90=1, ventas_365=2), fila(6, categoria_id="MLA2", categoria="Cables", visitas_365=None, margen_pct=0.12, margen_monto=1500.0),
             # SKU «dup»: dos publicaciones activas; una se propone eliminar
             fila(7, sku="DUP", skus_norm=["dup"]), fila(8, sku="DUP", skus_norm=["dup"], decision="mantener", clase="Estrella", ventas_90=9, ventas_365=40)]
    r = cargar(sf, filas)
    return sf, r


def ids_pend(sf, **f):
    r = L.cola_eliminar(sf, {"estado": "pendientes", **f}, "", 1, 200)
    return sorted(x["item_id"] for x in r["filas"])


# ── sincronizar ────────────────────────────────────────────────────────────────────────────────────────────────
def test_sincronizar_exige_corrida_y_analisis_nuevo(sf):
    with pytest.raises(L.ErrorLimpieza, match="Analizar"):
        L.sincronizar(sf, "Maxx")                                                   # corrida sin análisis
    AlmacenDB(sf, CID).escribir_json("analisis_filas.json", [{"id": "MLA1", "decision": "eliminar", "cuenta_codigo": "IT"}])
    with pytest.raises(L.ErrorLimpieza) as e:
        L.sincronizar(sf, "Maxx")                                                   # análisis viejo (sin las columnas nuevas)
    assert e.value.codigo == "analisis_viejo"


def test_sincronizar_crea_solo_propuestas_de_eliminar_y_es_idempotente(datos):
    sf, r = datos
    assert r["publicaciones"] == 8 and r["propuestas_eliminar"] == 6 and r["creadas"] == 6
    assert ids_pend(sf) == ["MLA1", "MLA2", "MLA3", "MLA5", "MLA6", "MLA7"]       # MLA4 y MLA8 no se proponen
    assert L.sincronizar(sf, "Maxx")["creadas"] == 0
    with sf() as db:
        assert db.execute(select(func.count()).select_from(LmDecisionHist).where(LmDecisionHist.accion == "propone")).scalar() == 6


def test_sincronizar_conserva_decisiones_y_retira_propuestas_viejas(datos):
    sf, _ = datos
    L.decidir(sf, ["MLA1"], {}, "Natalia", "eliminar", confirmo_unica_activa=True)
    filas = [fila(1), fila(2, decision="mantener", clase="Estable")]               # MLA2 ya no se propone; MLA1 sigue y está decidida
    AlmacenDB(sf, CID).escribir_json("analisis_filas.json", filas)
    r = L.sincronizar(sf, "Maxx")
    assert r["retiradas"] >= 1
    with sf() as db:
        d = db.execute(select(LmDecision).where(LmDecision.clave == "MLA1")).scalar()
        assert d.estado == "decidida" and d.decidido_por == "Natalia"
        assert db.execute(select(LmDecision).where(LmDecision.clave == "MLA2")).scalar() is None


# ── cola 1: filtros, columnas, sin dato ─────────────────────────────────────────────────────────────────────────
def test_filtros_de_la_cola(datos):
    sf, _ = datos
    assert ids_pend(sf, cuenta="MT") == ["MLA2"]
    assert ids_pend(sf, estado_ml="paused") == ["MLA3"]
    assert ids_pend(sf, pausadas_sin_stock=True) == ["MLA3"]                         # pausada y sin stock
    assert ids_pend(sf, categoria_id="MLA2") == ["MLA6"]
    assert ids_pend(sf, visitas_min=10) == ["MLA2"]
    assert ids_pend(sf, edad_min=800) == ["MLA2"]
    assert ids_pend(sf, q="producto 5") == ["MLA5"]
    assert ids_pend(sf, q="dup") == ["MLA7"]


def test_columnas_de_la_cola_y_sin_dato_nunca_cero(datos):
    sf, _ = datos
    filas = {x["item_id"]: x for x in L.cola_eliminar(sf, {}, "", 1, 50)["filas"]}
    x = filas["MLA1"]
    assert x["stock"] == 5 and x["forma_venta"] == "Clásica · Propia" and x["ventas_365"] == 0 and x["estado_ml"] == "active"
    assert x["margen_pct"] is None and x["margen_monto"] is None                    # sin dato (None), nunca 0
    assert filas["MLA6"]["visitas_365"] is None and filas["MLA6"]["margen_pct"] == pytest.approx(0.12)


def test_paginacion_del_lado_del_servidor(sf):
    cargar(sf, [fila(i) for i in range(1, 121)])
    r = L.cola_eliminar(sf, {}, "", 2, 50)
    assert r["total"] == 120 and r["paginas"] == 3 and len(r["filas"]) == 50
    assert L.cola_eliminar(sf, {}, "", 3, 50)["filas"][-1]["item_id"] and len(L.cola_eliminar(sf, {}, "", 3, 50)["filas"]) == 20


# ── seguridad ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_eliminar_con_ventas_en_90_dias_exige_confirmacion_aparte(datos):
    sf, _ = datos
    with pytest.raises(L.ErrorLimpieza) as e:
        L.decidir(sf, ["MLA5"], {}, "Natalia", "eliminar")
    assert e.value.codigo == "ventas_90" and e.value.detalle[0]["item_id"] == "MLA5"
    assert L.cola_eliminar(sf, {"estado": "decididas"}, "", 1, 50)["total"] == 0           # no se decidió nada
    with pytest.raises(L.ErrorLimpieza) as e2:                                              # confirmar ventas no alcanza: MLA5 también es la única activa de su SKU
        L.decidir(sf, ["MLA5"], {}, "Natalia", "eliminar", confirmo_ventas_90=True)
    assert e2.value.codigo == "unica_activa"
    assert L.decidir(sf, ["MLA5"], {}, "Natalia", "eliminar", confirmo_ventas_90=True, confirmo_unica_activa=True)["decididas"] == 1
    with sf() as db:
        assert db.execute(select(LmDecision.confirmo_ventas_90).where(LmDecision.clave == "MLA5")).scalar() is True


def test_aviso_si_es_la_unica_activa_del_sku(datos):
    sf, _ = datos
    # MLA7 tiene a MLA8 activa en el mismo SKU: se puede eliminar sin aviso
    assert L.previsualizar(sf, ["MLA7"], {}, "Maxx")["sin_activas"] == []
    # MLA1 es la única activa de SKU1: aviso y confirmación aparte
    p = L.previsualizar(sf, ["MLA1"], {}, "Maxx")
    assert [x["item_id"] for x in p["sin_activas"]] == ["MLA1"]
    with pytest.raises(L.ErrorLimpieza) as e:
        L.decidir(sf, ["MLA1"], {}, "Natalia", "eliminar")
    assert e.value.codigo == "unica_activa"
    assert L.decidir(sf, ["MLA1"], {}, "Natalia", "eliminar", confirmo_unica_activa=True)["decididas"] == 1


def test_eliminar_todas_las_activas_de_un_sku_en_el_mismo_lote_avisa(sf):
    cargar(sf, [fila(1, sku="X", skus_norm=["x"]), fila(2, sku="X", skus_norm=["x"])])
    p = L.previsualizar(sf, ["MLA1", "MLA2"], {}, "Maxx")
    assert len(p["sin_activas"]) == 2                                                  # juntas dejan al SKU sin ninguna activa
    with pytest.raises(L.ErrorLimpieza):
        L.decidir(sf, ["MLA1", "MLA2"], {}, "Maxx", "eliminar")
    assert L.decidir(sf, ["MLA1", "MLA2"], {}, "Maxx", "eliminar", confirmo_unica_activa=True)["decididas"] == 2


def test_mantener_no_pide_confirmaciones(datos):
    sf, _ = datos
    assert L.decidir(sf, ["MLA5", "MLA1"], {}, "Maca", "mantener")["decididas"] == 2


def test_seleccion_cambiada_y_todo_lo_filtrado(datos):
    sf, _ = datos
    with pytest.raises(L.ErrorLimpieza) as e:
        L.decidir(sf, [], {"cuenta": "IT", "estado": "pendientes"}, "Maxx", "mantener", esperado=1)
    assert e.value.codigo == "seleccion_cambio"
    n = len(ids_pend(sf, cuenta="IT"))
    assert L.previsualizar(sf, [], {"cuenta": "IT", "estado": "pendientes"}, "Maxx", "mantener")["total"] == n
    assert L.decidir(sf, [], {"cuenta": "IT", "estado": "pendientes"}, "Maxx", "mantener", esperado=n)["decididas"] == n


def test_no_se_pisa_lo_decidido_y_deshacer(datos):
    sf, _ = datos
    L.decidir(sf, ["MLA2"], {}, "Natalia", "eliminar", confirmo_unica_activa=True)
    assert L.decidir(sf, ["MLA2"], {}, "Maca", "mantener") == {"decididas": 0, "omitidas": 1}   # hay que deshacer primero
    assert L.deshacer(sf, ["MLA2"], {}, "Maca", False) == {"deshechas": 0, "ajenas_omitidas": 1, "ejecutadas_omitidas": 0}
    assert L.deshacer(sf, ["MLA2"], {}, "Natalia", False)["deshechas"] == 1                       # lo suyo sí
    L.decidir(sf, ["MLA2"], {}, "Natalia", "eliminar", confirmo_unica_activa=True)
    assert L.deshacer(sf, ["MLA2"], {}, "Maxx", True)["deshechas"] == 1                           # el admin deshace todo
    h = L.historial(sf, "MLA2")
    assert [x["accion"] for x in h][:4] == ["deshace", "decide", "deshace", "decide"] and h[0]["usuario"] == "Maxx"


def test_lo_ejecutado_no_se_deshace_ni_se_reasigna(datos):
    sf, _ = datos
    L.decidir(sf, ["MLA3"], {}, "Natalia", "eliminar", confirmo_unica_activa=True)
    with sf() as db:
        db.execute(LmDecision.__table__.update().where(LmDecision.clave == "MLA3").values(estado="ejecutada"))
    assert L.deshacer(sf, ["MLA3"], {}, "Natalia", True)["ejecutadas_omitidas"] == 1
    assert L.asignar(sf, ["MLA3"], {}, "Maxx", "Maca")["asignadas"] == 0


def test_responsable_y_mis_pendientes(datos):
    sf, _ = datos
    assert L.asignar(sf, ["MLA1", "MLA2"], {}, "Maxx", "Natalia")["asignadas"] == 2
    assert ids_pend(sf, responsable="Natalia") == ["MLA1", "MLA2"]
    assert L.cola_eliminar(sf, {"estado": "pendientes", "mis": True}, "Natalia", 1, 50)["total"] == 2
    assert L.cola_eliminar(sf, {"estado": "pendientes", "mis": True}, "Maca", 1, 50)["total"] == 0
    assert "MLA1" not in ids_pend(sf, responsable="sin")
    with pytest.raises(L.ErrorLimpieza):
        L.asignar(sf, ["MLA1"], {}, "Maxx", "Pepe")
    assert L.resumen(sf, "Natalia")["colas"]["eliminar"]["mis_pendientes"] == 2


def test_resumen_contadores_y_colas_pendientes_de_etapa(datos):
    sf, _ = datos
    L.decidir(sf, ["MLA6"], {}, "Maxx", "mantener")
    r = L.resumen(sf, "")
    assert r["sincronizado"] and r["colas"]["eliminar"] == {"activa": True, "total": 6, "decididas": 1, "pendientes": 5, "mis_pendientes": 0}
    assert all(r["colas"][c]["activa"] is False for c in ("sectorizacion", "duplicado", "catalogo", "manual"))


def test_exportar_solo_lo_decidido(datos, tmp_path):
    from openpyxl import load_workbook
    from limpieza_ml import excel
    sf, _ = datos
    L.decidir(sf, ["MLA6", "MLA7"], {}, "Maca", "eliminar", confirmo_unica_activa=True)
    L.decidir(sf, ["MLA5"], {}, "Maca", "eliminar", confirmo_ventas_90=True, confirmo_unica_activa=True)
    ws = load_workbook(excel.generar(L.filas_exportar(sf))).active
    filas = list(ws.iter_rows(min_row=2, values_only=True))
    assert len(filas) == 3 and {r[1] for r in filas} == {"MLA5", "MLA6", "MLA7"}
    assert any("vendió en 90 días" in (r[17] or "") for r in filas)


# ── API: identidad y permisos ───────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def api(sf, monkeypatch):
    monkeypatch.setenv("ERP_SESSION_SECRET", "secreto-de-prueba")
    monkeypatch.setenv("ERP_API_KEY", "k-prueba")
    monkeypatch.setattr(rdb, "sesion", sf)
    UE._FALLOS.clear()
    cargar(sf, [fila(1, sku="A", skus_norm=["a"]), fila(2, sku="A", skus_norm=["a"]), fila(3, sku="B", skus_norm=["b"])])
    return TestClient(main.app), sf


KEY = {"X-ERP-Key": "k-prueba"}


def test_modulo_registrado_y_consulta_ml_en_el_catalogo():
    assert "limpieza-ml" in UE.IDS_MODULOS and "consulta-ml" in UE.IDS_MODULOS


def test_api_erp_abierto_quien_soy_queda_en_el_historial(api):
    c, sf = api
    assert c.post("/limpieza-ml/colas/eliminar/decidir", headers=KEY, json={"ids": ["MLA3"], "accion": "mantener"}).status_code == 400      # sin «quién soy»
    r = c.post("/limpieza-ml/colas/eliminar/decidir", headers=KEY, json={"usuario": "Maca", "ids": ["MLA3"], "accion": "mantener"})
    assert r.status_code == 200 and r.json()["decididas"] == 1
    assert c.post("/limpieza-ml/colas/eliminar/decidir", headers=KEY, json={"usuario": "Pepe", "ids": ["MLA1"], "accion": "mantener"}).status_code == 400
    assert L.historial(sf, "MLA3")[0]["usuario"] == "Maca"
    # deshacer: otro no puede, el «admin» del modo abierto (Maxx) sí
    assert c.post("/limpieza-ml/colas/eliminar/deshacer", headers=KEY, json={"usuario": "Natalia", "ids": ["MLA3"]}).json()["ajenas_omitidas"] == 1
    assert c.post("/limpieza-ml/colas/eliminar/deshacer", headers=KEY, json={"usuario": "Maxx", "ids": ["MLA3"]}).json()["deshechas"] == 1


def test_api_confirmaciones_devuelven_409_con_codigo(api):
    c, _ = api
    r = c.post("/limpieza-ml/colas/eliminar/decidir", headers=KEY, json={"usuario": "Maca", "ids": ["MLA3"], "accion": "eliminar"})
    assert r.status_code == 409 and r.json()["detail"]["codigo"] == "unica_activa"
    r = c.post("/limpieza-ml/colas/eliminar/decidir", headers=KEY, json={"usuario": "Maca", "ids": ["MLA3"], "accion": "eliminar", "confirmo_unica_activa": True})
    assert r.status_code == 200


def test_api_con_usuarios_modulo_y_admin(api):
    c, sf = api
    UE.crear(sf, "maxx", "Maxx", "ClaveSegura99", [], rol="admin")
    UE.crear(sf, "natalia", "Natalia", "ClaveSegura99", ["limpieza-ml"])
    UE.crear(sf, "otro", "Otro", "ClaveSegura99", ["full-ml"])

    def h(u):
        return {"Authorization": f"Bearer {UE.login(sf, u, 'ClaveSegura99')['token']}", **KEY}
    assert c.get("/limpieza-ml/resumen", headers=KEY).status_code == 401
    assert c.get("/limpieza-ml/resumen", headers=h("otro")).status_code == 403
    assert c.get("/limpieza-ml/resumen", headers=h("natalia")).status_code == 200
    assert c.post("/limpieza-ml/sincronizar", headers=h("natalia"), json={}).status_code == 403             # sincronizar = solo admin
    r = c.post("/limpieza-ml/colas/eliminar/decidir", headers=h("natalia"), json={"ids": ["MLA3"], "accion": "mantener"})
    assert r.status_code == 200 and L.historial(sf, "MLA3")[0]["usuario"] == "Natalia"                       # con login manda la sesión (no hace falta «quién soy»)
    assert c.post("/limpieza-ml/colas/eliminar/deshacer", headers=h("maxx"), json={"ids": ["MLA3"]}).json()["deshechas"] == 1


def test_api_exportar_xlsx_y_categorias(api):
    c, _ = api
    c.post("/limpieza-ml/colas/eliminar/decidir", headers=KEY, json={"usuario": "Maca", "ids": ["MLA3"], "accion": "mantener"})
    r = c.get("/limpieza-ml/exportar.xlsx", headers=KEY)
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert c.get("/limpieza-ml/colas/eliminar/categorias", headers=KEY).json()["categorias"][0]["n"] == 3


def test_el_modulo_no_tiene_camino_a_mercado_libre():
    import inspect
    from limpieza_ml import api as A, excel as X
    src = "".join(inspect.getsource(m) for m in (L, A, X))
    for prohibido in ("requests", "httpx", "mercadolibre", "ml_http", "ml_auth", "api.mercadolibre", "ecom_"):
        assert prohibido not in src, prohibido


def test_sin_ids_ni_filtros_no_actua_sobre_nada(datos):
    sf, _ = datos
    assert L.previsualizar(sf, [], None, "Maxx")["total"] == 0
    with pytest.raises(L.ErrorLimpieza):
        L.decidir(sf, [], None, "Maxx", "mantener")
    assert L.asignar(sf, [], None, "Maxx", "Maca")["asignadas"] == 0
    L.decidir(sf, ["MLA6"], {}, "Maxx", "mantener")
    assert L.deshacer(sf, [], None, "Maxx", True)["deshechas"] == 0
    assert L.cola_eliminar(sf, {"estado": "decididas"}, "", 1, 50)["total"] == 1
