"""Sincroniza con el Sheet las filas de FRÁVEGA: que TODAS las columnas reflejen lo mismo que el ERP usó para el Neto (no solo el Neto).

Por qué: n8n escribe «Comision Venta» (M) y «Costo Envio» (O) de una orden de Frávega con una estimación fija (25,6 % y $ 4.609) cuando la orden entra; el ERP después la reemplaza (liquidación real, historial del
SKU o promedio) y recalcula el Neto, pero el Sheet quedaba con M y O viejos (orden 1464180: M $202.239,74 y O $4.609 contra Neto calculado con $249.639,68 y $15.539).

Qué hace (SOLO el Sheet; el ERP no cambia salvo guardar la fuente en `venta_ecom.fuente_cargos` si faltaba): para cada venta de Frávega que está en el Sheet compara «Comision Venta», «Costo Envio», «Neto», «Rentabilidad»,
«Rentabilidad USD», «% Rentabilidad», «Comision Venta SIN IVA», «Costo Envio SIN IVA», «IVA de cargos recuperable» y «Criterio de cargos» con lo que dice el ERP y arma el plan con las que difieren. La fuente de cada fila queda en
«Criterio de cargos»: «liquidación real (quincena …)», «estimado por historial del SKU», «estimado por promedio» o «25,6% por defecto (estimado)». Para cada fila el Simular informa la diferencia contra el valor anterior del Sheet
(la estimación anterior) por comisión, envío, Neto y rentabilidad, y el valor anterior de cada celda queda guardado en la auditoría (`correccion_iva_cargos`, categoría «fravega_sync»).
También informa las órdenes de Frávega con más de 20 días sin liquidar (`sin_liquidar`). Dos pasos: `simular` (no escribe nada) y `aplicar` (por tandas, reanudable, con auditoría). Después de cada carga de liquidación
(Excel o próxima liquidación del Seller Center) el ERP ya recalcula las ventas (`persistencia._reaplicar_ventas`): esta herramienta es la que lleva ese resultado al Sheet; `mantener_al_dia_en_segundo_plano` lo hace sola si
`FRAVEGA_SYNC_AUTO=1` (apagado por defecto: escribe en el Sheet). Exclusión mutua con el resto de las herramientas que escriben el Sheet.
"""
from __future__ import annotations

import csv
import io
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from . import correccion_costo_cero as CC
from .calculators import IVA_CARGOS, criterio_sin_iva
from .db import sesion
from .export_ventas_ecom import _fila
from .models import CorreccionIvaCargos, LiquidacionFravega, VentaEcom
from .rechequeo_ecom import norm_orden

COLUMNAS_SYNC = ("Comision Venta", "Costo Envio", "Neto", "Rentabilidad", "Rentabilidad USD", "% Rentabilidad", "Comision Venta SIN IVA", "Costo Envio SIN IVA", "IVA de cargos recuperable", "Criterio de cargos")
COLUMNAS_NUMERICAS = COLUMNAS_SYNC[:-1]
TOLERANCIA = 0.01
DIAS_SIN_LIQUIDAR = 20
TANDA_DEFECTO, PAUSA_ENTRE_TANDAS_SEG = 100, 2.0
VIGENCIA_SIMULACION_SEG = 3600
MAX_FILAS_TABLA = 400
ETIQUETA = "la sincronización de las filas de Frávega con el Sheet"
CAT_SYNC = "fravega_sync"
CATEGORIAS_APLICABLES = (CAT_SYNC,)

router = APIRouter(prefix="/fravega-sync-sheet", tags=["fravega-sync-sheet"])
_lock = threading.Lock()
_estado: dict = {"corriendo": False, "lote": None, "log": [], "error": None, "termino": None, "frenando": False}
_parar = threading.Event()
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}


def es_fravega(canal: str | None) -> bool:
    return "fravega" in unicodedata.normalize("NFKD", canal or "").encode("ascii", "ignore").decode().lower()


def _mes(fecha) -> str:
    return fecha.isoformat()[:7] if fecha else "s/f"


