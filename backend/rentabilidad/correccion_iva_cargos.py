"""Reexpresión de TODO el histórico con el criterio «comisión y envío SIN IVA (÷ 1,21)»: ERP (`venta_ecom`) y Sheet «Historial Automatizaciones».

Por qué: desde el 18/11/2026 (`calculators.CORTE_CARGOS_SIN_IVA`, #187) el motor toma la comisión y el envío que trae Ecom (con IVA) sin IVA; las ventas anteriores se calcularon como siempre, con IVA, y su Neto y su
Rentabilidad quedaron por debajo de lo real (17,4 % de comisión + envío). Decisión de Maxx (29/12/2026): reexpresar todo con el mismo criterio. Se marca cada venta (`venta_ecom.cargos_sin_iva = True`): el motor, el export al Sheet
y «Criterio de cargos» usan la marca antes que la fecha. NO cambia el impuesto al cheque (1,2 % sobre el precio con IVA) ni el costo por operación de Ecom ($149,12 tal cual): quedan como están hasta que Maxx confirme.

Qué filas: las ventas con Neto calculado (1) anteriores al corte sin marca («anterior_al_corte») y (2) desde el corte cuyo Neto guardado NO coincide con el recalculado («desde_el_corte_no_coincide»: cargadas antes del deploy del
#187 con el criterio viejo, o con otra tasa u OP). Las del punto 2 se listan aparte y se aplican igual: el informe separa lo que cambia por comisión, por envío y por otros efectos.

Dos pasos: `simular` (no escribe nada) y `aplicar` (solo después de simular, por tandas, con estado y auditoría del valor anterior en `correccion_iva_cargos`, reanudable, se puede frenar). Aplicar: marca + `recalcular_venta_ecom` y, en
el Sheet, SOLO las columnas que dependen de los cargos, por «Numero Orden» (sin tocar encabezados ni columnas de acreditación MP). Solo ERP y Sheet. Exclusión mutua con acreditación, «Agregar», censo, costo 0, Flex y esta misma.
"""
from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from . import correccion_costo_cero as CC
from .calculators import CORTE_CARGOS_SIN_IVA, IVA_CARGOS, LineaEcomInput, RentabilidadEcomCalculator, canal_divide_cargos, criterio_sin_iva
from .db import sesion
from .export_ventas_ecom import _fila
from .models import CorreccionIvaCargos, VentaEcom
from .rechequeo_ecom import norm_orden

# Columnas del Sheet que dependen de los cargos con/sin IVA (imp ch, IIBB, Costo Total y Costo por Operacion NO cambian con el criterio: no se escriben).
COLUMNAS_IVA = ("Neto", "Rentabilidad", "Rentabilidad USD", "% Rentabilidad", "Comision Venta SIN IVA", "Costo Envio SIN IVA", "IVA de cargos recuperable", "Criterio de cargos")
CAMPOS_ERP = ("cargos_sin_iva", "imp_cheque", "iibb", "neto", "costo_total", "rentabilidad", "rentabilidad_usd", "facturacion_usd", "pct_rentabilidad")
TOLERANCIA = Decimal("0.01")
TANDA_DEFECTO, PAUSA_ENTRE_TANDAS_SEG = 100, 2.0
VIGENCIA_SIMULACION_SEG = 3600
MAX_FILAS_TABLA = 400
ETIQUETA = "reexpresión de IVA de cargos"

router = APIRouter(prefix="/correccion-iva-cargos", tags=["correccion-iva-cargos"])
_lock = threading.Lock()
_estado: dict = {"corriendo": False, "lote": None, "log": [], "error": None, "termino": None, "frenando": False}
_parar = threading.Event()
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}


def _cuenta(v) -> str:
    try:
        import mp_acreditacion as MA
        return MA.cuenta_de(v.usuario_integracion) or "otra"
    except Exception:  # noqa: BLE001
        return "otra"


def _mes(fecha) -> str:
    return fecha.isoformat()[:7] if fecha else "sin fecha"


