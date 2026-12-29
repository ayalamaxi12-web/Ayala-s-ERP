"""Corrección de la comisión y el fee logístico de FRÁVEGA escritos con el criterio «sin IVA (÷ 1,21)» desde el 18/11/2026: ERP (`venta_ecom`) y Sheet «Historial Automatizaciones».

Por qué: la liquidación de Frávega informa comisión y fee logístico NETOS («no incluyen impuestos»; el IVA se aplica contra factura) y el Sheet ya los carga netos (orden 1442452: $125.439,74 = 25,6 % × $489.999, igual a la
liquidación). El motor dividía por 1,21 por fecha sin mirar el canal (orden 1464180: «Comision Venta SIN IVA» $167.140,28 = $202.239,74 ÷ 1,21): el costo quedaba subestimado 17,4 % y la rentabilidad, de más. Decisión de Maxx
(29/12/2026): el ÷ 1,21 aplica SOLO a Mercado Libre (cuentas IT y MT) — `calculators.canal_divide_cargos` — y las filas de Frávega desde el corte vuelven a «como trae Ecom».

Qué hace con cada venta de Frávega con Neto calculado y fecha desde el corte, sin marca «no dividir»: calcula con el motor el Neto con y sin ÷ 1,21 y lo compara con el guardado.
- «fravega_a_corregir»: el guardado coincide con el cálculo SIN IVA → se deshace SOLO la división: Neto y Rentabilidad bajan en (comisión − comisión ÷ 1,21) + (envío − envío ÷ 1,21); % y USD se recalculan desde ahí. No se toca el cheque, IIBB,
  costo, costo por operación ni nada más. Se guarda la marca `cargos_sin_iva = False` («no dividir», la usa el motor y «Criterio de cargos»).
- «fravega_solo_marca»: el guardado ya coincide con el cálculo CON IVA (se cargó antes del deploy del criterio) → solo se pone la marca; sin cambios de importes.
- «no_coincide»: ninguna de las dos (otras diferencias) → se lista y NO se aplica (a mano).
Se lista aparte, sin tocar, lo que queda por verificar canal por canal (Web, Megatone, OnCity, MERCADOECOMSA, resto) y cuánto de la cuenta «otra» es Frávega.

Dos pasos: `simular` (no escribe nada) y `aplicar` (solo después de simular, por tandas, con estado y auditoría del valor anterior en `correccion_iva_cargos` (categorías «fravega_*»), reanudable, se puede frenar). Sheet: SOLO las columnas que
dependen de los cargos, por «Numero Orden». Exclusión mutua con acreditación, «Agregar», censo, costo 0, Flex, la reexpresión de IVA, el cierre ERP vs Sheet y esta misma.
"""
from __future__ import annotations

import threading
import time
import unicodedata
import uuid
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from . import correccion_costo_cero as CC
from .calculators import CORTE_CARGOS_SIN_IVA, IVA_CARGOS, LineaEcomInput, RentabilidadEcomCalculator, canal_divide_cargos
from .db import sesion
from .export_ventas_ecom import _fila
from .models import CorreccionIvaCargos, VentaEcom
from .rechequeo_ecom import norm_orden

COLUMNAS_IVA = ("Neto", "Rentabilidad", "Rentabilidad USD", "% Rentabilidad", "Comision Venta SIN IVA", "Costo Envio SIN IVA", "IVA de cargos recuperable", "Criterio de cargos")
CAMPOS_ERP = ("cargos_sin_iva", "imp_cheque", "iibb", "neto", "costo_total", "rentabilidad", "rentabilidad_usd", "facturacion_usd", "pct_rentabilidad")
TOLERANCIA = Decimal("0.01")
TANDA_DEFECTO, PAUSA_ENTRE_TANDAS_SEG = 100, 2.0
VIGENCIA_SIMULACION_SEG = 3600
MAX_FILAS_TABLA = 400
ETIQUETA = "corrección de cargos de Frávega"
CAT_CORREGIR, CAT_MARCA, CAT_NO_COINCIDE = "fravega_a_corregir", "fravega_solo_marca", "no_coincide"
CATEGORIAS_APLICABLES = (CAT_CORREGIR, CAT_MARCA)

router = APIRouter(prefix="/correccion-cargos-fravega", tags=["correccion-cargos-fravega"])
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


def es_fravega(canal: str | None) -> bool:
    t = unicodedata.normalize("NFKD", str(canal or "").lower()).encode("ascii", "ignore").decode()
    return "fravega" in t