def fuente_de(db: Session, v: VentaEcom) -> str:
    """Fuente de la comisión y el fee de una venta de Frávega: la guardada (`fuente_cargos`) o, en las filas viejas que no la tienen, la que resulta de volver a mirar la liquidación / la estimación de hoy."""
    from .persistencia import (ORIGEN_COMISION_LIQUIDACION_FRAVEGA, estimar_fravega, fuente_estimacion, fuente_liquidacion)
    if v.fuente_cargos:
        return v.fuente_cargos
    if v.origen_comision == ORIGEN_COMISION_LIQUIDACION_FRAVEGA and v.orden_externa:
        return fuente_liquidacion(db, v.orden_externa)
    sku = v.skus_vendidos if v.skus_vendidos and "," not in v.skus_vendidos else None
    return fuente_estimacion(estimar_fravega(db, sku, v.precio_final or Decimal(0), v.fecha_creacion_venta)[2])



def _p(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _p(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def informe(res: dict) -> str:
    r = res["resumen"]
    out = [f"Frávega: {r['ventas_de_fravega']} ventas en el ERP · {r['en_el_sheet']} en el Sheet · {r['a_sincronizar']} filas para sincronizar ({r['sin_cambio']} ya coinciden).",
           f"Diferencia contra lo que tiene hoy el Sheet (la estimación anterior): comisión {_p(r['diferencia_comision'])} · envío {_p(r['diferencia_envio'])} · Neto {_p(r['diferencia_neto'])} · rentabilidad {_p(r['diferencia_rentabilidad'])}."]
    for k, d in r["por_fuente"].items():
        out.append(f"  · {k}: {d['filas']} filas · comisión {_p(d['diferencia_comision'])} · Neto {_p(d['diferencia_neto'])}")
    out.append(f"Más de {res['dias_sin_liquidar']} días sin liquidar: {len(res['sin_liquidar'])} órdenes de Frávega.")
    return "\n".join(out)


def sin_liquidar(db: Session, dias: int = DIAS_SIN_LIQUIDAR, hoy: date | None = None) -> list[dict]:
    """Aviso: ventas de Frávega que cuentan (no excluidas) con más de `dias` días desde la compra y sin ninguna fila en `liquidacion_fravega` (ni quincenal ni «próxima liquidación»). Solo lectura."""
    corte = (hoy or date.today()) - timedelta(days=dias)
    con_liq = {f[0] for f in db.query(LiquidacionFravega.orden).distinct().all()}
    out = []
    for v in db.query(VentaEcom).filter(VentaEcom.fecha_creacion_venta.isnot(None), VentaEcom.fecha_creacion_venta < corte).all():
        if not es_fravega(v.canal_de_venta) or v.excluido or v.neto is None:
            continue
        if v.orden_externa and v.orden_externa in con_liq:
            continue
        out.append({"numero_orden": v.numero_orden, "orden_externa": v.orden_externa, "fecha": v.fecha_creacion_venta.isoformat(), "dias": ((hoy or date.today()) - v.fecha_creacion_venta).days,
                    "precio_final": float(v.precio_final or 0), "estado_pago": v.estado_pago, "estado_venta": v.estado_venta, "fuente_actual": v.fuente_cargos, "observacion": v.observacion})
    return sorted(out, key=lambda x: x["fecha"])



def _leer_celdas(hoja) -> dict[int, dict]:
    """Valores CRUDOS de las columnas a sincronizar, por fila del Sheet (solo lectura)."""
    import ml_costo_envio as MC
    cab = hoja.encabezados
    cols = {t: MC._col(hoja.ws, cab.index(t) + 1, crudo=t != "Criterio de cargos") for t in COLUMNAS_SYNC if t in cab}
    return {"cols": cols}


def _numero(x):
    import ml_costo_envio as MC
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    return MC.num_es(x) if x not in (None, "") else None


def _distinto(titulo: str, sheet, erp) -> bool:
    if titulo == "Criterio de cargos":
        return str(sheet or "").strip() != str(erp or "").strip()
    a, b = _numero(sheet), _numero(erp)
    if a is None and b is None:
        return False
    return abs((a or 0.0) - (b or 0.0)) > (0.0001 if "%" in titulo else TOLERANCIA)


def _celda(celdas: dict, titulo: str, ref):
    return _numero(celdas[titulo][ref - 1]) if (ref is not None and titulo in celdas and ref - 1 < len(celdas[titulo])) else None


def _otros_efectos(f: dict) -> dict:
    """Rentabilidad = Neto − Costo Total. Por eso la rentabilidad baja MÁS (o menos) que el Neto solo cuando el Costo Total que usó la fila del Sheet no es el que tiene hoy el ERP: `otros = Δrentabilidad − Δneto = −Δcosto`.
    El costo que usó el Sheet se deduce de sus propias celdas (Neto viejo − Rentabilidad vieja); no se lee la columna «Costo Total» (esta herramienta no la sincroniza)."""
    nv, rv = f.get("neto_sheet"), f.get("rentabilidad_sheet")
    otros = round(f["diferencia_rentabilidad"] - f["diferencia_neto"], 2)
    if nv is None or rv is None:
        causa = "el Sheet no tiene Neto o Rentabilidad numéricos en la fila (no se puede deducir su costo)"
        return {"diferencia_otros": otros, "costo_total_sheet": None, "causa_otros": causa}
    costo_sheet = round(nv - rv, 2)
    c_erp = f["costo_total_erp"]
    if abs(otros) <= 0.01:
        causa = "sin diferencia: el costo del Sheet coincide con el del ERP"
    elif abs(costo_sheet) <= 0.01 and c_erp > 0:
        causa = "el Sheet tenía costo 0 (la fila se escribió antes de resolver el costo del producto) y el ERP hoy usa costo"
    elif costo_sheet > 0 and c_erp <= 0.01:
        causa = "el Sheet tenía costo y el ERP hoy tiene costo 0"
    else:
        causa = "el costo del producto cambió en el ERP desde que se escribió la fila (costo, tipo de cambio o unidades)"
    return {"diferencia_otros": otros, "costo_total_sheet": costo_sheet, "causa_otros": causa}


def _desglose(db: Session, plan: list[dict], ventas: list, sl: list[dict], hoy: date | None = None) -> dict:
    """Tablas del desglose (solo lectura): de dónde sale la diferencia entre rentabilidad y Neto, estimadas con la quincena ya cargada y sin liquidar por mes y estado."""
    from .persistencia import ARCHIVO_PROXIMA_LIQUIDACION
    # 1) otros efectos
    con = [f for f in plan if abs(f["diferencia_otros"]) > 0.01]
    por_causa: dict = {}
    for f in con:
        d = por_causa.setdefault(f["causa_otros"], {"filas": 0, "diferencia_otros": 0.0})
        d["filas"] += 1
        d["diferencia_otros"] = round(d["diferencia_otros"] + f["diferencia_otros"], 2)
    por_mes: dict = {}
    for f in con:
        d = por_mes.setdefault(f["fecha"][:7], {"filas": 0, "diferencia_otros": 0.0})
        d["filas"] += 1
        d["diferencia_otros"] = round(d["diferencia_otros"] + f["diferencia_otros"], 2)
    otros = {"diferencia_total": round(sum(f["diferencia_otros"] for f in plan), 2), "filas_con_diferencia": len(con), "por_causa": por_causa, "por_mes": dict(sorted(por_mes.items())),
             "mayores": [{k: f[k] for k in ("numero_orden", "fecha", "fuente", "neto_viejo", "neto_nuevo", "rentabilidad_vieja", "rentabilidad_nueva", "diferencia_neto", "diferencia_rentabilidad", "diferencia_otros", "costo_total_sheet", "costo_total_erp", "causa_otros")}
                         for f in sorted(con, key=lambda x: -abs(x["diferencia_otros"]))[:50]]}
    # 2) estimadas cuya quincena ya está cargada y la orden no figura en la liquidación
    liqs = db.query(LiquidacionFravega.liquidacion_desde, LiquidacionFravega.liquidacion_hasta, LiquidacionFravega.archivo).distinct().all()
    quincenas = sorted({(d, h) for d, h, a in liqs if (a or "") != ARCHIVO_PROXIMA_LIQUIDACION})
    con_liq = {f[0] for f in db.query(LiquidacionFravega.orden).distinct().all()}
    est = []
    for v in ventas:
        fuente = v.fuente_cargos or ""
        if fuente.startswith("liquidación real") or not v.fecha_creacion_venta or (v.orden_externa and v.orden_externa in con_liq):
            continue
        q = next(((d, h) for d, h in quincenas if d <= v.fecha_creacion_venta <= h), None)
        if q is None:
            continue
        est.append({"numero_orden": v.numero_orden, "orden_externa": v.orden_externa, "fecha": v.fecha_creacion_venta.isoformat(), "quincena": f"{q[0]:%d/%m}–{q[1]:%d/%m/%Y}", "cuenta": v.usuario_integracion,
                    "estado_pago": v.estado_pago, "estado_venta": v.estado_venta, "fuente": fuente, "precio_final": float(v.precio_final or 0), "neto": float(v.neto or 0), "observacion": v.observacion})
    est.sort(key=lambda x: (x["fecha"], x["numero_orden"]))
    e_mes: dict = {}
    for x in est:
        d = e_mes.setdefault(x["fecha"][:7], {"ordenes": 0, "facturacion": 0.0})
        d["ordenes"] += 1
        d["facturacion"] = round(d["facturacion"] + x["precio_final"], 2)
    e_est: dict = {}
    for x in est:
        k = f"{x['estado_pago'] or '—'} / {x['estado_venta'] or '—'}"
        e_est[k] = e_est.get(k, 0) + 1
    estimadas = {"total": len(est), "por_mes": dict(sorted(e_mes.items())), "por_estado_pago_y_venta": dict(sorted(e_est.items(), key=lambda kv: -kv[1])), "quincenas_cargadas": [f"{d:%d/%m/%Y}–{h:%d/%m/%Y}" for d, h in quincenas], "lista": est}
    # 3) sin liquidar por mes y por estado
    m: dict = {}
    for x in sl:
        d = m.setdefault(x["fecha"][:7], {"ordenes": 0, "facturacion": 0.0, "por_estado": {}})
        d["ordenes"] += 1
        d["facturacion"] = round(d["facturacion"] + x["precio_final"], 2)
        k = f"{x.get('estado_pago') or '—'} / {x.get('estado_venta') or '—'}"
        d["por_estado"][k] = d["por_estado"].get(k, 0) + 1
    por_estado: dict = {}
    for x in sl:
        k = f"{x.get('estado_pago') or '—'} / {x.get('estado_venta') or '—'}"
        e = por_estado.setdefault(k, {"ordenes": 0, "facturacion": 0.0})
        e["ordenes"] += 1
        e["facturacion"] = round(e["facturacion"] + x["precio_final"], 2)
    sin = {"total": len(sl), "por_mes": dict(sorted(m.items())), "por_estado_pago_y_venta": dict(sorted(por_estado.items(), key=lambda kv: -kv[1]["ordenes"])),
           "nota": "«Estado» = el que Ecom trajo al ingresar la orden (estado de pago / estado de venta guardados en el ERP). Para el estado ACTUAL en Ecom: tarjeta «Reembolsadas o canceladas en Ecom»."}
    return {"otros_efectos": otros, "estimadas_con_quincena_cargada": estimadas, "sin_liquidar": sin}


def simular(db: Session, hoja, costo_operacion=None, dias: int = DIAS_SIN_LIQUIDAR) -> dict:
    """Arma el plan SIN escribir nada: por cada venta de Frávega en el Sheet, compara las columnas con lo que el ERP usó para el Neto. `hoja` None = solo ERP (no se pudo leer el Sheet)."""
    cop = costo_operacion if costo_operacion is not None else _costo_operacion(db)
    celdas = _leer_celdas(hoja)["cols"] if hoja is not None else {}
    ventas = sorted((v for v in db.query(VentaEcom).all() if es_fravega(v.canal_de_venta) and not v.excluido and v.neto is not None), key=lambda x: (x.fecha_creacion_venta or date.min, x.numero_orden))
    plan, sin_cambio, no_en_sheet = [], 0, 0
    por_fuente: dict = {}
    tot = {"diferencia_comision": 0.0, "diferencia_envio": 0.0, "diferencia_neto": 0.0, "diferencia_rentabilidad": 0.0}
    for v in ventas:
        fuente = fuente_de(db, v)
        v.fuente_cargos = fuente                                   # solo en memoria para armar la fila (la simulación termina con rollback)
        f = _fila(v, cop)
        filas = hoja.filas_por_numero.get(norm_orden(v.numero_orden), []) if hoja is not None else []
        if hoja is not None and not filas:
            no_en_sheet += 1
            continue
        ref = filas[0] if filas else None
        antes, despues, dif = {}, {}, []
        for t in COLUMNAS_SYNC:
            if t not in celdas and hoja is not None:
                continue
            nuevo = f.get(t)
            viejo = celdas[t][ref - 1] if (ref is not None and t in celdas and ref - 1 < len(celdas[t])) else None
            if ref is None or _distinto(t, viejo, nuevo):
                antes[t], despues[t] = viejo, nuevo
                dif.append(t)
        if not dif:
            sin_cambio += 1
            continue
        d = lambda t: round((_numero(despues.get(t, f.get(t))) or 0.0) - (_numero(antes.get(t)) or 0.0), 2) if t in despues else 0.0
        fila = {"numero_orden": v.numero_orden, "venta_id": v.id, "categoria": CAT_SYNC, "cuenta": v.usuario_integracion, "fecha": (v.fecha_creacion_venta or date.min).isoformat(), "fuente": fuente, "filas_sheet": filas,
                "columnas": dif, "antes": {k: (x if isinstance(x, (int, float)) or x is None else str(x)) for k, x in antes.items()}, "despues": {k: (float(x) if isinstance(x, Decimal) else x) for k, x in despues.items()},
                "diferencia_comision": d("Comision Venta"), "diferencia_envio": d("Costo Envio"), "diferencia_neto": d("Neto"), "diferencia_rentabilidad": d("Rentabilidad"),
                "neto_viejo": _numero(antes.get("Neto")), "neto_nuevo": float(v.neto), "rentabilidad_vieja": _numero(antes.get("Rentabilidad")), "rentabilidad_nueva": float(v.rentabilidad or 0),
                "orden_externa": v.orden_externa, "estado_pago": v.estado_pago, "estado_venta": v.estado_venta, "costo_total_erp": float(v.costo_total or 0),
                "neto_sheet": _celda(celdas, "Neto", ref), "rentabilidad_sheet": _celda(celdas, "Rentabilidad", ref)}
        fila.update(_otros_efectos(fila))
        plan.append(fila)
        base = fuente.split(" (")[0].split(" · ")[0]
        pf = por_fuente.setdefault(base, {"filas": 0, "diferencia_comision": 0.0, "diferencia_envio": 0.0, "diferencia_neto": 0.0, "diferencia_rentabilidad": 0.0})
        pf["filas"] += 1
        for k in tot:
            pf[k] = round(pf[k] + fila[k], 2)
            tot[k] = round(tot[k] + fila[k], 2)
    sl = sin_liquidar(db, dias)
    res = {"sheet_leido": hoja is not None, "dias_sin_liquidar": dias, "plan": plan, "sin_liquidar": sl,
           "resumen": {"ventas_de_fravega": len(ventas), "en_el_sheet": len(ventas) - no_en_sheet, "a_sincronizar": len(plan), "sin_cambio": sin_cambio, "fuera_del_sheet": no_en_sheet, "por_fuente": dict(sorted(por_fuente.items())),
                       "sin_liquidar_mas_de_dias": len(sl), **tot}}
    res["informe"] = informe(res)
    res["plan"] = plan
    res["desglose"] = _desglose(db, plan, ventas, sl)
    r = res["desglose"]
    res["resumen"]["diferencia_otros"] = r["otros_efectos"]["diferencia_total"]
    res["resumen"]["estimadas_con_quincena_cargada"] = r["estimadas_con_quincena_cargada"]["total"]
    return res


def _costo_operacion(db: Session):
    from .rechequeo_ecom import costo_operacion_vigente
    return costo_operacion_vigente(db)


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
    for p in plan:
        db.add(CorreccionIvaCargos(lote=lote, numero_orden=p["numero_orden"], venta_id=p["venta_id"], cuenta=p["cuenta"], categoria=p["categoria"], estado="pendiente",
                                   neto_viejo=CC._num(p.get("neto_viejo")), neto_nuevo=CC._num(p.get("neto_nuevo")), rentabilidad_vieja=CC._num(p.get("rentabilidad_vieja")),
                                   rentabilidad_nueva=CC._num(p.get("rentabilidad_nueva")), detalle={k: p.get(k) for k in ("fuente", "columnas", "antes", "despues", "diferencia_comision", "diferencia_envio", "diferencia_neto", "diferencia_rentabilidad")}, creado=_ahora(), actualizado=_ahora()))
    db.flush()
    return lote


def conteo_lote(db: Session, lote: str) -> dict:
    out: dict = {}
    for r in db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.lote == lote, CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES)).all():
        out[r.estado] = out.get(r.estado, 0) + 1
    out["total"] = sum(out.values())
    return out