def recalcular_sin_iva(calc: RentabilidadEcomCalculator, v):
    """Lo que daría el motor con comisión y envío SIN IVA, con los datos que la venta ya tiene (mismo cálculo que `recalcular_venta_ecom`), sin tocar la venta."""
    return calc.calcular(LineaEcomInput(numero_orden=v.numero_orden, costo_sin_iva=v.costo_sin_iva, comision_venta=v.comision_venta, costo_envio=v.costo_envio, precio_sin_iva=v.precio_sin_iva,
                                        precio_final=v.precio_final, tc=v.tc, fecha=v.fecha_creacion_venta, cargos_sin_iva=True))


def simular(db: Session, hoja_numeros: set | None = None, solo_mes: str | None = None) -> dict:
    """Arma el plan SIN escribir nada. `hoja_numeros`: números de orden del Sheet (None = no se pudo leer). `solo_mes` («2026-09»): solo las ventas de ese mes (Simular y Aplicar propios de cada mes); None = todo el histórico."""
    calc = RentabilidadEcomCalculator(db)
    corregir: list[dict] = []
    ya = no_ml = 0
    for v in sorted(db.query(VentaEcom).all(), key=lambda x: (x.fecha_creacion_venta or date.min, x.numero_orden)):
        if v.neto is None or (solo_mes and _mes(v.fecha_creacion_venta) != solo_mes):
            continue
        if not canal_divide_cargos(v.canal_de_venta, v.usuario_integracion):      # el ÷ 1,21 es solo de Mercado Libre IT / MT (Frávega, Web, OnCity, MERCADOECOMSA… no se tocan)
            no_ml += 1
            continue
        n = norm_orden(v.numero_orden)
        antes = v.fecha_creacion_venta is None or v.fecha_creacion_venta < CORTE_CARGOS_SIN_IVA
        r = recalcular_sin_iva(calc, v)
        dif_neto = (r.neto - v.neto).copy_abs()
        if antes and not v.cargos_sin_iva:
            cat = "anterior_al_corte"
        elif dif_neto > TOLERANCIA:
            cat = "desde_el_corte_no_coincide"
        else:
            ya += 1
            continue
        com, env = v.comision_venta or Decimal(0), v.costo_envio or Decimal(0)
        # lo que cambia, por causa: comisión y envío pasan a ÷1,21 solo si la venta todavía los tenía con IVA (anterior al corte y sin marca); el resto es «otros efectos» del recálculo (tasas, OP).
        con_iva = antes and not v.cargos_sin_iva
        por_com, por_env = ((com - com / IVA_CARGOS), (env - env / IVA_CARGOS)) if con_iva else (Decimal(0), Decimal(0))
        impacto = r.rentabilidad - (v.rentabilidad or Decimal(0))
        corregir.append({"numero_orden": v.numero_orden, "venta_id": v.id, "categoria": cat, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "cuenta": _cuenta(v), "canal": v.canal_de_venta,
                         "excluido": bool(v.excluido), "comision": float(com), "costo_envio": float(env), "neto_viejo": float(v.neto), "neto_nuevo": float(r.neto), "rentabilidad_vieja": float(v.rentabilidad or 0),
                         "rentabilidad_nueva": float(r.rentabilidad), "impacto_rentabilidad": round(float(impacto), 2), "por_comision": round(float(por_com), 2), "por_envio": round(float(por_env), 2),
                         "otros_efectos": round(float(impacto - por_com - por_env), 2), "en_sheet": (n in hoja_numeros) if hoja_numeros is not None else None})
    cuentan = [p for p in corregir if not p["excluido"]]
    por: dict = {"categoria": {}, "cuenta": {}, "mes": {}, "cuenta_y_mes": {}}

    def sumar(dic, k, p):
        d = dic.setdefault(k, {"filas": 0, "impacto_rentabilidad": 0.0, "por_comision": 0.0, "por_envio": 0.0, "otros_efectos": 0.0})
        d["filas"] += 1
        for c in ("impacto_rentabilidad", "por_comision", "por_envio", "otros_efectos"):
            d[c] = round(d[c] + p[c], 2)
    for p in cuentan:
        mes = (p["fecha"] or "sin fecha")[:7]
        sumar(por["categoria"], p["categoria"], p)
        sumar(por["cuenta"], p["cuenta"], p)
        sumar(por["mes"], mes, p)
        sumar(por["cuenta_y_mes"], f"{p['cuenta']} · {mes}", p)
    desde = [p for p in corregir if p["categoria"] == "desde_el_corte_no_coincide"]
    res = {"mes": solo_mes, "sheet_leido": hoja_numeros is not None, "corte": CORTE_CARGOS_SIN_IVA.isoformat(),
           "resumen": {"se_reexpresan": len(corregir), "ya_consistentes": ya, "no_es_ml_it_mt_no_se_toca": no_ml, "excluidas_no_cuentan": len(corregir) - len(cuentan), "anterior_al_corte": sum(1 for p in corregir if p["categoria"] == "anterior_al_corte"),
                       "desde_el_corte_no_coincide": len(desde), "impacto_total_rentabilidad": round(sum(p["impacto_rentabilidad"] for p in cuentan), 2),
                       "por_comision": round(sum(p["por_comision"] for p in cuentan), 2), "por_envio": round(sum(p["por_envio"] for p in cuentan), 2), "otros_efectos": round(sum(p["otros_efectos"] for p in cuentan), 2),
                       "por_categoria": dict(sorted(por["categoria"].items())), "por_cuenta": dict(sorted(por["cuenta"].items())), "por_mes": dict(sorted(por["mes"].items())),
                       "por_cuenta_y_mes": dict(sorted(por["cuenta_y_mes"].items()))},
           "corregir": corregir, "desde_el_corte_no_coincide": desde}
    res["informe"] = informe(res)
    return res


