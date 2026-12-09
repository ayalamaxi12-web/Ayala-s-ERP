"""Lógica de «Limpieza ML» (fase 1). Todo sale del último análisis de Reestructura ML (`analisis_filas.json`, copiado a `lm_publicacion` para filtrar y paginar en SQL); no pide nada a ML ni a Ecom.

Estados de una decisión: propuesta → decidida → (fase 2) ejecutada. Se puede deshacer mientras no esté ejecutada. Cada cambio queda en `lm_decision_hist`.
Reglas de seguridad (se validan ACÁ, no solo en pantalla): eliminar algo con ventas en los últimos 90 días exige una confirmación aparte; eliminar lo que deja al SKU sin ninguna publicación
activa exige otra; el margen faltante es NULL («sin dato»), nunca 0."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import and_, delete, func, or_, select

from rentabilidad.models import LmDecision, LmDecisionHist, LmPublicacion, RmlCorrida

RESPONSABLES = ("Natalia", "Maca", "Maxi Inglese", "Maxx")
ADMINS_MODO_ABIERTO = ("Maxx",)      # mientras el ERP no tiene usuarios: quién puede deshacer lo de otros (con login manda el rol admin)
COLAS = ("eliminar", "sectorizacion", "duplicado", "catalogo", "manual")
COLAS_ACTIVAS = ("eliminar",)       # etapa A: solo la cola 1
ACCIONES_ELIMINAR = ("eliminar", "mantener")
ESTADOS_ML_ACTIVA = ("active",)
COLUMNAS_NUEVAS = ("ventas_monto_365", "edad_dias", "forma_venta", "categoria_id")


class ErrorLimpieza(Exception):
    """Error de uso (se muestra tal cual). `codigo` y `detalle` permiten a la pantalla pedir la confirmación que falta."""

    def __init__(self, msg: str, codigo: str = "", detalle=None, status: int = 409):
        super().__init__(msg)
        self.codigo, self.detalle, self.status = codigo, detalle, status


def _ahora() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _num(x):
    return None if x is None else float(x)


def _dec(x, nd=2):
    if x is None or x == "":
        return None
    try:
        return Decimal(str(round(float(x), nd)))
    except (TypeError, ValueError):
        return None


# ── sincronización con el análisis ─────────────────────────────────────────────────────────────────────────────
def _ultima_corrida(db) -> RmlCorrida | None:
    return db.execute(select(RmlCorrida).order_by(RmlCorrida.creado.desc()).limit(1)).scalar()


def sincronizar(sesion_fn, usuario: str) -> dict:
    """Copia el último análisis a `lm_publicacion` (la reemplaza entera) y crea las propuestas de la cola «eliminar» que falten. Conserva todas las decisiones ya tomadas."""
    from reestructura_ml.db_almacen import AlmacenDB
    with sesion_fn() as db:
        c = _ultima_corrida(db)
        if c is None:
            raise ErrorLimpieza("Todavía no hay una extracción de Reestructura ML.")
        cid = c.id
    filas = AlmacenDB(sesion_fn, cid).leer_json("analisis_filas.json")
    if not filas:
        raise ErrorLimpieza("La última corrida no tiene análisis: corré «Analizar» en Reestructura ML primero.")
    if any(k not in filas[0] for k in COLUMNAS_NUEVAS):
        raise ErrorLimpieza("El análisis guardado es anterior a «Limpieza ML» (le faltan columnas): volvé a correr «Analizar» en Reestructura ML y sincronizá de nuevo. No se pide nada a ML ni a Ecom.", "analisis_viejo")
    ahora = _ahora()
    nuevas = []
    for f in filas:
        skn = f.get("skus_norm") or []
        nuevas.append(LmPublicacion(
            item_id=str(f["id"]), corrida_id=cid, cuenta=f.get("cuenta_codigo") or "", sku_key=(skn[0] if skn else "")[:80], sku=(f.get("sku") or "")[:200],
            titulo=(f.get("titulo") or "")[:300], categoria_id=(f.get("categoria_id") or "")[:24], categoria=(f.get("categoria") or "")[:200], estado_ml=(f.get("estado_ml") or "")[:16],
            precio=_dec(f.get("precio")), stock=int(f.get("stock") or 0), forma_venta=(f.get("forma_venta") or "")[:80], es_full=bool(f.get("es_full")),
            clase=(f.get("clase") or "")[:20], decision=(f.get("decision") or "")[:24], motivo=f.get("motivo") or "", ventas_90=int(f.get("ventas_90") or 0),
            ventas_365=int(f.get("ventas_365") or 0), ventas_monto_365=_dec(f.get("ventas_monto_365")), visitas_365=f.get("visitas_365"), edad_dias=f.get("edad_dias"),
            margen_pct=_dec(f.get("margen_pct"), 6), margen_monto=_dec(f.get("margen_monto")), estado_match=(f.get("estado_match") or "")[:24],
            catalogo_estado=(f.get("catalogo_estado") or "")[:32], catalogo_actual=(f.get("catalogo_actual") or "")[:32], catalogo_destino=(f.get("catalogo_destino") or "")[:32],
            catalogo_motivo=f.get("catalogo_motivo") or "", gtin=(f.get("gtin") or "")[:32], pack_qty=f.get("pack_qty"), permalink=(f.get("permalink") or "")[:300],
            datos_incompletos=f.get("datos_incompletos") or "",
            extra=json.dumps({k: f.get(k) for k in ("skus_norm", "fuente_sku", "variantes_sin_resolver", "sku_en_ambas", "kit")}, ensure_ascii=False, default=str)))
    prop_ids = {p.item_id for p in nuevas if p.decision == "eliminar"}
    with sesion_fn() as db:
        db.execute(delete(LmPublicacion))
        db.add_all(nuevas)
        db.flush()
        existentes = {d.clave: d for d in db.execute(select(LmDecision).where(LmDecision.cola == "eliminar")).scalars()}
        creadas = retiradas = 0
        for p in nuevas:
            if p.item_id in prop_ids and p.item_id not in existentes:
                d = LmDecision(cola="eliminar", clave=p.item_id, sku_key=p.sku_key, propuesta=json.dumps({"decision": "eliminar", "motivo": p.motivo}, ensure_ascii=False),
                               estado="propuesta", creado=ahora, actualizado=ahora)
                db.add(d)
                db.flush()
                db.add(LmDecisionHist(decision_id=d.id, cola="eliminar", clave=p.item_id, accion="propone", usuario=usuario, en=ahora, despues="propuesta"))
                creadas += 1
        for clave, d in existentes.items():
            if clave not in prop_ids and d.estado == "propuesta":                    # ya no se propone eliminar y nadie la decidió: se retira
                db.execute(delete(LmDecision).where(LmDecision.id == d.id))
                retiradas += 1
    return {"corrida": cid, "publicaciones": len(nuevas), "propuestas_eliminar": len(prop_ids), "creadas": creadas, "retiradas": retiradas}


# ── resumen (pestañas con contador y barra de avance) ───────────────────────────────────────────────────────────
def resumen(sesion_fn, quien: str = "") -> dict:
    with sesion_fn() as db:
        pubs = db.execute(select(func.count()).select_from(LmPublicacion)).scalar() or 0
        corrida = db.execute(select(LmPublicacion.corrida_id).limit(1)).scalar()
        colas = {}
        for cola in COLAS:
            if cola not in COLAS_ACTIVAS:
                colas[cola] = {"activa": False, "total": 0, "decididas": 0, "pendientes": 0, "mis_pendientes": 0}
                continue
            q = select(LmDecision.estado, func.count()).where(LmDecision.cola == cola).group_by(LmDecision.estado)
            por = dict(db.execute(q).all())
            total = sum(por.values())
            dec = por.get("decidida", 0) + por.get("ejecutada", 0)
            mis = 0
            if quien:
                mis = db.execute(select(func.count()).select_from(LmDecision).where(LmDecision.cola == cola, LmDecision.estado == "propuesta", LmDecision.responsable == quien)).scalar() or 0
            colas[cola] = {"activa": True, "total": total, "decididas": dec, "pendientes": total - dec, "mis_pendientes": mis}
    return {"sincronizado": bool(pubs), "publicaciones": pubs, "corrida": corrida, "colas": colas, "responsables": list(RESPONSABLES)}


# ── cola 1: eliminar seguras ────────────────────────────────────────────────────────────────────────────────────
ORDENES = {"edad": LmPublicacion.edad_dias.desc(), "visitas": LmPublicacion.visitas_365.desc(), "titulo": LmPublicacion.titulo.asc(), "categoria": LmPublicacion.categoria.asc(),
           "ventas": LmPublicacion.ventas_365.desc()}


def _filtros_eliminar(f: dict, quien: str = ""):
    c = [LmDecision.cola == "eliminar"]
    est = f.get("estado") or "pendientes"
    if est == "pendientes":
        c.append(LmDecision.estado == "propuesta")
    elif est == "decididas":
        c.append(LmDecision.estado.in_(("decidida", "ejecutada")))
    if f.get("cuenta") in ("IT", "MT"):
        c.append(LmPublicacion.cuenta == f["cuenta"])
    if f.get("categoria_id"):
        c.append(LmPublicacion.categoria_id == f["categoria_id"])
    if f.get("estado_ml"):
        c.append(LmPublicacion.estado_ml == f["estado_ml"])
    if f.get("pausadas_sin_stock"):
        c.append(and_(LmPublicacion.estado_ml == "paused", LmPublicacion.stock == 0))
    if f.get("visitas_min") not in (None, ""):
        c.append(LmPublicacion.visitas_365 >= int(f["visitas_min"]))
    if f.get("visitas_max") not in (None, ""):
        c.append(LmPublicacion.visitas_365 <= int(f["visitas_max"]))
    if f.get("edad_min") not in (None, ""):
        c.append(LmPublicacion.edad_dias >= int(f["edad_min"]))
    r = f.get("responsable")
    if r == "sin":
        c.append(LmDecision.responsable == "")
    elif r:
        c.append(LmDecision.responsable == r)
    if f.get("mis") and quien:
        c.append(LmDecision.responsable == quien)
    t = (f.get("q") or "").strip().lower()
    if t:
        like = f"%{t}%"
        c.append(or_(func.lower(LmPublicacion.item_id).like(like), func.lower(LmPublicacion.sku).like(like), func.lower(LmPublicacion.titulo).like(like)))
    return c


def _base_eliminar(f: dict, quien: str):
    return select(LmDecision, LmPublicacion).join(LmPublicacion, LmPublicacion.item_id == LmDecision.clave).where(*_filtros_eliminar(f, quien))


def _fila_eliminar(d: LmDecision, p: LmPublicacion, activas: dict) -> dict:
    return {
        "item_id": p.item_id, "titulo": p.titulo, "sku": p.sku, "sku_key": p.sku_key, "cuenta": p.cuenta, "categoria": p.categoria, "categoria_id": p.categoria_id, "estado_ml": p.estado_ml,
        "stock": p.stock, "forma_venta": p.forma_venta, "ventas_90": p.ventas_90, "ventas_365": p.ventas_365, "visitas_365": p.visitas_365, "edad_dias": p.edad_dias,
        "precio": _num(p.precio), "margen_pct": _num(p.margen_pct), "margen_monto": _num(p.margen_monto), "permalink": p.permalink, "motivo": p.motivo,
        "es_unica_activa": bool(p.sku_key) and p.estado_ml in ESTADOS_ML_ACTIVA and activas.get(p.sku_key, 0) <= 1,
        "estado": d.estado, "decision": d.decision, "responsable": d.responsable, "decidido_por": d.decidido_por, "decidido_en": d.decidido_en.isoformat() if d.decidido_en else None, "nota": d.nota,
    }


def _activas_por_sku(db, skus) -> dict:
    skus = [s for s in set(skus) if s]
    if not skus:
        return {}
    q = select(LmPublicacion.sku_key, func.count()).where(LmPublicacion.sku_key.in_(skus), LmPublicacion.estado_ml.in_(ESTADOS_ML_ACTIVA)).group_by(LmPublicacion.sku_key)
    return dict(db.execute(q).all())


def cola_eliminar(sesion_fn, filtros: dict, quien: str = "", pagina: int = 1, por_pagina: int = 50) -> dict:
    por_pagina = max(1, min(int(por_pagina or 50), 200))
    pagina = max(1, int(pagina or 1))
    orden = ORDENES.get(filtros.get("orden") or "edad", ORDENES["edad"])
    with sesion_fn() as db:
        base = _base_eliminar(filtros, quien)
        total = db.execute(select(func.count()).select_from(base.subquery())).scalar() or 0
        rows = db.execute(base.order_by(orden, LmPublicacion.item_id).limit(por_pagina).offset((pagina - 1) * por_pagina)).all()
        activas = _activas_por_sku(db, [p.sku_key for _d, p in rows])
        filas = [_fila_eliminar(d, p, activas) for d, p in rows]
        por_cuenta = dict(db.execute(select(LmPublicacion.cuenta, func.count()).select_from(LmDecision).join(LmPublicacion, LmPublicacion.item_id == LmDecision.clave)
                                     .where(*_filtros_eliminar(filtros, quien)).group_by(LmPublicacion.cuenta)).all())
    return {"total": total, "pagina": pagina, "por_pagina": por_pagina, "paginas": max(1, -(-total // por_pagina)), "filas": filas, "por_cuenta": por_cuenta}


def categorias_eliminar(sesion_fn) -> list[dict]:
    """Categorías que tienen propuestas de eliminar (para el selector de filtros), con cuántas."""
    with sesion_fn() as db:
        q = (select(LmPublicacion.categoria_id, LmPublicacion.categoria, func.count()).join(LmDecision, LmDecision.clave == LmPublicacion.item_id)
             .where(LmDecision.cola == "eliminar").group_by(LmPublicacion.categoria_id, LmPublicacion.categoria).order_by(func.count().desc()))
        return [{"id": i, "nombre": n or i, "n": c} for i, n, c in db.execute(q).all()]


def _ids_objetivo(db, ids, filtros, quien: str, tope: int = 5000) -> list[str]:
    """Las publicaciones sobre las que se actúa: la lista elegida, o TODO lo que cumple los filtros (selección «todo lo filtrado»)."""
    if ids:
        return [str(i) for i in ids][:tope]
    if filtros is None:                                  # sin ids ni filtros = no se eligió nada (nunca «todo»)
        return []
    base = _base_eliminar(filtros, quien)
    return [p.item_id for _d, p in db.execute(base.limit(tope + 1)).all()][:tope]


def _riesgos(db, ids: list[str]) -> dict:
    """Qué publicaciones de la selección vendieron en 90 días y cuáles dejarían a su SKU sin ninguna publicación activa (contando lo ya decidido a eliminar)."""
    pubs = {p.item_id: p for p in db.execute(select(LmPublicacion).where(LmPublicacion.item_id.in_(ids))).scalars()} if ids else {}
    skus = {p.sku_key for p in pubs.values() if p.sku_key}
    activas = _activas_por_sku(db, skus)
    ya = {}
    if skus:
        q = (select(LmPublicacion.sku_key, func.count()).join(LmDecision, LmDecision.clave == LmPublicacion.item_id)
             .where(LmDecision.cola == "eliminar", LmDecision.estado.in_(("decidida", "ejecutada")), LmDecision.decision == "eliminar",
                    LmPublicacion.sku_key.in_(skus), LmPublicacion.estado_ml.in_(ESTADOS_ML_ACTIVA), LmPublicacion.item_id.notin_(ids)).group_by(LmPublicacion.sku_key))
        ya = dict(db.execute(q).all())
    nuevas = {}
    for p in pubs.values():
        if p.sku_key and p.estado_ml in ESTADOS_ML_ACTIVA:
            nuevas[p.sku_key] = nuevas.get(p.sku_key, 0) + 1
    ventas90 = [{"item_id": p.item_id, "titulo": p.titulo, "ventas_90": p.ventas_90} for p in pubs.values() if p.ventas_90 > 0]
    sin_activas = [{"item_id": p.item_id, "titulo": p.titulo, "sku": p.sku} for p in pubs.values()
                   if p.sku_key and p.estado_ml in ESTADOS_ML_ACTIVA and activas.get(p.sku_key, 0) - ya.get(p.sku_key, 0) - nuevas.get(p.sku_key, 0) <= 0]
    por_cuenta = {}
    for p in pubs.values():
        por_cuenta[p.cuenta] = por_cuenta.get(p.cuenta, 0) + 1
    return {"pubs": pubs, "ventas_90": ventas90, "sin_activas": sin_activas, "por_cuenta": por_cuenta}


def previsualizar(sesion_fn, ids, filtros, quien: str, accion: str = "eliminar") -> dict:
    """Resumen para mostrar ANTES de confirmar: cuántas, de qué cuenta, y los avisos que piden confirmación aparte."""
    if accion not in ACCIONES_ELIMINAR:
        raise ErrorLimpieza("Acción desconocida.", status=400)
    with sesion_fn() as db:
        objetivo = _ids_objetivo(db, ids, filtros, quien)
        r = _riesgos(db, objetivo)
        dec = {d.clave: d for d in db.execute(select(LmDecision).where(LmDecision.cola == "eliminar", LmDecision.clave.in_(objetivo))).scalars()} if objetivo else {}
        ya = sum(1 for d in dec.values() if d.estado != "propuesta")
    return {"accion": accion, "total": len(objetivo), "ya_decididas": ya, "por_cuenta": r["por_cuenta"],
            "ventas_90": r["ventas_90"] if accion == "eliminar" else [], "sin_activas": r["sin_activas"] if accion == "eliminar" else []}


# ── decidir / deshacer / asignar ───────────────────────────────────────────────────────────────────────────────
def decidir(sesion_fn, ids, filtros, quien: str, accion: str, confirmo_ventas_90: bool = False, confirmo_unica_activa: bool = False, nota: str = "", esperado: int | None = None) -> dict:
    if accion not in ACCIONES_ELIMINAR:
        raise ErrorLimpieza("Acción desconocida.", status=400)
    ahora = _ahora()
    with sesion_fn() as db:
        objetivo = _ids_objetivo(db, ids, filtros, quien)
        if not objetivo:
            raise ErrorLimpieza("No hay publicaciones para decidir.", status=400)
        if esperado is not None and esperado != len(objetivo):
            raise ErrorLimpieza(f"La selección cambió ({esperado} → {len(objetivo)}): revisá el resumen de nuevo.", "seleccion_cambio")
        r = _riesgos(db, objetivo)
        if accion == "eliminar":
            if r["ventas_90"] and not confirmo_ventas_90:
                raise ErrorLimpieza(f"{len(r['ventas_90'])} publicación(es) vendieron en los últimos 90 días: hace falta confirmarlo aparte.", "ventas_90", r["ventas_90"][:50])
            if r["sin_activas"] and not confirmo_unica_activa:
                raise ErrorLimpieza(f"{len(r['sin_activas'])} publicación(es) son la ÚNICA activa de su SKU (el SKU quedaría sin publicación activa): hace falta confirmarlo.", "unica_activa", r["sin_activas"][:50])
        decs = {d.clave: d for d in db.execute(select(LmDecision).where(LmDecision.cola == "eliminar", LmDecision.clave.in_(objetivo))).scalars()}
        hechas = omitidas = 0
        for k in objetivo:
            d = decs.get(k)
            if d is None or d.estado != "propuesta":
                omitidas += 1                                                  # ya decidida (hay que deshacer primero) o ejecutada, o no es propuesta de esta cola
                continue
            antes = d.estado
            d.decision, d.estado, d.decidido_por, d.decidido_en, d.nota, d.actualizado = accion, "decidida", quien, ahora, (nota or "")[:300], ahora
            d.confirmo_ventas_90 = bool(accion == "eliminar" and confirmo_ventas_90 and any(x["item_id"] == k for x in r["ventas_90"]))
            d.confirmo_unica_activa = bool(accion == "eliminar" and confirmo_unica_activa and any(x["item_id"] == k for x in r["sin_activas"]))
            db.add(LmDecisionHist(decision_id=d.id, cola="eliminar", clave=k, accion="decide", usuario=quien, en=ahora, antes=antes, despues=f"decidida:{accion}", nota=(nota or "")[:300]))
            hechas += 1
    return {"decididas": hechas, "omitidas": omitidas}


def deshacer(sesion_fn, ids, filtros, quien: str, es_admin: bool) -> dict:
    ahora = _ahora()
    with sesion_fn() as db:
        objetivo = _ids_objetivo(db, ids, None if filtros is None else {**filtros, "estado": "decididas"}, quien)
        hechas = ajenas = ejecutadas = 0
        for d in db.execute(select(LmDecision).where(LmDecision.cola == "eliminar", LmDecision.clave.in_(objetivo))).scalars():
            if d.estado == "ejecutada":
                ejecutadas += 1
                continue
            if d.estado != "decidida":
                continue
            if d.decidido_por != quien and not es_admin:
                ajenas += 1
                continue
            antes = f"decidida:{d.decision} por {d.decidido_por}"
            d.estado, d.decision, d.decidido_por, d.decidido_en, d.confirmo_ventas_90, d.confirmo_unica_activa, d.actualizado = "propuesta", "", "", None, False, False, ahora
            db.add(LmDecisionHist(decision_id=d.id, cola="eliminar", clave=d.clave, accion="deshace", usuario=quien, en=ahora, antes=antes, despues="propuesta"))
            hechas += 1
    return {"deshechas": hechas, "ajenas_omitidas": ajenas, "ejecutadas_omitidas": ejecutadas}


def asignar(sesion_fn, ids, filtros, quien: str, responsable: str) -> dict:
    if responsable and responsable not in RESPONSABLES:
        raise ErrorLimpieza("Responsable desconocido.", status=400)
    ahora = _ahora()
    with sesion_fn() as db:
        objetivo = _ids_objetivo(db, ids, filtros, quien)
        n = 0
        for d in db.execute(select(LmDecision).where(LmDecision.cola == "eliminar", LmDecision.clave.in_(objetivo))).scalars():
            if d.estado == "ejecutada" or d.responsable == responsable:
                continue
            db.add(LmDecisionHist(decision_id=d.id, cola="eliminar", clave=d.clave, accion="asigna", usuario=quien, en=ahora, antes=d.responsable, despues=responsable))
            d.responsable, d.actualizado = responsable, ahora
            n += 1
    return {"asignadas": n}


def historial(sesion_fn, item_id: str) -> list[dict]:
    with sesion_fn() as db:
        q = select(LmDecisionHist).where(LmDecisionHist.cola == "eliminar", LmDecisionHist.clave == item_id).order_by(LmDecisionHist.id.desc()).limit(100)
        return [{"accion": h.accion, "usuario": h.usuario, "en": h.en.isoformat() if h.en else None, "antes": h.antes, "despues": h.despues, "nota": h.nota} for h in db.execute(q).scalars()]


# ── exportar decisiones aprobadas ──────────────────────────────────────────────────────────────────────────────
def filas_exportar(sesion_fn) -> list[dict]:
    with sesion_fn() as db:
        activas = _activas_por_sku(db, [k for (k,) in db.execute(select(LmPublicacion.sku_key).distinct()).all()])
        q = select(LmDecision, LmPublicacion).join(LmPublicacion, LmPublicacion.item_id == LmDecision.clave).where(LmDecision.cola == "eliminar", LmDecision.estado.in_(("decidida", "ejecutada"))).order_by(LmDecision.decidido_en)
        out = []
        for d, p in db.execute(q).all():
            f = _fila_eliminar(d, p, activas)
            f["avisos"] = "; ".join(x for x in (("vendió en 90 días (confirmado aparte)" if p.ventas_90 > 0 else ""), ("única activa del SKU (confirmado)" if d.confirmo_unica_activa else "")) if x)
            f["cola"] = d.cola
            out.append(f)
        return out
