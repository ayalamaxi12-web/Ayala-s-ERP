"""Cruce de las publicaciones «sin permiso» (403 al leer `/items`) con lo ya extraído por Reestructura ML. SOLO LECTURA, solo admin: no pide nada a ML, lee la base (`rml_publicacion`).

`GET /ml-consulta/sin-permiso?ids=MLA1,MLA2` (sin `ids`: las que este servicio recuerda haber visto con 403, ver `ml_full._SIN_PERMISO`). Por cada una: cuenta dueña (la que la bajó
Reestructura ML con su propio token), SKU, estado (activa/pausada/otro + sub-estado), etiquetas de ML, si es de catálogo, si ML la rechazó también al extraer, y los motivos posibles.
Cada dato va rotulado: CONFIRMADO (sale de lo que ML devolvió y quedó guardado) o SUPUESTO (explicación probable, no verificada contra ML)."""
from __future__ import annotations

import json
import re
import time

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

import ml_full
from ml_auth import SELLERS

router = APIRouter(prefix="/ml-consulta", tags=["ml-consulta"])

ESTADOS = {"active": "activa", "paused": "pausada", "closed": "cerrada", "under_review": "en revisión", "inactive": "inactiva", "payment_required": "pago pendiente"}
# Etiquetas (`tags`) de ML que suelen acompañar a una publicación frenada o moderada. Es una lista de pistas, no una regla de ML.
ETIQUETAS_PISTA = ("moderation_penalty", "incomplete_technical_specs", "poor_quality_thumbnail", "poor_quality_picture", "forbidden", "banned", "under_infractions", "pause_by_moderation", "dragged_bids_visits")
SUBESTADOS_PISTA = ("banned", "forbidden", "moderation", "infractions", "under_review", "suspended", "freeze", "deleted", "expired")
_MLA = re.compile(r"^[A-Z]{3}\d{6,}$")


def _fila(item_id: str, rml: dict | None, rechazada: dict | None) -> dict:
    out = {"item_id": item_id, "en_reestructura": rml is not None}
    motivos: list[dict] = []
    if rml is None:
        out.update(cuenta_duena=None, sku=None, estado=None, sub_estado=None, etiquetas=[], catalogo=None)
        motivos.append({"dato": "SUPUESTO", "texto": "No está en lo extraído de IT ni MT: puede ser de otro vendedor, estar borrada o cerrada hace tiempo, o no haberse bajado todavía."})
    else:
        d, cuenta = rml["datos"], rml["cuenta"]
        st, sub = d.get("status"), d.get("sub_status") or []
        tags = [t for t in (d.get("tags") or [])]
        out.update(cuenta_duena=cuenta, sku=d.get("seller_custom_field"), estado=ESTADOS.get(st, st or "sin dato"), sub_estado=sub, etiquetas=tags,
                   catalogo=bool(d.get("catalog_listing")), titulo=d.get("title"), listing_type=d.get("listing_type_id"), stock=d.get("available_quantity"),
                   ultima_modificacion=d.get("last_updated"), permalink=d.get("permalink"))
        motivos.append({"dato": "CONFIRMADO", "texto": f"Es de la cuenta {cuenta}: Reestructura ML la leyó con el token de {cuenta}."})
        primera = next(iter(SELLERS))
        if cuenta != primera:
            motivos.append({"dato": "SUPUESTO", "texto": f"Campañas ML y otras pantallas leían primero con el token de {primera}: una publicación de {cuenta} leída con el token de otra cuenta puede dar 403. "
                                                          f"Se reintenta con el token de {cuenta}."})
        if st and st != "active":
            motivos.append({"dato": "SUPUESTO", "texto": f"Está {ESTADOS.get(st, st)}: ML puede restringir la lectura de publicaciones no activas." + (f" Sub-estado: {', '.join(sub)}." if sub else "")})
        pistas = [t for t in tags if t in ETIQUETAS_PISTA] + [s for s in sub if any(p in str(s) for p in SUBESTADOS_PISTA)]
        if pistas:
            motivos.append({"dato": "SUPUESTO", "texto": "ML la marca con " + ", ".join(sorted(set(pistas))) + ": suele indicar moderación o infracción, que puede bloquear la lectura."})
        if d.get("catalog_listing"):
            motivos.append({"dato": "SUPUESTO", "texto": "Es de catálogo: ML trata distinto estas publicaciones y puede limitar lo que se lee por `/items`."})
    if rechazada:
        motivos.append({"dato": "CONFIRMADO", "texto": "ML también la rechazó al extraerla (" + str(rechazada.get("motivo") or rechazada.get("error") or "403/404") + ")."})
    if not motivos:
        motivos.append({"dato": "SUPUESTO", "texto": "Sin datos para explicarlo."})
    out["motivos_posibles"] = motivos
    return out