def _p(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def informe(res: dict) -> str:
    r = res["resumen"]
    L = ["REEXPRESIÓN DE COMISIÓN Y ENVÍO SIN IVA (÷ 1,21) — SIMULACIÓN, no se escribió nada",
         f"Criterio vigente desde {res['corte']}; acá se aplica a " + (f"las ventas de {res['mes']} solamente" if res.get("mes") else "TODO el histórico") + f". El impuesto al cheque (1,2 % sobre precio con IVA) y el costo por operación de Ecom NO cambian.",
         f"Se reexpresan: {r['se_reexpresan']} ventas ({r['anterior_al_corte']} anteriores al corte · {r['desde_el_corte_no_coincide']} desde el corte con Neto que no coincide) · ya consistentes: {r['ya_consistentes']} · de las que {r['excluidas_no_cuentan']} están excluidas (no cuentan).",
         f"Impacto en la rentabilidad (solo ventas que cuentan): $ {_p(r['impacto_total_rentabilidad'])} = por comisión {_p(r['por_comision'])} + por envío {_p(r['por_envio'])} + otros efectos del recálculo {_p(r['otros_efectos'])}", "", "Por cuenta:"]
    L += [f"  {k}: {v['filas']} filas · rentabilidad {_p(v['impacto_rentabilidad'])} (comisión {_p(v['por_comision'])} · envío {_p(v['por_envio'])} · otros {_p(v['otros_efectos'])})" for k, v in r["por_cuenta"].items()]
    L += ["", "Por mes:"] + [f"  {k}: {v['filas']} filas · rentabilidad {_p(v['impacto_rentabilidad'])} (comisión {_p(v['por_comision'])} · envío {_p(v['por_envio'])} · otros {_p(v['otros_efectos'])})" for k, v in r["por_mes"].items()]
    L += ["", "Por cuenta y mes:"] + [f"  {k}: {v['filas']} · {_p(v['impacto_rentabilidad'])}" for k, v in r["por_cuenta_y_mes"].items()]
    L += ["", f"DESDE EL CORTE CON NETO QUE NO COINCIDE ({r['desde_el_corte_no_coincide']}) — orden · fecha · cuenta · neto guardado → recalculado · otros efectos:"]
    L += [f"  {p['numero_orden']} · {p['fecha']} · {p['cuenta']} · {_p(p['neto_viejo'])} → {_p(p['neto_nuevo'])} · {_p(p['otros_efectos'])}" for p in res["desde_el_corte_no_coincide"][:MAX_FILAS_TABLA]]
    return "\n".join(L)


# ───────────────────────── exclusión mutua ─────────────────────────
def corriendo() -> bool:
    return bool(_estado["corriendo"])


def bloqueos(agregar_corriendo=lambda: False) -> list[str]:
    out = [b for b in CC.bloqueos(agregar_corriendo) if ETIQUETA not in b]
    if CC._estado["corriendo"]:
        out.append("está corriendo la corrección de órdenes con costo 0")
    return out


# ───────────────────────── aplicación ─────────────────────────
def _ahora() -> datetime:
    return CC._ahora()


def preparar_lote(db: Session, plan: list[dict]) -> str:
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    hechas = {r.numero_orden for r in db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.estado == "completa").all()}
    for p in plan:
        if p["numero_orden"] in hechas:
            continue
        db.add(CorreccionIvaCargos(lote=lote, numero_orden=p["numero_orden"], venta_id=p["venta_id"], cuenta=p["cuenta"], categoria=p["categoria"], estado="pendiente",
                                   neto_viejo=CC._num(p.get("neto_viejo")), neto_nuevo=CC._num(p.get("neto_nuevo")), rentabilidad_vieja=CC._num(p.get("rentabilidad_vieja")),
                                   rentabilidad_nueva=CC._num(p.get("rentabilidad_nueva")), creado=_ahora(), actualizado=_ahora()))
    db.flush()
    return lote


