"""Cierre de la diferencia ERP vs Sheet: columna «Excluida en ERP» y estados de las filas que el ERP excluye.

Qué hace: para cada fila del Sheet «Historial Automatizaciones» (por «Numero Orden») compara con lo que el ERP cuenta:
- ERP la EXCLUYE (estado de pago Reembolsado / En Mediación / Sin Cobro, NOTA_DEBITO, SKU auxiliar, etc.): escribe el motivo REAL en «Excluida en ERP» (columna nueva al final) y actualiza «EstadoPago» y «EstadoVenta»
  con los valores actuales del ERP (criterio de Maxx: una orden reembolsada o cancelada cambia de estado y deja de contar para facturación y rentabilidad).
- La fila ESTABA excluida y el ERP ya la cuenta (p. ej. una mediación resuelta a favor): vuelve a contar: se limpia la columna y los estados toman el valor actual del ERP.
- Canal mp_external_reference: pagos de la cuenta nueva para que Future Graphics (mayorista) facture en blanco; NO son ventas del ERP (decisión final de Maxx, 29/12/2026): se marca «Canal externo (mp_external_reference): no es una venta»
  (motivo CANAL_EXTERNO) y dejan de contar en facturación y rentabilidad, siempre. No se borra nada: las filas las borra Maxx a mano en el Sheet.
No toca ningún otro valor ni renombra / mueve encabezados; el ÚNICO encabezado que escribe es «Excluida en ERP» (si falta, al final). No escribe en el ERP, Ecom, ML ni MP. No ordena el Sheet.

Simular (no escribe nada) muestra cuántas filas cambian, por motivo, con la facturación y la rentabilidad que salen (o vuelven) del conteo, por cuenta y por mes; lista las órdenes del Sheet que no están en el ERP y, con
`desde`/`hasta`, las que están solo en el ERP y las de importe distinto, cada una con su motivo y con CSV. Aplicar: solo después de simular, por tandas, con auditoría del valor anterior de cada celda (`cierre_erp_sheet`),
reanudable, se puede frenar, exclusión mutua con acreditación, «Agregar», censo, costo 0, Flex y reexpresión. Se mantiene al día solo después de la corrida diaria con CIERRE_ERP_SHEET_AUTO=1.
"""
from __future__ import annotations

import csv
import io
import os
import threading
import time
import uuid
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from . import correccion_costo_cero as CC
from .comparar_erp_sheet import comparar, leer_sheet as _leer_sheet_base
from .db import sesion
from .models import CierreErpSheet, VentaEcom
from .persistencia import es_canal_externo
from .rechequeo_ecom import norm_orden

COL_EXCLUIDA = "Excluida en ERP"
COL_ESTADO_PAGO, COL_ESTADO_VENTA = "EstadoPago", "EstadoVenta"
COLS_RENTABILIDAD = ("Rentabilidad", "Rentabilidad USD", "% Rentabilidad")
MOTIVO_EXTERNO = "Canal externo (mp_external_reference): no es una venta"
MOTIVO_NO_EXISTE = "No existe en Ecom, probable cancelada"
ACCION_FECHA = "fecha_a_fecha_real"          # `fechas_sheet`: texto ISO → fecha real en las columnas de fecha (usa este mismo lote / auditoría)
ESTADO_CANCELADA_CIERRE = "Cancelada (cierre)"           # lo que se escribe en EstadoPago (columna F) de las filas marcadas con MOTIVO_NO_EXISTE
TOPE_VERIFICACIONES_ECOM = 300
DIAS_DE_GRACIA_ECOM = 2          # una orden del Sheet de los últimos días puede estar por entrar al ERP: no se la da por inexistente
ESTADOS_VALIDOS = ("Cobrado", "Cobro Parcial")
TEXTO_MOTIVO = {"NOTA_DEBITO": "Nota de débito", "FIXTURE": "SKU de uso interno (fixture)", "ENVIO": "SKU de envío", "SKU_AUXILIAR": "SKU auxiliar", "MANUAL": "Excluida manualmente",
                "CANAL_EXTERNO": MOTIVO_EXTERNO, "DEVOLUCION_FRAVEGA": "Devolución Frávega", "CANCELADA_FRAVEGA": "Cancelada en Frávega (no facturada)", "ELIMINADA_ECOM": "Eliminada en Ecom"}
TANDA_DEFECTO, PAUSA_ENTRE_TANDAS_SEG = 100, 2.0
VIGENCIA_SIMULACION_SEG = 3600
MAX_FILAS_TABLA = 400
ETIQUETA = "el cierre ERP vs Sheet"

router = APIRouter(prefix="/cierre-erp-sheet", tags=["cierre-erp-sheet"])
_lock = threading.Lock()
_estado: dict = {"corriendo": False, "lote": None, "log": [], "error": None, "termino": None, "frenando": False}
_parar = threading.Event()
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}