def lote_pendiente(db: Session) -> str | None:
    r = db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.estado.in_(("pendiente",)), CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES)).order_by(CorreccionIvaCargos.creado.desc()).first()
    return r.lote if r else None


def aplicar_tanda(db_factory, hoja, lote: str, n: int, costo_operacion_fn, parar=lambda: False) -> dict:
    """Hasta `n` filas pendientes: escribe en el Sheet las columnas de Frávega con lo que el ERP usó para el Neto (los valores anteriores quedan en `valores_sheet_viejos` y la diferencia en `detalle`). El ERP no cambia salvo
    guardar la fuente (`fuente_cargos`) si la venta no la tenía. Reanudable; lo `completa` no se vuelve a tocar."""
    hechas = 0
    pend_sheet: list[tuple[int, str, dict, str]] = []
    with db_factory() as db:
        filas = (db.query(CorreccionIvaCargos).filter(CorreccionIvaCargos.lote == lote, CorreccionIvaCargos.estado == "pendiente", CorreccionIvaCargos.categoria.in_(CATEGORIAS_APLICABLES))
                 .order_by(CorreccionIvaCargos.numero_orden).limit(n).all())
        cop = costo_operacion_fn(db)
        titulos = list(hoja.encabezados) if hoja is not None else []
        for c in filas:
            if parar():
                break
            try:
                v = db.get(VentaEcom, c.venta_id)
                if v is None or v.neto is None:
                    c.estado, c.error = "omitida", "la venta ya no existe o no tiene Neto calculado"
                    continue
                if not v.fuente_cargos:
                    v.fuente_cargos = fuente_de(db, v)
                c.valores_erp_viejos = {"fuente_cargos": None if (c.detalle or {}).get("fuente_nueva") else v.fuente_cargos}
                filas_sheet = hoja.filas_por_numero.get(norm_orden(c.numero_orden), []) if hoja is not None else []
                if hoja is None or not filas_sheet:
                    c.sheet_estado, c.estado = ("sin_sheet" if hoja is None else "no_esta_en_el_sheet"), "completa"
                else:
                    f = _fila(v, cop)
                    vals = {t: ("" if f.get(t) is None else (float(f[t]) if isinstance(f[t], Decimal) else f[t])) for t in COLUMNAS_SYNC if t in titulos}
                    c.detalle = {**(c.detalle or {}), "valores_escritos": {k: x for k, x in vals.items()}}
                    pend_sheet.extend((fila, c.numero_orden, vals, c.id) for fila in filas_sheet)
                c.actualizado = _ahora()
                db.commit()
                hechas += 1
            except Exception as e:  # noqa: BLE001
                db.rollback()
                c = db.get(CorreccionIvaCargos, c.id)
                c.estado, c.error = "error", f"{type(e).__name__}: {str(e)[:200]}"
                db.commit()
        if pend_sheet:
            try:
                res = CC._escribir_sheet(hoja, [(f, o, v) for f, o, v, _ in pend_sheet])
            except Exception as e:  # noqa: BLE001 -- no se escribió nada: queda `pendiente` y se reintenta al reanudar
                res = {}
                for _, o, _, cid in pend_sheet:
                    x = db.get(CorreccionIvaCargos, cid)
                    x.error = f"Sheet: {type(e).__name__}: {str(e)[:150]}"
                db.commit()
            for _, o, _, cid in pend_sheet:
                x = db.get(CorreccionIvaCargos, cid)
                if o in res:
                    x.sheet_estado = res[o]["estado"]
                    x.valores_sheet_viejos = res[o]["viejos"]
                    if res[o]["estado"] == "escrita":
                        x.estado, x.error = "completa", None
                    else:
                        x.estado, x.error = "error", "Sheet: la fila ya no es esa orden: no se escribió nada"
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
                if not cnt.get("pendiente"):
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
        threading.Thread(target=hilo, name="fravega-sync-sheet", daemon=True).start()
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
        hoja = None
        try:
            j["log"].append("Leyendo el Sheet (solo lectura)...")
            hoja = CC._hoja()
        except Exception as e:  # noqa: BLE001
            j["log"].append(f"No se pudo leer el Sheet ({type(e).__name__}): la simulación es solo del ERP.")
        with sesion() as db:
            res = simular(db, hoja)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['a_sincronizar']} filas de Frávega para sincronizar.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None