def _calc(calc: RentabilidadEcomCalculator, v, sin_iva: bool):
    return calc.calcular(LineaEcomInput(numero_orden=v.numero_orden, costo_sin_iva=v.costo_sin_iva, comision_venta=v.comision_venta, costo_envio=v.costo_envio, precio_sin_iva=v.precio_sin_iva,
                                        precio_final=v.precio_final, tc=v.tc, fecha=v.fecha_creacion_venta, cargos_sin_iva=sin_iva))


def delta_division(v) -> Decimal:
    """Lo que la división por 1,21 le había sacado al costo: (comisión − comisión ÷ 1,21) + (envío − envío ÷ 1,21)."""
    com, env = v.comision_venta or Decimal(0), v.costo_envio or Decimal(0)
    return (com - com / IVA_CARGOS) + (env - env / IVA_CARGOS)


def deshacer_division(v) -> None:
    """Pone la venta «como trae Ecom»: SOLO baja Neto y Rentabilidad en `delta_division`, recalcula % y USD desde ahí y marca `cargos_sin_iva = False`. No toca cheque, IIBB, costo ni costo por operación."""
    d = delta_division(v)
    v.neto = v.neto - d
    v.rentabilidad = v.rentabilidad - d
    q, tc = v.precio_sin_iva or Decimal(0), v.tc or Decimal(0)
    v.pct_rentabilidad = (v.rentabilidad / q) if q else Decimal(0)
    if tc:
        v.rentabilidad_usd = v.rentabilidad / tc
    v.cargos_sin_iva = False


