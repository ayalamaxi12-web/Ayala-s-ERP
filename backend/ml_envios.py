"""Envíos reales de Mercado Libre: tarea diaria, incremental y guardada en la base. SOLO LECTURA sobre ML (nada se escribe en ML ni en Ecom).

Qué hace (antes era el botón «Actualizar costos de envío reales» + una caché en memoria que se perdía con cada deploy):
  1. Órdenes: por cuenta, desde donde quedó la última corrida (con 2 días de solape) hasta hoy, en tramos de 7 días (`GET /orders/search`, 50 por página, solo pagadas).
     De cada publicación se guarda la ÚLTIMA venta con envío (`shipping_id`). Tras cada tramo se guarda el avance en la base: si el servicio se reinicia, sigue desde ahí sin repetir.
  2. Envíos: `GET /shipments/{id}` solo de los `shipping_id` que todavía no tienen costo guardado (los nuevos y los que fallaron antes). Un envío compartido por varias
     publicaciones se pide una sola vez. Tope por corrida (`PRESUPUESTO_ENVIOS`): lo que no alcanza queda pendiente para la corrida siguiente.
  3. Ventana móvil: se descartan las publicaciones cuya última venta salió de los 60 días.
Motivos separados (nunca se mezclan): «sin venta pagada en 60 días» (la publicación no tiene fila) · «sin shipping_id (carrito o pack)» · «falló la consulta» (con el código: 403/429/5xx…).
Una consulta que falla NO se da por resuelta: queda `falla` con su código y se vuelve a pedir en la corrida siguiente.
Cuidado de la API: todo pasa por el cliente compartido `MLFullClient`/`ml_full._get_real` (tokens del ERP vía `ml_auth`, que rotan: nunca se copian; pausa entre pedidos y reintentos ante
429/503 con `Retry-After`); un solo pedido a la vez; si ML responde 429 seguido se corta la etapa (queda pendiente); no corre si hay una extracción de Reestructura ML en curso.
Programación: hilo del backend que mira cada 5 minutos si toca (por defecto 03:00 hora Argentina, `ENVIOS_AUTO_HORA`; `ENVIOS_AUTO=0` la apaga). Si el servicio estaba apagado a esa hora, corre
apenas vuelve; si falla, reintenta cada 30 minutos. Una sola corrida a la vez (dueño + latido en la base, igual que Reestructura ML): una corrida cortada por un reinicio se retoma sola.
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

import requests
from sqlalchemy import delete, func, select, update

from ml_auth import SELLERS
from ml_full import MLCuotaAgotada, MLFullClient
from rentabilidad.models import MlEnvioCorrida, MlEnvioCuenta, MlEnvioItem

VENTANA_DIAS = 60
SOLAPE_DIAS = 2
TRAMO_DIAS = 7
PRESUPUESTO_ENVIOS = 8000          # consultas a /shipments por corrida (el resto queda pendiente para la siguiente)
CORTE_429_SEGUIDOS = 3             # tres 429 seguidos (ya con los reintentos del cliente) = se corta la etapa
VENCE_SEG = 180                    # latido más viejo que esto = el hilo que la corría murió
LATIDO_SEG = 15
HORA_DEFAULT = "03:00"
CHEQUEO_SEG = 300
REINTENTO_TRAS_FALLO_MIN = 30
MAX_HORAS_VIGENTE = 48
INSTANCIA = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
_ZONA_AR = timezone(timedelta(hours=-3))
CUENTAS = tuple(SELLERS)

_lock = threading.Lock()
_hilo_activo: dict = {"id": None}


def _sf():
    from rentabilidad import db
    return db.sesion


def _utc_naive(dt: datetime | None = None) -> datetime:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)


def _parse_fecha(txt: str | None) -> datetime | None:
    if not txt:
        return None
    try:
        return datetime.fromisoformat(str(txt).replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def codigo_error(e: BaseException) -> str:
    """Código corto del fallo de una consulta a ML: el HTTP (403/429/5xx) o el tipo de error de red (timeout, conexión). Sin URL, sin ids, sin tokens."""
    if isinstance(e, MLCuotaAgotada):
        return str(e.status)
    resp = getattr(e, "response", None)
    st = getattr(resp, "status_code", None)
    if st:
        return str(st)
    if isinstance(e, requests.Timeout):
        return "timeout"
    if isinstance(e, requests.ConnectionError):
        return "conexion"
    return type(e).__name__[:16]


def _detalle_error(e: BaseException) -> str:
    return (str(e) or type(e).__name__).replace("\n", " ")[:200]


# ── Lectura de órdenes (un tramo) ───────────────────────────────────────────────────────────────────────────────────────────────

def ordenes_tramo(ml: MLFullClient, cuenta: str, d0: datetime, d1: datetime, on_pagina: Callable[[], None] | None = None):
    """Genera (item_id, fecha, shipping_id|None, orden_id, pack_id|None) de cada ítem de cada orden pagada cerrada entre d0 y d1 (UTC). ML no deja pasar de offset 10.000: si el tramo
    trae más, se parte a la mitad. Una orden sin `shipping.id` (carrito o pack) se entrega igual, con `shipping_id=None`: el llamador decide."""
    seller = SELLERS[cuenta]

    def iso(d: datetime) -> str:
        return d.strftime("%Y-%m-%dT%H:%M:%S.000-00:00")

    def pagina(a: datetime, b: datetime, offset: int) -> dict:
        headers = {"Authorization": f"Bearer {ml._token(cuenta)}"}           # el token se pide en cada página: rota solo, nunca se copia
        d = ml._get("https://api.mercadolibre.com/orders/search",
                    {"seller": seller, "order.status": "paid", "order.date_closed.from": iso(a), "order.date_closed.to": iso(b), "offset": offset, "limit": 50}, headers) or {}
        if on_pagina:
            on_pagina()
        return d

    def barrer(a: datetime, b: datetime):
        d = pagina(a, b, 0)
        total = (d.get("paging") or {}).get("total", 0)
        if total > 9950 and (b - a) > timedelta(hours=1):
            medio = a + (b - a) / 2
            yield from barrer(a, medio)
            yield from barrer(medio + timedelta(seconds=1), b)
            return
        offset = 0
        while True:
            res = d.get("results") or []
            for o in res:
                fecha = _parse_fecha(o.get("date_closed"))
                sid = (o.get("shipping") or {}).get("id")
                for oi in o.get("order_items") or []:
                    iid = (oi.get("item") or {}).get("id")
                    if iid and fecha:
                        yield iid, fecha, (str(sid) if sid else None), (str(o.get("id")) if o.get("id") else None), (str(o["pack_id"]) if o.get("pack_id") else None)
            offset += len(res)
            if offset >= total or not res or offset >= 10000:
                break
            d = pagina(a, b, offset)

    yield from barrer(d0, d1)


# ── Guardado ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def guardar_ordenes(sesion_fn, cuenta: str, filas, ahora: datetime) -> int:
    """Upsert de lo leído en un tramo. Devuelve cuántas publicaciones son nuevas. Reglas: gana la venta CON envío más reciente; una venta sin `shipping_id` solo crea la fila
    `sin_shipping` si la publicación no tenía ninguna con envío. Si el `shipping_id` cambia, la fila vuelve a `pendiente` (hay que pedir ese envío); si es el mismo, se conserva el costo."""
    mejor: dict[str, tuple] = {}
    for iid, fecha, sid, oid, pack in filas:
        previo = mejor.get(iid)
        if sid:
            if previo is None or not previo[1] or fecha >= previo[0]:
                mejor[iid] = (fecha, sid, oid, pack)
        elif previo is None:
            mejor[iid] = (fecha, None, oid, pack)
        elif previo[1] is None and fecha >= previo[0]:
            mejor[iid] = (fecha, None, oid, pack)
    if not mejor:
        return 0
    nuevas = 0
    with sesion_fn() as db:
        ids = list(mejor)
        existentes = {}
        for i in range(0, len(ids), 500):
            for r in db.execute(select(MlEnvioItem).where(MlEnvioItem.item_id.in_(ids[i:i + 500]))).scalars():
                existentes[r.item_id] = r
        for iid, (fecha, sid, oid, pack) in mejor.items():
            r = existentes.get(iid)
            if r is None:
                db.add(MlEnvioItem(item_id=iid, cuenta=cuenta, shipping_id=sid, orden_id=oid, pack_id=pack, fecha_venta=fecha,
                                   estado="pendiente" if sid else "sin_shipping", actualizado=ahora))
                nuevas += 1
                continue
            if sid is None:
                if r.shipping_id is None and fecha > (r.fecha_venta or datetime.min):
                    r.fecha_venta, r.orden_id, r.pack_id, r.actualizado = fecha, oid, pack, ahora
                continue
            if r.shipping_id is not None and r.fecha_venta and fecha < r.fecha_venta:
                continue                                                      # ya tenía una venta con envío más reciente
            if r.shipping_id != sid:
                r.shipping_id, r.estado, r.cost_type, r.costo_envio, r.error_codigo, r.error_detalle, r.intentos = sid, "pendiente", None, None, "", "", 0
            r.cuenta, r.orden_id, r.pack_id, r.fecha_venta, r.actualizado = cuenta, oid, pack, fecha, ahora
    return nuevas


def avance_cuenta(sesion_fn, cuenta: str) -> datetime | None:
    with sesion_fn() as db:
        c = db.get(MlEnvioCuenta, cuenta)
        return c.desde_ok if c else None


def guardar_avance(sesion_fn, cuenta: str, desde_ok: datetime | None, error: str, ahora: datetime) -> None:
    with sesion_fn() as db:
        c = db.get(MlEnvioCuenta, cuenta)
        if c is None:
            c = MlEnvioCuenta(cuenta=cuenta)
            db.add(c)
        if desde_ok is not None:
            c.desde_ok = desde_ok
        c.ultimo_error, c.actualizado = error[:200], ahora


# ── Corrida ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

class Ocupada(Exception):
    pass


class Interrumpida(Exception):
    pass


def _hay_extraccion_reestructura(sesion_fn) -> bool:
    try:
        from rentabilidad.models import RmlCorrida
        with sesion_fn() as db:
            return db.execute(select(RmlCorrida.id).where(RmlCorrida.estado == "en_curso").limit(1)).scalar() is not None
    except Exception:  # noqa: BLE001 -- sin tabla (base nueva): no hay extracción
        return False


def _reclamar(sesion_fn, origen: str, ahora_s: float, yo: str) -> str | None:
    """Crea la corrida `en_curso` si no hay otra viva (latido fresco). Una vencida (el servicio se reinició) se toma y se continúa: lo ya guardado no se repite."""
    with sesion_fn() as db:
        viva = db.execute(select(MlEnvioCorrida).where(MlEnvioCorrida.estado == "en_curso").order_by(MlEnvioCorrida.creado.desc())).scalars().all()
        for c in viva:
            if c.dueno != yo and c.heartbeat >= int(ahora_s) - VENCE_SEG:
                return None
        for c in viva:
            if c.dueno == yo and c.heartbeat >= int(ahora_s) - VENCE_SEG:
                return None                                                    # ya la estoy corriendo en otro hilo
            c.estado, c.terminado, c.detalle = "interrumpida", _utc_naive(), "cortada (el servicio se reinició); la siguiente sigue desde el avance guardado"
        c = MlEnvioCorrida(estado="en_curso", origen=origen, creado=_utc_naive(), dueno=yo, heartbeat=int(ahora_s), detalle="en cola")
        db.add(c)
        db.flush()
        return c.id


def correr(origen: str = "automatica", sesion_fn=None, ml: MLFullClient | None = None, ahora_fn: Callable[[], datetime] | None = None, yo: str = INSTANCIA,
           reloj: Callable[[], float] = time.time, progreso: Callable[[str], None] | None = None, cuentas=CUENTAS, forzar: bool = False) -> dict:
    """Una corrida completa e incremental. Devuelve {estado, ...contadores}. `estado`: completa | parcial | error | omitida | ocupada | interrumpida."""
    sesion_fn = sesion_fn or _sf()
    ahora_fn = ahora_fn or (lambda: _utc_naive())
    log = progreso or (lambda _t: None)
    if not forzar and _hay_extraccion_reestructura(sesion_fn):
        return {"estado": "omitida", "motivo": "Hay una extracción de Reestructura ML en curso: se reintenta más tarde (no se pisan los pedidos a ML)."}
    cid = _reclamar(sesion_fn, origen, reloj(), yo)
    if cid is None:
        return {"estado": "ocupada", "motivo": "Ya hay una corrida de envíos reales en curso."}
    ml = ml or MLFullClient()
    cont = {"paginas": 0, "envios": 0, "nuevas": 0, "descartadas": 0, "fallos": 0, "falla_ordenes": [], "pendientes_por_tope": 0}
    ultimo = {"latido": 0.0}

    def latido(etapa: str = "", detalle: str = "", fuerza: bool = False) -> None:
        t = reloj()
        if not fuerza and t - ultimo["latido"] < LATIDO_SEG:
            return
        ultimo["latido"] = t
        with sesion_fn() as db:
            ok = db.execute(update(MlEnvioCorrida).where(MlEnvioCorrida.id == cid, MlEnvioCorrida.estado == "en_curso", MlEnvioCorrida.dueno == yo)
                            .values(heartbeat=int(t), etapa=etapa or MlEnvioCorrida.etapa, detalle=detalle[:200] if detalle else MlEnvioCorrida.detalle,
                                    paginas_ordenes=cont["paginas"], envios_consultados=cont["envios"], publicaciones_nuevas=cont["nuevas"], fallos=cont["fallos"])).rowcount
        if not ok:
            raise Interrumpida()

    def cerrar(estado: str, error: str = "") -> None:
        with sesion_fn() as db:
            db.execute(update(MlEnvioCorrida).where(MlEnvioCorrida.id == cid).values(
                estado=estado, terminado=ahora_fn(), etapa="", error=error[:1000], paginas_ordenes=cont["paginas"], envios_consultados=cont["envios"],
                publicaciones_nuevas=cont["nuevas"], descartadas=cont["descartadas"], fallos=cont["fallos"], heartbeat=int(reloj())))

    def pagina() -> None:
        cont["paginas"] += 1
        latido("ordenes")

    try:
        latido("ordenes", "leyendo órdenes", fuerza=True)
        for cuenta in cuentas:
            ahora = ahora_fn()
            limite = ahora - timedelta(days=VENTANA_DIAS)
            cursor = avance_cuenta(sesion_fn, cuenta)
            tramo0 = max(cursor - timedelta(days=SOLAPE_DIAS), limite) if cursor else limite
            log(f"Órdenes {cuenta}: desde {tramo0:%d/%m %H:%M} ({'incremental' if cursor else 'primera vez, 60 días'}).")
            t = tramo0
            try:
                while t < ahora:
                    fin = min(t + timedelta(days=TRAMO_DIAS) - timedelta(seconds=1), ahora)
                    filas = list(ordenes_tramo(ml, cuenta, t, fin, pagina))
                    cont["nuevas"] += guardar_ordenes(sesion_fn, cuenta, filas, ahora)
                    guardar_avance(sesion_fn, cuenta, fin, "", ahora)             # retomable: el próximo arranque sigue de acá
                    t = fin + timedelta(seconds=1)
            except Interrumpida:
                raise
            except Exception as e:  # noqa: BLE001 -- un tramo que falla corta esa cuenta; queda para la corrida siguiente
                cod = codigo_error(e)
                cont["falla_ordenes"].append(f"{cuenta}: {cod}")
                cont["fallos"] += 1
                guardar_avance(sesion_fn, cuenta, None, f"{cod}: {_detalle_error(e)}", ahora)
                log(f"Órdenes {cuenta}: falló ({cod}); se retoma en la próxima corrida.")
        _etapa_envios(sesion_fn, ml, cont, ahora_fn, latido, log)
        with sesion_fn() as db:
            cont["descartadas"] = db.execute(delete(MlEnvioItem).where(MlEnvioItem.fecha_venta < ahora_fn() - timedelta(days=VENTANA_DIAS))).rowcount or 0
        pend = _contar_pendientes(sesion_fn)
        parcial = bool(cont["falla_ordenes"]) or cont["pendientes_por_tope"] > 0 or pend["falla"] > 0 or pend["pendiente"] > 0
        estado = "parcial" if parcial else "completa"
        cerrar(estado, "; ".join(cont["falla_ordenes"]))
        return {"estado": estado, "corrida": cid, **cont, "pendientes": pend}
    except Interrumpida:
        return {"estado": "interrumpida", "corrida": cid, **cont}
    except Exception as e:  # noqa: BLE001
        cerrar("error", f"{codigo_error(e)}: {_detalle_error(e)}")
        return {"estado": "error", "corrida": cid, "error": _detalle_error(e), **cont}


def _etapa_envios(sesion_fn, ml: MLFullClient, cont: dict, ahora_fn, latido, log) -> None:
    from ml_ofertas import costo_envio_real
    with sesion_fn() as db:
        pend = db.execute(select(MlEnvioItem.item_id, MlEnvioItem.cuenta, MlEnvioItem.shipping_id).where(
            MlEnvioItem.estado.in_(("pendiente", "falla")), MlEnvioItem.shipping_id.is_not(None))
            .order_by((MlEnvioItem.estado == "falla"), MlEnvioItem.fecha_venta.desc())).all()          # primero los nuevos, después los que fallaron antes
    por_envio: dict[tuple, list[str]] = {}
    for iid, cuenta, sid in pend:
        por_envio.setdefault((cuenta, sid), []).append(iid)
    log(f"Envíos a consultar: {len(por_envio)} (de {len(pend)} publicaciones).")
    seguidos_429, hechos = 0, 0
    for (cuenta, sid), items in por_envio.items():
        if hechos >= PRESUPUESTO_ENVIOS:
            cont["pendientes_por_tope"] += len(items)
            continue
        if seguidos_429 >= CORTE_429_SEGUIDOS:
            cont["pendientes_por_tope"] += len(items)
            continue
        latido("envios", f"envíos {hechos}/{len(por_envio)}")
        ahora = ahora_fn()
        hechos += 1
        cont["envios"] += 1
        try:
            r = costo_envio_real(ml, cuenta, sid)
            seguidos_429 = 0
            vals = dict(estado="ok", cost_type=r.get("cost_type"), costo_envio=Decimal(str(r["costo_envio_real"])), error_codigo="", error_detalle="", consultado_en=ahora, actualizado=ahora)
        except Exception as e:  # noqa: BLE001 -- la consulta falló: queda `falla` con su código y se reintenta mañana (nunca se da por resuelta)
            cod = codigo_error(e)
            seguidos_429 = seguidos_429 + 1 if cod == "429" else 0
            cont["fallos"] += len(items)
            vals = dict(estado="falla", error_codigo=cod, error_detalle=_detalle_error(e), consultado_en=ahora, actualizado=ahora)
        with sesion_fn() as db:
            db.execute(update(MlEnvioItem).where(MlEnvioItem.item_id.in_(items), MlEnvioItem.shipping_id == sid).values(**vals, intentos=MlEnvioItem.intentos + 1))


def _contar_pendientes(sesion_fn) -> dict:
    with sesion_fn() as db:
        filas = dict(db.execute(select(MlEnvioItem.estado, func.count()).group_by(MlEnvioItem.estado)).all())
    return {"ok": filas.get("ok", 0), "sin_shipping": filas.get("sin_shipping", 0), "falla": filas.get("falla", 0), "pendiente": filas.get("pendiente", 0)}


# ── Lectura para el resto del ERP (no pide nada a ML) ─────────────────────────────────────────────────────────────────────────────

def buscar(item_id: str, sesion_fn=None) -> dict | None:
    """Fila guardada de una publicación o None (sin venta pagada en la ventana, o sin base). Nunca levanta: un fallo de la base equivale a «sin dato»."""
    try:
        with (sesion_fn or _sf())() as db:
            r = db.get(MlEnvioItem, item_id)
            if r is None:
                return None
            return {"item_id": r.item_id, "cuenta": r.cuenta, "shipping_id": r.shipping_id, "orden_id": r.orden_id, "fecha": r.fecha_venta.isoformat() if r.fecha_venta else "",
                    "estado": r.estado, "cost_type": r.cost_type, "costo_envio_real": float(r.costo_envio) if r.costo_envio is not None else None,
                    "error_codigo": r.error_codigo}
    except Exception:  # noqa: BLE001
        return None


def hay_datos(sesion_fn=None) -> bool:
    try:
        with (sesion_fn or _sf())() as db:
            return db.execute(select(MlEnvioCorrida.id).where(MlEnvioCorrida.estado.in_(("completa", "parcial"))).limit(1)).scalar() is not None
    except Exception:  # noqa: BLE001
        return False


def clasificar(item_ids: list[str], sesion_fn=None) -> dict:
    """De las publicaciones pedidas, por qué motivo cada una no tiene envío real: {con_envio, sin_venta, sin_shipping, fallo: {codigo: n}, pendiente}. «sin_venta» = sin fila (no vendió
    ninguna orden pagada en 60 días)."""
    out = {"con_envio": 0, "sin_venta": 0, "sin_shipping": 0, "fallo": {}, "pendiente": 0}
    try:
        with (sesion_fn or _sf())() as db:
            filas = {}
            ids = list(dict.fromkeys(item_ids))
            for i in range(0, len(ids), 500):
                for r in db.execute(select(MlEnvioItem.item_id, MlEnvioItem.estado, MlEnvioItem.error_codigo).where(MlEnvioItem.item_id.in_(ids[i:i + 500]))).all():
                    filas[r[0]] = (r[1], r[2])
    except Exception:  # noqa: BLE001
        return {**out, "sin_venta": len(set(item_ids))}
    for iid in dict.fromkeys(item_ids):
        e = filas.get(iid)
        if e is None:
            out["sin_venta"] += 1
        elif e[0] == "ok":
            out["con_envio"] += 1
        elif e[0] == "sin_shipping":
            out["sin_shipping"] += 1
        elif e[0] == "falla":
            out["fallo"][e[1] or "?"] = out["fallo"].get(e[1] or "?", 0) + 1
        else:
            out["pendiente"] += 1
    return out


def hora_objetivo() -> tuple[int, int]:
    txt = os.environ.get("ENVIOS_AUTO_HORA", HORA_DEFAULT)
    try:
        h, m = txt.split(":")
        return min(max(int(h), 0), 23), min(max(int(m), 0), 59)
    except ValueError:
        h, m = HORA_DEFAULT.split(":")
        return int(h), int(m)


def auto_activa() -> bool:
    return os.environ.get("ENVIOS_AUTO", "1") != "0"


def estado(sesion_fn=None, ahora: datetime | None = None) -> dict:
    """Lo que muestran Campañas ML y Precios y ofertas ML. `nivel`: ok (al día) · aviso (al día pero con datos pendientes) · error (la última corrida falló o tiene más de 48 h) · nunca (todavía no corrió)."""
    ahora = ahora or _utc_naive()
    base = {"nivel": "nunca", "mensaje": "Todavía no corrió la tarea de envíos reales.", "actualizado": None, "corriendo": None, "auto": {"activa": auto_activa(), "hora": "%02d:%02d" % hora_objetivo()},
            "con_envio": 0, "sin_dato": {"sin_shipping": 0, "falla": 0, "pendiente": 0, "codigos": {}}, "ultima": None}
    try:
        with (sesion_fn or _sf())() as db:
            ult = db.execute(select(MlEnvioCorrida).where(MlEnvioCorrida.estado != "en_curso").order_by(MlEnvioCorrida.creado.desc()).limit(1)).scalar()
            buena = db.execute(select(MlEnvioCorrida).where(MlEnvioCorrida.estado.in_(("completa", "parcial"))).order_by(MlEnvioCorrida.terminado.desc()).limit(1)).scalar()
            viva = db.execute(select(MlEnvioCorrida).where(MlEnvioCorrida.estado == "en_curso", MlEnvioCorrida.heartbeat >= int(time.time()) - VENCE_SEG).limit(1)).scalar()
            cu = {c.cuenta: (c.desde_ok, c.ultimo_error) for c in db.execute(select(MlEnvioCuenta)).scalars()}
            codigos = dict(db.execute(select(MlEnvioItem.error_codigo, func.count()).where(MlEnvioItem.estado == "falla").group_by(MlEnvioItem.error_codigo)).all())
            u = None if ult is None else {"estado": ult.estado, "terminado": ult.terminado.isoformat() if ult.terminado else None, "origen": ult.origen, "error": ult.error,
                                          "paginas_ordenes": ult.paginas_ordenes, "envios_consultados": ult.envios_consultados, "publicaciones_nuevas": ult.publicaciones_nuevas, "descartadas": ult.descartadas}
            ok_en = buena.terminado if buena else None
            viva_id = viva.id if viva else None
        c = _contar_pendientes(sesion_fn or _sf())
    except Exception as e:  # noqa: BLE001 -- sin base: no se rompe la pantalla
        return {**base, "nivel": "error", "mensaje": f"No se pudo leer el estado de los envíos reales ({type(e).__name__})."}
    base.update(ultima=u, corriendo=viva_id, con_envio=c["ok"], actualizado=ok_en.isoformat() if ok_en else None,
                sin_dato={"sin_shipping": c["sin_shipping"], "falla": c["falla"], "pendiente": c["pendiente"], "codigos": codigos})
    if ult is None:
        return base
    horas = (ahora - ok_en).total_seconds() / 3600 if ok_en else None
    ult_mal = u["estado"] in ("error", "interrumpida")
    errores_cuenta = [f"{k}: {v[1]}" for k, v in cu.items() if v[1]]
    if ok_en is None or horas is None or horas > MAX_HORAS_VIGENTE or ult_mal:
        motivo = u["error"] or "; ".join(errores_cuenta) or ("la última corrida se cortó" if ult_mal else "")
        if ok_en is None:
            msg = "Los envíos reales nunca se actualizaron con éxito."
        elif horas is not None and horas > MAX_HORAS_VIGENTE:
            msg = f"Los envíos reales no se actualizan hace {int(horas)} horas."
        else:
            msg = "La última actualización de envíos reales falló."
        base.update(nivel="error", mensaje=msg + (f" Motivo: {motivo}." if motivo else ""))
        return base
    ar = ok_en.replace(tzinfo=timezone.utc).astimezone(_ZONA_AR)
    sin_dato = c["sin_shipping"] + c["falla"] + c["pendiente"]
    base["mensaje"] = f"Envíos reales actualizados el {ar:%d/%m %H:%M} · {c['ok']} publicaciones con envío real, {sin_dato} sin dato"
    base["nivel"] = "aviso" if (c["falla"] or c["pendiente"] or errores_cuenta) else "ok"
    return base


# ── Programador ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def toca_correr(ahora_utc: datetime, ultima_ok_utc: datetime | None, ultimo_fallo_utc: datetime | None, hay_viva: bool) -> bool:
    """Toca si la última corrida terminada (completa o parcial) es anterior a la última hora programada (hoy a la hora elegida, hora Argentina; si todavía no llegó, la de ayer): así, si el
    servicio estaba apagado a esa hora, corre apenas vuelve. Sin ninguna corrida previa toca ya (la primera vez baja los 60 días). Tras un fallo no se reintenta antes de 30 minutos."""
    if hay_viva:
        return False
    ar = ahora_utc.replace(tzinfo=timezone.utc).astimezone(_ZONA_AR)
    h, m = hora_objetivo()
    objetivo = ar.replace(hour=h, minute=m, second=0, microsecond=0)
    if ar < objetivo:
        objetivo -= timedelta(days=1)
    if ultima_ok_utc is not None and ultima_ok_utc.replace(tzinfo=timezone.utc) >= objetivo.astimezone(timezone.utc):
        return False
    if ultimo_fallo_utc is not None and (ahora_utc - ultimo_fallo_utc) < timedelta(minutes=REINTENTO_TRAS_FALLO_MIN):
        return False
    return True


def _ultimos(sesion_fn) -> tuple[datetime | None, datetime | None, bool]:
    """(fin de la última corrida completa o parcial, fin del último fallo/corte, hay una viva)."""
    with sesion_fn() as db:
        ok = db.execute(select(func.max(MlEnvioCorrida.terminado)).where(MlEnvioCorrida.estado.in_(("completa", "parcial")))).scalar()
        malo = db.execute(select(func.max(MlEnvioCorrida.terminado)).where(MlEnvioCorrida.estado.in_(("error", "interrumpida")))).scalar()
        viva = db.execute(select(MlEnvioCorrida.id).where(MlEnvioCorrida.estado == "en_curso", MlEnvioCorrida.heartbeat >= int(time.time()) - VENCE_SEG).limit(1)).scalar()
    return ok, malo, viva is not None


def iniciar_programador(espera_inicial: float = 45.0) -> threading.Thread | None:
    """Hilo que cada 5 minutos mira si toca la corrida de la madrugada. No hace nada con `ENVIOS_AUTO=0`."""
    if not auto_activa():
        return None

    def bucle():
        time.sleep(espera_inicial)
        while True:
            try:
                sf = _sf()
                ok, malo, viva = _ultimos(sf)
                if toca_correr(_utc_naive(), ok, malo, viva):
                    correr("automatica", sf)
            except Exception as e:  # noqa: BLE001 -- el programador nunca se cae: reintenta en el próximo chequeo
                print(f"[ml_envios] programador: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(CHEQUEO_SEG)

    t = threading.Thread(target=bucle, name="ml-envios-diario", daemon=True)
    t.start()
    return t


def lanzar_manual(job_registro: Callable[[str, dict], None] | None = None) -> dict:
    """Botón manual: lanza una corrida en un hilo (si no hay otra) y devuelve {job_id, status}. El progreso se ve en `GET /ml-ofertas/costos-envio/status/{job_id}` (mismo formato de antes)."""
    sf = _sf()
    with _lock:
        t0 = _hilo_activo.get("t")
        if t0 is not None and t0.is_alive():
            return {"job_id": _hilo_activo["id"], "status": "ya_corriendo"}
        job_id = f"mlenvios_{int(time.time())}"
        reg = {"status": "running", "log": ["En cola..."], "result": None, "progress": None}
        if job_registro:
            job_registro(job_id, reg)

        def hilo():
            try:
                r = correr("manual", sf, progreso=lambda t: reg["log"].append(t), forzar=False)
                reg["result"] = {"publicaciones_actualizadas": r.get("nuevas", 0), **{k: v for k, v in r.items() if k in ("estado", "motivo", "envios", "paginas", "fallos")}}
                reg["status"] = "error" if r["estado"] == "error" else "done"
                reg["log"].append(f"Listo: {r['estado']}." + (f" {r.get('motivo', '')}" if r.get("motivo") else ""))
            except Exception as e:  # noqa: BLE001
                reg["status"], reg["log"] = "error", reg["log"] + [f"Error: {_detalle_error(e)}"]
        t = threading.Thread(target=hilo, name="ml-envios-manual", daemon=True)
        _hilo_activo.update(id=job_id, t=t)
        t.start()
    return {"job_id": job_id, "status": "started"}
