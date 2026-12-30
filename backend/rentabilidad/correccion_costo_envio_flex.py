"""Corrección de «Costo Envio» de las ventas Flex (`logistic_type = self_service`) ya guardadas: ERP (`venta_ecom`) y Sheet «Historial Automatizaciones».

Por qué: en Flex ML no le cobra el envío al vendedor (la venta muestra comisión, costo fijo y una «Bonificación por envío» a favor; la bonificación se trata a fin de mes, NO por orden, y acá no se
agrega ninguna columna para ella). La ingesta vieja le ponía `listCost − cost` (tarifa de lista, no un cargo). La ingesta nueva ya sale con 0 (`ingesta_ecom_api._costo_envio_ml_detalle`); esto corrige el historial.

Qué filas: las del CENSO por tipo logístico (`ml_censo_envio`, guardado en `ml_foto`: orden → envío → `logistic_type`), solo `self_service`, con `venta_ecom.costo_envio > 0`. No se consulta nada a ML.
Las órdenes 1460157, 1460159 y 1460160 (valor viejo guardado) se muestran aparte como «recalcular desde Ecom» y NO se aplican hasta que Maxx lo confirme. Las que no tienen neto (costo 0 sin calcular)
quedan «a mano»: primero hay que corregir su costo.

Dos pasos: `simular` (no escribe nada) y `aplicar` (solo con confirmación, por tandas, con estado y auditoría en `correccion_costo_envio`, reanudable, se puede frenar). Aplicar: `costo_envio = 0` +
`recalcular_venta_ecom` (la misma función de siempre) y, en el Sheet, SOLO las columnas que dependen del costo de envío, por «Numero Orden» (sin tocar encabezados ni columnas de acreditación MP).
Solo ERP y Sheet: nada en Ecom, Mercado Libre ni Mercado Pago. Exclusión mutua con acreditación, «Agregar», censo, corrección de costo 0 y esta misma.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import date, datetime
from collections import Counter
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from . import correccion_costo_cero as CC
from .calculators import IVA_CARGOS, LineaEcomInput, RentabilidadEcomCalculator, criterio_sin_iva
from .db import sesion
from .export_ventas_ecom import _fila
from .models import CorreccionCostoEnvio, VentaEcom
from .rechequeo_ecom import norm_orden

# Columnas del Sheet que dependen del costo de envío (imp ch, IIBB, Costo Total y Costo por Operacion NO dependen: salen de otros datos de la orden).
COLUMNAS_ENVIO = ("Costo Envio", "Costo Envio SIN IVA", "IVA de cargos recuperable", "Neto", "Rentabilidad", "Rentabilidad USD", "% Rentabilidad")
CAMPOS_ERP = ("costo_envio", "imp_cheque", "iibb", "neto", "costo_total", "rentabilidad", "rentabilidad_usd", "facturacion_usd", "pct_rentabilidad")
RECALCULAR_DESDE_ECOM = ("1460157", "1460159", "1460160")
MONTOS_FLEX = (Decimal("4491"), Decimal("6291"), Decimal("8091"), Decimal("8990"))   # los mismos de `ingesta_ecom_api.MONTOS_FLEX_EXACTOS`
TANDA_DEFECTO, PAUSA_ENTRE_TANDAS_SEG = 100, 2.0
VIGENCIA_SIMULACION_SEG = 3600
MAX_FILAS_TABLA = 400

router = APIRouter(prefix="/correccion-costo-envio-flex", tags=["correccion-costo-envio-flex"])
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


def ordenes_self_service(censo: dict) -> set[str]:
    """Órdenes del censo cuyo envío es `self_service` (solo lo ya consultado y guardado)."""
    return {norm_orden(o) for o, sid in (censo.get("res") or {}).items() if ((censo.get("envios") or {}).get(sid) or [None])[0] == "self_service"}


def calcular_nuevo(calc: RentabilidadEcomCalculator, v) -> dict:
    """Lo que daría el motor con `costo_envio = 0` (mismo cálculo que `recalcular_venta_ecom`), sin tocar la venta."""
    r = calc.calcular(LineaEcomInput(numero_orden=v.numero_orden, costo_sin_iva=v.costo_sin_iva, comision_venta=v.comision_venta, costo_envio=Decimal(0), precio_sin_iva=v.precio_sin_iva,
                                     precio_final=v.precio_final, tc=v.tc, fecha=v.fecha_creacion_venta, cargos_sin_iva=v.cargos_sin_iva, canal=v.canal_de_venta, usuario=v.usuario_integracion))
    return {"neto": r.neto, "rentabilidad": r.rentabilidad, "pct": r.pct_rentabilidad}


def leer_celdas(hoja) -> dict[str, dict]:
    """Solo lectura: por número de orden normalizado, la primera fila del Sheet y el valor CRUDO de las columnas de envío (`COLUMNAS_ENVIO`). Las filas repetidas se listan en `filas`."""
    import ml_costo_envio as MC
    cab = hoja.encabezados
    cols = {t: MC._col(hoja.ws, cab.index(t) + 1, crudo=True) for t in COLUMNAS_ENVIO if t in cab}
    out = {}
    for n, filas in hoja.filas_por_numero.items():
        i = filas[0] - 1
        out[n] = {"fila": filas[0], "filas": list(filas), **{t: (c[i] if i < len(c) else "") for t, c in cols.items()}}
    return out


def _num_sheet(x) -> float:
    import ml_costo_envio as MC
    if isinstance(x, bool) or x in (None, ""):
        return 0.0
    return float(x) if isinstance(x, (int, float)) else (MC.num_es(x) or 0.0)


def simular(db: Session, censo: dict, hoja_numeros: set | None = None, desde: date | None = None, celdas: dict | None = None, incluir: frozenset = frozenset(), incluir_ecom: bool = False) -> dict:
    """Arma el plan SIN escribir nada. `hoja_numeros`: números de orden del Sheet (None = no se pudo leer). `desde`: solo órdenes con fecha de venta >= esa fecha (None = todas)."""
    ss = ordenes_self_service(censo)
    ecom_flex = censo.get("ecom_flex") or {}
    ss_ecom = {norm_orden(o) for o, f in ecom_flex.items() if f is True} - ss         # cuentas sin token de ML (MERCADOECOMSA): Ecom confirmó self_service (`ecom_flex = true`): se incluyen solas, aparte en el Simular
    ss = ss | ss_ecom                                                                  # (`incluir_ecom` se mantiene por compatibilidad: ya no hace falta)
    ya = {r.numero_orden for r in db.query(CorreccionCostoEnvio).filter(CorreccionCostoEnvio.estado == "completa").all()}
    todas = db.query(VentaEcom).all()
    if desde is not None:
        todas = [v for v in todas if v.fecha_creacion_venta and v.fecha_creacion_venta >= desde]
    calc = RentabilidadEcomCalculator(db)
    corregir, a_mano, recalcular = [], [], []
    sheet_pendiente, candidatas_monto, en_censo_otro_tipo = [], [], []
    descartadas: dict = {}

    def _pend_sheet(v, base, en_censo):
        """ERP ya en 0 pero el Sheet todavía trae el envío (O): hay que llevarlo al Sheet. Devuelve la fila del plan o None. Con el Sheet sin leer no se puede saber."""
        if celdas is None or (v.neto is None):
            return None
        c = celdas.get(norm_orden(v.numero_orden))
        if not c or _num_sheet(c.get("Costo Envio")) <= 0:
            return None
        dist = [t for t in COLUMNAS_ENVIO if t in c and t in ("Costo Envio", "Neto", "Rentabilidad") and abs(_num_sheet(c[t]) - float(_fila(v, None).get(t) or 0)) > 0.01]
        return {**base, "categoria": "sheet_pendiente", "en_censo_self_service": en_censo, "costo_envio_sheet": _num_sheet(c.get("Costo Envio")), "neto_sheet": _num_sheet(c.get("Neto")), "neto_erp": float(v.neto),
                "rentabilidad_sheet": _num_sheet(c.get("Rentabilidad")), "rentabilidad_erp": float(v.rentabilidad or 0), "fila_sheet": c["fila"], "costo_envio_viejo": 0.0,
                "neto_viejo": float(v.neto), "neto_nuevo": float(v.neto), "rentabilidad_nueva": float(v.rentabilidad or 0), "columnas_distintas": dist}
    for v in sorted(todas, key=lambda x: (x.fecha_creacion_venta or date.min, x.numero_orden)):
        n = norm_orden(v.numero_orden)
        base = {"numero_orden": v.numero_orden, "venta_id": v.id, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "cuenta": _cuenta(v), "canal": v.canal_de_venta,
                "costo_envio_viejo": float(v.costo_envio or 0), "rentabilidad_vieja": float(v.rentabilidad) if v.rentabilidad is not None else None, "en_sheet": (n in hoja_numeros) if hoja_numeros is not None else None}
        if n in RECALCULAR_DESDE_ECOM and n not in incluir:
            tipo = (censo.get("envios") or {}).get((censo.get("res") or {}).get(n) or "")
            recalcular.append({**base, "motivo": "valor viejo guardado: recalcular desde Ecom; no se aplica hasta que lo confirmes", "en_censo_self_service": n in ss, "tipo_logistico_censo": f"{tipo[0]} / {tipo[1]}" if tipo else None,
                               "regla_hoy": ("self_service (Flex): Costo Envio 0" if n in ss else "no es Flex según el censo: listCost − cost de Ecom, recalcular" if tipo else "sin tipo logístico en el censo")})
            continue
        if n not in ss:
            if not v.excluido:                                   # fuera del censo (p. ej. MERCADOECOMSA, sin token de ML): no se decide por tipo logístico, pero si el ERP ya está en 0 y el Sheet no, se sincroniza el Sheet
                env_erp = v.costo_envio or Decimal(0)
                if env_erp <= 0:
                    p = _pend_sheet(v, base, False)
                    if p and Decimal(str(p["costo_envio_sheet"])) in MONTOS_FLEX:
                        sheet_pendiente.append(p)
                elif env_erp in MONTOS_FLEX and "mercadolibre" in (v.canal_de_venta or "").lower().replace(" ", ""):
                    motivo, tipo_censo = _motivo_fuera_del_censo(v, n, censo, hoja_numeros, celdas)
                    if tipo_censo:               # el censo SÍ la consultó y no es self_service: el envío es real (el monto coincide con la escalera de Flex, pero no es Flex)
                        en_censo_otro_tipo.append({**base, "motivo": motivo, "tipo_logistico": tipo_censo})
                    else:
                        candidatas_monto.append({**base, "motivo": "monto exacto de Flex pero fuera del censo (sin tipo logístico confirmado): NO se aplica, confirmar. Por qué quedó afuera: " + motivo, "motivo_fuera_del_censo": motivo})
            continue
        # Las self_service del censo que NO se corrigen: cada una cae en un motivo (antes se descartaban en silencio).
        motivo = ("excluida" if v.excluido else "ya_en_0" if (v.costo_envio or 0) <= 0 else "ya_aplicada" if n in ya else None)
        if motivo == "ya_en_0":
            p = _pend_sheet(v, base, True)
            if p:
                sheet_pendiente.append(p)
                continue
            motivo = "ya_en_0 en ERP y en Sheet" if celdas is not None else "ya_en_0"             # sin leer el Sheet no se puede separar: queda como antes
        if motivo:
            d = descartadas.setdefault(motivo + (f": {v.estado_pago or 'sin estado de pago'}" if motivo == "excluida" else ""), {"ordenes": 0, "costo_envio": 0.0})
            d["ordenes"] += 1
            d["costo_envio"] = round(d["costo_envio"] + float(v.costo_envio or 0), 2)
            continue
        if v.neto is None:
            a_mano.append({**base, "motivo": "la orden entró sin calcular (costo 0): corregí primero el costo y después el envío"})
            continue
        nuevo = calcular_nuevo(calc, v)
        impacto = round(float(nuevo["rentabilidad"]) - float(v.rentabilidad or 0), 2)
        env = v.costo_envio or Decimal(0)
        por_envio = round(float(env / IVA_CARGOS if criterio_sin_iva(v.fecha_creacion_venta, v.cargos_sin_iva, v.canal_de_venta, v.usuario_integracion) else env), 2)       # lo que sale por quitar el envío (sin IVA si la fila ya tiene ese criterio)
        sheet_en_0 = celdas is not None and n in celdas and _num_sheet(celdas[n].get("Costo Envio")) <= 0          # el Sheet ya tiene el envío en 0: se corrige solo el ERP
        corregir.append({**base, "confirmada_por_ecom": n in ss_ecom, "solo_erp": sheet_en_0, "incluida": n in RECALCULAR_DESDE_ECOM, "costo_envio_nuevo": 0.0, "neto_viejo": float(v.neto), "neto_nuevo": float(nuevo["neto"]), "rentabilidad_nueva": float(nuevo["rentabilidad"]),
                         "impacto_rentabilidad": impacto, "impacto_por_envio": por_envio, "impacto_otros_efectos": round(impacto - por_envio, 2)})
    por_cuenta: dict = {}
    por_mes: dict = {}
    por_cuenta_mes: dict = {}
    for p in corregir:
        mes = (p["fecha"] or "sin fecha")[:7]
        for dic, k in ((por_cuenta, p["cuenta"]), (por_mes, mes), (por_cuenta_mes, f"{p['cuenta']} · {mes}")):
            d = dic.setdefault(k, {"filas": 0, "costo_envio_que_se_quita": 0.0, "impacto_rentabilidad": 0.0, "impacto_por_envio": 0.0, "impacto_otros_efectos": 0.0})
            d["impacto_por_envio"] = round(d["impacto_por_envio"] + p["impacto_por_envio"], 2)
            d["impacto_otros_efectos"] = round(d["impacto_otros_efectos"] + p["impacto_otros_efectos"], 2)
            d["filas"] += 1
            d["costo_envio_que_se_quita"] = round(d["costo_envio_que_se_quita"] + p["costo_envio_viejo"], 2)
            d["impacto_rentabilidad"] = round(d["impacto_rentabilidad"] + p["impacto_rentabilidad"], 2)
    en_erp = {norm_orden(p["numero_orden"]) for p in corregir + a_mano}
    res = {"sheet_leido": hoja_numeros is not None,
           "censo": {"ordenes_consultadas": len(censo.get("res") or {}), "self_service": len(ss), "sin_resolver": len(censo.get("sin") or {}), "self_service_sin_fila_con_envio_en_el_erp": len(ss - en_erp)},
           "resumen": {"impacto_por_envio": round(sum(p["impacto_por_envio"] for p in corregir), 2), "impacto_otros_efectos": round(sum(p["impacto_otros_efectos"] for p in corregir), 2),
                       "no_estan_en_el_sheet": sum(1 for p in corregir if p["en_sheet"] is False), "self_service_sin_fila_en_el_erp": len(ss - {norm_orden(x.numero_orden) for x in todas}), "descartadas": dict(sorted(descartadas.items())),
                       "se_corrigen": len(corregir), "a_mano": len(a_mano), "recalcular_desde_ecom": len(recalcular), "costo_envio_que_se_quita": round(sum(p["costo_envio_viejo"] for p in corregir), 2),
                       "impacto_total_rentabilidad": round(sum(p["impacto_rentabilidad"] for p in corregir), 2), "por_cuenta": dict(sorted(por_cuenta.items())), "por_mes": dict(sorted(por_mes.items())),
                       "por_cuenta_y_mes": dict(sorted(por_cuenta_mes.items()))},
           "corregir": corregir, "a_mano": a_mano, "recalcular_desde_ecom": recalcular, "sheet_pendiente": sheet_pendiente, "candidatas_por_monto_fuera_del_censo": candidatas_monto, "en_censo_otro_tipo": en_censo_otro_tipo}
    conf_ecom = [p for p in corregir if p.get("confirmada_por_ecom")]
    res["confirmadas_por_ecom"] = conf_ecom
    res["resumen"]["confirmadas_por_ecom"] = len(conf_ecom)
    res["resumen"]["confirmadas_por_ecom_envio"] = round(sum(p["costo_envio_viejo"] for p in conf_ecom), 2)
    res["resumen"]["se_corrigen_solo_erp"] = sum(1 for p in corregir if p["solo_erp"])
    res["resumen"]["se_corrigen_solo_erp_envio"] = round(sum(p["costo_envio_viejo"] for p in corregir if p["solo_erp"]), 2)
    res["resumen"]["se_corrigen_y_no_estan_en_el_sheet_por_mes"] = dict(sorted(Counter(((p["fecha"] or "sin fecha")[:7]) for p in corregir if p.get("en_sheet") is False).items()))
    res["resumen"]["ya_en_0_en_erp_pendiente_en_el_sheet"] = len(sheet_pendiente)
    res["resumen"]["sheet_pendiente_envio"] = round(sum(p["costo_envio_sheet"] for p in sheet_pendiente), 2)
    res["resumen"]["sheet_pendiente_fuera_del_censo"] = sum(1 for p in sheet_pendiente if not p["en_censo_self_service"])
    res["resumen"]["candidatas_por_monto_fuera_del_censo"] = len(candidatas_monto)
    por_motivo: dict = {}
    for p in candidatas_monto:
        d = por_motivo.setdefault(p["motivo_fuera_del_censo"], {"filas": 0, "costo_envio": 0.0})
        d["filas"] += 1
        d["costo_envio"] = round(d["costo_envio"] + p["costo_envio_viejo"], 2)
    res["resumen"]["candidatas_por_motivo"] = dict(sorted(por_motivo.items(), key=lambda x: -x[1]["filas"]))
    res["resumen"]["en_censo_otro_tipo"] = len(en_censo_otro_tipo)
    res["resumen"]["en_censo_otro_tipo_por"] = _agrupar(en_censo_otro_tipo, "costo_envio_viejo")
    res["resumen"]["sheet_pendiente_por"] = _agrupar(sheet_pendiente, "costo_envio_sheet")        # solo informe: mismas tablas por cuenta y por mes que las que se corrigen
    res["resumen"]["candidatas_por_monto_por"] = _agrupar(candidatas_monto, "costo_envio_viejo")
    res["informe"] = informe(res)
    return res


def _p(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _motivo_fuera_del_censo(v, n: str, censo: dict, hoja_numeros: set | None, celdas: dict | None) -> tuple[str, str | None]:
    """Por qué una venta de ML con monto de Flex y envío en el ERP no está entre las self_service del censo. Devuelve (motivo, tipo) donde `tipo` solo viene si el censo SÍ la consultó y no es self_service."""
    res, sin = censo.get("res") or {}, censo.get("sin") or {}
    sid = res.get(n)
    if sid is not None and (censo.get("envios") or {}).get(sid):
        t = censo["envios"][sid]
        return f"el censo la consultó y es {t[0]} / {t[1]}: no es Flex, el envío es real", f"{t[0]} / {t[1]}"
    if n in sin:
        return "el censo no pudo resolverla: " + str(sin[n]), None
    if _cuenta(v) not in ("IT", "MT"):
        ef = (censo.get("ecom_flex") or {}).get(n)
        if ef is not None:
            return ("cuenta sin token de ML: Ecom la confirma self_service (Flex)" if ef else "cuenta sin token de ML: Ecom dice que NO es self_service (no se corrige)"), None
        return "cuenta no vinculada a Mercado Libre (sin token): el censo no la consulta (confirmar con POST /ml-costo-envio/censo/confirmar-ecom)", None
    if hoja_numeros is not None and n not in hoja_numeros:
        return "no está en el Sheet y el censo todavía no la consultó (el censo del Sheet no la ve: correr POST /ml-costo-envio/censo?desde_erp=true)", None
    if celdas is not None and n in celdas and _num_sheet(celdas[n].get("Costo Envio")) <= 0:
        return "en el Sheet tiene Costo Envio 0 (el censo solo toma filas con envío mayor que 0)", None
    return "todavía sin consultar (el censo no llegó a esta fila o se interrumpió antes)", None


def _agrupar(filas: list[dict], campo_envio: str) -> dict:
    """Por cuenta, por mes y por cuenta y mes: filas y envío (`campo_envio`) de una lista del plan. Solo informe."""
    out: dict = {"por_cuenta": {}, "por_mes": {}, "por_cuenta_y_mes": {}}
    for p in filas:
        mes = (p.get("fecha") or "sin fecha")[:7]
        for dic, k in ((out["por_cuenta"], p["cuenta"]), (out["por_mes"], mes), (out["por_cuenta_y_mes"], f"{p['cuenta']} · {mes}")):
            d = dic.setdefault(k, {"filas": 0, "costo_envio": 0.0})
            d["filas"] += 1
            d["costo_envio"] = round(d["costo_envio"] + float(p.get(campo_envio) or 0), 2)
    return {k: dict(sorted(v.items())) for k, v in out.items()}


def informe(res: dict) -> str:
    r, c = res["resumen"], res["censo"]
    L = ["CORRECCIÓN DE COSTO ENVIO FLEX (self_service) — SIMULACIÓN, no se escribió nada",
         f"Censo: {c['ordenes_consultadas']} órdenes consultadas, {c['self_service']} self_service ({c['sin_resolver']} sin resolver).",
         f"Se corrigen: {r['se_corrigen']} · a mano: {r['a_mano']} · recalcular desde Ecom (no se aplican): {r['recalcular_desde_ecom']}",
         f"Costo de envío que se quita: $ {_p(r['costo_envio_que_se_quita'])} · impacto total en la rentabilidad: $ {_p(r['impacto_total_rentabilidad'])}",
         f"  de ese impacto, por quitar el envío: $ {_p(r['impacto_por_envio'])} · por OTROS efectos del recálculo: $ {_p(r['impacto_otros_efectos'])}",
         "  (los «otros efectos» salen de que «Aplicar» recalcula toda la fila con el motor de hoy: comisión sin IVA si la fila se cargó con el criterio viejo, costo por operación, tasas. Si es distinto de 0, reexpresá antes con «Reexpresar IVA de cargos».)",
         "", f"De las {c['self_service']} self_service del censo no se corrigen {r['self_service_sin_fila_en_el_erp'] + sum(v['ordenes'] for v in r['descartadas'].values())} (más las {r['a_mano']} «a mano» y las recalcular desde Ecom):",
         f"  sin fila en el ERP: {r['self_service_sin_fila_en_el_erp']}"] + [f"  {k}: {v['ordenes']} órdenes · envío $ {_p(v['costo_envio'])}" for k, v in r["descartadas"].items()] + [
         f"Entre las que se corrigen, {r['no_estan_en_el_sheet']} no están en el Sheet (se corrigen solo en el ERP).",
         "   por mes: " + (", ".join(f"{k} × {v}" for k, v in r["se_corrigen_y_no_estan_en_el_sheet_por_mes"].items()) or "ninguna"),
         f"Confirmadas por Ecom como Flex (cuentas sin token de ML, se incluyen solas): {r['confirmadas_por_ecom']} (envío en el ERP $ {_p(r['confirmadas_por_ecom_envio'])}); las que no están en el Sheet se corrigen solo en el ERP.",
         f"Entre las que se corrigen, {r['se_corrigen_solo_erp']} ya tienen Costo Envio 0 en el Sheet (envío en el ERP $ {_p(r['se_corrigen_solo_erp_envio'])}): se corrigen SOLO en el ERP, el Sheet no se escribe.",
         f"YA EN 0 EN EL ERP, PENDIENTES EN EL SHEET: {r['ya_en_0_en_erp_pendiente_en_el_sheet']} filas (envío en el Sheet $ {_p(r['sheet_pendiente_envio'])}; {r['sheet_pendiente_fuera_del_censo']} fuera del censo): «Aplicar» solo escribe el Sheet (envío, Neto, rentabilidad, %, SIN IVA), con el valor anterior en la auditoría.",
         f"Fuera del censo con monto exacto de Flex y ERP todavía con envío (NO se aplican, confirmar): {r['candidatas_por_monto_fuera_del_censo']}"] + [
         f"   · {k}: {v['filas']} filas · envío $ {_p(v['costo_envio'])}" for k, v in r["candidatas_por_motivo"].items()] + [
         f"En el censo como OTRO tipo logístico (monto de la escalera pero NO es Flex: el envío es real, no se toca): {r['en_censo_otro_tipo']}", "", "Por cuenta:"]
    L += [f"  {k}: {v['filas']} filas · envío −{_p(v['costo_envio_que_se_quita'])} · rentabilidad {_p(v['impacto_rentabilidad'])}" for k, v in r["por_cuenta"].items()]
    L += ["", "Por mes:"] + [f"  {k}: {v['filas']} filas · envío −{_p(v['costo_envio_que_se_quita'])} · rentabilidad {_p(v['impacto_rentabilidad'])}" for k, v in r["por_mes"].items()]
    L += ["", "Por cuenta y mes:"] + [f"  {k}: {v['filas']} · {_p(v['impacto_rentabilidad'])}" for k, v in r["por_cuenta_y_mes"].items()]
    for titulo, clave in (("PENDIENTES EN EL SHEET (se escriben con «Aplicar»)", "sheet_pendiente_por"), ("FUERA DEL CENSO CON MONTO DE FLEX, ERP CON ENVÍO (no se aplican)", "candidatas_por_monto_por")):
        g = r[clave]
        L += ["", titulo + " · por cuenta:"] + [f"  {k}: {v['filas']} filas · envío $ {_p(v['costo_envio'])}" for k, v in g["por_cuenta"].items()]
        L += ["  por mes:"] + [f"  {k}: {v['filas']} filas · envío $ {_p(v['costo_envio'])}" for k, v in g["por_mes"].items()]
        L += ["  por cuenta y mes:"] + [f"  {k}: {v['filas']} filas · envío $ {_p(v['costo_envio'])}" for k, v in g["por_cuenta_y_mes"].items()]
    L += ["", "RECALCULAR DESDE ECOM (no se aplican):"] + [f"  {p['numero_orden']} · {p['fecha']} · {p['cuenta']} · envío guardado {p['costo_envio_viejo']}" for p in res["recalcular_desde_ecom"]]
    L += ["", "A MANO:"] + [f"  {p['numero_orden']} · {p['fecha']} · {p['motivo']}" for p in res["a_mano"][:MAX_FILAS_TABLA]]
    return "\n".join(L)


# ───────────────────────── exclusión mutua ─────────────────────────
def corriendo() -> bool:
    return bool(_estado["corriendo"])


def bloqueos(agregar_corriendo=lambda: False) -> list[str]:
    out = [b for b in CC.bloqueos(agregar_corriendo) if "Flex" not in b]
    if CC._estado["corriendo"]:
        out.append("está corriendo la corrección de órdenes con costo 0")
    return out


# ───────────────────────── aplicación ─────────────────────────
def _ahora() -> datetime:
    return CC._ahora()


def preparar_lote(db: Session, plan: list[dict]) -> str:
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    hechas = {r.numero_orden for r in db.query(CorreccionCostoEnvio).filter(CorreccionCostoEnvio.estado == "completa").all()}
    for p in plan:
        solo_sheet = p.get("categoria") == "sheet_pendiente"
        if (p["numero_orden"] in hechas and not solo_sheet) or (norm_orden(p["numero_orden"]) in RECALCULAR_DESDE_ECOM and not p.get("incluida")):
            continue
        db.add(CorreccionCostoEnvio(lote=lote, numero_orden=p["numero_orden"], venta_id=p["venta_id"], cuenta=p["cuenta"], estado="pendiente", costo_envio_viejo=Decimal(str(p["costo_envio_viejo"])),
                                    costo_envio_nuevo=Decimal(0), neto_viejo=CC._num(p.get("neto_viejo")), neto_nuevo=CC._num(p.get("neto_nuevo")), rentabilidad_vieja=CC._num(p.get("rentabilidad_vieja")),
                                    rentabilidad_nueva=CC._num(p.get("rentabilidad_nueva")), detalle={"tipo": "sheet_pendiente"} if solo_sheet else ({"tipo": "solo_erp"} if p.get("solo_erp") else None), creado=_ahora(), actualizado=_ahora()))
    db.flush()
    return lote


def conteo_lote(db: Session, lote: str) -> dict:
    out: dict = {}
    for r in db.query(CorreccionCostoEnvio).filter(CorreccionCostoEnvio.lote == lote).all():
        out[r.estado] = out.get(r.estado, 0) + 1
    out["total"] = sum(out.values())
    return out


def lote_pendiente(db: Session) -> str | None:
    r = db.query(CorreccionCostoEnvio).filter(CorreccionCostoEnvio.estado.in_(("pendiente", "erp_ok"))).order_by(CorreccionCostoEnvio.creado.desc()).first()
    return r.lote if r else None


def aplicar_tanda(db_factory, hoja, lote: str, n: int, costo_operacion_fn, parar=lambda: False) -> dict:
    """Hasta `n` filas pendientes: ERP (`costo_envio = 0` + `recalcular_venta_ecom`, commit) y después el Sheet (valores anteriores guardados). Reanudable; lo `completa` no se vuelve a tocar."""
    from .persistencia import recalcular_venta_ecom
    hechas = 0
    pend_sheet: list[tuple[int, str, dict, str]] = []
    with db_factory() as db:
        filas = db.query(CorreccionCostoEnvio).filter(CorreccionCostoEnvio.lote == lote, CorreccionCostoEnvio.estado.in_(("pendiente", "erp_ok"))).order_by(CorreccionCostoEnvio.numero_orden).limit(n).all()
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
                solo_sheet = (c.detalle or {}).get("tipo") == "sheet_pendiente"         # el ERP ya estaba en 0: se escribe solo el Sheet
                if c.estado == "pendiente" and solo_sheet:
                    c.valores_erp_viejos = {k: (str(getattr(v, k)) if getattr(v, k) is not None else None) for k in CAMPOS_ERP}
                elif c.estado == "pendiente":
                    if (v.costo_envio or 0) <= 0:
                        c.estado, c.error = "omitida", "la orden ya tiene Costo Envio 0 (no se vuelve a tocar)"
                        continue
                    c.valores_erp_viejos = {k: (str(getattr(v, k)) if getattr(v, k) is not None else None) for k in CAMPOS_ERP}
                    c.neto_viejo, c.rentabilidad_vieja = v.neto, v.rentabilidad
                    v.costo_envio = Decimal(0)
                    recalcular_venta_ecom(db, v)
                    c.neto_nuevo, c.rentabilidad_nueva = v.neto, v.rentabilidad
                c.estado, c.actualizado = "erp_ok", _ahora()
                db.commit()
                filas_sheet = hoja.filas_por_numero.get(norm_orden(c.numero_orden), []) if hoja is not None else []
                if (c.detalle or {}).get("tipo") == "solo_erp":                 # el Sheet ya tenía el envío en 0: no se escribe
                    c.sheet_estado, c.estado = "ya_en_0_en_el_sheet", "completa"
                elif hoja is None or not filas_sheet:
                    c.sheet_estado, c.estado = ("sin_sheet" if hoja is None else "no_esta_en_el_sheet"), "completa"
                else:
                    f = _fila(v, cop)
                    vals = {t: ("" if f.get(t) is None else f[t]) for t in COLUMNAS_ENVIO if t in titulos}
                    if not vals:
                        c.sheet_estado, c.estado = "sin_columnas", "completa"
                    else:
                        pend_sheet.extend((fila, c.numero_orden, vals, c.id) for fila in filas_sheet)
                hechas += 1
            except Exception as e:  # noqa: BLE001
                db.rollback()
                c = db.get(CorreccionCostoEnvio, c.id)
                c.estado, c.error = "error", f"{type(e).__name__}: {str(e)[:200]}"
                db.commit()
        db.commit()
        if pend_sheet:
            try:
                res = CC._escribir_sheet(hoja, [(f, o, v) for f, o, v, _ in pend_sheet])
            except Exception as e:  # noqa: BLE001 -- el ERP ya está corregido: queda `erp_ok` y el Sheet se reintenta al reanudar
                res = {}
                for _, o, _, cid in pend_sheet:
                    db.get(CorreccionCostoEnvio, cid).error = f"Sheet: {type(e).__name__}: {str(e)[:150]}"
                db.commit()
            for _, o, _, cid in pend_sheet:
                x = db.get(CorreccionCostoEnvio, cid)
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
        threading.Thread(target=hilo, name="correccion-costo-envio-flex", daemon=True).start()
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
def _job_simular(job_id: str, desde: date | None = None, incluir: frozenset = frozenset(), incluir_ecom: bool = False) -> None:
    j = _simulaciones[job_id]
    try:
        import ml_censo_envio
        j["log"].append("Leyendo el censo por tipo logístico guardado (no se consulta nada a ML)...")
        censo = ml_censo_envio.cargar()
        numeros = celdas = None
        try:
            j["log"].append("Leyendo el Sheet (solo lectura)...")
            hoja = CC._hoja()
            numeros = set(hoja.numeros)
            celdas = leer_celdas(hoja)
        except Exception as e:  # noqa: BLE001
            j["log"].append(f"No se pudo leer el Sheet ({type(e).__name__}): la simulación es solo del ERP.")
        with sesion() as db:
            res = simular(db, censo, numeros, desde, celdas, incluir, incluir_ecom)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['se_corrigen']} se corrigen.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular(desde: str | None = None, incluir: str | None = None, incluir_ecom: bool = False) -> dict:
    """Simulación: no escribe nada. `?desde=YYYY-MM-DD` limita el plan a las órdenes de esa fecha en adelante (cola nueva tras el censo). `?incluir=1460157,1460159` suma a lo que se corrige esas órdenes
    de «recalcular desde Ecom» (solo si Maxx lo confirmó)."""
    try:
        d = date.fromisoformat(desde) if desde else None
    except ValueError:
        raise HTTPException(status_code=422, detail="desde: fecha YYYY-MM-DD.")
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"ccef_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular, args=(job_id, d, frozenset(norm_orden(x) for x in (incluir or '').split(',') if x.strip()), incluir_ecom), daemon=True).start()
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
        lote = preparar_lote(db, j["result"]["corregir"] + j["result"].get("sheet_pendiente", []))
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