def simular(db: Session, hoja_numeros: set | None = None) -> dict:
    """Arma el plan SIN escribir nada. `hoja_numeros`: números de orden del Sheet (None = no se pudo leer)."""
    calc = RentabilidadEcomCalculator(db)
    corregir: list[dict] = []
    no_coincide: list[dict] = []
    ya = 0
    pendientes: dict = {}                  # canales por verificar: «canal · cuenta» → filas / cargos / lo que sobraría
    otra_por_canal: dict = {}
    ventas = sorted(db.query(VentaEcom).all(), key=lambda x: (x.fecha_creacion_venta or date.min, x.numero_orden))
    for v in ventas:
        if v.neto is None:
            continue
        cuenta = _cuenta(v)
        if cuenta == "otra":
            o = otra_por_canal.setdefault(v.canal_de_venta or "(sin canal)", {"filas": 0, "es_fravega": es_fravega(v.canal_de_venta)})
            o["filas"] += 1
        if v.fecha_creacion_venta is None or v.fecha_creacion_venta < CORTE_CARGOS_SIN_IVA:
            continue
        if not es_fravega(v.canal_de_venta):
            if not canal_divide_cargos(v.canal_de_venta, v.usuario_integracion) and v.cargos_sin_iva is not False and not v.excluido:
                r_sin = _calc(calc, v, True)
                if (r_sin.neto - v.neto).copy_abs() <= TOLERANCIA:            # guardada con ÷ 1,21: cuánto sobraría de rentabilidad si no correspondiera
                    k = f"{v.canal_de_venta or '(sin canal)'} · {cuenta}"
                    d = pendientes.setdefault(k, {"filas": 0, "comision": 0.0, "envio": 0.0, "rentabilidad_que_sobraria_si_no_correspondiera": 0.0})
                    d["filas"] += 1
                    d["comision"] = round(d["comision"] + float(v.comision_venta or 0), 2)
                    d["envio"] = round(d["envio"] + float(v.costo_envio or 0), 2)
                    d["rentabilidad_que_sobraria_si_no_correspondiera"] = round(d["rentabilidad_que_sobraria_si_no_correspondiera"] + float(delta_division(v)), 2)
            continue
        if v.cargos_sin_iva is False:
            ya += 1
            continue
        n = norm_orden(v.numero_orden)
        r_sin, r_con = _calc(calc, v, True), _calc(calc, v, False)
        com, env = v.comision_venta or Decimal(0), v.costo_envio or Decimal(0)
        if (r_sin.neto - v.neto).copy_abs() <= TOLERANCIA:
            cat, sobraba = CAT_CORREGIR, delta_division(v)
        elif (r_con.neto - v.neto).copy_abs() <= TOLERANCIA:
            cat, sobraba = CAT_MARCA, Decimal(0)
        else:
            cat, sobraba = CAT_NO_COINCIDE, Decimal(0)
        fila = {"numero_orden": v.numero_orden, "venta_id": v.id, "categoria": cat, "fecha": v.fecha_creacion_venta.isoformat(), "cuenta": cuenta, "canal": v.canal_de_venta, "excluido": bool(v.excluido),
                "comision": float(com), "costo_envio": float(env), "neto_viejo": float(v.neto), "neto_nuevo": float(v.neto - sobraba), "rentabilidad_vieja": float(v.rentabilidad or 0),
                "rentabilidad_nueva": float((v.rentabilidad or 0) - sobraba), "rentabilidad_que_sobraba": round(float(sobraba), 2), "por_comision": round(float(com - com / IVA_CARGOS) if cat == CAT_CORREGIR else 0.0, 2),
                "por_envio": round(float(env - env / IVA_CARGOS) if cat == CAT_CORREGIR else 0.0, 2), "en_sheet": (n in hoja_numeros) if hoja_numeros is not None else None}
        if cat == CAT_NO_COINCIDE:
            fila["neto_con_iva_calculado"], fila["neto_sin_iva_calculado"] = float(r_con.neto), float(r_sin.neto)
            no_coincide.append(fila)
        else:
            corregir.append(fila)
    cuentan = [p for p in corregir if not p["excluido"]]
    por: dict = {"categoria": {}, "canal_y_cuenta": {}, "mes": {}, "cuenta_y_mes": {}}

    def sumar(dic, k, p):
        d = dic.setdefault(k, {"filas": 0, "rentabilidad_que_sobraba": 0.0, "por_comision": 0.0, "por_envio": 0.0})
        d["filas"] += 1
        for c in ("rentabilidad_que_sobraba", "por_comision", "por_envio"):
            d[c] = round(d[c] + p[c], 2)
    for p in cuentan:
        mes = p["fecha"][:7]
        sumar(por["categoria"], p["categoria"], p)
        sumar(por["canal_y_cuenta"], f"{p['canal']} · {p['cuenta']}", p)
        sumar(por["mes"], mes, p)
        sumar(por["cuenta_y_mes"], f"{p['cuenta']} · {mes}", p)
    fra_otra = sum(o["filas"] for o in otra_por_canal.values() if o["es_fravega"])
    tot_otra = sum(o["filas"] for o in otra_por_canal.values())
    res = {"sheet_leido": hoja_numeros is not None, "corte": CORTE_CARGOS_SIN_IVA.isoformat(),
           "resumen": {"se_corrigen": len(corregir), "ya_con_marca_no_dividir": ya, "excluidas_no_cuentan": len(corregir) - len(cuentan), "a_corregir_importes": sum(1 for p in corregir if p["categoria"] == CAT_CORREGIR),
                       "solo_marca": sum(1 for p in corregir if p["categoria"] == CAT_MARCA), "no_coincide_a_mano": len(no_coincide),
                       "rentabilidad_que_sobraba": round(sum(p["rentabilidad_que_sobraba"] for p in cuentan), 2), "por_comision": round(sum(p["por_comision"] for p in cuentan), 2), "por_envio": round(sum(p["por_envio"] for p in cuentan), 2),
                       "por_categoria": dict(sorted(por["categoria"].items())), "por_canal_y_cuenta": dict(sorted(por["canal_y_cuenta"].items())), "por_mes": dict(sorted(por["mes"].items())),
                       "por_cuenta_y_mes": dict(sorted(por["cuenta_y_mes"].items())),
                       "cuenta_otra": {"filas": tot_otra, "de_ellas_fravega": fra_otra, "por_canal": dict(sorted(otra_por_canal.items(), key=lambda x: -x[1]["filas"]))},
                       "canales_por_verificar": dict(sorted(pendientes.items()))},
           "corregir": corregir, "no_coincide": no_coincide}
    res["informe"] = informe(res)
    return res