def conteo_lote(db: Session, lote: str) -> dict:
    out: dict = {}
    for r in db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.lote == lote).all():
        out[r.estado] = out.get(r.estado, 0) + 1
    out["total"] = sum(out.values())
    return out


def lote_pendiente(db: Session) -> str | None:
    r = db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.estado.in_(("pendiente", "erp_ok"))).order_by(CorreccionIvaCargos.creado.desc()).first()
    return r.lote if r else None


def aplicar_tanda(db_factory, hoja, lote: str, n: int, costo_operacion_fn, parar=lambda: False) -> dict:
    """Hasta `n` filas pendientes: ERP (marca `cargos_sin_iva` + `recalcular_venta_ecom`, commit) y después el Sheet (valores anteriores guardados). Reanudable; lo `completa` no se vuelve a tocar."""
    from .persistencia import recalcular_venta_ecom
    hechas = 0
    pend_sheet: list[tuple[int, str, dict, str]] = []
    with db_factory() as db:
        filas = db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.lote == lote, CorreccionIvaCargos.estado.in_(("pendiente", "erp_ok"))).order_by(CorreccionIvaCargos.numero_orden).limit(n).all()
        cop = costo_operacion_fn(db)
        titulos = list(hoja.encabezados) if hoja is not None else []
        for c in filas:
            if parar():
                break
            try:
                v = db.get(VentaEcom, c.venta_id)
                if v is None:
                    c.estado, c.error = "omitida", "la venta ya no existe en el ERP"
                    continue
                if c.estado == "pendiente":
                    if v.neto is None:
                        c.estado, c.error = "omitida", "la orden no tiene Neto calculado (primero corregí su costo)"
                        continue
                    c.valores_erp_viejos = {k: (str(getattr(v, k)) if getattr(v, k) is not None else None) for k in CAMPOS_ERP}
                    c.neto_viejo, c.rentabilidad_vieja = v.neto, v.rentabilidad
                    v.cargos_sin_iva = True
                    recalcular_venta_ecom(db, v)
                    c.neto_nuevo, c.rentabilidad_nueva = v.neto, v.rentabilidad
                c.estado, c.actualizado = "erp_ok", _ahora()
                db.commit()
                filas_sheet = hoja.filas_por_numero.get(norm_orden(c.numero_orden), []) if hoja is not None else []
                if hoja is None or not filas_sheet:
                    c.sheet_estado, c.estado = ("sin_sheet" if hoja is None else "no_esta_en_el_sheet"), "completa"
                else:
                    f = _fila(v, cop)
                    vals = {t: ("" if f.get(t) is None else f[t]) for t in COLUMNAS_IVA if t in titulos}
                    if not vals:
                        c.sheet_estado, c.estado = "sin_columnas", "completa"
                    else:
                        pend_sheet.extend((fila, c.numero_orden, vals, c.id) for fila in filas_sheet)
                hechas += 1
            except Exception as e:  # noqa: BLE001
                db.rollback()
                c = db.get(CorreccionIvaCargos, c.id)
                c.estado, c.error = "error", f"{type(e).__name__}: {str(e)[:200]}"
                db.commit()
        db.commit()
        if pend_sheet:
            try:
                res = CC._escribir_sheet(hoja, [(f, o, v) for f, o, v, _ in pend_sheet])
            except Exception as e:  # noqa: BLE001 -- el ERP ya está corregido: queda `erp_ok` y el Sheet se reintenta al reanudar
                res = {}
                for _, o, _, cid in pend_sheet:
                    db.get(CorreccionIvaCargos, cid).error = f"Sheet: {type(e).__name__}: {str(e)[:150]}"
                db.commit()
            for _, o, _, cid in pend_sheet:
                x = db.get(CorreccionIvaCargos, cid)
                if o in res:
                    x.sheet_estado = res[o]["estado"]
                    x.valores_sheet_viejos = res[o]["viejos"]
                    if res[o]["estado"] == "escrita":
                        x.estado, x.error = "completa", None
                    else:
                        x.estado, x.error = "error", "Sheet: la fila ya no es esa orden: no se escribió; el ERP sí quedó corregido"
                x.actualizado = _ahora()
            db.commit()
    return {"procesadas": hechas}


