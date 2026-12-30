"""Censo por tipo logístico de las ventas de ML con «Costo Envio» > 0 del Historial. SOLO LECTURA: no escribe en el Sheet, ni en ML/MP/Ecom; solo guarda lo ya consultado en `ml_foto` (módulo «cenvio_censo»).

Por qué: la etiqueta «Entrega/Envio» del Sheet («Prioritario a domicilio») NO equivale a Flex (en la muestra de 150, solo 10 eran `self_service`). El tipo real sale de `GET /shipments/{id}` (`logistic_type`, `logistic.mode`).
Cadena por fila: «Id Pago MP» del Sheet → pago de MP (`order.id`) → `GET /orders/{id}` (`shipping.id`) → `GET /shipments/{id}`. Un envío se consulta UNA sola vez (varias filas del mismo envío lo comparten).
Se corre SOLO, en segundo plano: `POST /ml-costo-envio/censo?tanda=200` encadena tandas (con pausa de `MP_CENSO_PAUSA_SEG` entre una y otra) hasta «Censo completo»; `POST /ml-costo-envio/censo/frenar` lo detiene
(termina la fila en curso y guarda). No arranca si hay una acreditación corriendo y la acreditación no arranca mientras corre el censo. Cada tanda retoma donde quedó la anterior (lo ya resuelto no se vuelve a pedir, aunque se reinicie el servidor), con topes propios de consultas a MP y a ML
(`MP_CENSO_TOPE_MP`, `MP_CENSO_TOPE_ML`) y el ritmo de `ml_full._get_real` / `ClienteMP`. `GET /ml-costo-envio/censo`: avance y resultado por cuenta y `logistic_type / mode`. Solo administrador.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from typing import Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

import ml_costo_envio as CE
import mp_acreditacion as MA

router = APIRouter(prefix="/ml-costo-envio", tags=["ml-costo-envio"])

MODULO_FOTO, CUENTA_FOTO = "cenvio_censo", "todas"
TOPE_MP = int(os.getenv("MP_CENSO_TOPE_MP", "400"))
TOPE_ML = int(os.getenv("MP_CENSO_TOPE_ML", "800"))
TANDA_DEFECTO, TANDA_MAX = 200, 1000
PAUSA_ENTRE_TANDAS_SEG = float(os.getenv("MP_CENSO_PAUSA_SEG", "20"))
MAX_TANDAS_SEGUIDAS_CON_429 = 3          # si ML o MP siguen respondiendo 429 tras varias tandas seguidas, se frena en vez de insistir
MAX_TANDAS_SIN_PROGRESO = 2
_lock = threading.Lock()
_estado: dict = {"corriendo": False, "inicio": None, "log": [], "resultado": None, "error": None, "progreso": None, "frenando": False, "termino": None}
_parar = threading.Event()
_mem: dict = {}        # copia en memoria de lo ya consultado (si la base no responde, la corrida igual sigue y no repite en este proceso)


def _vacio() -> dict:
    return {"res": {}, "envios": {}, "sin": {}, "ecom_flex": {}}


def cargar() -> dict:
    try:
        import ml_foto
        from rentabilidad import db as _db
        with _db.sesion() as db:
            f = ml_foto.leer(db, MODULO_FOTO, CUENTA_FOTO, "")
            if f is not None and f.payload:
                return {**_vacio(), **f.payload}
    except Exception as e:  # noqa: BLE001
        print(f"[ml_censo_envio] no se pudo leer lo ya consultado: {type(e).__name__}")
    return _mem.get("c") or _vacio()


def guardar(c: dict) -> bool:
    _mem["c"] = c
    try:
        import ml_foto
        from rentabilidad import db as _db
        with _db.sesion() as db:
            ml_foto.guardar_exito(db, MODULO_FOTO, CUENTA_FOTO, "", c, "completa", 0, 0, [])
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[ml_censo_envio] no se pudo guardar lo ya consultado: {type(e).__name__}")
        return False


def candidatas(filas: list[dict]) -> list[dict]:
    """Ventas de ML de IT/MT con Costo Envio > 0, en un orden estable (las repetidas por Numero Orden cuentan una vez)."""
    vistas, out = set(), []
    for f in sorted((f for f in filas if f["cuenta"] and f["costo"] > 0), key=lambda f: (f["cuenta"], f["orden"])):
        if f["orden"] not in vistas:
            vistas.add(f["orden"])
            out.append(f)
    return out


def resumen(cands: list[dict], c: dict) -> dict:
    """Por cuenta y `logistic_type / mode`: filas, suma de Costo Envio y cuántas son self_service; más cuántas faltan y por qué no se pudieron resolver."""
    por: dict = {}
    sin_motivo: dict = {}
    valores: dict = {}
    escalera: dict = {}
    resueltas = 0
    esc_mes: dict = {}
    for f in cands:
        sid = c["res"].get(f["orden"])
        tipo = c["envios"].get(sid) if sid is not None else None
        if tipo is None:
            m = c["sin"].get(f["orden"])
            if m:
                sin_motivo[m] = sin_motivo.get(m, 0) + 1
            if any(abs(f["costo"] - e) < 0.01 for e in CE.ESCALERA):
                em = esc_mes.setdefault(str(f.get("fecha") or "sin fecha")[:7], {"filas": 0, "self_service": 0, "otros_tipos": {}, "sin_resolver": 0, "pendientes": 0})
                em["filas"] += 1
                em["sin_resolver" if m else "pendientes"] += 1
            continue
        resueltas += 1
        k = f"{tipo[0]} / {tipo[1]}"
        d = por.setdefault(f["cuenta"], {}).setdefault(k, {"filas": 0, "suma_costo_envio": 0.0, "self_service": 0})
        d["filas"] += 1
        d["suma_costo_envio"] = round(d["suma_costo_envio"] + f["costo"], 2)
        d["self_service"] += 1 if tipo[0] == "self_service" else 0
        ss = tipo[0] == "self_service"
        v = valores.setdefault(CE._valor(f["costo"]), {"filas": 0, "self_service": 0, "otros_tipos": {}})
        v["filas"] += 1
        if ss:
            v["self_service"] += 1
        else:
            v["otros_tipos"][tipo[0]] = v["otros_tipos"].get(tipo[0], 0) + 1
        if any(abs(f["costo"] - e) < 0.01 for e in CE.ESCALERA):
            em = esc_mes.setdefault(str(f.get("fecha") or "sin fecha")[:7], {"filas": 0, "self_service": 0, "otros_tipos": {}, "sin_resolver": 0, "pendientes": 0})
            em["filas"] += 1
            if ss:
                em["self_service"] += 1
            else:
                em["otros_tipos"][tipo[0]] = em["otros_tipos"].get(tipo[0], 0) + 1
            e_ = escalera.setdefault(f["cuenta"], {"filas": 0, "self_service": 0, "otros_tipos": {}})
            e_["filas"] += 1
            if ss:
                e_["self_service"] += 1
            else:
                e_["otros_tipos"][tipo[0]] = e_["otros_tipos"].get(tipo[0], 0) + 1
    sin_detalle = [{"orden": f["orden"], "cuenta": f["cuenta"], "costo": f["costo"], "fecha": str(f.get("fecha") or ""), "motivo": c["sin"][f["orden"]], "fila": f.get("fila")}
                   for f in cands if f["orden"] in c["sin"] and not (c["res"].get(f["orden"]) and c["envios"].get(c["res"].get(f["orden"])))][:100]
    totales = {}
    for cu, tipos in por.items():
        ss = [d for d in tipos.values() if d["self_service"]]
        totales[cu] = {"filas": sum(d["filas"] for d in tipos.values()), "suma_costo_envio": round(sum(d["suma_costo_envio"] for d in tipos.values()), 2),
                       "self_service_filas": sum(d["self_service"] for d in tipos.values()), "self_service_suma_costo_envio": round(sum(d["suma_costo_envio"] for d in ss), 2)}
    for v in valores.values():
        v["pct_self_service"] = round(100 * v["self_service"] / v["filas"], 1)
    por_valor = dict(sorted(valores.items(), key=lambda x: -x[1]["filas"])[:25])
    return {"escalera_4491_6291_8091": {"por_cuenta": escalera, "filas": sum(x["filas"] for x in escalera.values()), "self_service": sum(x["self_service"] for x in escalera.values())},
            "escalera_por_mes": {k: {**v, "pct_self_service_de_las_resueltas": (round(100 * v["self_service"] / (v["filas"] - v["sin_resolver"] - v["pendientes"]), 1) if v["filas"] - v["sin_resolver"] - v["pendientes"] else None)} for k, v in sorted(esc_mes.items())},
            "por_valor_de_costo_envio": por_valor,
            "valores_100_por_ciento_self_service": sorted(k for k, v in valores.items() if v["filas"] >= 5 and v["self_service"] == v["filas"]),
            "candidatas": len(cands), "resueltas": resueltas, "pendientes": len(cands) - resueltas - sum(sin_motivo.values()), "sin_resolver_por_motivo": sin_motivo, "sin_resolver_detalle": sin_detalle,
            "por_cuenta_y_tipo": {cu: dict(sorted(t.items(), key=lambda x: -x[1]["filas"])) for cu, t in sorted(por.items())}, "totales_por_cuenta": totales,
            "completo": resueltas + sum(sin_motivo.values()) >= len(cands)}


MOTIVO_SIN_ID = "sin Id Pago MP en el Sheet (todavía no acreditada)"


def _reintentable(f: dict, c: dict) -> bool:
    """Una fila que quedó «sin Id Pago MP» porque todavía no estaba acreditada se vuelve a intentar cuando el Sheet ya trae el Id (antes quedaba para siempre sin resolver)."""
    return c["sin"].get(f["orden"]) == MOTIVO_SIN_ID and bool(f["ids"])


def tanda(filas: list[dict], c: dict, mp: MA.ClienteMP, ml_get, n: int = TANDA_DEFECTO, tope_ml: int = TOPE_ML, guardar_fn: Callable[[dict], object] = lambda c: None,
          progreso: Callable[[str], None] = lambda t: None, parar: Callable[[], bool] = lambda: False, avance: Callable[[int, int, int], None] = lambda a, b, c_: None) -> dict:
    """Procesa hasta `n` filas pendientes. Lo resuelto queda en `c` (se guarda cada 25 filas y al final). Devuelve el resumen y por qué cortó."""
    cands = candidatas(filas)
    pend = [f for f in cands if f["orden"] not in c["res"] and (f["orden"] not in c["sin"] or _reintentable(f, c))]
    llamadas_ml, hechas, corte, errores = 0, 0, None, {}
    pagos: dict = {}
    for f in pend:
        if parar():
            corte = "frenado por el usuario"
            break
        if hechas >= n:
            corte = f"tanda de {n} filas completa"
            break
        if mp.agotado() or llamadas_ml + 2 > tope_ml:
            corte = "tope de consultas de la tanda (MP o ML)"
            break
        if not f["ids"]:
            c["sin"][f["orden"]] = MOTIVO_SIN_ID
            continue
        c["sin"].pop(f["orden"], None)           # si era un reintento y vuelve a fallar, se vuelve a anotar abajo con su motivo
        try:
            venta = None
            for pid in f["ids"]:
                p = CE._pago_mp(mp, pid, f["cuenta"], pagos)
                if p and not p["es_envio"] and p.get("order_id"):
                    venta = p
                    break
            if not venta:
                c["sin"][f["orden"]] = "MP no devolvió un pago de venta con orden de ML"
                continue
            od = ml_get(f"https://api.mercadolibre.com/orders/{venta['order_id']}", f["cuenta"]) or {}
            llamadas_ml += 1
            sid = (od.get("shipping") or {}).get("id")
            if not sid:
                c["sin"][f["orden"]] = "la orden de ML no trae envío"
                continue
            sid = str(sid)
            if sid not in c["envios"]:
                sh = ml_get(f"https://api.mercadolibre.com/shipments/{sid}", f["cuenta"]) or {}
                llamadas_ml += 1
                c["envios"][sid] = [sh.get("logistic_type") or (sh.get("logistic") or {}).get("type") or "sin_dato", (sh.get("logistic") or {}).get("mode") or "sin_dato"]
            c["res"][f["orden"]] = sid
        except MA.MPCorte:
            corte = "MP respondió 429 seguido: se cortó la tanda"
            break
        except Exception as e:  # noqa: BLE001 -- transitorio o de ML: no se guarda, se reintenta en la próxima tanda
            nombre = type(e).__name__
            errores[nombre] = errores.get(nombre, 0) + 1
            if nombre == "MLCuotaAgotada":
                corte = "ML respondió 429 seguido: se cortó la tanda"
                break
            continue
        hechas += 1
        avance(len(c["res"]), len(c["sin"]), len(cands))
        if hechas % 25 == 0:
            guardar_fn(c)
            progreso(f"{hechas} filas de esta tanda, {llamadas_ml} consultas a ML, {mp.llamadas} a MP")
    guardar_fn(c)
    return {**resumen(cands, c), "tanda": {"filas_procesadas": hechas, "consultas_ml": llamadas_ml, "consultas_mp": mp.llamadas, "tope_ml": tope_ml, "tope_mp": mp.tope, "corte": corte,
                                          "errores_transitorios": errores}}


MOTIVO_SIN_ENVIO_ECOM = "Ecom no trae el envío de ML de la orden (o no la ubicó ese día)"


def candidatas_erp(db) -> list[dict]:
    """Ventas de ML de IT/MT que el ERP cuenta, con Costo Envio en la escalera de Flex (4491 / 6291 / 8091), de cualquier mes, EXISTAN O NO en el Sheet (el Sheet puede empezar después, o tener el envío en 0).
    Mismo formato que `CE.leer_ventas` (orden, cuenta, costo, fecha) para que `resumen` y el resto sirvan igual."""
    from rentabilidad.models import VentaEcom
    from rentabilidad.rechequeo_ecom import norm_orden
    out, vistas = [], set()
    for v in db.query(VentaEcom).filter(VentaEcom.excluido == False).order_by(VentaEcom.fecha_creacion_venta, VentaEcom.numero_orden).all():  # noqa: E712
        n = norm_orden(v.numero_orden)
        cuenta = MA.cuenta_de(v.usuario_integracion)
        costo = float(v.costo_envio or 0)
        if n in vistas or not cuenta or "mercadolibre" not in (v.canal_de_venta or "").lower().replace(" ", "") or not any(abs(costo - e) < 0.01 for e in CE.ESCALERA):
            continue
        vistas.add(n)
        out.append({"fila": None, "orden": n, "cuenta": cuenta, "costo": costo, "fecha": v.fecha_creacion_venta, "ids": [], "origen": "erp"})
    return out


def tanda_erp(cands: list[dict], c: dict, ml_get, envios_fn, n: int = TANDA_DEFECTO, tope_ml: int = TOPE_ML, guardar_fn: Callable[[dict], object] = lambda c: None,
              progreso: Callable[[str], None] = lambda t: None, parar: Callable[[], bool] = lambda: False, avance: Callable[[int, int, int], None] = lambda a, b, c_: None) -> dict:
    """Como `tanda`, pero partiendo de las órdenes del ERP: el envío de ML sale de Ecom (`envios_fn({orden: fecha}) → {orden: {envio, ...}}`, solo lectura) y el tipo logístico de `GET /shipments/{id}` en ML (una
    consulta por envío; un envío ya consultado no se vuelve a pedir). Lo resuelto queda en `c` igual que en el censo del Sheet. Mismos topes de ML."""
    pend = [f for f in cands if f["orden"] not in c["res"] and f["orden"] not in c["sin"]][:max(1, n)]
    llamadas_ml, hechas, corte, errores = 0, 0, None, {}
    if parar():
        corte = "frenado por el usuario"
        pend = []
    ubicadas = envios_fn({f["orden"]: f["fecha"] for f in pend if f.get("fecha")}) if pend else {}
    for f in pend:
        if parar():
            corte = "frenado por el usuario"
            break
        if llamadas_ml + 1 > tope_ml:
            corte = "tope de consultas de la tanda (ML)"
            break
        info = ubicadas.get(f["orden"])
        sid = (info or {}).get("envio")
        if not sid:
            c["sin"][f["orden"]] = MOTIVO_SIN_ENVIO_ECOM
            continue
        try:
            if sid not in c["envios"]:
                sh = ml_get(f"https://api.mercadolibre.com/shipments/{sid}", f["cuenta"]) or {}
                llamadas_ml += 1
                c["envios"][sid] = [sh.get("logistic_type") or (sh.get("logistic") or {}).get("type") or "sin_dato", (sh.get("logistic") or {}).get("mode") or "sin_dato"]
            c["res"][f["orden"]] = sid
        except Exception as e:  # noqa: BLE001 -- transitorio o de ML: no se guarda, se reintenta en la próxima tanda
            nombre = type(e).__name__
            errores[nombre] = errores.get(nombre, 0) + 1
            if nombre == "MLCuotaAgotada":
                corte = "ML respondió 429 seguido: se cortó la tanda"
                break
            continue
        hechas += 1
        avance(len(c["res"]), len(c["sin"]), len(cands))
        if hechas % 25 == 0:
            guardar_fn(c)
            progreso(f"{hechas} órdenes de esta tanda, {llamadas_ml} consultas a ML")
    if corte is None and len([f for f in cands if f["orden"] not in c["res"] and f["orden"] not in c["sin"]]) and hechas >= n:
        corte = f"tanda de {n} filas completa"
    guardar_fn(c)
    return {**resumen(cands, c), "tanda": {"filas_procesadas": hechas + sum(1 for f in pend if c["sin"].get(f["orden"]) == MOTIVO_SIN_ENVIO_ECOM), "consultas_ml": llamadas_ml, "consultas_mp": 0, "tope_ml": tope_ml, "tope_mp": 0,
                                          "corte": corte, "errores_transitorios": errores}}


def confirmar_por_ecom(cands: list[dict], c: dict, flex_fn, n: int = TANDA_MAX) -> dict:
    """Cuentas SIN token de ML (MERCADOECOMSA): le pregunta a Ecom (`flex_fn({orden: fecha}) → {orden: {flex}}`, filtro `logistic_type = self_service`, solo lectura) y lo guarda aparte en `c["ecom_flex"]`
    (NO en `res`: es una confirmación para decidir, no el tipo confirmado por ML)."""
    c.setdefault("ecom_flex", {})
    pend = [f for f in cands if f["orden"] not in c["ecom_flex"]][:n]
    for orden, r in flex_fn({f["orden"]: f["fecha"] for f in pend if f.get("fecha")}).items():
        if r.get("flex") is not None:
            c["ecom_flex"][orden] = bool(r["flex"])
    hechas = [f for f in pend if f["orden"] in c["ecom_flex"]]
    return {"consultadas": len(pend), "confirmadas_por_ecom": len(hechas), "flex": sum(1 for f in hechas if c["ecom_flex"][f["orden"]]), "no_flex": sum(1 for f in hechas if not c["ecom_flex"][f["orden"]]),
            "sin_ubicar_en_ecom": [f["orden"] for f in pend if f["orden"] not in c["ecom_flex"]]}


def candidatas_sin_token(db) -> list[dict]:
    """Ventas de ML con envío en la escalera de Flex de cuentas SIN token de ML (MERCADOECOMSA, «otra»)."""
    from rentabilidad.models import VentaEcom
    from rentabilidad.rechequeo_ecom import norm_orden
    out, vistas = [], set()
    for v in db.query(VentaEcom).filter(VentaEcom.excluido == False).order_by(VentaEcom.fecha_creacion_venta, VentaEcom.numero_orden).all():  # noqa: E712
        n, costo = norm_orden(v.numero_orden), float(v.costo_envio or 0)
        if n in vistas or MA.cuenta_de(v.usuario_integracion) or "mercadolibre" not in (v.canal_de_venta or "").lower().replace(" ", "") or not any(abs(costo - e) < 0.01 for e in CE.ESCALERA):
            continue
        vistas.add(n)
        out.append({"fila": None, "orden": n, "cuenta": v.usuario_integracion or "otra", "costo": costo, "fecha": v.fecha_creacion_venta})
    return out


def _correccion_corriendo() -> bool:
    return MA.correccion_costo_cero_corriendo()


def acreditacion_corriendo() -> bool:
    return bool(MA._estado.get("corriendo"))


def lanzar(n: int = TANDA_DEFECTO, hoja_fn=None, mp_get=None, ml_fn=None, sincrono: bool = False, reiniciar: bool = False, pausa: float | None = None, encadenar: bool = True, solo_escalera: bool = False, desde_erp: bool = False, envios_fn=None) -> dict:
    """Arranca el censo en segundo plano y encadena tandas hasta «Censo completo» (o hasta que se frene). No arranca si hay una acreditación corriendo."""
    pausa = PAUSA_ENTRE_TANDAS_SEG if pausa is None else pausa
    with _lock:
        if _estado["corriendo"]:
            return {"status": "ya_corriendo", **estado()}
        if acreditacion_corriendo():
            return {"status": "bloqueada_por_acreditacion", "motivo": "Hay una acreditación de MP corriendo: el censo no arranca mientras tanto (comparten el Sheet y las consultas a MP). Esperá a que termine.", **estado()}
        if _confirmacion["corriendo"]:
            return {"status": "bloqueada_por_acreditacion", "motivo": "Está corriendo la confirmación por Ecom (guarda en el mismo censo): el censo no arranca mientras tanto. Esperá a que termine.", **estado()}
        if _correccion_corriendo():
            return {"status": "bloqueada_por_acreditacion", "motivo": "Está corriendo la corrección de órdenes con costo 0 (escribe en el Sheet): el censo no arranca mientras tanto. Esperá a que termine.", **estado()}
        _parar.clear()
        _estado["corriendo"], _estado["inicio"], _estado["log"], _estado["error"] = True, datetime.now(timezone.utc).isoformat(), ["Inicio del censo."], None
        _estado["progreso"], _estado["frenando"], _estado["termino"] = None, False, None

    corrida: dict = {"ordenes": None, "c": None}

    def avance(res, sin, total):
        """Avance de ESTA corrida: solo las órdenes que esta corrida recorre (el censo guardado trae también las resueltas de corridas anteriores y de otras fuentes: no se cuentan)."""
        o, c_ = corrida["ordenes"], corrida["c"]
        if o is not None and c_ is not None:
            res, sin = sum(1 for k in c_["res"] if k in o), sum(1 for k in c_["sin"] if k in o and k not in c_["res"])
        _estado["progreso"] = {"resueltas": res, "sin_resolver": sin, "total": total}

    def esperar(seg: float) -> None:
        _parar.wait(seg)          # se corta al instante si se frena

    def hilo():
        sin_progreso = seguidas_429 = 0
        try:
            if desde_erp:               # las órdenes del ERP (existan o no en el Sheet): el envío sale de Ecom, el tipo de ML
                from rentabilidad import db as _db
                with _db.sesion() as db_:
                    filas = candidatas_erp(db_)
            else:
                filas = CE.leer_ventas((hoja_fn or MA._hoja_real)())
            if solo_escalera and not desde_erp:               # solo las filas con el monto de la escalera de Flex (4491 / 6291 / 8091), de cualquier mes: las que importan para la corrección de Flex
                filas = [f for f in filas if any(abs(f["costo"] - e) < 0.01 for e in CE.ESCALERA)]
            c = _vacio() if reiniciar else cargar()
            corrida["ordenes"], corrida["c"] = {f["orden"] for f in filas}, c
            mp = None if desde_erp else MA.ClienteMP(mp_get or MA.mp_real(), tope=TOPE_MP)
            ml = (ml_fn or CE._ml_real)()
            if desde_erp:
                envios = envios_fn            # no se reasigna `envios_fn`: dentro de `hilo` lo volvería local y daría UnboundLocalError
                if envios is None:
                    from rentabilidad.envios_ecom import envios_de_ordenes
                    from rentabilidad.ingesta_ecom_api import EcomApiClient
                    cli = EcomApiClient()
                    envios = lambda ped: envios_de_ordenes(cli, ped)  # noqa: E731
                _estado["log"].append(f"{len(filas)} ventas de ML con Costo Envio de la escalera leídas del ERP (solo lectura); ya resueltas: {len(c['res'])}.")
            else:
                _estado["log"].append(f"{len(filas)} ventas de ML leídas del Sheet (solo lectura); ya resueltas: {len(c['res'])}.")
            k = 0
            while True:
                k += 1
                if desde_erp:
                    r = tanda_erp(filas, c, ml, envios, max(1, min(int(n), TANDA_MAX)), guardar_fn=guardar, progreso=lambda t: _estado["log"].append(t), parar=_parar.is_set, avance=avance)
                else:
                    mp.llamadas = 0
                    r = tanda(filas, c, mp, ml, max(1, min(int(n), TANDA_MAX)), guardar_fn=guardar, progreso=lambda t: _estado["log"].append(t), parar=_parar.is_set, avance=avance)
                _estado["resultado"] = r
                avance(0, 0, r["candidatas"])
                t = r["tanda"]
                _estado["log"].append(f"Tanda {k}: {t['filas_procesadas']} filas, {t['consultas_ml']} consultas a ML, {t['consultas_mp']} a MP" + (f" · {t['corte']}" if t["corte"] else ""))
                if r["completo"]:
                    _estado["termino"] = "completo"
                    _estado["log"].append("Censo completo.")
                    break
                if _parar.is_set():
                    _estado["termino"] = "frenado"
                    _estado["log"].append("Frenado por el usuario: lo resuelto quedó guardado; al volver a arrancar sigue desde acá.")
                    break
                if not encadenar:
                    _estado["termino"] = "una_tanda"
                    break
                sin_progreso = sin_progreso + 1 if t["filas_procesadas"] == 0 else 0
                seguidas_429 = seguidas_429 + 1 if "429" in (t["corte"] or "") else 0
                if seguidas_429 >= MAX_TANDAS_SEGUIDAS_CON_429 or sin_progreso >= MAX_TANDAS_SIN_PROGRESO:
                    _estado["termino"] = "cortado"
                    _estado["error"] = ("ML o MP siguen respondiendo 429 tras varias tandas seguidas: se frenó para no insistir. " if seguidas_429 >= MAX_TANDAS_SEGUIDAS_CON_429
                                        else "Dos tandas seguidas sin resolver ninguna fila (ver errores de la tanda): se frenó. ") + "Lo resuelto quedó guardado; volvé a arrancarlo más tarde."
                    _estado["log"].append(_estado["error"])
                    break
                esperar(pausa * (5 if seguidas_429 else 1))
                if _parar.is_set():
                    _estado["termino"] = "frenado"
                    _estado["log"].append("Frenado por el usuario.")
                    break
                if acreditacion_corriendo():          # no debería pasar (la acreditación no arranca con el censo corriendo), pero si pasa se cede el lugar
                    _estado["termino"] = "cedido"
                    _estado["log"].append("Arrancó una acreditación: el censo se detiene y retoma al volver a arrancarlo.")
                    break
        except Exception as e:  # noqa: BLE001
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _estado["log"].append("Error: " + _estado["error"])
        finally:
            _estado["corriendo"], _estado["frenando"] = False, False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="ml-censo-envio", daemon=True).start()
    return {"status": "started", **estado()}


def frenar() -> dict:
    if not _estado["corriendo"]:
        return {"status": "no_corre", **estado()}
    _parar.set()
    _estado["frenando"] = True
    return {"status": "frenando", **estado()}


def corriendo() -> bool:
    return bool(_estado["corriendo"])


def estado() -> dict:
    return {"corriendo": _estado["corriendo"], "frenando": _estado["frenando"], "termino": _estado["termino"], "inicio": _estado["inicio"], "log": _estado["log"][-20:],
            "progreso": _estado["progreso"], "resultado": _estado["resultado"], "error": _estado["error"]}


@router.post("/censo")
async def ep_censo(request: Request, tanda: int = TANDA_DEFECTO, reiniciar: bool = False, solo_escalera: bool = False, desde_erp: bool = False):
    """Arranca el censo por tipo logístico y encadena tandas hasta «Censo completo» (segundo plano; avance y resultado en GET /censo). Solo lectura, solo administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    if not (1 <= tanda <= TANDA_MAX):
        raise HTTPException(status_code=422, detail=f"tanda: entre 1 y {TANDA_MAX}.")
    r = await run_in_threadpool(lambda: lanzar(tanda, reiniciar=reiniciar, solo_escalera=solo_escalera, desde_erp=desde_erp))
    if r.get("status") == "bloqueada_por_acreditacion":
        raise HTTPException(status_code=409, detail=r["motivo"])
    return r


