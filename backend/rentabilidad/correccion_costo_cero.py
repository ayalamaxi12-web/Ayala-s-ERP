"""Corrección de las órdenes con costo 0 (probable SKU madre) en el ERP (`venta_ecom`) y en el Sheet «Historial Automatizaciones».

Por qué entran con costo 0: la ingesta (`ingesta_ecom_api._fila_desde_orden`) toma el costo de `Variant.cost × cantidad` DE LA VARIANTE QUE TRAE LA LÍNEA de la orden y NO consulta el catálogo de costos
(`costos_ecom.CatalogoCostos`). Si la línea viene con el SKU madre (o sin SKU) la variante no trae costo → total 0 → incidencia `COSTO_NO_RESUELTO` y la orden se guarda SIN calcular (neto, rentabilidad y
% en blanco). El catálogo sí sabe resolver madre → variantes; este módulo lo usa para corregir lo ya guardado.

REGLA (la única que se aplica sola): SKU madre cuyas variantes (todas) tienen el MISMO costo > 0 en el catálogo de Ecom → ese costo × unidades. Todo lo demás (variantes con costos distintos o sin costo,
SKU vacío que no se resuelve con certeza, varias líneas, SKU que no existe) queda en «revisar a mano» con el motivo. No se inventan costos ni se promedia.

Dos pasos: `simular` (no escribe nada) y `aplicar` (solo con confirmación; por tandas, con estado y auditoría en `correccion_costo_cero`, reanudable y deteniéndose cuando se pide).
Solo escribe en el ERP y en las columnas del Sheet que dependen del costo (por «Numero Orden», sin tocar encabezados ni mover columnas). NO escribe en Ecom, Mercado Libre ni Mercado Pago.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from .calculators import LineaEcomInput, RentabilidadEcomCalculator
from .costos_ecom import CatalogoCostos
from .db import sesion
from .export_ventas_ecom import _fila
from .models import CorreccionCostoCero, VentaEcom
from .rechequeo_ecom import norm_orden

# Columnas del Sheet que dependen del costo (se rellenan al recalcular; las demás no se tocan).
COLUMNAS_DEPENDIENTES = ("Costo Sin Iva", "imp ch", "IIBB", "Costo por Operacion Ecom", "Neto", "Costo Total", "Rentabilidad", "Rentabilidad USD", "Facturacion USD", "% Rentabilidad",
                         "Comision Venta SIN IVA", "Costo Envio SIN IVA", "IVA de cargos recuperable", "Criterio de cargos")
CAMPOS_ERP = ("costo_sin_iva", "imp_cheque", "iibb", "neto", "costo_total", "rentabilidad", "rentabilidad_usd", "facturacion_usd", "pct_rentabilidad")
TANDA_DEFECTO, PAUSA_ENTRE_TANDAS_SEG = 25, 2.0
MIN_VENTAS_PARA_RESOLVER_POR_PUBLICACION = 2
VIGENCIA_SIMULACION_SEG = 3600
MAX_FILAS_TABLA = 400

router = APIRouter(prefix="/correccion-costo-cero", tags=["correccion-costo-cero"])
_lock = threading.Lock()
_estado: dict = {"corriendo": False, "lote": None, "log": [], "error": None, "termino": None, "frenando": False}
_parar = threading.Event()
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}


# ───────────────────────── plan (puro, sin red ni base) ─────────────────────────
def _num(v) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None


def clasificar_sku(sku: str, cat: CatalogoCostos) -> dict:
    """Qué pasa con un SKU en el catálogo: costo único (con las variantes si las tiene) o por qué no se puede resolver."""
    s = (sku or "").strip()
    if not s:
        return {"caso": "vacio", "costo": None, "variantes": [], "motivo": "SKU vacío"}
    hijas = cat.variantes_de(s)
    variantes = [{"sku": h, "costo_usd": float(c) if c is not None else None} for h, c in hijas]
    if hijas:
        costos = [c for _, c in hijas]
        propio = cat.costo(s)
        if propio is not None:
            costos.append(propio)
        if any(c is None or c <= 0 for c in costos):
            sin = [h for h, c in hijas if c is None or c <= 0]
            return {"caso": "madre_variantes_sin_costo", "costo": None, "variantes": variantes, "motivo": f"SKU madre con variantes sin costo cargado en Ecom ({', '.join(sin[:6])})"}
        if len(set(costos)) > 1:
            return {"caso": "madre_variantes_distintas", "costo": None, "variantes": variantes, "motivo": "SKU madre cuyas variantes tienen costos distintos (USD " + ", ".join(str(x) for x in sorted(set(costos))) + ")"}
        return {"caso": "madre_variantes_iguales", "costo": costos[0], "variantes": variantes, "motivo": f"SKU madre con {len(hijas)} variantes, todas al mismo costo"}
    est = cat.estado_costo(s)
    if est == "ok":
        return {"caso": "catalogo_unico", "costo": cat.costo(s), "variantes": [], "motivo": "costo único en el catálogo de Ecom (SKU simple o madre con variantes de igual costo)"}
    if est == "ambiguo":
        return {"caso": "madre_variantes_distintas", "costo": None, "variantes": [{"sku": s, "costo_usd": float(c)} for c in cat.ambiguos[s]],
                "motivo": "SKU madre cuyas variantes tienen costos distintos (USD " + ", ".join(str(x) for x in cat.ambiguos[s]) + ")"}
    if est == "sin_costo":
        return {"caso": "sin_costo_en_ecom", "costo": None, "variantes": [], "motivo": "el SKU está en Ecom pero sin costo cargado (costo 0): cargalo en Ecom"}
    return {"caso": "no_existe", "costo": None, "variantes": [], "motivo": "el SKU no figura en el catálogo de costos de Ecom (pack, kit, SKU nuevo o mal cargado)"}


def sku_por_publicacion(ventas: list) -> dict:
    """{item_ml: {sku: cantidad de ventas}} de las ventas YA guardadas que traen SKU (la relación publicación → SKU que ya tiene el ERP)."""
    out: dict = {}
    for v in ventas:
        s = [x.strip() for x in (v.skus_vendidos or "").split(",") if x.strip()]
        if v.item_ml and len(set(s)) == 1:
            out.setdefault(v.item_ml, {})
            out[v.item_ml][s[0]] = out[v.item_ml].get(s[0], 0) + 1
    return out


def planear_orden(v, cat: CatalogoCostos, por_pub: dict, mapeo: dict | None = None, lineas: list | None = None, manual: dict | None = None) -> dict:
    """Plan de UNA venta con costo 0. `accion`: «corregir» (regla segura) o «a_mano» (con el motivo). `mapeo` = {item_ml: sku} cargado a mano: tiene PRIORIDAD sobre las demás reglas."""
    skus = [x.strip() for x in (v.skus_vendidos or "").split(",") if x.strip()]
    distintos = list(dict.fromkeys(skus))
    base = {"numero_orden": v.numero_orden, "venta_id": v.id, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "canal": v.canal_de_venta,
            "cuenta": v.usuario_integracion, "sku_original": v.skus_vendidos or "", "item_ml": v.item_ml, "unidades": v.unidades, "periodo": v.periodo,
            "facturacion": float(v.precio_final or 0), "rentabilidad_vieja": float(v.rentabilidad) if v.rentabilidad is not None else None,
            "excluido": bool(v.excluido), "permalink": v.permalink_ml, "usuario": v.usuario_integracion}
    if manual and norm_orden(v.numero_orden) in manual:                  # costo cargado a mano por orden (total en USD): prioridad sobre toda otra regla
        costo_m, nota_m = manual[norm_orden(v.numero_orden)]
        return {**base, "categoria": "c_costo_manual", "accion": "corregir", "motivo": f"costo manual de la orden: USD {costo_m:.2f}" + (f" ({nota_m})" if nota_m else ""), "regla": "costo_manual_orden",
                "sku_resuelto": v.skus_vendidos or "", "fuente_sku": "costo manual por orden", "variantes": [], "costo_unitario_usd": None, "costo_nuevo": float(costo_m), "costo_manual": True}
    fuente = None
    unidades = v.unidades
    item_ml = v.item_ml
    if lineas and (not unidades or unidades < 1):                     # cantidad leída de Ecom (solo lectura): la ingesta no la guardó
        claves = {(l["item_ml"], l["sku"]) for l in lineas}
        if len(claves) > 1:
            return _planear_carrito(v, base, cat, mapeo or {}, lineas)
        unidades = sum(l["cantidad"] for l in lineas) or None
        item_ml = item_ml or lineas[0]["item_ml"]
        base = {**base, "unidades": unidades, "unidades_de_ecom": bool(unidades), "item_ml": item_ml}
    sku_mapeado = (mapeo or {}).get(item_ml or "")
    if sku_mapeado and len(distintos) <= 1:
        distintos, fuente = [sku_mapeado], f"mapeo manual: publicación {v.item_ml} → {sku_mapeado}"
    if not distintos:
        info = por_pub.get(item_ml or "", {}) if item_ml else {}
        if len(info) == 1 and sum(info.values()) >= MIN_VENTAS_PARA_RESOLVER_POR_PUBLICACION:
            sku, n = next(iter(info.items()))
            distintos, fuente = [sku], f"publicación {item_ml}: {n} ventas guardadas, todas con el SKU {sku}"
        else:
            motivo = ("SKU vacío y la publicación no tiene ventas guardadas con SKU" if not item_ml or not info else
                      "SKU vacío y la publicación ya se vendió con SKU distintos o con muy pocas ventas (" + ", ".join(f"{s}×{n}" for s, n in info.items()) + ")")
            return {**base, "categoria": "b_sku_vacio", "accion": "a_mano", "motivo": motivo + ": no se resolvió con certeza", "variantes": []}
    if len(distintos) > 1:
        return {**base, "categoria": "c_otro", "accion": "a_mano", "motivo": f"varias líneas o SKU ({', '.join(distintos[:5])}): no está guardada la cantidad por línea", "variantes": []}
    sku = distintos[0]
    c = clasificar_sku(sku, cat)
    cat_letra = "a_madre_con_variantes" if c["caso"].startswith("madre_") or c["caso"] == "catalogo_unico" else "c_otro"
    if fuente:
        cat_letra = "b_sku_vacio"
    if sku_mapeado and c["costo"] is None:
        c = {**c, "motivo": f"mapeo manual {item_ml} → {sku}: {c['motivo']} (no se corrige nada)"}
    if c["costo"] is None:
        return {**base, "categoria": cat_letra, "accion": "a_mano", "motivo": c["motivo"], "sku_resuelto": sku, "fuente_sku": fuente, "variantes": c["variantes"]}
    if not unidades or unidades < 1:
        return {**base, "categoria": cat_letra, "accion": "a_mano", "motivo": "no está guardada la cantidad de unidades de la orden", "sku_resuelto": sku, "fuente_sku": fuente, "variantes": c["variantes"]}
    return {**base, "categoria": cat_letra, "accion": "corregir", "motivo": ("mapeo manual de la publicación: " + c["motivo"]) if sku_mapeado else c["motivo"], "regla": "mapeo_publicacion" if sku_mapeado else c["caso"], "sku_resuelto": sku, "fuente_sku": fuente, "variantes": c["variantes"],
            "costo_unitario_usd": float(c["costo"]), "costo_nuevo": float(c["costo"] * unidades)}


def _planear_carrito(v, base: dict, cat: CatalogoCostos, mapeo: dict, lineas: list) -> dict:
    """Orden con VARIOS productos (líneas de Ecom con distinta publicación / SKU): solo se corrige si CADA línea se resuelve con certeza (SKU de la línea o mapeo de su publicación) y tiene costo único en el
    catálogo; el costo es la suma de costo × cantidad de cada línea. Si alguna no se resuelve queda «a mano» y se listan las líneas (publicación, SKU, cantidad) para mapear la que falta."""
    detalle, total, falta = [], Decimal(0), []
    for l in lineas:
        sku = l["sku"] or mapeo.get(l["item_ml"] or "")
        d = {"item_ml": l["item_ml"], "sku": sku, "cantidad": l["cantidad"], "fuente": "SKU de la línea en Ecom" if l["sku"] else ("mapeo manual de la publicación" if sku else None)}
        if not sku:
            falta.append(f"{l['item_ml'] or 'sin publicación'} ×{l['cantidad']}: sin SKU ni mapeo")
        else:
            c = clasificar_sku(sku, cat)
            if c["costo"] is None or l["cantidad"] < 1:
                falta.append(f"{sku} ×{l['cantidad']}: {c['motivo'] if c['costo'] is None else 'sin cantidad'}")
            else:
                d["costo_unitario_usd"] = float(c["costo"])
                total += c["costo"] * l["cantidad"]
        detalle.append(d)
    unidades = sum(l["cantidad"] for l in lineas)
    base = {**base, "unidades": unidades, "unidades_de_ecom": True, "lineas": detalle, "categoria": "c_otro"}
    if falta:
        return {**base, "accion": "a_mano", "motivo": "carrito con varios productos, no se resuelve con certeza: " + "; ".join(falta), "variantes": []}
    return {**base, "accion": "corregir", "motivo": f"carrito de {len(lineas)} líneas: costo de cada línea × su cantidad", "regla": "carrito_por_linea", "sku_resuelto": ", ".join(d["sku"] for d in detalle),
            "fuente_sku": "; ".join(f"{d['item_ml']}→{d['sku']}" for d in detalle), "variantes": [], "costo_unitario_usd": None, "costo_nuevo": float(total)}


def calcular_nuevo(db: Session, v, costo_nuevo: Decimal, costo_operacion: Decimal | None = None) -> dict:
    """Lo que daría el motor con ese costo (misma cuenta que `persistencia.recalcular_venta_ecom`), SIN tocar la venta."""
    r = RentabilidadEcomCalculator(db).calcular(LineaEcomInput(
        numero_orden=v.numero_orden, costo_sin_iva=costo_nuevo, comision_venta=v.comision_venta, costo_envio=v.costo_envio, precio_sin_iva=v.precio_sin_iva, precio_final=v.precio_final,
        tc=v.tc, fecha=v.fecha_creacion_venta, cargos_sin_iva=v.cargos_sin_iva, canal=v.canal_de_venta, usuario=v.usuario_integracion))
    return {"neto": r.neto, "rentabilidad": r.rentabilidad, "pct": r.pct_rentabilidad}


# ───────────────────────── Sheet (solo lectura) ─────────────────────────
def leer_sheet(hoja) -> dict:
    """{orden: [{fila, costo, rentabilidad, neto, sku, fecha}]} de las filas del Sheet (solo lectura). Texto como se ve; números sin formato."""
    cab = hoja.encabezados
    ws = hoja.ws

    def col(nombre, crudo):
        if nombre not in cab:
            return []
        i = cab.index(nombre) + 1
        if not crudo:
            return ws.col_values(i)
        try:
            return ws.col_values(i, value_render_option="UNFORMATTED_VALUE")
        except TypeError:
            return ws.col_values(i)
    cols = {"orden": col("Numero Orden", False), "costo": col("Costo Sin Iva", True), "rent": col("Rentabilidad", True), "neto": col("Neto", True), "sku": col("Sku's Vendidos", False),
            "fecha": col("FechaCreacionVenta", False)}
    n = max((len(c) for c in cols.values()), default=0)
    g = lambda k, i: cols[k][i] if i < len(cols[k]) else ""  # noqa: E731
    out: dict = {}
    for i in range(1, n):
        o = norm_orden(g("orden", i))
        if not o:
            continue
        out.setdefault(o, []).append({"fila": i + 1, "costo": _num(g("costo", i)), "rentabilidad": _num(g("rent", i)), "neto": _num(g("neto", i)), "sku": str(g("sku", i)).strip(), "fecha": str(g("fecha", i)).strip()})
    return out


# ───────────────────────── simulación ─────────────────────────
def simular(db: Session, cat: CatalogoCostos, filas_sheet: dict | None, costo_operacion: Decimal | None = None, lineas_ecom: dict | None = None) -> dict:
    """Arma el plan completo (ERP + Sheet) SIN escribir nada. `filas_sheet=None` = no se pudo leer el Sheet (se informa)."""
    todas = db.query(VentaEcom).all()
    por_orden: dict = {}
    for v in todas:
        por_orden.setdefault(v.numero_orden.strip(), []).append(v)
    from . import costo_cero_publicaciones as CP
    mapeo = CP.cargar_mapeo(db)
    por_pub = sku_por_publicacion([v for v in todas if (v.costo_sin_iva or 0) > 0])
    ya = {r.numero_orden for r in db.query(CorreccionCostoCero).filter(CorreccionCostoCero.estado == "completa").all()}
    cero = [v for v in todas if (v.costo_sin_iva or 0) == 0 and not v.excluido and v.numero_orden not in ya]
    excluidas = sum(1 for v in todas if (v.costo_sin_iva or 0) == 0 and v.excluido)
    manual = {norm_orden(k): x for k, x in CP.cargar_costo_manual(db).items()}
    plan = [planear_orden(v, cat, por_pub, mapeo, (lineas_ecom or {}).get(v.numero_orden), manual) for v in sorted(cero, key=lambda x: (x.fecha_creacion_venta or date.min, x.numero_orden))]
    vistas = {p["numero_orden"] for p in plan}
    en_sheet = filas_sheet or {}
    for p in plan:
        v = next(x for x in por_orden[p["numero_orden"]] if x.id == p["venta_id"])
        filas = en_sheet.get(p["numero_orden"], [])
        p["en_sheet"] = bool(filas)
        p["sheet_filas"] = [f["fila"] for f in filas]
        p["sheet_rentabilidad_actual"] = next((float(f["rentabilidad"]) for f in filas if f["rentabilidad"] is not None), None)
        if p["accion"] == "corregir":
            nuevo = calcular_nuevo(db, v, Decimal(str(p["costo_nuevo"])), costo_operacion)
            p["costo_viejo"] = float(v.costo_sin_iva or 0)
            p["neto_nuevo"], p["rentabilidad_nueva"], p["pct_nuevo"] = float(nuevo["neto"]), float(nuevo["rentabilidad"]), float(nuevo["pct"])
            vieja = p["rentabilidad_vieja"] if p["rentabilidad_vieja"] is not None else p["sheet_rentabilidad_actual"]
            p["rentabilidad_vieja_usada"] = vieja
            p["impacto_rentabilidad"] = round(p["rentabilidad_nueva"] - (vieja or 0), 2)
    sin_cantidad = [{"numero_orden": p["numero_orden"], "fecha": p["fecha"], "canal": p["canal"], "item_ml": p["item_ml"], "sku_original": p["sku_original"], "facturacion": p["facturacion"], "motivo": p["motivo"]}
                    for p in plan if not p.get("unidades")]
    # Solo en el Sheet: filas con costo 0 cuya orden no está en la lista del ERP
    solo_sheet = []
    if filas_sheet:
        for o, filas in filas_sheet.items():
            if o in vistas or o in ya or not all((f["costo"] or 0) == 0 for f in filas):
                continue
            ventas = por_orden.get(o)
            if not ventas:
                solo_sheet.append({"numero_orden": o, "accion": "a_mano", "categoria": "c_otro", "motivo": "la orden está en el Sheet con costo 0 pero no existe en el ERP", "sku_original": filas[0]["sku"], "fecha": filas[0]["fecha"],
                                   "canal": None, "cuenta": None, "variantes": [], "facturacion": None, "sheet_filas": [f["fila"] for f in filas], "en_sheet": True})
            elif all((x.costo_sin_iva or 0) > 0 and x.neto is not None for x in ventas) and not any(x.excluido for x in ventas):
                v = ventas[0]
                solo_sheet.append({"numero_orden": o, "venta_id": v.id, "accion": "corregir_sheet", "categoria": "a_madre_con_variantes", "regla": "erp_ya_corregido", "motivo": "el ERP ya tiene costo; el Sheet quedó con costo 0: se copia lo del ERP",
                                   "sku_original": v.skus_vendidos, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "canal": v.canal_de_venta, "cuenta": v.usuario_integracion,
                                   "variantes": [], "facturacion": float(v.precio_final or 0), "costo_viejo": 0.0, "costo_nuevo": float(v.costo_sin_iva), "rentabilidad_nueva": float(v.rentabilidad or 0),
                                   "rentabilidad_vieja": None, "sheet_filas": [f["fila"] for f in filas], "en_sheet": True,
                                   "sheet_rentabilidad_actual": next((float(f["rentabilidad"]) for f in filas if f["rentabilidad"] is not None), None)})
    plan += solo_sheet
    corregir = [p for p in plan if p["accion"] in ("corregir", "corregir_sheet")]
    a_mano = [p for p in plan if p["accion"] == "a_mano"]
    erp = [p for p in corregir if p["accion"] == "corregir"]
    meses: dict = {}
    periodos: dict = {}
    for p in erp:
        m = (p["fecha"] or "sin fecha")[:7]
        meses[m] = round(meses.get(m, 0) + p["impacto_rentabilidad"], 2)
        periodos[p["periodo"] or "sin periodo"] = round(periodos.get(p["periodo"] or "sin periodo", 0) + p["impacto_rentabilidad"], 2)
    motivos: dict = {}
    for p in a_mano:
        motivos[p["motivo"][:70]] = motivos.get(p["motivo"][:70], 0) + 1
    res = {"generado": datetime.now(timezone.utc).isoformat(), "sheet_leido": filas_sheet is not None,
           "resumen": {"con_costo_cero_en_erp": len(cero), "excluidas_no_se_tocan": excluidas, "se_corrigen": len(erp), "se_copia_al_sheet_solo": len(corregir) - len(erp), "quedan_a_mano": len(a_mano),
                       "impacto_total_rentabilidad": round(sum(p["impacto_rentabilidad"] for p in erp), 2), "impacto_por_mes": dict(sorted(meses.items())), "impacto_por_periodo": dict(sorted(periodos.items())),
                       "a_mano_por_motivo": dict(sorted(motivos.items(), key=lambda x: -x[1])[:15]),
                       "por_categoria": {c: sum(1 for p in plan if p["categoria"] == c) for c in sorted({p["categoria"] for p in plan})}},
           "corregir": corregir, "a_mano": a_mano, "sin_cantidad_guardada": sin_cantidad,
           "solo_en_el_sheet": [{"numero_orden": p["numero_orden"], "fecha": p["fecha"], "sku": p["sku_original"], "filas_del_sheet": p["sheet_filas"]} for p in solo_sheet if p["accion"] == "a_mano"],
           "mapeo_cargado": len(mapeo),
           "por_publicacion": CP.agrupar_por_publicacion([p for p in a_mano if p.get("venta_id")], CP.previos_por_publicacion(todas), cat, mapeo)}
    res["resumen"]["publicaciones_a_mano"] = len(res["por_publicacion"])
    res["informe"] = informe(res)
    return res


def informe(res: dict) -> str:
    """Texto plano para copiar (la pantalla lo muestra en un cuadro con botón «Copiar»)."""
    r = res["resumen"]
    L = ["CORRECCIÓN DE ÓRDENES CON COSTO 0 (probable SKU madre) — SIMULACIÓN, no se escribió nada",
         f"Con costo 0 en el ERP (cobradas): {r['con_costo_cero_en_erp']} · se corrigen: {r['se_corrigen']} · solo se copia al Sheet: {r['se_copia_al_sheet_solo']} · quedan a mano: {r['quedan_a_mano']} · excluidas (no se tocan): {r['excluidas_no_se_tocan']}",
         f"Impacto total en la rentabilidad: {r['impacto_total_rentabilidad']:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")]
    for m, x in r["impacto_por_mes"].items():
        L.append(f"  {m}: " + f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."))
    if not res["sheet_leido"]:
        L.append("(No se pudo leer el Sheet: la simulación es solo del ERP.)")
    L += ["", "SE CORRIGEN (orden · fecha · SKU · regla · costo 0 → nuevo USD · rentabilidad vieja → nueva):"]
    for p in res["corregir"][:MAX_FILAS_TABLA]:
        L.append(f"{p['numero_orden']} · {p['fecha']} · {p.get('sku_resuelto') or p['sku_original']} · {p.get('regla')} · 0 → {p['costo_nuevo']:.2f} · {p.get('rentabilidad_vieja_usada') or p.get('rentabilidad_vieja')} → {p['rentabilidad_nueva']:.2f}")
    L += ["", "REVISAR A MANO (orden · fecha · canal · SKU · motivo):"]
    for p in res["a_mano"][:MAX_FILAS_TABLA]:
        vs = (" · variantes: " + ", ".join(f"{x['sku']}={x['costo_usd']}" for x in p["variantes"][:6])) if p.get("variantes") else ""
        L.append(f"{p['numero_orden']} · {p['fecha']} · {p.get('canal')} · {p['sku_original'] or '(sin SKU)'} · {p['motivo']}{vs}")
    L += ["", f"POR PUBLICACIÓN ({len(res.get('por_publicacion', []))} publicaciones; ID · título aprox. · órdenes · fechas · cuenta · importe con IVA · SKUs previos (órdenes, costo USD) · mapeo):"]
    for g in res.get("por_publicacion", []):
        pv = "; ".join(f"{x['sku']} ({x['ordenes']} ord., USD {x['costo_usd']})" for x in g["skus_previos"]) or "sin ventas previas con SKU"
        L.append(f"{g['item_ml']} · {g['titulo_aprox'] or '(sin título)'} · {g['cantidad_ordenes']} · {g['fecha_desde']}→{g['fecha_hasta']} · {'/'.join(g['cuentas'])} · {g['importe_iva']:,.2f} · {pv} · mapeo: {g['mapeo_actual'] or '—'}")
    L += ["", f"SIN CANTIDAD GUARDADA ({len(res.get('sin_cantidad_guardada', []))}) — no se tocan:"]
    L += [f"{x['numero_orden']} · {x['fecha']} · {x['canal']} · {x['item_ml'] or '(sin publicación)'} · {x['motivo']}" for x in res.get("sin_cantidad_guardada", [])[:MAX_FILAS_TABLA]]
    L += ["", f"EN EL SHEET Y NO EN EL ERP ({len(res.get('solo_en_el_sheet', []))}) — no se tocan:"]
    L += [f"{x['numero_orden']} · {x['fecha']} · {x['sku'] or '(sin SKU)'} · filas del Sheet {x['filas_del_sheet']}" for x in res.get("solo_en_el_sheet", [])[:MAX_FILAS_TABLA]]
    return "\n".join(L)


# ───────────────────────── exclusión con otras tareas pesadas ─────────────────────────
# Herramientas que escriben el historial (ERP + Sheet): para las demás tareas pesadas son una sola «escritura del historial». (módulo, etiqueta en el mensaje de bloqueo)
_HERMANAS = (("fravega_sync_sheet", "la sincronización de las filas de Frávega con el Sheet"), ("correccion_costo_envio_flex", "la corrección de Costo Envio Flex"), ("correccion_iva_cargos", "la reexpresión de IVA de cargos"), ("cierre_erp_sheet", "el cierre ERP vs Sheet"), ("correccion_cargos_fravega", "la corrección de cargos de Frávega"))


def _hermanas_corriendo() -> list[str]:
    out = []
    for modulo, etiqueta in _HERMANAS:
        try:
            m = __import__(f"rentabilidad.{modulo}", fromlist=["corriendo"])
            if m.corriendo():
                out.append(etiqueta)
        except Exception:  # noqa: BLE001
            pass
    return out


def _flex_corriendo() -> bool:
    return bool(_hermanas_corriendo())


def corriendo() -> bool:
    """Esta herramienta O cualquiera de las hermanas (Costo Envio Flex, reexpresión de IVA de cargos): todas escriben en el Sheet y en `venta_ecom`."""
    return bool(_estado["corriendo"]) or _flex_corriendo()


def bloqueos(agregar_corriendo=lambda: False) -> list[str]:
    """Por qué NO se puede correr ahora (comparten cuota de MP y escrituras al Sheet). Vacía = se puede."""
    out = []
    try:
        import mp_acreditacion as MA
        if MA._estado.get("corriendo"):
            out.append("hay una acreditación de MP corriendo")
    except Exception:  # noqa: BLE001
        pass
    try:
        import ml_censo_envio
        if ml_censo_envio.corriendo():
            out.append("está corriendo el censo por tipo logístico")
    except Exception:  # noqa: BLE001
        pass
    if agregar_corriendo():
        out.append("hay un «Agregar» del rechequeo corriendo")
    out += [f"está corriendo {e}" for e in _hermanas_corriendo()]
    return out


# ───────────────────────── aplicación (por tandas, con estado y auditoría) ─────────────────────────
def _ahora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def preparar_lote(db: Session, plan: list[dict]) -> str:
    """Guarda el plan como filas `pendiente` (estado persistido). Una orden ya `completa` en otro lote no se vuelve a incluir."""
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    hechas = {r.numero_orden for r in db.query(CorreccionCostoCero).filter(CorreccionCostoCero.estado == "completa").all()}
    for p in plan:
        if p["accion"] not in ("corregir", "corregir_sheet") or p["numero_orden"] in hechas:
            continue
        db.add(CorreccionCostoCero(lote=lote, numero_orden=p["numero_orden"], estado="pendiente", regla=p.get("regla") or "", costo_viejo=Decimal(str(p.get("costo_viejo") or 0)),
                                   costo_nuevo=Decimal(str(p["costo_nuevo"])), rentabilidad_vieja=_num(p.get("rentabilidad_vieja_usada") or p.get("rentabilidad_vieja")),
                                   rentabilidad_nueva=_num(p.get("rentabilidad_nueva")), detalle={k: p.get(k) for k in ("venta_id", "sku_original", "sku_resuelto", "fuente_sku", "variantes", "unidades", "unidades_de_ecom", "lineas", "costo_unitario_usd", "accion", "sheet_filas")},
                                   creado=_ahora(), actualizado=_ahora()))
    db.flush()
    return lote


def conteo_lote(db: Session, lote: str) -> dict:
    out: dict = {}
    for r in db.query(CorreccionCostoCero).filter(CorreccionCostoCero.lote == lote).all():
        out[r.estado] = out.get(r.estado, 0) + 1
    out["total"] = sum(out.values())
    return out


def lote_pendiente(db: Session) -> str | None:
    r = db.query(CorreccionCostoCero).filter(CorreccionCostoCero.estado.in_(("pendiente", "erp_ok"))).order_by(CorreccionCostoCero.creado.desc()).first()
    return r.lote if r else None


def _valores_sheet(v: VentaEcom, costo_operacion: Decimal | None, titulos: list[str]) -> dict:
    f = _fila(v, costo_operacion)
    return {t: ("" if f.get(t) is None else f[t]) for t in COLUMNAS_DEPENDIENTES if t in titulos}


def _escribir_sheet(hoja, items: list[tuple[int, str, dict]]) -> dict:
    """items: (fila, orden, {columna: valor}). Verifica que la fila siga siendo esa orden, guarda los valores anteriores y escribe SOLO esas celdas (por título, en tramos contiguos).
    Devuelve {orden: {"estado", "viejos"}}."""
    from gspread.utils import rowcol_to_a1
    cab = hoja.encabezados
    k = cab.index("Numero Orden")
    ws = hoja.ws
    out: dict = {}
    if not items:
        return out
    rangos = [f"{rowcol_to_a1(f, 1)}:{rowcol_to_a1(f, len(cab))}" for f, _, _ in items]
    try:
        leidas = ws.batch_get(rangos, value_render_option="UNFORMATTED_VALUE")
    except TypeError:
        leidas = ws.batch_get(rangos)
    datos = []
    for (fila, orden, vals), leida in zip(items, leidas):
        row = (leida[0] if leida else []) + [""] * len(cab)
        clave = norm_orden(row[k])
        if clave != orden:
            out[orden] = {"estado": "fila_corrida", "viejos": {}}
            continue
        viejos = {t: row[cab.index(t)] for t in vals}
        out.setdefault(orden, {"estado": "escrita", "viejos": {}})["viejos"][str(fila)] = viejos
        cols = sorted(cab.index(t) for t in vals)
        i = 0
        while i < len(cols):                                    # tramos contiguos de columnas → un rango por tramo
            j = i
            while j + 1 < len(cols) and cols[j + 1] == cols[j] + 1:
                j += 1
            datos.append({"range": f"{rowcol_to_a1(fila, cols[i] + 1)}:{rowcol_to_a1(fila, cols[j] + 1)}", "values": [[vals[cab[c]] for c in range(cols[i], cols[j] + 1)]]})
            i = j + 1
    for i in range(0, len(datos), 100):
        ws.batch_update(datos[i:i + 100], value_input_option="USER_ENTERED")
    return out


def aplicar_tanda(db_factory, hoja, lote: str, n: int, costo_operacion_fn, parar=lambda: False, avance=lambda *a: None) -> dict:
    """Procesa hasta `n` filas pendientes del lote: ERP (costo + `recalcular_venta_ecom`, commit) y después el Sheet (valores anteriores guardados). Reanudable: lo `completa` no se vuelve a tocar."""
    from .persistencia import recalcular_venta_ecom
    hechas = 0
    pend_sheet: list[tuple[int, str, dict, str]] = []     # (fila, orden, valores, id de la corrección)
    with db_factory() as db:
        filas = db.query(CorreccionCostoCero).filter(CorreccionCostoCero.lote == lote, CorreccionCostoCero.estado.in_(("pendiente", "erp_ok"))).order_by(CorreccionCostoCero.numero_orden).limit(n).all()
        cop = costo_operacion_fn(db)
        titulos = list(hoja.encabezados) if hoja is not None else []
        for c in filas:
            if parar():
                break
            det = c.detalle or {}
            try:
                v = db.get(VentaEcom, det.get("venta_id"))
                if v is None:
                    c.estado, c.error = "omitida", "la venta ya no existe en el ERP"
                    continue
                if c.estado == "pendiente" and det.get("accion") != "corregir_sheet":
                    if (v.costo_sin_iva or 0) != 0:
                        c.estado, c.error = "omitida", "la orden ya tiene costo (no se vuelve a tocar)"
                        continue
                    c.valores_erp_viejos = {k: (str(getattr(v, k)) if getattr(v, k) is not None else None) for k in CAMPOS_ERP}
                    c.neto_viejo = v.neto
                    v.costo_sin_iva = c.costo_nuevo
                    if det.get("unidades_de_ecom") and not v.unidades and det.get("unidades"):         # cantidad leída de Ecom: se guarda en el ERP (valor anterior en la auditoría)
                        c.valores_erp_viejos["unidades"] = None
                        v.unidades = int(det["unidades"])
                    recalcular_venta_ecom(db, v)
                    c.neto_nuevo, c.rentabilidad_nueva = v.neto, v.rentabilidad
                c.estado, c.actualizado = "erp_ok", _ahora()
                db.commit()
                filas_sheet = hoja.filas_por_numero.get(norm_orden(c.numero_orden), []) if hoja is not None else []
                if hoja is None or not filas_sheet:
                    c.sheet_estado, c.estado = ("sin_sheet" if hoja is None else "no_esta_en_el_sheet"), "completa"
                else:
                    vals = _valores_sheet(v, cop, titulos)
                    if not vals:
                        c.sheet_estado, c.estado = "sin_columnas", "completa"
                    else:
                        pend_sheet.extend((fila, c.numero_orden, vals, c.id) for fila in filas_sheet)
                hechas += 1
                avance(hechas)
            except Exception as e:  # noqa: BLE001
                db.rollback()
                c = db.get(CorreccionCostoCero, c.id)
                c.estado, c.error = "error", f"{type(e).__name__}: {str(e)[:200]}"
                db.commit()
        db.commit()
        if pend_sheet:
            try:
                res = _escribir_sheet(hoja, [(f, o, v) for f, o, v, _ in pend_sheet])
            except Exception as e:  # noqa: BLE001 -- el ERP ya está corregido: queda `erp_ok` y se reintenta el Sheet al reanudar
                res = {}
                for _, o, _, cid in pend_sheet:
                    x = db.get(CorreccionCostoCero, cid)
                    x.error = f"Sheet: {type(e).__name__}: {str(e)[:150]}"
                db.commit()
            for _, o, _, cid in pend_sheet:
                x = db.get(CorreccionCostoCero, cid)
                if o in res:
                    x.sheet_estado = res[o]["estado"]
                    x.valores_sheet_viejos = res[o]["viejos"]
                    if res[o]["estado"] == "escrita":
                        x.estado, x.error = "completa", None
                    else:
                        x.estado, x.error = "error", "Sheet: la fila ya no es esa orden (columnas o filas corridas): no se escribió; el ERP sí quedó corregido"
                x.actualizado = _ahora()
            db.commit()
    return {"procesadas": hechas}


def correr_lote(lote: str, hoja_fn, db_factory=sesion, costo_operacion_fn=None, n: int = TANDA_DEFECTO, pausa: float = PAUSA_ENTRE_TANDAS_SEG, sincrono: bool = False,
                agregar_corriendo=lambda: False) -> dict:
    """Corre las tandas del lote hasta terminar o hasta que se frene. Una sola a la vez; no arranca si hay una acreditación, un «Agregar» o el censo corriendo."""
    from .rechequeo_ecom import costo_operacion_vigente
    costo_operacion_fn = costo_operacion_fn or costo_operacion_vigente
    with _lock:
        if _estado["corriendo"]:
            return {"status": "ya_corriendo", **estado()}
        b = bloqueos(agregar_corriendo)
        if b:
            return {"status": "bloqueada", "motivo": "No se puede aplicar ahora: " + "; ".join(b) + ". Comparten cuota y escrituras al Sheet: esperá a que terminen.", **estado()}
        _parar.clear()
        _estado["corriendo"], _estado["lote"], _estado["log"], _estado["error"], _estado["termino"], _estado["frenando"] = True, lote, ["Inicio de la aplicación."], None, None, False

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
                hoja = hoja_fn()          # se vuelve a leer (filas por orden): si el Sheet cambió, no se escribe en una fila corrida
        except Exception as e:  # noqa: BLE001
            _estado["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            _estado["log"].append("Error: " + _estado["error"])
        finally:
            _estado["corriendo"], _estado["frenando"] = False, False
    if sincrono:
        hilo()
    else:
        threading.Thread(target=hilo, name="correccion-costo-cero", daemon=True).start()
    return {"status": "started", **estado()}


def frenar() -> dict:
    if not _estado["corriendo"]:
        return {"status": "no_corre", **estado()}
    _parar.set()
    _estado["frenando"] = True
    return {"status": "frenando", **estado()}


def estado(db_factory=sesion) -> dict:
    out = {"corriendo": _estado["corriendo"], "frenando": _estado["frenando"], "lote": _estado["lote"], "termino": _estado["termino"], "error": _estado["error"], "log": _estado["log"][-15:], "conteo": None, "reanudable": None}
    try:
        with db_factory() as db:
            lote = _estado["lote"] or lote_pendiente(db)
            if lote:
                out["conteo"] = conteo_lote(db, lote)
                out["lote"] = lote
                out["reanudable"] = lote_pendiente(db)
    except Exception as e:  # noqa: BLE001
        out["error"] = out["error"] or f"{type(e).__name__}: no se pudo leer el estado"
    return out


# ───────────────────────── endpoints ─────────────────────────
def _agregar_corriendo() -> bool:
    try:
        from . import api
        return any(r.get("status") == "running" and j.startswith("rechequeo_c_") for j, r in api._rechequeos.items())
    except Exception:  # noqa: BLE001
        return False


def _hoja():
    from . import gsheets
    from .rechequeo_ecom import HojaSheet
    return HojaSheet.detectar(gsheets.get_client())


def _job_simular(job_id: str) -> None:
    from .costos_ecom import obtener_catalogo
    from .rechequeo_ecom import costo_operacion_vigente
    j = _simulaciones[job_id]
    try:
        j["log"].append("Leyendo el catálogo de costos de Ecom (foto guardada; no se le pide nada a Ecom)...")
        cat = obtener_catalogo()
        filas_sheet = None
        try:
            j["log"].append("Leyendo el Sheet «Historial Automatizaciones» (solo lectura)...")
            filas_sheet = leer_sheet(_hoja())
        except Exception as e:  # noqa: BLE001
            j["log"].append(f"No se pudo leer el Sheet ({type(e).__name__}): la simulación es solo del ERP.")
        lineas = None
        try:
            with sesion() as db:
                pedidas = {v.numero_orden: v.fecha_creacion_venta for v in db.query(VentaEcom).all() if (v.costo_sin_iva or 0) == 0 and not v.excluido and not v.unidades and v.fecha_creacion_venta}
            if pedidas:
                from .ingesta_ecom_api import EcomApiClient
                from .unidades_ecom import lineas_de_ordenes
                j["log"].append(f"Leyendo de Ecom (solo lectura) la cantidad de unidades de {len(pedidas)} órdenes...")
                lineas = lineas_de_ordenes(EcomApiClient(), pedidas, log=j["log"].append)
                j["log"].append(f"Ecom devolvió las líneas de {len(lineas)} de {len(pedidas)} órdenes.")
        except Exception as e:  # noqa: BLE001 -- sin Ecom el plan queda como antes (a mano por falta de unidades)
            j["log"].append(f"No se pudieron leer las unidades de Ecom ({type(e).__name__}): esas órdenes quedan a mano.")
        j["log"].append("Armando el plan...")
        with sesion() as db:
            res = simular(db, cat, filas_sheet, costo_operacion_vigente(db), lineas)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['se_corrigen']} se corrigen, {res['resumen']['quedan_a_mano']} quedan a mano.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular() -> dict:
    """MODO SIMULACIÓN: no escribe nada. Devuelve el `job_id` para consultar `GET /simular/{job_id}`."""
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"ccc_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job_simular, args=(job_id,), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_simular_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    """Aplica lo que mostró UNA simulación (`revision_id` = su job_id; vale 60 min). Por tandas, en segundo plano. Solo corrige lo que la regla segura marcó «corregir»."""
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or time.time() - j.get("en", 0) > VIGENCIA_SIMULACION_SEG:
        raise HTTPException(409, "Primero hay que simular (esa simulación no existe, ya se usó o pasó más de una hora): apretá «Simular».")
    b = bloqueos(_agregar_corriendo)
    if b or _estado["corriendo"]:
        raise HTTPException(409, "No se puede aplicar ahora: " + ("; ".join(b) if b else "ya hay una aplicación corriendo") + ".")
    with sesion() as db:
        lote = preparar_lote(db, j["result"]["corregir"])
        total = conteo_lote(db, lote)["total"]
    _simulaciones.pop(str(payload["revision_id"]), None)
    if not total:
        raise HTTPException(409, "No hay nada para corregir (todo se corrigió ya).")
    r = correr_lote(lote, _hoja, agregar_corriendo=_agregar_corriendo)
    if r.get("status") == "bloqueada":
        raise HTTPException(409, r["motivo"])
    return r


@router.post("/reanudar")
def ep_reanudar() -> dict:
    with sesion() as db:
        lote = lote_pendiente(db)
    if not lote:
        raise HTTPException(409, "No hay una aplicación a medias para reanudar.")
    r = correr_lote(lote, _hoja, agregar_corriendo=_agregar_corriendo)
    if r.get("status") == "bloqueada":
        raise HTTPException(409, r["motivo"])
    return r


@router.post("/frenar")
def ep_frenar() -> dict:
    return frenar()


@router.get("/progreso")
def ep_progreso() -> dict:
    return estado()