@router.get("/sin-liquidar")
def ep_sin_liquidar(dias: int = DIAS_SIN_LIQUIDAR) -> dict:
    """Aviso: órdenes de Frávega con más de N días (parámetro dias) sin liquidar (solo lectura)."""
    with sesion() as db:
        filas = sin_liquidar(db, max(1, dias))
    return {"dias": dias, "cantidad": len(filas), "filas": filas[:MAX_FILAS_TABLA]}


@router.post("/simular")
def ep_simular() -> dict:
    """Simulación: no escribe nada."""
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"fvsy_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular, args=(job_id,), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_simular_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


def _simulacion_lista(job_id: str) -> dict:
    j = _simulaciones.get(job_id)
    if j is None or j.get("status") != "done":
        raise HTTPException(404, "Esa simulación no existe, no terminó o ya se usó (vale 60 minutos y se borra al aplicar): bajá el CSV antes de aplicar.")
    return j["result"]


@router.get("/simular/{job_id}/desglose")
def ep_desglose(job_id: str) -> dict:
    """Solo lectura: de dónde sale la diferencia entre rentabilidad y Neto, las estimadas con la quincena ya cargada y las sin liquidar por mes y estado (de la simulación `job_id`)."""
    return _simulacion_lista(job_id)["desglose"]