_confirmacion: dict = {"corriendo": False, "inicio": None, "termino": None, "error": None, "log": [], "progreso": None, "resultado": None, "frenando": False}
_parar_confirmacion = threading.Event()
CONFIRMAR_LOTE = 40            # órdenes por consulta a Ecom (rango de fechas corto = consulta liviana)


def confirmacion_estado() -> dict:
    return {**{k: v for k, v in _confirmacion.items() if k != "log"}, "log": _confirmacion["log"][-20:]}


def lanzar_confirmacion(flex_fn=None, cands_fn=None, sincrono: bool = False, lote: int = CONFIRMAR_LOTE) -> dict:
    """Confirmación por Ecom en SEGUNDO PLANO (solo lectura en Ecom): de a `lote` órdenes, guarda en `ecom_flex` después de cada lote (reanudable: lo ya confirmado no se vuelve a pedir). Avance y resultado:
    GET /ml-costo-envio/censo/confirmar-ecom. No arranca con el censo corriendo (comparten lo guardado)."""
    with _lock:
        if _confirmacion["corriendo"]:
            return {"status": "ya_corriendo", **confirmacion_estado()}
        if _estado["corriendo"]:
            return {"status": "bloqueada", "motivo": "El censo está corriendo (guarda en el mismo lugar): esperá a que termine o frenalo.", **confirmacion_estado()}
        _parar_confirmacion.clear()
        _confirmacion["corriendo"], _confirmacion["inicio"], _confirmacion["termino"], _confirmacion["error"] = True, datetime.now(timezone.utc).isoformat(), None, None
        _confirmacion["log"], _confirmacion["progreso"], _confirmacion["resultado"], _confirmacion["frenando"] = ["Inicio de la confirmación por Ecom."], None, None, False

    def hilo():
        try:
            from rentabilidad import db as _db
            if cands_fn is None:
                with _db.sesion() as db:
                    cands = candidatas_sin_token(db)
            else:
                cands = cands_fn()
            fn = flex_fn
            if fn is None:
                from rentabilidad.envios_ecom import flex_de_ordenes
                from rentabilidad.ingesta_ecom_api import EcomApiClient
                cli = EcomApiClient()
                fn = lambda ped: flex_de_ordenes(cli, ped)  # noqa: E731
            c = cargar()
            c.setdefault("ecom_flex", {})
            cands = sorted(cands, key=lambda f: (str(f.get("fecha") or ""), f["orden"]))
            pend = [f for f in cands if f["orden"] not in c["ecom_flex"]]
            _confirmacion["log"].append(f"{len(cands)} ventas de ML sin token con envío de la escalera; por confirmar: {len(pend)}.")
            sin_ubicar: list[str] = []
            for i in range(0, len(pend), max(1, lote)):
                if _parar_confirmacion.is_set():
                    _confirmacion["termino"] = "frenado"
                    _confirmacion["log"].append("Frenado por el usuario: lo confirmado quedó guardado.")
                    break
                r = confirmar_por_ecom(pend[i:i + lote], c, fn, n=lote)
                guardar(c)
                sin_ubicar += r["sin_ubicar_en_ecom"]
                hechas = sum(1 for f in cands if f["orden"] in c["ecom_flex"])
                _confirmacion["progreso"] = {"confirmadas": hechas, "total": len(cands), "sin_ubicar_en_ecom": len(sin_ubicar)}
                _confirmacion["log"].append(f"Lote {i // lote + 1}: {r['confirmadas_por_ecom']} confirmadas de {r['consultadas']}.")
            else:
                _confirmacion["termino"] = "completo"
            _confirmacion["resultado"] = {"candidatas": len(cands), "confirmadas_por_ecom": sum(1 for f in cands if f["orden"] in c["ecom_flex"]), "flex": sum(1 for f in cands if c["ecom_flex"].get(f["orden"]) is True),
                                          "no_flex": sum(1 for f in cands if c["ecom_flex"].get(f["orden"]) is False), "sin_ubicar_en_ecom": sin_ubicar,
                                          "ordenes": [{"orden": f["orden"], "cuenta": f["cuenta"], "fecha": str(f["fecha"]), "envio": f["costo"], "ecom_flex": c["ecom_flex"].get(f["orden"])} for f in cands]}
        except Exception as e:  # noqa: BLE001
            _confirmacion["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _confirmacion["log"].append("Error: " + _confirmacion["error"])
        finally:
            _confirmacion["corriendo"], _confirmacion["frenando"] = False, False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="ml-censo-confirmar-ecom", daemon=True).start()
    return {"status": "started", **confirmacion_estado()}