def correr_lote(lote: str, hoja_fn, db_factory=sesion, costo_operacion_fn=None, n: int = TANDA_DEFECTO, pausa: float = PAUSA_ENTRE_TANDAS_SEG, sincrono: bool = False,
                agregar_corriendo=lambda: False) -> dict:
    from .rechequeo_ecom import costo_operacion_vigente
    costo_operacion_fn = costo_operacion_fn or costo_operacion_vigente
    with _lock:
        if _estado["corriendo"]:
            return {"status": "ya_corriendo", **estado()}
        b = bloqueos(agregar_corriendo)
        if b:
            return {"status": "bloqueada", "motivo": "No se puede aplicar ahora: " + "; ".join(b) + ". Comparten cuota y escrituras al Sheet: esperá a que terminen.", **estado()}
        _parar.clear()
        _estado.update(corriendo=True, lote=lote, log=["Inicio de la aplicación."], error=None, termino=None, frenando=False)

    def hilo():
        try:
            hoja = hoja_fn()
            k = 0
            while True:
                k += 1
                r = aplicar_tanda(db_factory, hoja, lote, n, costo_operacion_fn, _parar.is_set)
                with db_factory() as db:
                    cnt = conteo_lote(db, lote)
                _estado["log"].append(f"Tanda {k}: {r['procesadas']} órdenes · {cnt}")
                if not cnt.get("pendiente") and not cnt.get("erp_ok"):
                    _estado["termino"] = "completo"
                    break
                if _parar.is_set():
                    _estado["termino"] = "frenado"
                    break
                if r["procesadas"] == 0:
                    _estado["termino"], _estado["error"] = "cortado", "Una tanda sin avanzar: se frenó (ver las filas con error). Lo hecho quedó guardado; «Reanudar» reintenta."
                    break
                _parar.wait(pausa)
                if _parar.is_set():
                    _estado["termino"] = "frenado"
                    break
                if bloqueos(agregar_corriendo):
                    _estado["termino"] = "cedido"
                    _estado["log"].append("Arrancó otra tarea pesada: se detiene; «Reanudar» sigue desde acá.")
                    break
                hoja = hoja_fn()
        except Exception as e:  # noqa: BLE001
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _estado["log"].append("Error: " + _estado["error"])
        finally:
            _estado["corriendo"], _estado["frenando"] = False, False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="correccion-iva-cargos", daemon=True).start()
    return {"status": "started", **estado()}