def cruzar(ids: list[str], sesion_fn=None) -> dict:
    """{filas: [...], resumen: {por_cuenta, por_estado, no_estan}}. Lee la base; nunca levanta si la base no tiene la tabla (devuelve «no está en Reestructura»)."""
    from rentabilidad import db as _db
    from rentabilidad.models import RmlCheckpoint, RmlPublicacion
    sesion_fn = sesion_fn or _db.sesion
    ids = list(dict.fromkeys(i.strip().upper() for i in ids if i and i.strip()))
    rml: dict[str, dict] = {}
    rech: dict[str, dict] = {}
    try:
        with sesion_fn() as db:
            for i in range(0, len(ids), 500):
                for r in db.execute(select(RmlPublicacion).where(RmlPublicacion.item_id.in_(ids[i:i + 500]))).scalars():
                    rml[r.item_id] = {"cuenta": r.cuenta, "datos": json.loads(r.datos or "{}")}
            for r in db.execute(select(RmlCheckpoint.nombre, RmlCheckpoint.datos).where(RmlCheckpoint.nombre.like("items_rechazados_%")).order_by(RmlCheckpoint.id)).all():
                try:
                    for k, v in (json.loads(r[1]) or {}).items():
                        if k in ids:
                            rech[k] = v if isinstance(v, dict) else {"motivo": str(v)}
                except ValueError:
                    pass
    except Exception:  # noqa: BLE001 -- sin base o sin tablas: se informa que ninguna está en Reestructura
        rml, rech = {}, {}
    filas = [_fila(i, rml.get(i), rech.get(i)) for i in ids]
    por_cuenta, por_estado = {}, {}
    for f in filas:
        por_cuenta[f["cuenta_duena"] or "sin dato"] = por_cuenta.get(f["cuenta_duena"] or "sin dato", 0) + 1
        por_estado[f["estado"] or "sin dato"] = por_estado.get(f["estado"] or "sin dato", 0) + 1
    return {"total": len(filas), "filas": filas, "resumen": {"por_cuenta": por_cuenta, "por_estado": por_estado, "no_estan_en_reestructura": sum(1 for f in filas if not f["en_reestructura"])}}


@router.get("/sin-permiso")
async def sin_permiso(request: Request, ids: str | None = None):
    import ml_consulta
    from fastapi.concurrency import run_in_threadpool
    ml_consulta._admin(request)
    if ids:
        lista = [i for i in re.split(r"[\s,;]+", ids) if i]
        if any(not _MLA.match(i.upper()) for i in lista):
            raise HTTPException(status_code=422, detail="ids: publicaciones tipo MLA123456789 separadas por coma.")
        origen = "ids pedidos"
    else:
        ahora = time.time()
        lista = sorted(i for i, t in ml_full._SIN_PERMISO.items() if ahora - t < ml_full.TTL_SIN_PERMISO_SEG * 4)
        origen = "las que este servicio vio con 403 desde que arrancó"
    r = await run_in_threadpool(cruzar, lista)
    return {**r, "origen": origen}