@router.post("/censo/confirmar-ecom")
async def ep_confirmar_ecom(request: Request):
    """Solo lectura en Ecom, en SEGUNDO PLANO: para las órdenes de ML de cuentas SIN token (MERCADOECOMSA) con envío en la escalera de Flex, dice qué tipo logístico tiene Ecom (filtro `logistic_type = self_service`).
    Responde enseguida; el avance y el resultado se ven en GET /ml-costo-envio/censo/confirmar-ecom; lo confirmado queda en el censo guardado (`ecom_flex`). No cambia el censo de ML ni corrige nada. Solo administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    return await run_in_threadpool(lanzar_confirmacion)


@router.get("/censo/confirmar-ecom")
async def ep_confirmar_ecom_estado(request: Request):
    import ml_consulta
    ml_consulta._admin(request)
    return confirmacion_estado()


@router.post("/censo/confirmar-ecom/frenar")
async def ep_confirmar_ecom_frenar(request: Request):
    import ml_consulta
    ml_consulta._admin(request)
    if not _confirmacion["corriendo"]:
        return {"status": "no_corre", **confirmacion_estado()}
    _parar_confirmacion.set()
    _confirmacion["frenando"] = True
    return {"status": "frenando", **confirmacion_estado()}


def sin_resolver_vs_erp(db, c: dict, motivo: str | None = MOTIVO_SIN_ENVIO_ECOM) -> dict:
    """Las órdenes que el censo dejó «sin resolver» (por defecto las de «Ecom no trae el envío»), cruzadas con el ERP (solo lectura): cuántas el ERP YA no cuenta (reembolsadas / canceladas por estado de pago,
    eliminadas en Ecom, otras exclusiones) y cuáles SIGUEN contando (listadas, con su envío, fecha, cuenta y estado de pago)."""
    from rentabilidad.models import VentaEcom
    from rentabilidad.rechequeo_ecom import norm_orden
    sin = {o: m for o, m in (c.get("sin") or {}).items() if o not in (c.get("res") or {}) and (motivo is None or m == motivo)}
    por: dict[str, list] = {}
    for v in db.query(VentaEcom).filter(VentaEcom.numero_orden.in_(list(sin) or [""])).all():
        por.setdefault(norm_orden(v.numero_orden), []).append(v)
    excluidas: dict[str, dict] = {}
    siguen, no_estan = [], []
    for o in sorted(sin):
        vs = por.get(o) or []
        if not vs:
            no_estan.append(o)
            continue
        vivas = [v for v in vs if not v.excluido]
        if not vivas:
            m = getattr(vs[0].motivo_exclusion, "value", vs[0].motivo_exclusion) or "sin motivo"
            clave = f"ESTADO_PAGO: {vs[0].estado_pago}" if m == "ESTADO_PAGO" else str(m)
            e = excluidas.setdefault(clave, {"ordenes": 0, "envio": 0.0})
            e["ordenes"] += 1
            e["envio"] = round(e["envio"] + sum(float(v.costo_envio or 0) for v in vs), 2)
            continue
        v = vivas[0]
        siguen.append({"numero_orden": o, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "cuenta": MA.cuenta_de(v.usuario_integracion) or (v.usuario_integracion or "otra"), "canal": v.canal_de_venta,
                       "estado_pago": v.estado_pago, "costo_envio": float(v.costo_envio or 0), "facturacion": float(sum((x.precio_final or 0) for x in vivas)), "motivo_censo": sin[o]})
    return {"motivo_filtrado": motivo, "total_sin_resolver": len(sin), "ya_excluidas": excluidas, "ya_excluidas_total": sum(x["ordenes"] for x in excluidas.values()),
            "siguen_contando": siguen, "siguen_contando_total": len(siguen), "siguen_contando_envio": round(sum(x["costo_envio"] for x in siguen), 2), "no_estan_en_el_erp": no_estan}


@router.get("/censo/sin-resolver-erp")
async def ep_sin_resolver_erp(request: Request, motivo: str | None = MOTIVO_SIN_ENVIO_ECOM, todos: bool = False):
    """Solo lectura, solo administrador: cruza las «sin resolver» del censo con el ERP. `?todos=true` incluye cualquier motivo."""
    import ml_consulta
    ml_consulta._admin(request)

    def hacer():
        from rentabilidad import db as _db
        with _db.sesion() as db:
            return sin_resolver_vs_erp(db, cargar(), None if todos else motivo)
    return await run_in_threadpool(hacer)


@router.post("/censo/frenar")
async def ep_censo_frenar(request: Request):
    """Frena el censo (termina la fila en curso y guarda). Solo administrador."""
    import ml_consulta
    ml_consulta._admin(request)
    return frenar()


@router.get("/censo")
async def ep_censo_estado(request: Request):
    import ml_consulta
    ml_consulta._admin(request)
    return estado()


def ventas_con_envio(db, c: dict, monto: float = 8990.0, desde=None) -> dict:
    """Solo lectura: las ventas del ERP con ese Costo Envio exacto (por defecto $8.990) y lo que el censo sabe de cada una. $8.990 NO es un escalón de la escalera que el censo consulta (4491 / 6291 / 8091, `ml_costo_envio.ESCALERA`),
    pero SÍ está en la lista de montos «Flex por monto exacto» de la ingesta y de la corrección de Flex: por eso no se resuelve sola y aparece, si es de ML, como «candidata por monto fuera del censo»."""
    import mp_acreditacion as MA
    from datetime import date as _d
    from rentabilidad.models import VentaEcom
    from rentabilidad.rechequeo_ecom import norm_orden
    filas = []
    for v in db.query(VentaEcom).all():
        if abs(float(v.costo_envio or 0) - monto) > 0.01 or (desde and (not v.fecha_creacion_venta or v.fecha_creacion_venta < desde)):
            continue
        n = norm_orden(v.numero_orden)
        sid = (c.get("res") or {}).get(n)
        tipo = (c.get("envios") or {}).get(sid or "")
        filas.append({"numero_orden": v.numero_orden, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "canal": v.canal_de_venta, "cuenta": MA.cuenta_de(v.usuario_integracion) or (v.usuario_integracion or "otra"),
                      "excluida": bool(v.excluido), "estado_pago": v.estado_pago, "costo_envio": float(v.costo_envio or 0), "en_censo": sid is not None, "tipo_logistico": f"{tipo[0]} / {tipo[1]}" if tipo else None,
                      "motivo_sin_resolver": (c.get("sin") or {}).get(n), "ecom_flex": (c.get("ecom_flex") or {}).get(n)})
    return {"monto": monto, "desde": desde.isoformat() if desde else None, "cantidad": len(filas), "filas": sorted(filas, key=lambda x: (x["fecha"] or "", x["numero_orden"])),
            "por_que": "El censo solo consulta los montos de la escalera (4491 / 6291 / 8091); $8.990 queda afuera aunque la ingesta lo trate como Flex por monto exacto cuando no pudo saber el tipo logístico."}


@router.get("/censo/ventas-con-envio")
async def ep_ventas_con_envio(request: Request, monto: float = 8990.0, desde: str | None = "2026-09-01"):
    """Solo lectura, solo administrador: qué ventas tienen ese Costo Envio (por defecto $8.990) y qué sabe el censo de cada una."""
    import ml_consulta
    from datetime import date as _d
    ml_consulta._admin(request)
    try:
        d = _d.fromisoformat(desde) if desde else None
    except ValueError:
        raise HTTPException(422, "desde: YYYY-MM-DD.")

    def hacer():
        from rentabilidad import db as _db
        with _db.sesion() as db:
            return ventas_con_envio(db, cargar(), monto, d)
    return await run_in_threadpool(hacer)