def frenar() -> dict:
    if not _estado["corriendo"]:
        return {"status": "no_corre", **estado()}
    _parar.set()
    _estado["frenando"] = True
    return {"status": "frenando", **estado()}


def estado(db_factory=sesion) -> dict:
    out = {"corriendo": _estado["corriendo"], "frenando": _estado["frenando"], "lote": _estado["lote"], "termino": _estado["termino"], "error": _estado["error"], "log": _estado["log"][-15:],
           "conteo": None, "reanudable": None}
    try:
        with db_factory() as db:
            lote = _estado["lote"] or lote_pendiente(db)
            if lote:
                out["conteo"], out["lote"], out["reanudable"] = conteo_lote(db, lote), lote, lote_pendiente(db)
    except Exception as e:  # noqa: BLE001
        out["error"] = out["error"] or f"{type(e).__name__}: no se pudo leer el estado"
    return out


# ───────────────────────── endpoints ─────────────────────────
def _job_simular(job_id: str, mes: str | None = None) -> None:
    j = _simulaciones[job_id]
    try:
        numeros = None
        try:
            j["log"].append("Leyendo el Sheet (solo lectura)...")
            numeros = set(CC._hoja().numeros)
        except Exception as e:  # noqa: BLE001
            j["log"].append(f"No se pudo leer el Sheet ({type(e).__name__}): la simulación es solo del ERP.")
        with sesion() as db:
            res = simular(db, numeros, mes)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo{(' (' + mes + ')') if mes else ''}: {res['resumen']['se_reexpresan']} ventas se reexpresan.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular(mes: str | None = None) -> dict:
    """Simulación: no escribe nada. `?mes=2026-09` limita a ese mes (el Aplicar de esa simulación toca solo ese mes)."""
    if mes is not None and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mes):
        raise HTTPException(422, "mes: AAAA-MM (por ejemplo 2026-09).")
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"cciv_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular, args=(job_id, mes), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_simular_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or time.time() - j.get("en", 0) > VIGENCIA_SIMULACION_SEG:
        raise HTTPException(409, "Primero hay que simular (esa simulación no existe, ya se usó o pasó más de una hora): apretá «Simular».")
    b = bloqueos(CC._agregar_corriendo)
    if b or _estado["corriendo"]:
        raise HTTPException(409, "No se puede aplicar ahora: " + ("; ".join(b) if b else "ya hay una aplicación corriendo") + ".")
    with sesion() as db:
        lote = preparar_lote(db, j["result"]["corregir"])
        total = conteo_lote(db, lote)["total"]
    _simulaciones.pop(str(payload["revision_id"]), None)
    if not total:
        raise HTTPException(409, "No hay nada para reexpresar (todo se reexpresó ya).")
    r = correr_lote(lote, CC._hoja, agregar_corriendo=CC._agregar_corriendo)
    if r.get("status") == "bloqueada":
        raise HTTPException(409, r["motivo"])
    return r


@router.post("/reanudar")
def ep_reanudar() -> dict:
    with sesion() as db:
        lote = lote_pendiente(db)
    if not lote:
        raise HTTPException(409, "No hay una aplicación a medias para reanudar.")
    r = correr_lote(lote, CC._hoja, agregar_corriendo=CC._agregar_corriendo)
    if r.get("status") == "bloqueada":
        raise HTTPException(409, r["motivo"])
    return r


@router.post("/frenar")
def ep_frenar() -> dict:
    return frenar()


@router.get("/progreso")
def ep_progreso() -> dict:
    return estado()