def csv_de(res: dict, que: str = "plan") -> str:
    """CSV (`;`, UTF-8 con BOM) de la simulación: `plan` = las filas a sincronizar con la columna de fuente; `estimadas` = estimadas con la quincena cargada; `sin_liquidar` = más de N días sin liquidar."""
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    if que == "estimadas":
        cab = ["numero_orden", "orden_externa", "fecha", "quincena_cargada", "cuenta", "estado_pago", "estado_venta", "fuente", "precio_final", "neto", "observacion"]
        w.writerow(cab)
        for x in res["desglose"]["estimadas_con_quincena_cargada"]["lista"]:
            w.writerow([x[k] if x[k] is not None else "" for k in cab])
    elif que == "sin_liquidar":
        cab = ["numero_orden", "orden_externa", "fecha", "dias", "estado_pago", "estado_venta", "fuente_actual", "precio_final", "observacion"]
        w.writerow(cab)
        for x in res["sin_liquidar"]:
            w.writerow([x.get(k) if x.get(k) is not None else "" for k in cab])
    else:
        cab = ["numero_orden", "orden_externa", "fecha", "mes", "cuenta", "fuente", "columnas_que_cambian", "filas_sheet", "estado_pago", "estado_venta", "comision_antes", "comision_despues", "diferencia_comision", "envio_antes",
               "envio_despues", "diferencia_envio", "neto_viejo", "neto_nuevo", "diferencia_neto", "rentabilidad_vieja", "rentabilidad_nueva", "diferencia_rentabilidad", "diferencia_otros", "costo_total_sheet", "costo_total_erp", "causa_otros"]
        w.writerow(cab)
        for f in res["plan"]:
            a, d = f["antes"], f["despues"]
            w.writerow([f["numero_orden"], f.get("orden_externa") or "", f["fecha"], f["fecha"][:7], f.get("cuenta") or "", f["fuente"], " | ".join(f["columnas"]), ",".join(str(x) for x in f["filas_sheet"]),
                        f.get("estado_pago") or "", f.get("estado_venta") or "", a.get("Comision Venta", ""), d.get("Comision Venta", ""), f["diferencia_comision"], a.get("Costo Envio", ""), d.get("Costo Envio", ""), f["diferencia_envio"],
                        f["neto_viejo"] if f["neto_viejo"] is not None else "", f["neto_nuevo"], f["diferencia_neto"], f["rentabilidad_vieja"] if f["rentabilidad_vieja"] is not None else "", f["rentabilidad_nueva"],
                        f["diferencia_rentabilidad"], f["diferencia_otros"], f["costo_total_sheet"] if f["costo_total_sheet"] is not None else "", f["costo_total_erp"], f["causa_otros"]])
    return out.getvalue()