def _cuenta_de(usuario: str | None) -> str:
    try:
        import mp_acreditacion as MA
        return MA.cuenta_de(usuario) or "otra"
    except Exception:  # noqa: BLE001
        return "otra"


def es_posventa(canal: str | None) -> bool:
    """Posventa / Postventa (RMA): venta de $0 con costo de reposición real. NUNCA se excluye desde el cierre (decisión de Maxx, 29/12/2026)."""
    t = str(canal or "").lower()
    return "posventa" in t or "postventa" in t


def ecom_verificable(canal: str | None, usuario: str | None) -> bool:
    """¿«No existe en Ecom» es una conclusión confiable para esta fila? SOLO Mercado Libre de las cuentas IT y MT (validado con el caso 1464504). Woocommerce, MERCADOECOMSA y demás canales / cuentas
    no están validados (la fecha de creación en Ecom, o el número, pueden no coincidir con los del Sheet): se listan aparte para revisar y no se excluyen."""
    import mp_acreditacion as MA
    return bool(MA.es_ml(canal)) and not MA.es_no_vinculada(usuario) and MA.cuenta_de(usuario) in ("IT", "MT")


def _num(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def _ahora() -> datetime:
    return CC._ahora()


def leer_sheet(hoja) -> list[dict]:
    """Como `comparar_erp_sheet.leer_sheet` más lo que esta herramienta necesita: «Excluida en ERP» actual, y Rentabilidad / USD / % crudos. Solo lectura."""
    import ml_costo_envio as MC
    filas = _leer_sheet_base(hoja)
    cab = hoja.encabezados
    cols = {t: MC._col(hoja.ws, cab.index(t) + 1, crudo=t != COL_EXCLUIDA) for t in (COL_EXCLUIDA,) + COLS_RENTABILIDAD if t in cab}
    for f in filas:
        i = f["fila"] - 1
        f["excluida_actual"] = str(cols[COL_EXCLUIDA][i]).strip() if COL_EXCLUIDA in cols and i < len(cols[COL_EXCLUIDA]) else ""
        for t in COLS_RENTABILIDAD:
            v = cols[t][i] if t in cols and i < len(cols[t]) else ""
            f["rent:" + t] = v
        r = f["rent:Rentabilidad"]
        f["rentabilidad"] = float(r) if isinstance(r, (int, float)) and not isinstance(r, bool) else (MC.num_es(r) or 0.0)
    return filas


def motivo_erp(v: VentaEcom) -> str | None:
    """Texto del motivo REAL por el que el ERP no cuenta la venta (None si la cuenta)."""
    if not v.excluido:
        return None
    mv = getattr(v.motivo_exclusion, "value", v.motivo_exclusion)
    if mv in (None, "ESTADO_PAGO") or (mv == "MANUAL" and (v.estado_pago or "") not in ESTADOS_VALIDOS):
        return (v.estado_pago or "").strip() or "Sin estado de pago"
    return TEXTO_MOTIVO.get(mv, str(mv))


def _vigente(vs: list[VentaEcom]) -> VentaEcom:
    return next((v for v in vs if not v.excluido), vs[0])


def ecom_existe_real():
    """Verificador de solo lectura contra Ecom: (orden, fecha) → True si la orden está en Ecom ese día (o el anterior / siguiente, por el huso horario), False si no, None si no se pudo consultar."""
    from datetime import timedelta
    from ecom_sonda import ubicar
    from .ingesta_ecom_api import EcomApiClient
    cliente = EcomApiClient()

    def existe(orden: str, dia: date) -> bool | None:
        try:
            return any(ubicar(cliente, orden, d) is not None for d in (dia, dia + timedelta(days=1), dia - timedelta(days=1)))
        except Exception:  # noqa: BLE001 -- sin credenciales / Ecom caído: no se decide nada
            return None
    return existe


def simular(db: Session, filas_sheet: list[dict], desde: date | None = None, hasta: date | None = None, ecom_existe=None, hoy: date | None = None) -> dict:
    """SOLO LECTURA (no escribe en el ERP ni en el Sheet): arma el plan fila por fila del Sheet.
    `ecom_existe(orden, fecha) -> True/False/None` (solo lectura en Ecom): una orden del Sheet que no está en el ERP y TAMPOCO en Ecom se excluye igual que las reembolsadas con el motivo
    «No existe en Ecom, probable cancelada»; si Ecom no se pudo consultar (None) o se pasó el tope, queda en «no están en el ERP» sin tocar."""
    from datetime import timedelta
    limite_fecha = (hoy or date.today()) - timedelta(days=DIAS_DE_GRACIA_ECOM)
    verificadas = 0
    ventas = db.query(VentaEcom).all()
    por_orden: dict[str, list[VentaEcom]] = {}
    for v in ventas:
        por_orden.setdefault(norm_orden(v.numero_orden), []).append(v)
    plan, no_esta, ya_al_dia, ignoradas, posventa_sin_tocar = [], [], 0, 0, 0
    for f in filas_sheet:
        o = f["orden"]
        vs = por_orden.get(o)
        externo = es_canal_externo(f["canal"]) or (bool(vs) and es_canal_externo(_vigente(vs).canal_de_venta))
        base = {"numero_orden": o, "fila_sheet": f["fila"], "fecha": f["fecha"].isoformat() if f["fecha"] else None, "cuenta": _cuenta_de(f["usuario"]), "canal": f["canal"], "facturacion": round(f["precio"], 2),
                "estado_pago_sheet": f["estado_pago"], "estado_venta_sheet": f["estado_venta"], "excluida_actual": f["excluida_actual"]}
        valores: dict[str, str] = {}
        v = _vigente(vs) if vs else None
        estado_erp = v.estado_pago if v is not None else None
        if es_posventa(f["canal"]) or (v is not None and es_posventa(v.canal_de_venta)):       # Posventa: no se excluye nunca; si el Sheet la tenía marcada, vuelve a contar
            if f["excluida_actual"]:
                accion, motivo = "volver_a_contar", f"vuelve a contar (antes: {f['excluida_actual']}) · Posventa"
                valores[COL_EXCLUIDA] = ""
                rent_sale = f["rentabilidad"]
                plan.append({**base, "accion": accion, "motivo": motivo, "valores": valores, "rentabilidad": round(rent_sale, 2), "cambia_estado": False, "estado_pago_erp": estado_erp, "excluida_nueva": ""})
            else:
                posventa_sin_tocar += 1
            continue
        if externo:
            accion, motivo = "excluir", MOTIVO_EXTERNO
            if f["excluida_actual"] != motivo:
                valores[COL_EXCLUIDA] = motivo
            rent_sale = f["rentabilidad"]
            if v is not None and v.excluido and (v.estado_pago or "") not in ESTADOS_VALIDOS:           # además está excluida por estado de pago: eso manda en los estados
                for col, nuevo, actual in ((COL_ESTADO_PAGO, v.estado_pago, f["estado_pago"]), (COL_ESTADO_VENTA, v.estado_venta, f["estado_venta"])):
                    if nuevo and nuevo != actual:
                        valores[col] = nuevo
        elif not vs:
            if f["excluida_actual"] == MOTIVO_NO_EXISTE:                      # ya marcada y sigue sin existir en el ERP: nada para hacer (si apareciera en el ERP entra por la rama de abajo)
                ignoradas += 1
                continue
            existe = None
            if not ecom_verificable(f["canal"], f["usuario"]):
                no_esta.append({**base, "motivo": "no existe en el ERP; la consulta a Ecom NO está validada para este canal / cuenta: no se excluye, revisar a mano", "en_ecom": None,
                                "costo_cero": (f["costo"] or 0) == 0, "revisar_canal": True})
                continue
            if ecom_existe is not None and f["fecha"] and f["fecha"] <= limite_fecha and verificadas < TOPE_VERIFICACIONES_ECOM:
                existe = ecom_existe(f["orden"], f["fecha"])
                verificadas += 1
            if existe is False:
                accion, motivo = "excluir", MOTIVO_NO_EXISTE
                valores[COL_EXCLUIDA] = motivo
                rent_sale = f["rentabilidad"]
            else:
                texto = ("está en Ecom y falta en el ERP: no se toca (cargarla con Rechequeo → Agregar)" if existe else
                         "no existe en el ERP y no se pudo verificar en Ecom: no se toca (consultar con /ecom-venta-ml)")
                no_esta.append({**base, "motivo": texto, "en_ecom": existe, "costo_cero": (f["costo"] or 0) == 0})
                continue
        else:
            motivo = motivo_erp(v)
            if motivo is not None:
                accion = "excluir"
                if f["excluida_actual"] != motivo:
                    valores[COL_EXCLUIDA] = motivo
                for col, nuevo, actual in ((COL_ESTADO_PAGO, v.estado_pago, f["estado_pago"]), (COL_ESTADO_VENTA, v.estado_venta, f["estado_venta"])):
                    if nuevo and nuevo != actual:
                        valores[col] = nuevo
                rent_sale = float(v.rentabilidad or 0) if v.rentabilidad is not None else f["rentabilidad"]
            elif f["excluida_actual"]:
                accion, motivo = "volver_a_contar", f"vuelve a contar (antes: {f['excluida_actual']})"
                valores[COL_EXCLUIDA] = ""
                for col, nuevo, actual in ((COL_ESTADO_PAGO, v.estado_pago, f["estado_pago"]), (COL_ESTADO_VENTA, v.estado_venta, f["estado_venta"])):
                    if nuevo and nuevo != actual:
                        valores[col] = nuevo
                rent_sale = float(v.rentabilidad or 0) if v.rentabilidad is not None else f["rentabilidad"]
            else:
                ignoradas += 1
                continue
        if not valores:
            ya_al_dia += 1
            continue
        plan.append({**base, "accion": accion, "motivo": motivo, "valores": valores, "rentabilidad": round(rent_sale, 2), "cambia_estado": COL_ESTADO_PAGO in valores or COL_ESTADO_VENTA in valores,
                     "estado_pago_erp": estado_erp, "excluida_nueva": valores.get(COL_EXCLUIDA, f["excluida_actual"])})
    res = _armar(plan, no_esta, ya_al_dia, ignoradas, filas_sheet)
    res["resumen"]["posventa_no_se_excluye"] = posventa_sin_tocar
    res["resumen"]["a_revisar_canal_sin_verificacion"] = sum(1 for d in no_esta if d.get("revisar_canal"))
    if desde and hasta:
        c = comparar(filas_sheet, ventas, desde, hasta)
        res["listas"] = {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "solo_en_erp": c["solo_en_erp"]["detalle"], "solo_en_erp_por_motivo": c["solo_en_erp"]["por_motivo"],
                         "importes_distintos": c["importes_distintos"]["todas"], "no_contadas_por_motivo": c["resumen_por_motivo"]}
    res["informe"] = informe(res)
    return res


def simular_canceladas(db: Session, filas_sheet: list[dict]) -> dict:
    """PASO APARTE, SOLO LECTURA: filas del Sheet ya marcadas «No existe en Ecom, probable cancelada» en «Excluida en ERP» cuyo EstadoPago (columna F) todavía no dice «Cancelada (cierre)» (el Aplicar del cierre solo escribe la
    marca, no el estado). Si la orden apareció en el ERP no se toca (el cierre normal la vuelve a contar con el estado del ERP). Plan: EstadoPago ← «Cancelada (cierre)»; no cambia lo que cuenta (ya estaban fuera)."""
    en_erp = {norm_orden(n) for (n,) in db.query(VentaEcom.numero_orden).all()}
    plan, ya, ahora_en_erp = [], 0, []
    for f in filas_sheet:
        if f["excluida_actual"] != MOTIVO_NO_EXISTE:
            continue
        base = {"numero_orden": f["orden"], "fila_sheet": f["fila"], "fecha": f["fecha"].isoformat() if f["fecha"] else None, "cuenta": _cuenta_de(f["usuario"]), "canal": f["canal"], "facturacion": round(f["precio"], 2),
                "estado_pago_sheet": f["estado_pago"], "estado_venta_sheet": f["estado_venta"], "excluida_actual": f["excluida_actual"]}
        if f["orden"] in en_erp:
            ahora_en_erp.append({**base, "motivo": "ya está en el ERP: no se toca (correr el cierre normal)"})
        elif str(f["estado_pago"]).strip() == ESTADO_CANCELADA_CIERRE:
            ya += 1
        else:
            plan.append({**base, "accion": "marcar_cancelada", "motivo": f"EstadoPago «{f['estado_pago']}» → «{ESTADO_CANCELADA_CIERRE}»", "valores": {COL_ESTADO_PAGO: ESTADO_CANCELADA_CIERRE},
                         "rentabilidad": round(f["rentabilidad"], 2), "cambia_estado": True, "estado_pago_erp": None, "excluida_nueva": f["excluida_actual"]})
    por: dict = {}
    for p in plan:
        d = por.setdefault(p["estado_pago_sheet"] or "(vacío)", {"filas": 0, "facturacion": 0.0})
        d["filas"] += 1
        d["facturacion"] = round(d["facturacion"] + p["facturacion"], 2)
    res = {"plan": plan, "ahora_en_erp": ahora_en_erp, "resumen": {"filas_que_cambian": len(plan), "ya_con_el_estado": ya, "ahora_en_el_erp_no_se_tocan": len(ahora_en_erp), "por_estado_actual": por}}
    res["informe"] = (f"Canceladas del cierre: {len(plan)} filas pasan a EstadoPago «{ESTADO_CANCELADA_CIERRE}» (hoy: "
                      + ", ".join(f"{k} × {v['filas']}" for k, v in por.items()) + f"); {ya} ya lo tienen; {len(ahora_en_erp)} están ahora en el ERP y no se tocan. No cambia lo que cuenta: ya estaban excluidas.")
    return res


def _armar(plan: list[dict], no_esta: list[dict], ya_al_dia: int, ignoradas: int, filas_sheet: list[dict]) -> dict:
    por_acc, por_mot, por_cuenta, por_mes, por_cm = {}, {}, {}, {}, {}

    def sumar(dic, k, p):
        d = dic.setdefault(k, {"filas": 0, "facturacion": 0.0, "rentabilidad": 0.0})
        d["filas"] += 1
        sig = 1 if p["accion"] == "volver_a_contar" else -1
        d["facturacion"] = round(d["facturacion"] + sig * p["facturacion"], 2)
        d["rentabilidad"] = round(d["rentabilidad"] + sig * p["rentabilidad"], 2)
    for p in plan:
        mes = (p["fecha"] or "sin fecha")[:7]
        sumar(por_acc, p["accion"], p)
        sumar(por_mot, p["motivo"].split(" (antes")[0], p)
        sumar(por_cuenta, p["cuenta"], p)
        sumar(por_mes, mes, p)
        sumar(por_cm, f"{p['cuenta']} · {mes}", p)
    return {"corte": None, "sheet_filas": len(filas_sheet), "plan": plan, "no_esta_en_erp": no_esta,
            "resumen": {"filas_que_cambian": len(plan), "ya_al_dia": ya_al_dia, "sin_cambio_ni_marca": ignoradas, "no_estan_en_el_erp": len(no_esta),
                        "facturacion_neta_que_sale_del_conteo": round(sum(v["facturacion"] for v in por_acc.values()), 2), "rentabilidad_neta_que_sale_del_conteo": round(sum(v["rentabilidad"] for v in por_acc.values()), 2),
                        "por_accion": dict(sorted(por_acc.items())), "por_motivo": dict(sorted(por_mot.items(), key=lambda x: -abs(x[1]["facturacion"]))), "por_cuenta": dict(sorted(por_cuenta.items())),
                        "por_mes": dict(sorted(por_mes.items())), "por_cuenta_y_mes": dict(sorted(por_cm.items()))}}


def _p(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def informe(res: dict) -> str:
    r = res["resumen"]
    L = ["CIERRE ERP vs SHEET — SIMULACIÓN, no se escribió nada",
         f"Filas del Sheet que cambian: {r['filas_que_cambian']} · ya al día: {r['ya_al_dia']} · órdenes del Sheet que no están en el ERP (no se tocan): {r['no_estan_en_el_erp']}",
         f"Facturación (con IVA) que sale del conteo: $ {_p(-r['facturacion_neta_que_sale_del_conteo'])} · rentabilidad que sale: $ {_p(-r['rentabilidad_neta_que_sale_del_conteo'])} (los montos de la fila no se borran: dejan de contar por el estado y por la columna «{COL_EXCLUIDA}»)", "", "Por motivo:"]
    L += [f"  {k}: {v['filas']} filas · facturación {_p(v['facturacion'])} · rentabilidad {_p(v['rentabilidad'])}" for k, v in r["por_motivo"].items()]
    L += ["", "Por cuenta:"] + [f"  {k}: {v['filas']} filas · facturación {_p(v['facturacion'])} · rentabilidad {_p(v['rentabilidad'])}" for k, v in r["por_cuenta"].items()]
    L += ["", "Por mes:"] + [f"  {k}: {v['filas']} filas · facturación {_p(v['facturacion'])} · rentabilidad {_p(v['rentabilidad'])}" for k, v in r["por_mes"].items()]
    L += ["", "Por cuenta y mes:"] + [f"  {k}: {v['filas']} · {_p(v['facturacion'])}" for k, v in r["por_cuenta_y_mes"].items()]
    ls = res.get("listas")
    if ls:
        L += ["", f"SOLO EN EL ERP ({len(ls['solo_en_erp'])}) del {ls['desde']} al {ls['hasta']} — orden · fecha · motivo:"] + [f"  {d['orden']} · {d['fecha']} · {d['detalle']}" for d in ls["solo_en_erp"][:MAX_FILAS_TABLA]]
        L += ["", f"IMPORTE DISTINTO ({len(ls['importes_distintos'])}) — orden · Sheet → ERP · motivo:"] + [f"  {d['orden']} · {d['precio_sheet']} → {d['precio_erp']} · {d['motivo']}" for d in ls["importes_distintos"][:MAX_FILAS_TABLA]]
    L += ["", f"NO ESTÁN EN EL ERP ({len(res['no_esta_en_erp'])}) — no se tocan:"] + [f"  {d['numero_orden']} · {d['fecha']} · {d['canal']} · {_p(d['facturacion'])}" for d in res["no_esta_en_erp"][:MAX_FILAS_TABLA]]
    return "\n".join(L)


# ───────────────────────── exclusión mutua ─────────────────────────
def corriendo() -> bool:
    return bool(_estado["corriendo"])


def bloqueos(agregar_corriendo=lambda: False) -> list[str]:
    out = [b for b in CC.bloqueos(agregar_corriendo) if ETIQUETA not in b]
    if CC._estado["corriendo"]:
        out.append("está corriendo la corrección de órdenes con costo 0")
    return out


def preparar_lote(db: Session, plan: list[dict]) -> str:
    """Guarda el plan como filas `pendiente`. Si ya hay una fila pendiente igual (misma orden y fila) no se duplica."""
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    pend = {(r.numero_orden, r.fila_sheet) for r in db.query(CierreErpSheet).filter(CierreErpSheet.estado == "pendiente").all()}
    for p in plan:
        if (p["numero_orden"], p["fila_sheet"]) in pend:
            continue
        db.add(CierreErpSheet(lote=lote, numero_orden=p["numero_orden"], fila_sheet=p["fila_sheet"], accion=p["accion"], motivo=p["motivo"][:120], estado="pendiente", valores_nuevos=p["valores"],
                              facturacion=_num(p["facturacion"]), rentabilidad=_num(p["rentabilidad"]), creado=_ahora(), actualizado=_ahora()))
    db.flush()
    return lote


def conteo_lote(db: Session, lote: str) -> dict:
    out: dict = {}
    for r in db.query(CierreErpSheet).filter(CierreErpSheet.lote == lote).all():
        out[r.estado] = out.get(r.estado, 0) + 1
    out["total"] = sum(out.values())
    return out


def lote_pendiente(db: Session) -> str | None:
    r = db.query(CierreErpSheet).filter(CierreErpSheet.estado.in_(("pendiente",))).order_by(CierreErpSheet.creado.desc()).first()
    return r.lote if r else None


def asegurar_columna(hoja) -> bool:
    """Agrega «Excluida en ERP» al FINAL de los encabezados si no está (el único encabezado que esta herramienta escribe). Devuelve True si la creó."""
    if COL_EXCLUIDA in hoja.encabezados:
        return False
    n = len(hoja.encabezados) + 1
    ws = hoja.ws
    if getattr(ws, "col_count", n) < n:
        ws.add_cols(n - ws.col_count)
    from gspread.utils import rowcol_to_a1
    ws.update(values=[[COL_EXCLUIDA]], range_name=rowcol_to_a1(1, n))
    hoja.encabezados.append(COL_EXCLUIDA)
    return True


def _dar_formato_de_fecha(hoja, hechas: list[tuple]) -> None:
    """Formato de fecha d/m/yyyy a las celdas recién convertidas (agrupadas por columna en tramos de filas contiguas)."""
    if not hechas:
        return
    from gspread.utils import rowcol_to_a1
    from sheet_seguro import dar_formato_fecha
    por_col: dict[str, list[int]] = {}
    for c, fila in hechas:
        for t in (c.valores_nuevos or {}):
            por_col.setdefault(t, []).append(fila)
    rangos = []
    for t, filas in por_col.items():
        col = hoja.encabezados.index(t) + 1
        filas = sorted(set(filas))
        ini = prev = filas[0]
        for f in filas[1:] + [None]:
            if f != (prev + 1 if f is not None else None):
                rangos.append(f"{rowcol_to_a1(ini, col)}:{rowcol_to_a1(prev, col)}")
                ini = f
            prev = f if f is not None else prev
    dar_formato_fecha(hoja.ws, rangos)


def aplicar_tanda(db_factory, hoja, lote: str, n: int, parar=lambda: False) -> dict:
    """Hasta `n` filas pendientes: escribe en el Sheet SOLO las celdas planeadas (columna nueva, EstadoPago, EstadoVenta y, en «sin costo», la rentabilidad), guardando el valor anterior de cada una. El ERP no se toca.
    Reanudable; lo `completa` no se vuelve a tocar. La fila se vuelve a ubicar por «Numero Orden» (si el Sheet se movió) y se verifica antes de escribir."""
    hechas = 0
    with db_factory() as db:
        filas = db.query(CierreErpSheet).filter(CierreErpSheet.lote == lote, CierreErpSheet.estado == "pendiente").order_by(CierreErpSheet.numero_orden, CierreErpSheet.fila_sheet).limit(n).all()
        if not filas:
            return {"procesadas": 0}
        asegurar_columna(hoja)
        items, por_item = [], []
        for c in filas:
            if parar():
                break
            donde = hoja.filas_por_numero.get(norm_orden(c.numero_orden), [])
            fila = c.fila_sheet if c.fila_sheet in donde else (donde[0] if len(donde) == 1 else None)
            if fila is None:
                c.estado, c.error = "omitida", "la fila ya no está en el Sheet (o hay varias y ninguna es la planeada)"
                continue
            vals = dict(c.valores_nuevos or {})
            if c.accion == ACCION_FECHA:                         # fecha real: número de serie (el formato de fecha se da después de escribir)
                from sheet_seguro import a_serial_fecha
                vals = {t: a_serial_fecha(x) for t, x in vals.items()}
            items.append((fila, c.numero_orden, vals))
            por_item.append(c)
        db.commit()
        if items:
            try:
                res = CC._escribir_sheet(hoja, items)
            except Exception as e:  # noqa: BLE001 -- no se escribió o quedó a medias: se reintenta al reanudar
                for c in por_item:
                    c.error = f"Sheet: {type(e).__name__}: {str(e)[:150]}"
                db.commit()
                return {"procesadas": 0}
            _dar_formato_de_fecha(hoja, [(c, fila) for c, (fila, o, _) in zip(por_item, items) if c.accion == ACCION_FECHA and (res.get(o) or {}).get("estado") == "escrita"])
            for c, (fila, o, _) in zip(por_item, items):
                r = res.get(o)
                if r is None:
                    continue
                c.sheet_estado = r["estado"]
                c.valores_sheet_viejos = (r.get("viejos") or {}).get(str(fila))
                if r["estado"] == "escrita":
                    c.estado, c.error = "completa", None
                else:
                    c.estado, c.error = "error", "la fila ya no es esa orden: no se escribió"
                c.actualizado = _ahora()
                hechas += 1
            db.commit()
    return {"procesadas": hechas}


def correr_lote(lote: str, hoja_fn, db_factory=sesion, n: int = TANDA_DEFECTO, pausa: float = PAUSA_ENTRE_TANDAS_SEG, sincrono: bool = False,
                agregar_corriendo=lambda: False) -> dict:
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
                r = aplicar_tanda(db_factory, hoja, lote, n, _parar.is_set)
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
        threading.Thread(target=hilo, name="cierre-erp-sheet", daemon=True).start()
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
def _ecom_seguro():
    try:
        return ecom_existe_real()
    except Exception:  # noqa: BLE001 -- sin credenciales de Ecom: el cierre sigue sin verificar
        return None


def _ecom_para_simular(j: dict):
    f = _ecom_seguro()
    j["log"].append("Verificación en Ecom (solo lectura) activa." if f else "No se pudo preparar la consulta a Ecom: las órdenes que no están en el ERP quedan sin verificar.")
    return f


def _job_simular(job_id: str, desde: date | None, hasta: date | None) -> None:
    j = _simulaciones[job_id]
    try:
        j["log"].append("Leyendo el Sheet (solo lectura)...")
        hoja = CC._hoja()
        filas = leer_sheet(hoja)
        j["log"].append(f"Sheet: {len(filas)} filas con orden. Leyendo el ERP...")
        with sesion() as db:
            res = simular(db, filas, desde, hasta, ecom_existe=_ecom_para_simular(j))
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['filas_que_cambian']} filas del Sheet cambian.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


def _job_simular_canceladas(job_id: str) -> None:
    j = _simulaciones[job_id]
    try:
        j["log"].append("Leyendo el Sheet (solo lectura)...")
        filas = leer_sheet(CC._hoja())
        with sesion() as db:
            res = simular_canceladas(db, filas)
            db.rollback()
        j.update(status="done", result=res, en=time.time(), tipo="canceladas")
        j["log"].append(f"Listo: {res['resumen']['filas_que_cambian']} filas pasan a «{ESTADO_CANCELADA_CIERRE}».")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/canceladas/simular")
def ep_simular_canceladas() -> dict:
    """Paso aparte: simula escribir «Cancelada (cierre)» en EstadoPago de las filas marcadas «No existe en Ecom, probable cancelada». No escribe nada."""
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"ccie_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time(), "tipo": "canceladas"}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular_canceladas, args=(job_id,), daemon=True).start()
    return {"job_id": job_id}


@router.post("/canceladas/aplicar")
def ep_aplicar_canceladas(payload: dict) -> dict:
    """Aplica la simulación de `/canceladas/simular` (misma auditoría por celda que el cierre; «Reanudar» y «Frenar» sirven igual)."""
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or j.get("tipo") != "canceladas" or time.time() - j.get("en", 0) > VIGENCIA_SIMULACION_SEG:
        raise HTTPException(409, "Primero hay que simular las canceladas (esa simulación no existe, no es de este paso, ya se usó o pasó más de una hora).")
    return ep_aplicar({**payload, "_canceladas": True})


@router.post("/simular")
def ep_simular(payload: dict | None = None) -> dict:
    """Simulación: no escribe nada. `desde`/`hasta` (opcionales) agregan las listas «solo en el ERP» e «importe distinto» de ese período."""
    payload = payload or {}
    try:
        desde = date.fromisoformat(payload["desde"]) if payload.get("desde") else None
        hasta = date.fromisoformat(payload["hasta"]) if payload.get("hasta") else None
    except ValueError:
        raise HTTPException(422, "desde y hasta: AAAA-MM-DD.")
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"ccie_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular, args=(job_id, desde, hasta), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_simular_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or j.get("tipo") == "canceladas" and not payload.get("_canceladas") or time.time() - j.get("en", 0) > VIGENCIA_SIMULACION_SEG:
        raise HTTPException(409, "Primero hay que simular (esa simulación no existe, ya se usó o pasó más de una hora): apretá «Simular».")
    b = bloqueos(CC._agregar_corriendo)
    if b or _estado["corriendo"]:
        raise HTTPException(409, "No se puede aplicar ahora: " + ("; ".join(b) if b else "ya hay una aplicación corriendo") + ".")
    with sesion() as db:
        lote = preparar_lote(db, j["result"]["plan"])
        total = conteo_lote(db, lote)["total"]
    _simulaciones.pop(str(payload["revision_id"]), None)
    if not total:
        raise HTTPException(409, "No hay nada para actualizar (el Sheet ya está al día).")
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


@router.get("/csv/{job_id}/{lista}")
def ep_csv(job_id: str, lista: str) -> Response:
    """CSV de una lista de la simulación: `plan` (filas que cambian), `solo_en_erp`, `importes_distintos`, `no_esta_en_erp`."""
    j = _simulaciones.get(job_id)
    if not j or j.get("status") != "done":
        raise HTTPException(404, "No hay una simulación terminada con ese id: simulá de nuevo.")
    r = j["result"]
    fuentes = {"plan": r["plan"], "solo_en_erp": (r.get("listas") or {}).get("solo_en_erp") or [], "importes_distintos": (r.get("listas") or {}).get("importes_distintos") or [], "no_esta_en_erp": r["no_esta_en_erp"]}
    if lista not in fuentes:
        raise HTTPException(404, "Lista inexistente.")
    filas = fuentes[lista]
    cols = list(dict.fromkeys(k for f in filas for k, v in f.items() if not isinstance(v, (dict, list))))
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(cols)
    for f in filas:
        w.writerow(["" if f.get(c) is None else (str(f[c]).replace(".", ",") if isinstance(f[c], float) else f[c]) for c in cols])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="cierre_erp_sheet_{lista}.csv"'})


# ───────────────────────── que se mantenga al día solo ─────────────────────────
def auto_activo() -> bool:
    return os.getenv("CIERRE_ERP_SHEET_AUTO", "0") == "1"


def mantener_al_dia(hoja_fn=None, db_factory=sesion, sincrono: bool = False, agregar_corriendo=None) -> dict:
    """Después de la corrida diaria: simula y aplica solo lo que cambió (sin pedir confirmación), con las mismas garantías (tandas, auditoría, exclusión mutua). Solo con CIERRE_ERP_SHEET_AUTO=1.
    No hace nada si hay otra herramienta pesada corriendo (lo anota y sale: la próxima corrida diaria lo retoma)."""
    if not auto_activo():
        return {"status": "apagada", "motivo": "CIERRE_ERP_SHEET_AUTO no está en 1"}
    agregar_corriendo = agregar_corriendo or CC._agregar_corriendo
    hoja_fn = hoja_fn or CC._hoja
    b = bloqueos(agregar_corriendo)
    if b or _estado["corriendo"]:
        return {"status": "bloqueada", "motivo": "; ".join(b) or "ya hay una aplicación corriendo"}
    with db_factory() as db:
        pendiente = lote_pendiente(db)
    if pendiente:
        return correr_lote(pendiente, hoja_fn, db_factory, sincrono=sincrono, agregar_corriendo=agregar_corriendo)
    hoja = hoja_fn()
    filas = leer_sheet(hoja)
    with db_factory() as db:
        res = simular(db, filas, ecom_existe=_ecom_seguro())
        lote = preparar_lote(db, res["plan"])
        total = conteo_lote(db, lote)["total"]
        db.commit()
    if not total:
        return {"status": "al_dia", "filas": 0}
    return correr_lote(lote, hoja_fn, db_factory, sincrono=sincrono, agregar_corriendo=agregar_corriendo)


def mantener_al_dia_en_segundo_plano() -> None:
    """Para enganchar al final de la corrida diaria (`POST /cierres/ecom`): nunca rompe ni demora esa respuesta."""
    if not auto_activo():
        return

    def hilo():
        try:
            mantener_al_dia(sincrono=True)
        except Exception as e:  # noqa: BLE001
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    threading.Thread(target=hilo, name="cierre-erp-sheet-auto", daemon=True).start()
