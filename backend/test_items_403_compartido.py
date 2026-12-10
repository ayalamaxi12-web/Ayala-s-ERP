"""Lectura de `/items?ids=` con un 403 aislado en el cliente compartido: la usan TODAS las pantallas. Sin red."""
import json
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import ml_full
from ml_full import MLFullClient, MLSinAcceso, items_multiget
from rentabilidad.db import Base
from rentabilidad.models import RmlCheckpoint, RmlPublicacion


def _ml(malos, solo_otra_cuenta=()):
    """`malos`: ids que dan 403 siempre. `solo_otra_cuenta`: ids que dan 403 con el token de IT pero se leen con el de MT."""
    llamadas = []

    def get(url, params, headers):
        ids = params["ids"].split(",")
        llamadas.append((len(ids), headers["Authorization"]))
        if any(i in malos for i in ids):
            raise MLSinAcceso(url)
        if headers["Authorization"] == "Bearer T_IT" and any(i in solo_otra_cuenta for i in ids):
            raise MLSinAcceso(url)
        return [{"code": 200, "body": {"id": i}} for i in ids]
    return MLFullClient(get_fn=get, token_fn=lambda c: "T_" + c), llamadas


def test_un_403_se_aisla_y_se_lee_el_resto():
    ml, _ = _ml({"MLA7"})
    r = items_multiget(ml, [f"MLA{i}" for i in range(20)], "IT", "id")
    assert sorted(x["body"]["id"] for x in r) == sorted(f"MLA{i}" for i in range(20) if i != 7)
    assert ml.items_sin_acceso == [{"item_id": "MLA7", "cuenta": "IT", "motivo": ml_full.MOTIVO_403}]


def test_se_prueba_con_el_token_de_la_otra_cuenta():
    ml, ll = _ml(set(), solo_otra_cuenta={"MLA3"})
    r = items_multiget(ml, ["MLA1", "MLA2", "MLA3", "MLA4"], "IT", "id")
    assert len(r) == 4 and ml.items_sin_acceso == [] and ("Bearer T_MT" in [h for _, h in ll])


def test_27_publicaciones_sin_permiso_no_tiran_nada_aunque_haya_muchos_lotes():
    malos = {f"MLA{i}" for i in range(0, 540, 20)}                       # una por lote, 27 en total
    ml, _ = _ml(malos)
    ids = [f"MLA{i}" for i in range(540)]
    sanas = []
    for i in range(0, 540, 20):
        sanas += items_multiget(ml, ids[i:i + 20], "IT", "id")
    assert len(sanas) == 540 - 27 and len(ml.items_sin_acceso) == 27


def test_agotado_el_tope_no_levanta_y_anota_el_sublote():
    ml, _ = _ml({f"MLA{i}" for i in range(20)})
    ml._presupuesto_items_403 = 2
    r = items_multiget(ml, [f"MLA{i}" for i in range(20)], "IT", "id")
    assert r == [] and len(ml.items_sin_acceso) == 20                    # no hay excepción: la actualización sigue
    assert any("tope" in x["motivo"] for x in ml.items_sin_acceso)


def test_la_memoria_evita_volver_a_probar_la_misma_publicacion():
    ml, ll = _ml({"MLA2"})
    items_multiget(ml, ["MLA1", "MLA2", "MLA3"], "IT", "id")
    ml2, ll2 = _ml({"MLA2"})
    r = items_multiget(ml2, ["MLA1", "MLA2", "MLA3"], "IT", "id")
    assert [c[0] for c in ll2] == [2] and len(r) == 2                    # un solo pedido, sin la mala
    assert ml2.items_sin_acceso[0]["item_id"] == "MLA2" and "recordada" in ml2.items_sin_acceso[0]["motivo"]


def test_otros_errores_siguen_subiendo():
    import requests

    class R:
        status_code = 500
    def get(url, params, headers):
        raise requests.HTTPError("500", response=R())
    ml = MLFullClient(get_fn=get, token_fn=lambda c: "T")
    with pytest.raises(requests.HTTPError):
        items_multiget(ml, ["MLA1"], "IT", "id")