def _p(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def informe(res: dict) -> str:
    r = res["resumen"]
    o = r["cuenta_otra"]
    L = ["CORRECCIÓN DE COMISIÓN Y FEE LOGÍSTICO DE FRÁVEGA (volver a «como trae Ecom», sin ÷ 1,21) — SIMULACIÓN, no se escribió nada",
         f"Desde {res['corte']}. El ÷ 1,21 queda solo para Mercado Libre IT y MT. No cambia cheque, IIBB, costo ni costo por operación.",
         f"Se corrigen: {r['se_corrigen']} ventas ({r['a_corregir_importes']} con cambio de importes · {r['solo_marca']} solo marca) · ya con marca «no dividir»: {r['ya_con_marca_no_dividir']} · excluidas (no cuentan): {r['excluidas_no_cuentan']} · a mano (no coincide): {r['no_coincide_a_mano']}",
         f"Rentabilidad que sobraba (solo ventas que cuentan): $ {_p(r['rentabilidad_que_sobraba'])} = comisión {_p(r['por_comision'])} + fee logístico / envío {_p(r['por_envio'])}",
         f"De la cuenta «otra» ({o['filas']} filas con Neto), {o['de_ellas_fravega']} son Frávega; el resto por canal:"]
    L += [f"  {k}: {v['filas']} filas{' (Frávega)' if v['es_fravega'] else ''}" for k, v in o["por_canal"].items()]
    L += ["", "Por canal y cuenta:"] + [f"  {k}: {v['filas']} filas · rentabilidad que sobraba {_p(v['rentabilidad_que_sobraba'])} (comisión {_p(v['por_comision'])} · envío {_p(v['por_envio'])})" for k, v in r["por_canal_y_cuenta"].items()]
    L += ["", "Por mes:"] + [f"  {k}: {v['filas']} filas · {_p(v['rentabilidad_que_sobraba'])}" for k, v in r["por_mes"].items()]
    L += ["", "Por cuenta y mes:"] + [f"  {k}: {v['filas']} · {_p(v['rentabilidad_que_sobraba'])}" for k, v in r["por_cuenta_y_mes"].items()]
    L += ["", "POR VERIFICAR CANAL POR CANAL (guardadas con ÷ 1,21; NO se tocan; desde ahora el motor tampoco las divide):"]
    L += [f"  {k}: {v['filas']} filas · comisión {_p(v['comision'])} · envío {_p(v['envio'])} · rentabilidad que sobraría {_p(v['rentabilidad_que_sobraria_si_no_correspondiera'])}" for k, v in r["canales_por_verificar"].items()]
    L += ["", f"NO COINCIDE ({r['no_coincide_a_mano']}) — no se aplican — orden · fecha · neto guardado · con IVA / sin IVA calculado:"]
    L += [f"  {p['numero_orden']} · {p['fecha']} · {_p(p['neto_viejo'])} · {_p(p['neto_con_iva_calculado'])} / {_p(p['neto_sin_iva_calculado'])}" for p in res["no_coincide"][:MAX_FILAS_TABLA]]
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
    hechas = {r.numero_orden for r in db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.estado == "completa", CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES)).all()}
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
    for r in db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.lote == lote, CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES)).all():
        out[r.estado] = out.get(r.estado, 0) + 1
    out["total"] = sum(out.values())
    return out


def lote_pendiente(db: Session) -> str | None:
    r = db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.estado.in_(("pendiente", "erp_ok")), CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES)).order_by(CorreccionIvaCargos.creado.desc()).first()
    return r.lote if r else None


def aplicar_tanda(db_factory, hoja, lote: str, n: int, costo_operacion_fn, parar=lambda: False) -> dict:
    """Hasta `n` filas pendientes: ERP (marca `cargos_sin_iva = False` y, si el guardado estaba dividido, `deshacer_division`; commit) y después el Sheet (valores anteriores guardados). Reanudable; lo `completa` no se vuelve a tocar."""
    hechas = 0
    pend_sheet: list[tuple[int, str, dict, str]] = []
    with db_factory() as db:
        filas = db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.lote == lote, CorreccionIvaCargos.estado.in_(("pendiente", "erp_ok")), CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES)).order_by(CorreccionIvaCargos.numero_orden).limit(n).all()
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
                    if c.categoria == CAT_CORREGIR:
                        deshacer_division(v)
                    else:
                        v.cargos_sin_iva = False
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
        threading.Thread(target=hilo, name="correccion-cargos-fravega", daemon=True).start()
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
def _job_simular(job_id: str) -> None:
    j = _simulaciones[job_id]
    try:
        numeros = None
        try:
            j["log"].append("Leyendo el Sheet (solo lectura)...")
            numeros = set(CC._hoja().numeros)
        except Exception as e:  # noqa: BLE001
            j["log"].append(f"No se pudo leer el Sheet ({type(e).__name__}): la simulación es solo del ERP.")
        with sesion() as db:
            res = simular(db, numeros)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['se_corrigen']} ventas de Frávega se corrigen.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular() -> dict:
    """Simulación: no escribe nada."""
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"ccfv_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular, args=(job_id,), daemon=True).start()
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
        raise HTTPException(409, "No hay nada para corregir (todo se corrigió ya).")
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
