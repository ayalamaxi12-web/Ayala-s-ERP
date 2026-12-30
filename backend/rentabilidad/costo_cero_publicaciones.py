"""Costo 0 por PUBLICACIÓN de ML (en vez de orden por orden): informe agrupado, diagnóstico y mapeo manual «publicación (+variante) → SKU».

- `agrupar_por_publicacion`: SOLO LECTURA. Agrupa las órdenes «a mano» de la corrección del costo 0 (#247) por publicación (MLA).
- `diagnosticar_publicacion`: SOLO LECTURA sobre Ecom y Mercado Libre. Para UNA orden del grupo mira qué trae Ecom en el ítem (variante vinculada o no, SKU) y qué dice ML (`seller_sku` /
  `seller_custom_field` de la orden y de la variante) y concluye por qué el SKU llega vacío.
- Tabla `publicacion_sku` (`PublicacionSku`): la carga Maxx. La corrección del costo 0 la usa con PRIORIDAD sobre las demás reglas y la ingesta la usa como respaldo del costo
  (`cargar_fallback_costo`): así las órdenes nuevas de esa publicación no entran con costo 0. Un SKU sin costo > 0 en el catálogo de Ecom NO corrige nada (ni acá ni en la ingesta).

El ERP no guarda la variante de ML de cada orden (la consulta a Ecom de la ingesta no la trae): el mapeo por variante (`variacion_id`) queda previsto en la tabla, pero hoy el informe y la corrección
trabajan por publicación; el diagnóstico dice si la publicación tiene variantes con SKU distintos (en ese caso un SKU por publicación no alcanza).
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from .correccion_costo_cero import clasificar_sku
from .costos_ecom import CatalogoCostos
from .db import sesion
from .models import CostoManualOrden, PublicacionSku, VentaEcom

router = APIRouter(prefix="/costo-cero-publicaciones", tags=["costo-cero-publicaciones"])
SIN_PUBLICACION = "(sin publicación de ML)"
_MLA = re.compile(r"^MLA\d{6,}$")
_jobs: dict[str, dict] = {}
_corriendo = {"job": None}


def _ahora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def titulo_de_permalink(permalink: str | None) -> str:
    """Título APROXIMADO sacado del link (…/MLA-123456789-plancha-de-pelo-_JM): sin consultar nada. El título real lo da el diagnóstico (ML)."""
    m = re.search(r"/MLA-?\d+-(.+?)(?:-_JM)?(?:[?#].*)?$", permalink or "")
    return m.group(1).replace("-", " ").strip() if m else ""


# ───────────────────────── mapeo ─────────────────────────
def cargar_mapeo(db: Session) -> dict[str, str]:
    """{item_ml: sku} de los mapeos de TODA la publicación (variacion_id vacío)."""
    return {m.item_ml: m.sku for m in db.query(PublicacionSku).filter(PublicacionSku.variacion_id == "").all()}


def cargar_fallback_costo(db: Session, cat: CatalogoCostos) -> dict[str, tuple[str, Decimal]]:
    """{item_ml: (sku, costo unitario USD)} SOLO de los mapeos cuyo SKU tiene costo > 0 (SKU simple, o madre con variantes de igual costo). Es lo que usa la ingesta como respaldo."""
    out: dict = {}
    for item, sku in cargar_mapeo(db).items():
        c = clasificar_sku(sku, cat)
        if c["costo"] is not None and c["costo"] > 0:
            out[item] = (sku, c["costo"])
    return out


def fallback_para_ingesta(db_factory: Callable = sesion) -> dict[str, tuple[str, Decimal]] | None:
    """Para `EcomApiAdapter`: lee el mapeo y la ÚLTIMA foto guardada del catálogo (nunca descarga nada de Ecom). None si no se pudo (la ingesta sigue sin respaldo y lo avisa)."""
    from .costos_ecom import leer_snapshot
    try:
        f = leer_snapshot(db_factory)
        if f is None:
            return None
        with db_factory() as db:
            return cargar_fallback_costo(db, f[0])
    except Exception:  # noqa: BLE001
        return None


# ───────────────────────── informe por publicación ─────────────────────────
def _cuenta(usuario: str | None) -> str:
    try:
        import mp_acreditacion as MA
        return MA.cuenta_de(usuario) or ("sin vincular" if MA.es_no_vinculada(usuario) else (usuario or "sin dato"))
    except Exception:  # noqa: BLE001
        return usuario or "sin dato"


def previos_por_publicacion(ventas: list) -> dict[str, dict[str, dict]]:
    """{item_ml: {sku: {"ordenes", "unidades"}}} de las ventas YA guardadas con costo > 0 y un único SKU (con qué SKU se vendió esa publicación antes)."""
    out: dict = {}
    for v in ventas:
        if not v.item_ml or (v.costo_sin_iva or 0) <= 0:
            continue
        s = list(dict.fromkeys(x.strip() for x in (v.skus_vendidos or "").split(",") if x.strip()))
        if len(s) != 1:
            continue
        d = out.setdefault(v.item_ml, {}).setdefault(s[0], {"ordenes": 0, "unidades": 0})
        d["ordenes"] += 1
        d["unidades"] += int(v.unidades or 0)
    return out


def agrupar_por_publicacion(a_mano: list[dict], previos: dict, cat: CatalogoCostos, mapeo: dict[str, str]) -> list[dict]:
    """Un grupo por publicación con las órdenes «a mano» (planes de `correccion_costo_cero.planear_orden`). Ordenados por importe vendido."""
    grupos: dict[str, dict] = {}
    for p in a_mano:
        if not p.get("venta_id"):
            continue                                             # filas solo del Sheet: no tienen publicación
        k = p.get("item_ml") or SIN_PUBLICACION
        g = grupos.setdefault(k, {"item_ml": k, "permalink": p.get("permalink"), "titulo_aprox": titulo_de_permalink(p.get("permalink")), "variante": None, "ordenes": [], "fechas": [], "cuentas": set(),
                                  "canales": set(), "importe_iva": 0.0, "motivos": {}})
        g["permalink"] = g["permalink"] or p.get("permalink")
        g["titulo_aprox"] = g["titulo_aprox"] or titulo_de_permalink(p.get("permalink"))
        g["ordenes"].append({"orden": p["numero_orden"], "fecha": p["fecha"], "cuenta": _cuenta(p.get("cuenta")), "canal": p.get("canal"), "unidades": p.get("unidades"), "importe_iva": round(p["facturacion"], 2),
                             "sku_original": p["sku_original"], "motivo": p["motivo"]})
        if p["fecha"]:
            g["fechas"].append(p["fecha"])
        g["cuentas"].add(_cuenta(p.get("cuenta")))
        g["canales"].add(p.get("canal") or "(sin canal)")
        g["importe_iva"] += p["facturacion"]
        g["motivos"][p["motivo"][:90]] = g["motivos"].get(p["motivo"][:90], 0) + 1
    out = []
    for k, g in grupos.items():
        skus = []
        for sku, d in sorted((previos.get(k) or {}).items(), key=lambda x: -x[1]["ordenes"]):
            c = clasificar_sku(sku, cat)
            skus.append({"sku": sku, "ordenes": d["ordenes"], "unidades": d["unidades"], "costo_usd": float(c["costo"]) if c["costo"] is not None else None, "estado": c["caso"], "motivo_costo": None if c["costo"] is not None else c["motivo"]})
        m = mapeo.get(k)
        mc = clasificar_sku(m, cat) if m else None
        out.append({"item_ml": k, "permalink": g["permalink"], "titulo_aprox": g["titulo_aprox"], "variante": g["variante"], "cantidad_ordenes": len(g["ordenes"]), "fecha_desde": min(g["fechas"]) if g["fechas"] else None,
                    "fecha_hasta": max(g["fechas"]) if g["fechas"] else None, "cuentas": sorted(g["cuentas"]), "canales": sorted(g["canales"]), "importe_iva": round(g["importe_iva"], 2),
                    "skus_previos": skus, "mapeo_actual": m, "mapeo_costo_usd": float(mc["costo"]) if mc and mc["costo"] is not None else None, "mapeo_motivo": (mc["motivo"] if mc and mc["costo"] is None else None),
                    "motivos": g["motivos"], "ordenes": sorted(g["ordenes"], key=lambda o: (o["fecha"] or "", o["orden"]))})
    return sorted(out, key=lambda g: -g["importe_iva"])


# ───────────────────────── diagnóstico (solo lectura sobre Ecom y ML) ─────────────────────────
_SEL_LINEAS = ("id customOrderId owner account { userName } ownerData { ... on ChChannelOrder { owner ownerId } } "
               "orderLists { quantity variant { sku cost product { sku } } listing { owner ownerId ownerData { ... on MlItem { permalink } } } }")


def _linea_ecom(cliente, numero: str, dia) -> dict | None:
    """La orden de Ecom con sus líneas CRUDAS (los mismos campos que pide la ingesta). Solo lectura."""
    import ecom_sonda as ES
    for tab in ES.TABS:
        for page in range(1, ES.MAX_PAGINAS + 1):
            lote = ES._pagina(cliente, tab, dia, page, _SEL_LINEAS)
            if not lote:
                break
            for o in lote:
                if str(o.get("customOrderId") or "") == str(numero).strip():
                    return o
    return None


def _campos_del_item_en_ecom(cliente) -> list[str] | None:
    """Nombres de los campos que Ecom ofrece en cada línea de la orden (introspección, sin datos): para ver si hay algo más que sku/variante (productId, variación, título)."""
    try:
        import ecom_sonda as ES
        orden = ES.tipo(cliente, "Order")
        ol = next((c for c in orden["campos"] if c["nombre"] == "orderLists"), None)
        if not ol or not ol["tipo"]:
            return None
        return sorted(ES._simples(ES.tipo(cliente, ol["tipo"])["campos"]))
    except Exception:  # noqa: BLE001
        return None


def _sku_de_ml(item: dict) -> str | None:
    for k in ("seller_sku", "seller_custom_field"):
        if item.get(k):
            return str(item[k])
    for a in item.get("attributes") or []:
        if a.get("id") == "SELLER_SKU" and a.get("value_name"):
            return str(a["value_name"])
    return None


def leer_ml(ml_get: Callable[[str, str], dict], cuenta: str, ml_order_id: str | None, item_ml: str) -> dict:
    """`GET /orders/{id}` y `GET /items/{item}` de ML (solo lectura): título, variante y SKU del vendedor."""
    out: dict = {}
    if ml_order_id:
        try:
            od = ml_get(f"https://api.mercadolibre.com/orders/{ml_order_id}", cuenta) or {}
            its = []
            for oi in od.get("order_items") or []:
                it = oi.get("item") or {}
                its.append({"item_id": it.get("id"), "titulo": it.get("title"), "variation_id": it.get("variation_id"), "variation_attributes": it.get("variation_attributes") or [],
                            "sku": _sku_de_ml(it), "cantidad": oi.get("quantity")})
            out["orden_ml"] = {"id": ml_order_id, "items": its}
        except Exception as e:  # noqa: BLE001
            out["orden_ml_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    try:
        it = ml_get(f"https://api.mercadolibre.com/items/{item_ml}", cuenta) or {}
        out["publicacion"] = {"titulo": it.get("title"), "sku_publicacion": _sku_de_ml(it),
                              "variantes": [{"id": v.get("id"), "sku": _sku_de_ml(v), "atributos": [f"{a.get('name')}: {a.get('value_name')}" for a in v.get("attribute_combinations") or []]} for v in it.get("variations") or []]}
    except Exception as e:  # noqa: BLE001
        out["publicacion_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return out


def concluir(erp_sku: str, lineas_ecom: list[dict], ml: dict) -> list[str]:
    """Por qué llega vacío el SKU, con lo observado (cada frase dice de dónde sale)."""
    c: list[str] = []
    if not lineas_ecom:
        c.append("No se pudo leer la orden en Ecom: no se puede decir qué trae el ítem.")
    for i, l in enumerate(lineas_ecom, 1):
        v = l.get("variant")
        if v is None:
            c.append(f"Línea {i}: Ecom trae `variant` = null → la publicación NO está vinculada a un producto/variante en Ecom (el ERP no puede tomar SKU ni costo de ahí).")
        elif not (v.get("sku") or (v.get("product") or {}).get("sku")):
            c.append(f"Línea {i}: Ecom trae la variante pero sin SKU (ni en la variante ni en el producto) → el vínculo existe y el SKU no está cargado en Ecom.")
        else:
            c.append(f"Línea {i}: Ecom SÍ trae SKU ({v.get('sku') or (v.get('product') or {}).get('sku')}): si el ERP lo guardó vacío, lo perdió al ingerir (revisar `_sku_de_linea`).")
    skus_ml = {i["sku"] for i in (ml.get("orden_ml") or {}).get("items", []) if i.get("sku")}
    var_ml = {v["sku"] for v in (ml.get("publicacion") or {}).get("variantes", []) if v.get("sku")}
    if skus_ml:
        c.append(f"ML SÍ tiene el SKU en la orden ({', '.join(sorted(skus_ml))}, seller_sku/seller_custom_field): se puede resolver con una consulta de solo lectura `GET /orders/{{id}}` por orden (trae también la variante).")
    elif var_ml or (ml.get("publicacion") or {}).get("sku_publicacion"):
        c.append("ML tiene SKU en la publicación/variante (" + ", ".join(sorted(var_ml | {(ml.get("publicacion") or {}).get("sku_publicacion") or ""} - {""})) + "): se puede resolver por ID de publicación (`GET /items/{id}`).")
    elif ml.get("orden_ml") or ml.get("publicacion"):
        c.append("ML tampoco tiene SKU del vendedor (seller_sku / seller_custom_field vacíos): no hay de dónde resolverlo por API; hace falta el mapeo manual.")
    if len(var_ml) > 1:
        c.append(f"La publicación tiene {len(var_ml)} SKU distintos entre sus variantes: un SKU por publicación NO alcanza (hace falta por variante).")
    if erp_sku:
        c.append(f"(El ERP guardó skus_vendidos = «{erp_sku}».)")
    return c


def diagnosticar_publicacion(db: Session, item_ml: str, cliente, ml_get: Callable[[str, str], dict] | None) -> dict:
    """Una orden de costo 0 de la publicación: qué trae Ecom y qué dice ML. Solo lectura."""
    v = (db.query(VentaEcom).filter(VentaEcom.item_ml == item_ml, VentaEcom.costo_sin_iva == 0, VentaEcom.excluido.is_(False)).order_by(VentaEcom.fecha_creacion_venta).first())
    if v is None:
        return {"item_ml": item_ml, "error": "no hay órdenes con costo 0 de esa publicación"}
    out: dict = {"item_ml": item_ml, "orden_muestra": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "sku_guardado_en_erp": v.skus_vendidos or ""}
    ml_order_id, lineas = None, []
    try:
        o = _linea_ecom(cliente, v.numero_orden, v.fecha_creacion_venta)
        if o:
            ml_order_id = (o.get("ownerData") or {}).get("ownerId")
            lineas = o.get("orderLists") or []
            out["ecom"] = {"lineas": [{"cantidad": l.get("quantity"), "variant": ({"sku": l["variant"].get("sku"), "costo": l["variant"].get("cost"), "product_sku": (l["variant"].get("product") or {}).get("sku")} if l.get("variant") else None),
                                       "publicacion": (l.get("listing") or {}).get("ownerId")} for l in lineas], "id_orden_de_canal": ml_order_id}
        else:
            out["ecom_error"] = "la orden no apareció en Ecom ese día"
        out["campos_que_ecom_ofrece_en_la_linea"] = _campos_del_item_en_ecom(cliente)
    except Exception as e:  # noqa: BLE001
        out["ecom_error"] = f"{type(e).__name__}: {str(e)[:150]}"
    if ml_get is not None:
        try:
            cuenta = _cuenta(v.usuario_integracion)
            oid = str(ml_order_id) if ml_order_id and str(ml_order_id).isdigit() else None
            out["ml"] = leer_ml(ml_get, cuenta if cuenta in ("IT", "MT") else "IT", oid, item_ml)
        except Exception as e:  # noqa: BLE001
            out["ml_error"] = f"{type(e).__name__}: {str(e)[:150]}"
    out["conclusion"] = concluir(v.skus_vendidos or "", lineas, out.get("ml") or {})
    return out


def _job_diagnostico(job_id: str, items: list[str]) -> None:
    j = _jobs[job_id]
    try:
        from ecom_sonda import _ml_get_real
        from .ingesta_ecom_api import EcomApiClient
        cliente, ml_get = EcomApiClient(), _ml_get_real()
        for it in items:
            j["log"].append(f"Diagnosticando {it}…")
            with sesion() as db:
                j["result"].append(diagnosticar_publicacion(db, it, cliente, ml_get))
                db.rollback()
        j["status"] = "done"
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _corriendo["job"] = None


# ───────────────────────── endpoints ─────────────────────────
def _validar(item: str, sku: str, variacion: str) -> tuple[str, str, str]:
    item, sku, variacion = (item or "").strip().upper(), (sku or "").strip(), (variacion or "").strip()
    if not _MLA.match(item):
        raise HTTPException(422, "El ID de publicación tiene que ser un MLA (ej. MLA1234567890).")
    if not sku:
        raise HTTPException(422, "Falta el SKU.")
    return item, sku, variacion


@router.get("/mapeo")
def ep_listar() -> dict:
    from .costos_ecom import leer_snapshot
    f = leer_snapshot(sesion)
    cat = f[0] if f else None
    with sesion() as db:
        filas = db.query(PublicacionSku).order_by(PublicacionSku.item_ml).all()
        out = []
        for m in filas:
            c = clasificar_sku(m.sku, cat) if cat else None
            out.append({"id": m.id, "item_ml": m.item_ml, "variacion_id": m.variacion_id, "sku": m.sku, "nota": m.nota, "costo_usd": float(c["costo"]) if c and c["costo"] is not None else None,
                        "aviso": None if (c and c["costo"] is not None) else (c["motivo"] if c else "no hay foto del catálogo de costos"), "actualizado": m.actualizado.isoformat() if m.actualizado else None})
    return {"mapeo": out}


@router.put("/mapeo")
def ep_guardar(payload: dict) -> dict:
    """Crea o actualiza «publicación (+variante) → SKU». No escribe en el Sheet ni toca ventas: la corrección de costo 0 y la ingesta lo leen."""
    item, sku, variacion = _validar(payload.get("item_ml"), payload.get("sku"), payload.get("variacion_id"))
    from .costos_ecom import leer_snapshot
    f = leer_snapshot(sesion)
    c = clasificar_sku(sku, f[0]) if f else None
    with sesion() as db:
        m = db.query(PublicacionSku).filter_by(item_ml=item, variacion_id=variacion).first()
        if m is None:
            m = PublicacionSku(item_ml=item, variacion_id=variacion, creado=_ahora())
            db.add(m)
        m.sku, m.nota, m.actualizado = sku, (str(payload.get("nota") or "")[:300] or None), _ahora()
        db.flush()
        rid = m.id
    return {"id": rid, "item_ml": item, "sku": sku, "costo_usd": float(c["costo"]) if c and c["costo"] is not None else None,
            "aviso": None if (c and c["costo"] is not None) else ("el SKU no tiene costo > 0 en el catálogo de Ecom: no corrige nada hasta que lo tenga (" + c["motivo"] + ")" if c else "no hay foto del catálogo de costos")}


def cargar_costo_manual(db: Session) -> dict[str, tuple[Decimal, str]]:
    """{numero_orden: (costo total en USD, nota)} de los costos cargados a mano por orden (`costo_manual_orden`). La corrección de costo 0 los usa con prioridad sobre toda otra regla."""
    return {m.numero_orden: (Decimal(m.costo_usd), m.nota or "") for m in db.query(CostoManualOrden).all()}


@router.get("/costo-manual")
def ep_costo_manual_listar() -> dict:
    """Costos cargados a mano por orden, y qué tiene hoy esa orden en el ERP (costo guardado). Solo lectura."""
    with sesion() as db:
        out = []
        for m in db.query(CostoManualOrden).order_by(CostoManualOrden.numero_orden).all():
            vs = db.query(VentaEcom).filter(VentaEcom.numero_orden == m.numero_orden).all()
            out.append({"numero_orden": m.numero_orden, "costo_usd": float(m.costo_usd), "nota": m.nota, "creado": m.creado.isoformat() if m.creado else None, "en_erp": bool(vs),
                        "costo_en_erp": float(sum((v.costo_sin_iva or 0) for v in vs)) if vs else None, "excluida": bool(vs) and all(v.excluido for v in vs)})
    return {"costos": out}


@router.put("/costo-manual")
def ep_costo_manual_guardar(payload: dict) -> dict:
    """Crea o actualiza el costo manual de UNA orden (`{"numero_orden", "costo_usd", "nota"}`, total de la orden en USD). No toca ventas ni el Sheet: se aplica con Simular y Aplicar de «Costo 0»."""
    from .rechequeo_ecom import norm_orden
    n = norm_orden(payload.get("numero_orden"))
    try:
        costo = Decimal(str(payload.get("costo_usd")).replace(",", "."))
    except Exception:  # noqa: BLE001
        raise HTTPException(422, "costo_usd: un número (total de la orden en USD, p. ej. 32.55).")
    if not n or costo <= 0:
        raise HTTPException(422, "Hace falta el número de orden y un costo mayor que 0.")
    with sesion() as db:
        m = db.query(CostoManualOrden).filter_by(numero_orden=n).first()
        if m is None:
            m = CostoManualOrden(numero_orden=n, creado=_ahora())
            db.add(m)
        m.costo_usd, m.nota = costo, (str(payload.get("nota") or "")[:300] or None)
        existe = db.query(VentaEcom).filter(VentaEcom.numero_orden == n).count()
    return {"numero_orden": n, "costo_usd": float(costo), "aviso": None if existe else "esa orden no está en el ERP: el costo queda guardado pero no corrige nada hasta que entre"}


@router.delete("/costo-manual/{numero_orden}")
def ep_costo_manual_borrar(numero_orden: str) -> dict:
    with sesion() as db:
        m = db.query(CostoManualOrden).filter_by(numero_orden=numero_orden.strip()).first()
        if m is None:
            raise HTTPException(404, "Esa orden no tiene costo manual.")
        db.delete(m)
    return {"borrado": numero_orden}


@router.delete("/mapeo/{mapeo_id}")
def ep_borrar(mapeo_id: str) -> dict:
    with sesion() as db:
        m = db.get(PublicacionSku, mapeo_id)
        if m is None:
            raise HTTPException(404, "No existe ese mapeo.")
        db.delete(m)
    return {"borrado": mapeo_id}


@router.post("/diagnostico")
def ep_diagnostico(payload: dict) -> dict:
    """Solo lectura sobre Ecom y ML (una orden por publicación). Devuelve `job_id`; el resultado en `GET /diagnostico/{job_id}`."""
    items = [str(x).strip().upper() for x in (payload.get("items") or []) if str(x).strip()][:12]
    if not items or any(_MLA.match(i) is None for i in items):
        raise HTTPException(422, "Pasá hasta 12 IDs de publicación (MLA…).")
    if _corriendo["job"]:
        return {"job_id": _corriendo["job"]}
    job_id = f"ccp_{int(time.time() * 1000)}"
    _jobs[job_id] = {"status": "running", "log": [], "result": []}
    _corriendo["job"] = job_id
    threading.Thread(target=_job_diagnostico, args=(job_id, items), daemon=True).start()
    return {"job_id": job_id}


@router.get("/diagnostico/{job_id}")
def ep_diagnostico_estado(job_id: str) -> dict:
    return _jobs.get(job_id) or {"status": "not_found"}