def test_todos_los_llamadores_usan_la_misma_puerta():
    """Ningún módulo vuelve a pedir `/items` directo con `ml._get`/`cliente._get` (salvo el cliente y la extracción de Reestructura, que tiene su propio aislamiento)."""
    import re
    from pathlib import Path
    raiz = Path(__file__).parent
    for nombre in ("ml_full_candidatos.py", "cyber_input.py", "competencia_publicaciones.py", "ml_ofertas.py", "ml_full.py"):
        src = (raiz / nombre).read_text(encoding="utf-8")
        directas = re.findall(r"\._get\(\s*\"https://api\.mercadolibre\.com/items\"", src)
        assert len(directas) == (1 if nombre == "ml_full.py" else 0), nombre         # en ml_full.py solo `items_multiget` (la puerta)


def test_mis_publicaciones_informa_las_que_quedaron_sin_permiso():
    import competencia_publicaciones as cp

    def get(url, params, headers):
        if url.endswith("/items/search"):
            return {"results": ["MLA1", "MLA2", "MLA3"]}
        ids = params["ids"].split(",")
        if "MLA2" in ids:
            raise MLSinAcceso(url)
        return [{"code": 200, "body": {"id": i, "seller_custom_field": "SKU-A", "status": "active", "price": 10}} for i in ids]
    cliente = MLFullClient(get_fn=get, token_fn=lambda c: "T_" + c)
    r = cp.publicaciones_por_sku("SKU-A", cliente, ["IT"])
    assert sorted(p["item_id"] for p in r["publicaciones"]) == ["MLA1", "MLA3"] and r["errores"] == []
    assert r["sin_permiso"]["total"] == 1 and r["sin_permiso"]["items"][0]["item_id"] == "MLA2"


def test_full_guarda_en_la_foto_cuantas_quedaron_sin_permiso():
    ml, _ = _ml({"MLA5"})
    ml.detalle_items([f"MLA{i}" for i in range(10)], "IT")
    assert ml_full.resumen_sin_permiso(ml) == {"total": 1, "items": [{"item_id": "MLA5", "cuenta": "IT", "motivo": ml_full.MOTIVO_403}]}
    import inspect
    import ml_full_foto
    src = inspect.getsource(ml_full_foto)
    assert src.count("resumen_sin_permiso(ml)") >= 3                        # conciliación (2 caminos) y reposición


# ── cruce con Reestructura ML ──
@pytest.fixture
def sf():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng, tables=[RmlPublicacion.__table__, RmlCheckpoint.__table__])
    S = sessionmaker(bind=eng, future=True, expire_on_commit=False)

    @contextmanager
    def sesion():
        db = S()
        try:
            yield db
            db.commit()
        finally:
            db.close()
    return sesion


def test_cruce_con_reestructura(sf):
    import ml_sin_permiso as SP
    with sf() as db:
        db.add(RmlPublicacion(item_id="MLA610011251", corrida_id="c", cuenta="MT", datos=json.dumps({"id": "MLA610011251", "status": "paused", "sub_status": ["out_of_stock"], "seller_custom_field": "MLTD111SCOMPV2", "tags": ["moderation_penalty"], "catalog_listing": True})))
        db.add(RmlPublicacion(item_id="MLA2", corrida_id="c", cuenta="IT", datos=json.dumps({"id": "MLA2", "status": "active", "tags": []})))
        db.add(RmlCheckpoint(corrida_id="c", nombre="items_rechazados_IT.json", datos=json.dumps({"MLA2": {"motivo": "403"}})))
    r = SP.cruzar(["MLA610011251", "MLA2", "MLA9"], sf)
    a, b, c = r["filas"]
    assert a["cuenta_duena"] == "MT" and a["estado"] == "pausada" and a["sku"] == "MLTD111SCOMPV2" and a["catalogo"] is True
    textos = " ".join(m["texto"] for m in a["motivos_posibles"])
    assert "token de otra cuenta" in textos and "moderation_penalty" in textos and "pausada" in textos
    assert b["cuenta_duena"] == "IT" and any("también la rechazó" in m["texto"] for m in b["motivos_posibles"])
    assert c["en_reestructura"] is False and r["resumen"]["no_estan_en_reestructura"] == 1
    assert r["resumen"]["por_cuenta"] == {"MT": 1, "IT": 1, "sin dato": 1}


def test_endpoint_de_cruce_es_solo_lectura():
    import inspect
    import ml_sin_permiso as SP
    src = inspect.getsource(SP)
    assert "requests" not in src and ".put(" not in src and ".post(" not in src and "_get(" not in src
    assert any(r.path == "/ml-consulta/sin-permiso" and "GET" in r.methods for r in SP.router.routes)
