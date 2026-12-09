"""Corridas de extracción de «Reestructura ML» dentro del ERP: tarea en segundo plano, progreso consultable y reanudación automática. SOLO LECTURA sobre ML.

Dueño y latido: la corrida `en_curso` tiene un `dueno` (esta instancia) y un `heartbeat` que el hilo renueva mientras trabaja. Si Railway reinicia el servicio, el hilo muere,
el latido se vence (`VENCE_SEG`) y el vigilante de la instancia nueva toma la corrida con un UPDATE condicional (compare-and-swap): dos instancias a la vez nunca la avanzan juntas,
y una que pierde la corrida se corta sola en su siguiente pedido (`Interrumpida`). Lo ya bajado está en la base, así que se retoma sin repetir.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import UTC, date, datetime
from typing import Callable

from sqlalchemy import func, select, update

from rentabilidad.models import RmlCheckpoint, RmlCorrida, RmlFallo, RmlPublicacion

from . import pendientes as PEND
from .db_almacen import AlmacenDB
from .extraer import BORDES_VISITAS, ENFRIAMIENTO_429_SEG, ESTADOS_DEFECTO, PAUSA_EXTRACCION_SEG, Extractor, Interrumpida

INSTANCIA = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
VENCE_SEG = 120          # un latido más viejo que esto = el hilo que corría la corrida murió
LATIDO_SEG = 15
PROGRESO_SEG = 2
VIGILA_SEG = 60
PASOS_DEFECTO = ("items", "ventas", "visitas", "vinculos", "categorias", "catalogo", "reputacion", "tc", "ecom")
CUENTAS_DEFECTO = ("IT", "MT")
ESTADOS_FINALES = ("completa", "parcial", "error", "cancelada")   # parcial = terminó todas las etapas pero ML no respondió algunos pedidos (datos parciales); error = se cortó (crítico)


class Ocupado(Exception):
    """Ya hay una corrida en curso."""


class NoEncontrada(Exception):
    pass


def _ahora() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _sf():
    from rentabilidad import db
    return db.sesion


def vista(c: RmlCorrida, cant_pub: dict | None = None, ahora: float | None = None) -> dict:
    ahora = time.time() if ahora is None else ahora
    return {"id": c.id, "estado": c.estado, "iniciado_por": c.iniciado_por, "hoy": c.hoy, "cuentas": json.loads(c.cuentas or "[]"), "pasos": json.loads(c.pasos or "[]"),
            "hechos": json.loads(c.hechos or "[]"), "etapa": c.etapa, "cuenta_actual": c.cuenta_actual, "hecho": c.hecho, "total": c.total, "detalle": c.detalle,
            "fallos": c.fallos, "error": c.error, "creado": c.creado.isoformat() if c.creado else None, "actualizado": c.actualizado.isoformat() if c.actualizado else None,
            "terminado": c.terminado.isoformat() if c.terminado else None,
            "latido_hace_seg": (int(ahora - c.heartbeat) if c.heartbeat else None) if c.estado == "en_curso" else None,
            "publicaciones": cant_pub or {}}


def estado(sesion_fn=None, corrida_id: str | None = None) -> dict:
    """La corrida pedida o la última (la que está en curso, si hay)."""
    sesion_fn = sesion_fn or _sf()
    with sesion_fn() as db:
        c = db.get(RmlCorrida, corrida_id) if corrida_id else (
            db.execute(select(RmlCorrida).where(RmlCorrida.estado == "en_curso").limit(1)).scalar()
            or db.execute(select(RmlCorrida).order_by(RmlCorrida.creado.desc()).limit(1)).scalar())
        if c is None:
            return {"corrida": None}
        pubs = dict(db.execute(select(RmlPublicacion.cuenta, func.count()).where(RmlPublicacion.corrida_id == c.id).group_by(RmlPublicacion.cuenta)).all())
        out = vista(c, pubs)
        out["fallos_detalle"] = [{"etapa": f.etapa, "cuenta": f.cuenta, "detalle": f.detalle, "error": f.error, "http_status": f.http_status, "cuerpo": f.cuerpo or "", "parametros": f.parametros or ""}
                                 for f in db.execute(select(RmlFallo).where(RmlFallo.corrida_id == c.id).order_by(RmlFallo.id.desc()).limit(50)).scalars()]
        # Fallos agrupados por tipo (etapa, cuenta, código HTTP, pedido): «cuántos de cada tipo» sin recorrer miles de filas.
        out["fallos_resumen"] = [{"etapa": e, "cuenta": cu, "http_status": h, "error": er, "parametros": pa, "cantidad": n, "ejemplo": ej or ""}
                                 for e, cu, h, er, pa, n, ej in db.execute(
                                     select(RmlFallo.etapa, RmlFallo.cuenta, RmlFallo.http_status, RmlFallo.error, RmlFallo.parametros, func.count(), func.min(RmlFallo.cuerpo))
                                     .where(RmlFallo.corrida_id == c.id).group_by(RmlFallo.etapa, RmlFallo.cuenta, RmlFallo.http_status, RmlFallo.error, RmlFallo.parametros)
                                     .order_by(func.count().desc())).all()]
        out["visitas_pedidos_por_publicacion"] = len(BORDES_VISITAS) - 1   # pedidos a ML por publicación en la etapa de visitas (un pedido por tramo)
        out["rechazos"] = _rechazos(db, c.id, json.loads(c.cuentas or "[]"))
        # Fallos de OTRAS corridas: no cuentan en los pendientes (cada corrida tiene sus propios datos); se muestran aparte para no mezclarlos con los de la actual.
        out["fallos_corridas_anteriores"] = [{"corrida": cid, "fallos": n} for cid, n in db.execute(
            select(RmlFallo.corrida_id, func.count()).where(RmlFallo.corrida_id != c.id).group_by(RmlFallo.corrida_id).order_by(func.count().desc()).limit(5)).all()]
        cuentas = json.loads(c.cuentas or "[]") or list(CUENTAS_DEFECTO)
        cid = c.id
    # Lo que quedó sin datos y qué fallos ya se resolvieron (solo lectura de la base; fuera del `with` para no anidar sesiones).
    try:
        alm = AlmacenDB(sesion_fn, cid)
        p = PEND.calcular(alm, cuentas)
        out["pendientes"] = PEND.resumen(p)
        out["fallos_estado"] = PEND.clasificar_fallos(alm.leer_jsonl("fallos.jsonl"), alm, p)
    except Exception as e:  # noqa: BLE001  — el estado básico no debe caerse porque falle este cálculo
        out["pendientes"], out["fallos_estado"] = None, {"error": f"{type(e).__name__}: {str(e)[:120]}"}
    return {"corrida": out}


def _rechazos(db, corrida_id: str, cuentas) -> list[dict]:
    """Publicaciones que ML rechazó de forma definitiva (403/404…) al bajarlas, contadas por cuenta, estado de la publicación, código y motivo."""
    from collections import Counter
    cnt: Counter = Counter()
    for cu in cuentas:
        d = db.execute(select(RmlCheckpoint.datos).where(RmlCheckpoint.corrida_id == corrida_id, RmlCheckpoint.nombre == f"items_rechazados_{cu}.json")
                       .order_by(RmlCheckpoint.id.desc()).limit(1)).scalar()
        for r in (json.loads(d) if d else {}).values():
            cnt[(cu, r.get("estado") or "?", r.get("http"), r.get("motivo") or "")] += 1
    return [{"cuenta": cu, "estado": es, "http_status": h, "motivo": m, "cantidad": n} for (cu, es, h, m), n in cnt.most_common()]


def crear(sesion_fn, usuario: str, cuentas=CUENTAS_DEFECTO, pasos=PASOS_DEFECTO, estados=ESTADOS_DEFECTO, hoy: date | None = None) -> str:
    """Registra la corrida (queda `en_curso`, sin dueño: la toma el hilo que la lance). Solo una a la vez."""
    with sesion_fn() as db:
        if db.execute(select(RmlCorrida.id).where(RmlCorrida.estado == "en_curso").limit(1)).scalar():
            raise Ocupado("Ya hay una extracción en curso: esperá a que termine (o usá «Reanudar» si quedó trabada).")
        c = RmlCorrida(estado="en_curso", creado=_ahora(), actualizado=_ahora(), iniciado_por=usuario, hoy=(hoy or date.today()).isoformat(),
                       cuentas=json.dumps(list(cuentas)), pasos=json.dumps(list(pasos)), estados=json.dumps(list(estados)), detalle="en cola")
        db.add(c)
        db.flush()
        return c.id


def reclamar(sesion_fn, corrida_id: str, ahora: float | None = None, forzar: bool = False, yo: str = INSTANCIA) -> bool:
    """Toma la corrida si no tiene dueño, es mía o su latido venció (o `forzar`). UPDATE condicional: gana una sola instancia."""
    ahora = int(time.time() if ahora is None else ahora)
    cond = [RmlCorrida.id == corrida_id, RmlCorrida.estado == "en_curso"]
    if not forzar:
        cond.append((RmlCorrida.dueno == "") | (RmlCorrida.dueno == yo) | (RmlCorrida.heartbeat < ahora - VENCE_SEG))
    with sesion_fn() as db:
        return db.execute(update(RmlCorrida).where(*cond).values(dueno=yo, heartbeat=ahora, actualizado=_ahora())).rowcount == 1


def ejecutar(sesion_fn, corrida_id: str, get_fn=None, token_fn=None, pausa: float = PAUSA_EXTRACCION_SEG, enfriamiento: float = ENFRIAMIENTO_429_SEG,
             dormir: Callable[[float], None] = time.sleep, reloj: Callable[[], float] = time.time, ecom_fn=None, tc_fn=None, yo: str = INSTANCIA, log=print, vinculos_fn=None) -> str:
    """Avanza la corrida hasta terminarla. Devuelve «completa», «error» o «interrumpida» (otra instancia la tomó / se canceló: no se toca el estado)."""
    if not reclamar(sesion_fn, corrida_id, reloj(), yo=yo):
        return "interrumpida"
    with sesion_fn() as db:
        c = db.get(RmlCorrida, corrida_id)
        cuentas, pasos, estados, hechos, hoy = json.loads(c.cuentas), json.loads(c.pasos), json.loads(c.estados), set(json.loads(c.hechos)), date.fromisoformat(c.hoy)
    ultimo = {"latido": 0.0, "progreso": 0.0}

    def _set(**campos):
        with sesion_fn() as db:
            return db.execute(update(RmlCorrida).where(RmlCorrida.id == corrida_id, RmlCorrida.estado == "en_curso", RmlCorrida.dueno == yo)
                              .values(actualizado=_ahora(), **campos)).rowcount == 1

    def control():
        t = reloj()
        if t - ultimo["latido"] >= LATIDO_SEG:
            if not _set(heartbeat=int(t)):
                raise Interrumpida()
            ultimo["latido"] = t

    def progreso(etapa, cuenta, hecho, total, detalle=""):
        t = reloj()
        if t - ultimo["progreso"] >= PROGRESO_SEG or hecho == 0:
            _set(etapa=etapa, cuenta_actual=cuenta, hecho=hecho, total=total, detalle=detalle[:200])
            ultimo["progreso"] = t

    alm = AlmacenDB(sesion_fn, corrida_id)
    ext = Extractor(alm, get_fn=get_fn, token_fn=token_fn, hoy=hoy, log=lambda t: log(f"[reestructura_ml] {t}"), tc_fn=tc_fn,
                    pausa=pausa, enfriamiento=enfriamiento, dormir=dormir, control=control, progreso=progreso, vinculos_fn=vinculos_fn)
    ext.cuentas = list(cuentas)

    incompletas: list[str] = []

    def paso(nombre: str, cuenta: str, fn):
        clave = f"{nombre}:{cuenta}"
        if nombre not in pasos or clave in hechos:
            return
        progreso(nombre, cuenta, 0, 0)
        ext.pendiente = 0
        ext._seguidos.clear()
        fn()
        if ext.pendiente:
            # ML no respondió algunos pedidos (429/503/timeout): la etapa NO se da por hecha. «Reanudar» la repite pidiendo solo lo que falta (lo ya bajado está en la base).
            incompletas.append(f"{nombre}{' ' + cuenta if cuenta else ''} ({ext.pendiente} pedidos sin respuesta)")
        elif not incompletas:
            hechos.add(clave)   # tras una etapa incompleta tampoco se marcan las siguientes: dependen de lo que falta, y repasarlas solo pide lo pendiente
        n = len(alm.leer_jsonl("fallos.jsonl"))
        if not _set(hechos=json.dumps(sorted(hechos)), fallos=n):
            raise Interrumpida()

    try:
        for c in cuentas:
            paso("items", c, lambda c=c: ext.publicaciones(c, estados))
            paso("ventas", c, lambda c=c: ext.ventas(c))
            paso("visitas", c, lambda c=c: ext.visitas(c))
            paso("vinculos", c, lambda c=c: ext.vinculos(c))
        paso("categorias", "", ext.categorias)
        paso("catalogo", "", ext.catalogo)
        paso("reputacion", "", ext.reputacion)
        paso("tc", "", ext.tc)
        paso("ecom", "", lambda: _paso_ecom(alm, ecom_fn))
    except Interrumpida:
        return "interrumpida"
    except Exception as e:  # noqa: BLE001  — nunca se pierde lo ya bajado: queda `error` y el admin puede reanudar
        _set(estado="error", error=f"{type(e).__name__}: {str(e)[:400]}", terminado=_ahora())
        return "error"
    n = len(alm.leer_jsonl("fallos.jsonl"))
    if not incompletas:
        try:
            falta = PEND.faltantes(PEND.calcular(alm, list(cuentas)), pasos)
        except Exception:  # noqa: BLE001 — si no se puede calcular, se queda con lo que ya se sabe
            falta = []
        incompletas = falta
    if incompletas:
        _set(estado="parcial", etapa="", cuenta_actual="", fallos=n, terminado=_ahora(), hecho=0, total=0,
             error="Completa con datos parciales: ML no respondió algunos pedidos (" + "; ".join(incompletas)[:300] + "). Usá «Reintentar fallos»: pide solo lo que falta.")
        return "parcial"
    _set(estado="completa", etapa="", cuenta_actual="", detalle="", fallos=n, terminado=_ahora(), hecho=0, total=0)
    return "completa"


def _paso_ecom(alm: AlmacenDB, ecom_fn=None) -> None:
    """Costos (USD) e IVA por SKU con la integración que el ERP ya tiene con Ecom (foto en la base), sin bajar nada de nuevo ni usar CSV."""
    try:
        if ecom_fn:
            alm.escribir_json("ecom_catalogo.json", ecom_fn())
            return
        from rentabilidad.costos_ecom import catalogo_a_json, obtener_catalogo
        alm.escribir_json("ecom_catalogo.json", json.loads(catalogo_a_json(obtener_catalogo())))
    except Exception as e:  # noqa: BLE001
        alm.anexar("fallos.jsonl", {"etapa": "ecom", "cuenta": "", "detalle": str(e)[:200], "error": type(e).__name__})


def lanzar(corrida_id: str, **kw) -> threading.Thread:
    t = threading.Thread(target=lambda: ejecutar(kw.pop("sesion_fn", None) or _sf(), corrida_id, **kw), daemon=True, name=f"rml-{corrida_id[:8]}")
    t.start()
    return t


def iniciar(sesion_fn, usuario: str, lanzar_fn=None, **kw) -> str:
    cid = crear(sesion_fn, usuario, **kw)
    (lanzar_fn or (lambda i: lanzar(i, sesion_fn=sesion_fn)))(cid)
    return cid


def reanudar(sesion_fn, corrida_id: str | None = None, lanzar_fn=None) -> str:
    """Botón «Reanudar» (solo admin): retoma la corrida en curso trabada o la que quedó en error. Lo ya bajado no se repite."""
    with sesion_fn() as db:
        c = db.get(RmlCorrida, corrida_id) if corrida_id else db.execute(select(RmlCorrida).where(RmlCorrida.estado.in_(("en_curso", "error", "parcial"))).order_by(RmlCorrida.creado.desc()).limit(1)).scalar()
        if c is None or c.estado not in ("en_curso", "error", "parcial"):
            raise NoEncontrada("No hay una extracción para reanudar.")
        otra = db.execute(select(RmlCorrida.id).where(RmlCorrida.estado == "en_curso", RmlCorrida.id != c.id).limit(1)).scalar()
        if otra:
            raise Ocupado("Hay otra extracción en curso.")
        c.estado, c.error, c.terminado, c.detalle = "en_curso", "", None, "reanudada"
        cid = c.id
    if not reclamar(sesion_fn, cid, forzar=True):
        raise NoEncontrada("No se pudo tomar la extracción.")
    (lanzar_fn or (lambda i: lanzar(i, sesion_fn=sesion_fn)))(cid)
    return cid


PASOS_REINTENTO = ("items", "ventas", "visitas", "vinculos", "categorias", "catalogo")


def reintentar_fallos(sesion_fn, corrida_id: str | None = None, lanzar_fn=None) -> dict:
    """Botón «Reintentar fallos» (solo admin): vuelve a pedir ÚNICAMENTE lo que quedó pendiente de la corrida (publicaciones sin datos, visitas y ventanas de ventas sin bajar,
    ids de estados que fallaron), sin repetir lo ya bajado y sin `attributes`. Anda también si la corrida figura «Completa». Las publicaciones que ML había rechazado (403/404) se
    piden una vez más. Reputación / TC / Ecom solo si faltan. Devuelve {corrida, rechazadas_a_reintentar, pendientes}."""
    with sesion_fn() as db:
        if db.execute(select(RmlCorrida.id).where(RmlCorrida.estado == "en_curso").limit(1)).scalar():
            raise Ocupado("Hay una extracción en curso: esperá a que termine.")
        c = db.get(RmlCorrida, corrida_id) if corrida_id else db.execute(select(RmlCorrida).order_by(RmlCorrida.creado.desc()).limit(1)).scalar()
        if c is None:
            raise NoEncontrada("No hay una extracción para reintentar.")
        cid, cuentas = c.id, json.loads(c.cuentas or "[]") or list(CUENTAS_DEFECTO)
    alm = AlmacenDB(sesion_fn, cid)
    p = PEND.calcular(alm, cuentas)
    rech = sum(len(d["rechazadas"]) for d in p.values())
    if not PEND.hay_pendientes(p) and not rech:
        return {"corrida": cid, "nada": True, "mensaje": "No hay nada pendiente: todas las publicaciones tienen datos, visitas y ventas.", "pendientes": PEND.resumen(p)}
    for cu in cuentas:
        if p[cu]["rechazadas"]:
            alm.escribir_json(f"items_rechazados_{cu}.json", {})   # se vuelven a pedir; si ML las rechaza otra vez, quedan anotadas de nuevo
    pasos = list(PASOS_REINTENTO)
    pasos += [n for n, arch in (("reputacion", "reputacion.json"), ("tc", "tc.json"), ("ecom", "ecom_catalogo.json")) if not alm.existe(arch)]
    with sesion_fn() as db:
        c = db.get(RmlCorrida, cid)
        c.estado, c.error, c.terminado, c.detalle, c.hechos, c.pasos = "en_curso", "", None, "reintentando fallos", "[]", json.dumps(pasos)
    if not reclamar(sesion_fn, cid, forzar=True):
        raise NoEncontrada("No se pudo tomar la extracción.")
    (lanzar_fn or (lambda i: lanzar(i, sesion_fn=sesion_fn)))(cid)
    return {"corrida": cid, "nada": False, "rechazadas_a_reintentar": rech, "pendientes": PEND.resumen(p)}


def cancelar(sesion_fn, corrida_id: str | None = None) -> bool:
    with sesion_fn() as db:
        q = update(RmlCorrida).where(RmlCorrida.estado == "en_curso")
        if corrida_id:
            q = q.where(RmlCorrida.id == corrida_id)
        return db.execute(q.values(estado="cancelada", terminado=_ahora(), detalle="cancelada por un administrador")).rowcount > 0


def retomar_vencidas(sesion_fn=None, lanzar_fn=None, ahora: float | None = None) -> list[str]:
    """Una pasada del vigilante: toma las corridas `en_curso` sin dueño o con el latido vencido y las lanza. Devuelve los ids tomados."""
    sesion_fn = sesion_fn or _sf()
    ahora = time.time() if ahora is None else ahora
    with sesion_fn() as db:
        ids = db.execute(select(RmlCorrida.id).where(RmlCorrida.estado == "en_curso", (RmlCorrida.dueno == "") | (RmlCorrida.heartbeat < int(ahora) - VENCE_SEG))).scalars().all()
    tomadas = []
    for i in ids:
        if reclamar(sesion_fn, i, ahora):
            (lanzar_fn or (lambda x: lanzar(x, sesion_fn=sesion_fn)))(i)
            tomadas.append(i)
    return tomadas


_vigilante: threading.Thread | None = None


def iniciar_vigilante(espera_inicial: float = 20.0, cada: float = VIGILA_SEG) -> None:
    """Arranque del servicio: cada tanto busca corridas vencidas (la propia de antes del deploy incluida) y las retoma. Se apaga con RML_AUTO=0."""
    global _vigilante
    if os.getenv("RML_AUTO", "1") == "0" or (_vigilante and _vigilante.is_alive()):
        return

    def bucle():
        time.sleep(espera_inicial)
        while True:
            try:
                retomar_vencidas()
            except Exception as e:  # noqa: BLE001  — sin base o sin tabla todavía: se reintenta en la próxima pasada
                print(f"[reestructura_ml] vigilante: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(cada)

    _vigilante = threading.Thread(target=bucle, daemon=True, name="rml-vigilante")
    _vigilante.start()