@router.get("/simular/{job_id}/csv")
def ep_csv(job_id: str, que: str = "plan") -> Response:
    """CSV de la simulación (`?que=plan|estimadas|sin_liquidar`). Solo lectura; hay que bajarlo antes de Aplicar (la simulación se usa una sola vez)."""
    if que not in ("plan", "estimadas", "sin_liquidar"):
        raise HTTPException(422, "que: plan, estimadas o sin_liquidar.")
    return Response("\ufeff" + csv_de(_simulacion_lista(job_id), que), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="fravega_sync_{que}.csv"'})


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or time.time() - j.get("en", 0) > VIGENCIA_SIMULACION_SEG:
        raise HTTPException(409, "Primero hay que simular (esa simulación no existe, ya se usó o pasó más de una hora): apretá «Simular».")
    b = bloqueos(CC._agregar_corriendo)
    if b or _estado["corriendo"]:
        raise HTTPException(409, "No se puede aplicar ahora: " + ("; ".join(b) if b else "ya hay una aplicación corriendo") + ".")
    with sesion() as db:
        lote = preparar_lote(db, j["result"]["plan"])
        total = conteo_lote(db, lote)["total"]
    _simulaciones.pop(str(payload["revision_id"]), None)
    if not total:
        raise HTTPException(409, "No hay nada para sincronizar (el Sheet ya coincide con el ERP).")
    r = correr_lote(lote, CC._hoja, agregar_corriendo=CC._agregar_corriendo)
    if r.get("status") == "bloqueada":
        raise HTTPException(409, r["motivo"])
    return r


def mantener_al_dia_en_segundo_plano() -> None:
    """Para enganchar después de cargar una liquidación (y a la corrida diaria): simula y aplica solo lo que difiere, sin pedir confirmación. Solo con FRAVEGA_SYNC_AUTO=1 (apagado por defecto: escribe en el Sheet).
    Si hay otra herramienta pesada corriendo, no hace nada (la próxima carga lo retoma). Nunca rompe ni demora la respuesta."""
    import os
    if os.environ.get("FRAVEGA_SYNC_AUTO", "") != "1":
        return

    def hilo():
        try:
            if bloqueos(CC._agregar_corriendo) or _estado["corriendo"]:
                return
            hoja = CC._hoja()
            with sesion() as db:
                res = simular(db, hoja)
                lote = preparar_lote(db, res["plan"])
                total = conteo_lote(db, lote)["total"]
                db.commit()
            if total:
                correr_lote(lote, CC._hoja, sincrono=True, agregar_corriendo=CC._agregar_corriendo)
        except Exception as e:  # noqa: BLE001
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    threading.Thread(target=hilo, name="fravega-sync-sheet-auto", daemon=True).start()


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
