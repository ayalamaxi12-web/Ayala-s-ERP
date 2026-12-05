"""Salida: un .xlsx (importable a Google Sheets) + un CSV plano por tabla de datos. Sin celdas combinadas.

- «Limpieza»: una fila por publicación (clave = ID). La columna «Clase» es una FÓRMULA que lee los cortes de «Parámetros»: se editan ahí y se reclasifica sola.
- «Resumen por categoría», «Reportes», «Reparto de trabajo»: resúmenes con fórmulas sobre «Limpieza».
- «Sectorización», «Estructura final», «Catálogo»: tablas planas con los valores propuestos (snapshot del análisis).
"""
from __future__ import annotations

import csv
import os

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from .analizar import CLASES
from .params import lista_params

MONEY, PCT, INT = '"$"#,##0.00', "0%", "#,##0"
DECISIONES = ["eliminar", "fusionar", "mantener", "corregir", "revisar", "vincular a catálogo"]
RESPONSABLES = ["Natalia", "Maxx"]
ESTADOS_EJEC = ["pendiente", "en curso", "hecha"]
SH = {"par": "Parámetros", "res": "Resumen por categoría", "sec": "Sectorización", "lim": "Limpieza", "est": "Estructura final", "rep": "Reparto de trabajo", "cat": "Catálogo", "inf": "Reportes"}
COLORES_CLASE = {"Estrella": "C6EFCE", "Estable": "DDEBF7", "Cayó": "FFEB9C", "Débil": "F8CBAD", "Muerta": "D9D9D9", "Sin clasificar": "FFFFFF"}

# (clave, encabezado, formato, ancho). Las primeras 18 son las pedidas, en orden; el resto son auxiliares (las usa la fórmula de clase y los resúmenes).
LIMPIEZA = [
    ("cuenta", "Cuenta", None, 9), ("sku", "SKU", None, 22), ("id", "ID publicación", None, 16), ("categoria", "Categoría", None, 28),
    ("forma_venta", "Forma de venta", None, 22), ("precio", "Precio", MONEY, 14), ("stock", "Stock", INT, 8), ("ventas_90", "Ventas 90 días (u.)", INT, 10),
    ("ventas_365", "Ventas 365 días (u.)", INT, 10), ("tendencia", "Tendencia (90 días vs. referencia)", PCT, 13), ("percentil", "Percentil (categoría y cuenta)", "0.0", 12),
    ("conversion", "Conversión (ventas/visitas 365)", "0.00%", 12), ("margen_monto", "Margen neto $ (por unidad)", MONEY, 15), ("margen_pct", "Margen neto % (s/ venta sin IVA)", "0.0%", 12),
    ("clase", "Clase", None, 14), ("decision", "Decisión", None, 19), ("motivo", "Motivo", None, 70),
    ("responsable", "Responsable", None, 12), ("estado_ejecucion", "Estado de ejecución", None, 13), ("fecha_cambio", "Fecha de cambio", "dd/mm/yyyy", 13),
    ("titulo", "Título", None, 40), ("estado_ml", "Estado en ML", None, 11), ("edad_dias", "Edad (días)", INT, 9), ("visitas_365", "Visitas 365 días", INT, 10),
    ("dias_activos_365", "Días con stock activo (365)", INT, 12), ("ref90_max", "Referencia u./90 días (máx.)", "0.0", 12), ("base90", "12-24 meses previos u./90 días", "0.0", 12),
    ("yoy90", "Mismo período año anterior u./90 días", "0.0", 12), ("velocidad_365", "Velocidad (u./día activo)", "0.000", 11), ("ventas_monto_365", "Ventas $ 365 días", MONEY, 16),
    ("precio_tachado", "Precio tachado (si hay oferta)", MONEY, 14), ("plan_cuotas", "Cuotas sin interés (plan)", INT, 10),
    ("costo_usd", "Costo Ecom USD (total de la publicación)", "0.00", 14), ("iva_factor", "Factor IVA del SKU", "0.000", 9), ("cuota_pct", "Costo de cuotas % del plan", "0.0%", 10),
    ("precio_sin_iva", "Precio sin IVA", MONEY, 15), ("costo_producto", "Costo del producto $ (USD × TC)", MONEY, 16), ("c_comision", "Comisión ML (sin IVA)", MONEY, 14),
    ("c_cuotas", "Costo de cuotas (sin IVA)", MONEY, 14), ("c_costo_fijo", "Costo fijo ML (sin IVA)", MONEY, 14), ("c_envio", "Envío a cargo del vendedor (sin IVA)", MONEY, 14),
    ("c_cheque", "Imp. cheque", MONEY, 12), ("c_iibb", "IIBB", MONEY, 12), ("c_orden", "Costo por orden de Ecom", MONEY, 12),
    ("margen_total_365", "Margen neto $ × ventas 365 días", MONEY, 17), ("venta_neta_365", "Venta sin IVA × ventas 365 días (con margen)", MONEY, 17),
    ("margen_motivo", "Margen: por qué no se calculó", None, 40), ("estado_match", "Cruce SKU", None, 20), ("fuente_sku", "Fuente del SKU", None, 22),
    ("variantes_sin_resolver", "Variantes sin resolver", INT, 10), ("sku_en_ambas", "SKU en ambas cuentas", None, 10), ("cuenta_destino", "Cuenta destino (sectorización)", None, 12),
    ("catalogo_estado", "Catálogo: estado", None, 20), ("catalogo_actual", "Catálogo: producto actual", None, 16), ("catalogo_destino", "Catálogo: producto destino", None, 16),
    ("catalogo_motivo", "Catálogo: motivo", None, 50), ("categoria_id", "ID categoría", None, 12), ("percentil_ambito", "Ámbito del percentil", None, 20),
    ("ultima_venta", "Última venta", "dd/mm/yyyy", 12), ("permalink", "Link", None, 30),
]
COL = {k: get_column_letter(i + 1) for i, (k, *_r) in enumerate(LIMPIEZA)}
HDR_FILL = PatternFill("solid", fgColor="1F3864")
AUX_FILL = PatternFill("solid", fgColor="7F7F7F")


FORMULAS = {"clase", "cuota_pct", "precio_sin_iva", "costo_producto", "c_comision", "c_cuotas", "c_costo_fijo", "c_envio", "c_cheque", "c_iibb", "c_orden",
            "margen_monto", "margen_pct", "margen_total_365", "venta_neta_365"}


def formulas_margen(r: int, pc: dict[str, str], P: dict) -> dict[str, str]:
    """La cuenta de `motor_precios.precio_a_margen` (canal ML) en fórmulas que leen «Parámetros»: cambiar TC, alícuotas o comisiones recalcula. Un test las compara contra el motor."""
    c = lambda k: f"{COL[k]}{r}"  # noqa: E731
    F, iva, cusd, plan, sin, cp, v365, m = c("precio"), c("iva_factor"), c("costo_usd"), c("plan_cuotas"), c("precio_sin_iva"), c("cuota_pct"), c("ventas_365"), c("margen_monto")
    ivas, ivac = pc["iva_servicios"], pc["iva_cargos_ml"]
    cuotas = sorted(int(k.split("_")[1]) for k in P if k.startswith("cuota_"))
    cuota = '""'
    for n in reversed(cuotas):
        cuota = f"IF({plan}={n},{pc[f'cuota_{n}']},{cuota})"
    tramos = [(pc[f"costo_fijo_techo_{i}"], pc[f"costo_fijo_monto_{i}"]) for i in range(1, 99) if f"costo_fijo_techo_{i}" in P]
    fijo = "0"
    for techo, monto in reversed(tramos):
        fijo = f"IF({F}<{techo},{monto},{fijo})"
    rango = f"{c('precio_sin_iva')}:{c('c_orden')}"
    return {
        "cuota_pct": f'=IF({iva}="","",IF({plan}="",0,{cuota}))',
        "precio_sin_iva": f'=IF(OR({iva}="",{F}=""),"",{F}/{iva})',
        "costo_producto": f'=IF(OR({sin}="",{cusd}=""),"",{cusd}*{pc["tc"]})',
        "c_comision": f'=IF({sin}="","",{F}*{pc["comision_ml"]}*(1+{ivac})/{ivas})',
        "c_cuotas": f'=IF(OR({sin}="",{cp}=""),"",{F}*{cp}*(1+{ivac})/{ivas})',
        "c_costo_fijo": f'=IF({sin}="","",{fijo}*(1+{ivac})/{ivas})',
        "c_envio": f'=IF({sin}="","",IF({F}>={pc["umbral_envio"]},{pc["envio_monto"]},0)/{ivas})',
        "c_cheque": f'=IF({sin}="","",{F}*{pc["imp_cheque"]})',
        "c_iibb": f'=IF({sin}="","",{sin}*{pc["iibb"]})',
        "c_orden": f'=IF({sin}="","",{pc["costo_orden"]})',
        "margen_monto": f'=IF(COUNT({rango})<9,"",{sin}-SUM({c("costo_producto")}:{c("c_orden")}))',
        "margen_pct": f'=IF({m}="","",{m}/{sin})',
        "margen_total_365": f'=IF({m}="","",{m}*{v365})',
        "venta_neta_365": f'=IF({m}="","",{sin}*{v365})',
    }


def _valor(f: dict, k: str):
    if k == "sku_en_ambas":
        return "Sí" if f["sku_en_ambas"] else "No"
    if k == "estado_ejecucion":
        return "pendiente" if f["decision"] != "mantener" else None
    if k in ("responsable", "fecha_cambio"):
        return None
    v = f.get(k)
    if isinstance(v, float):
        v = round(v, 6)
    return v


def formula_clase(r: int, pc: dict[str, str]) -> str:
    """Misma lógica que `analizar.clasificar`. pc = {param: referencia a su celda en «Parámetros»}."""
    E, V365, VIS, ACT, REF, T, PC, V90 = (f"{COL[k]}{r}" for k in ("edad_dias", "ventas_365", "visitas_365", "dias_activos_365", "ref90_max", "tendencia", "percentil", "ventas_90"))
    return (f'=IF({E}<{pc["gracia_dias"]},"Sin clasificar",'
            f'IF(AND({V365}=0,{VIS}<>"",{VIS}<={pc["muerta_visitas_max"]},{ACT}>={pc["muerta_dias_activos_min"]}),"Muerta",'
            f'IF(AND({REF}<>"",{REF}>={pc["cayo_base90_min"]},{T}<>"",{T}<={pc["cayo_tendencia_max"]}),"Cayó",'
            f'IF(AND({PC}<>"",{PC}>={pc["estrella_percentil_min"]},OR({T}="",{T}>={pc["estrella_tendencia_min"]})),"Estrella",'
            f'IF(AND({PC}<>"",{PC}>={pc["estable_percentil_min"]}),"Estable",'
            f'IF(AND({T}<>"",{T}>={pc["alza_tendencia"]},{V90}>={pc["alza_ventas90_min"]}),"Estable","Débil"))))))')


def _cabecera(ws, titulos, anchos=None, aux_desde: int | None = None) -> None:
    for i, t in enumerate(titulos, 1):
        c = ws.cell(1, i, t)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = AUX_FILL if (aux_desde and i >= aux_desde) else HDR_FILL
        c.alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[1].height = 45
    for i, w in enumerate(anchos or [], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(titulos))}1"


def _tabla_simple(wb, nombre: str, cols: list[tuple[str, str, str | None, int]], filas: list[dict]):
    ws = wb.create_sheet(nombre)
    _cabecera(ws, [c[1] for c in cols], [c[3] for c in cols])
    for r, f in enumerate(filas, 2):
        for i, (k, _h, fmt, _w) in enumerate(cols, 1):
            v = f.get(k)
            c = ws.cell(r, i, v)
            if fmt:
                c.number_format = fmt
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{max(len(filas) + 1, 2)}"
    return ws


def escribir(res: dict, carpeta: str) -> dict[str, str]:
    os.makedirs(carpeta, exist_ok=True)
    P, filas = res["P"], res["filas"]
    wb = Workbook()
    wb.remove(wb.active)

    # ── Parámetros ──
    ws = wb.create_sheet(SH["par"])
    _cabecera(ws, ["Parámetro", "Valor (editable)", "Qué hace"], [34, 22, 130])
    pc: dict[str, str] = {}
    tc = res["tc"]
    filas_par = [("tc", P["tc"], '"$"#,##0.00', f"Tipo de cambio del margen (costo USD × TC). Origen: {tc['origen']} (BNA dólar billete venta, como el motor)."),
                 ("tc_fecha_referencia", tc["fecha"], None, "Fecha de referencia del TC (cuándo se consultó). Al cambiar el TC a mano, actualizá esta fecha."),
                 ("criterios_ml_origen", res["origen_criterios"], None, "De dónde salieron comisión, cuotas, costo fijo, IIBB, cheque y costo por orden.")]
    filas_par += lista_params()
    for i, (k, v, fmt, desc) in enumerate(filas_par, 2):
        ws.cell(i, 1, k)
        c = ws.cell(i, 2, P[k] if k in P and k != "tc_fecha_referencia" and k != "criterios_ml_origen" else v)
        if fmt:
            c.number_format = fmt
        c.fill = PatternFill("solid", fgColor="FFF2CC")
        c.alignment = Alignment(horizontal="right")
        ws.cell(i, 3, desc)
        pc[k] = f"'{SH['par']}'!$B${i}"
    n = len(filas_par) + 3
    for t in ("La clase y el margen de cada publicación («Limpieza») son FÓRMULAS que leen estos valores: al cambiarlos se recalculan solas (y también los resúmenes).",
              "La DECISIÓN propuesta (eliminar/fusionar/corregir/…) es el resultado del análisis con los valores de arranque; si cambiás cortes o parámetros y querés recalcularla, volvé a correr `analizar`.",
              "Tendencia = ventas de los últimos 90 días ÷ la menor de dos referencias (promedio por 90 días de los 12-24 meses previos; mismo período del año anterior). Así lo estacional no se marca como caída.",
              "Velocidad = unidades por día con la publicación activa y con stock (ML no entrega historial de pausas: se aproxima con fecha de inicio y, si hoy está pausada o sin stock, con su última modificación).",
              "Margen neto = la cuenta de motor_precios.precio_a_margen (canal ML): venta sin IVA − costo (USD × TC) − comisión − cuotas − costo fijo − envío (sin IVA, ÷ IVA de servicios) − imp. cheque − IIBB − costo por orden de Ecom.",
              "Margen proyectado: precio publicado hoy × costo vigente × TC de hoy. En los resúmenes se pondera por las unidades vendidas en 365 días (margen unitario × unidades), no es un promedio simple."):
        ws.cell(n, 1, t)
        n += 1

    # ── Limpieza ──
    wl = wb.create_sheet(SH["lim"])
    _cabecera(wl, [c[1] for c in LIMPIEZA], [c[3] for c in LIMPIEZA], aux_desde=[c[0] for c in LIMPIEZA].index("titulo") + 1)
    for r, f in enumerate(filas, 2):
        fm = formulas_margen(r, pc, P)
        for i, (k, _h, fmt, _w) in enumerate(LIMPIEZA, 1):
            if k == "clase":
                c = wl.cell(r, i, formula_clase(r, pc))
            elif k in FORMULAS:
                c = wl.cell(r, i, fm[k])
            else:
                c = wl.cell(r, i, _valor(f, k))
            if fmt:
                c.number_format = fmt
    last = max(len(filas) + 1, 2)
    for rng, lista in ((f"{COL['decision']}2:{COL['decision']}{last}", DECISIONES), (f"{COL['responsable']}2:{COL['responsable']}{last}", RESPONSABLES),
                       (f"{COL['estado_ejecucion']}2:{COL['estado_ejecucion']}{last}", ESTADOS_EJEC)):
        dv = DataValidation(type="list", formula1='"' + ",".join(lista) + '"', allow_blank=True)
        wl.add_data_validation(dv)
        dv.add(rng)
    for clase, color in COLORES_CLASE.items():
        wl.conditional_formatting.add(f"{COL['clase']}2:{COL['clase']}{last}", CellIsRule(operator="equal", formula=[f'"{clase}"'], fill=PatternFill("solid", bgColor=color, fgColor=color)))
    wl.freeze_panes = "D2"

    def L(k):  # rango absoluto de una columna de «Limpieza»
        return f"'{SH['lim']}'!${COL[k]}$2:${COL[k]}${last}"

    # ── Resumen por categoría (fórmulas) ──
    cats = res["sectorizacion"]
    ws = wb.create_sheet(SH["res"])
    enc = (["Categoría", "ID categoría", "Publicaciones GROUP", "Publicaciones ARG", "Unidades 365 GROUP", "Unidades 365 ARG", "Ventas $ 365 GROUP", "Ventas $ 365 ARG",
            "Margen neto $ GROUP (ponderado por ventas)", "Margen neto $ ARG (ponderado por ventas)", "Margen neto % GROUP (ponderado)", "Margen neto % ARG (ponderado)"]
           + [f"{c}" for c in CLASES] + ["% Débil + Muerta", "Total publicaciones"])
    _cabecera(ws, enc, [34, 14] + [14] * (len(enc) - 2))
    for r, c in enumerate(cats, 2):
        ws.cell(r, 1, c["categoria"])
        ws.cell(r, 2, c["categoria_id"])
        for j, cta in enumerate(("GROUP", "ARG")):
            crit = f'{L("categoria_id")},$B{r},{L("cuenta")},"{cta}"'
            ws.cell(r, 3 + j, f"=COUNTIFS({crit})").number_format = INT
            ws.cell(r, 5 + j, f'=SUMIFS({L("ventas_365")},{crit})').number_format = INT
            ws.cell(r, 7 + j, f'=SUMIFS({L("ventas_monto_365")},{crit})').number_format = MONEY
            ws.cell(r, 9 + j, f'=SUMIFS({L("margen_total_365")},{crit})').number_format = MONEY
            ws.cell(r, 11 + j, f'=IFERROR(SUMIFS({L("margen_total_365")},{crit})/SUMIFS({L("venta_neta_365")},{crit}),"")').number_format = "0.0%"
        for j, cl in enumerate(CLASES):
            ws.cell(r, 13 + j, f'=COUNTIFS({L("categoria_id")},$B{r},{L("clase")},"{cl}")').number_format = INT
        col_tot = get_column_letter(13 + len(CLASES) + 1)
        ws.cell(r, 13 + len(CLASES), f'=IFERROR((COUNTIFS({L("categoria_id")},$B{r},{L("clase")},"Débil")+COUNTIFS({L("categoria_id")},$B{r},{L("clase")},"Muerta"))/{col_tot}{r},"")').number_format = PCT
        ws.cell(r, 13 + len(CLASES) + 1, f"=C{r}+D{r}").number_format = INT

    # ── Sectorización ──
    ws = wb.create_sheet(SH["sec"])
    enc = ["Categoría", "ID categoría", "Margen neto $ GROUP (365 días, ponderado)", "Margen neto $ ARG (365 días, ponderado)", "Margen neto % GROUP", "Margen neto % ARG",
           "Mayor margen neto hoy (fórmula, sigue los Parámetros)", "Ventas $ 365 GROUP (referencia)", "Ventas $ 365 ARG (referencia)", "Publicaciones GROUP", "Publicaciones ARG",
           "Reputación GROUP", "Reputación ARG", "SKUs con competidores (Base de Competencia)", "Competidores promedio por SKU", "SKUs publicados en ambas cuentas",
           "Cuenta actual (más publicaciones)", "Cuenta propuesta (análisis)", "Por qué", "Decisión final (elegir)"]
    _cabecera(ws, enc, [34, 14, 18, 18, 12, 12, 20, 16, 16, 13, 13, 22, 22, 16, 14, 14, 16, 14, 70, 16])
    for r, c in enumerate(cats, 2):
        ws.cell(r, 1, c["categoria"])
        ws.cell(r, 2, c["categoria_id"])
        for j, cta in enumerate(("GROUP", "ARG")):
            crit = f'{L("categoria_id")},$B{r},{L("cuenta")},"{cta}"'
            ws.cell(r, 3 + j, f'=SUMIFS({L("margen_total_365")},{crit})').number_format = MONEY
            ws.cell(r, 5 + j, f'=IFERROR(SUMIFS({L("margen_total_365")},{crit})/SUMIFS({L("venta_neta_365")},{crit}),"")').number_format = "0.0%"
            ws.cell(r, 8 + j, f'=SUMIFS({L("ventas_monto_365")},{crit})').number_format = MONEY
            ws.cell(r, 10 + j, f"=COUNTIFS({crit})").number_format = INT
        ws.cell(r, 7, f'=IF(AND(C{r}=0,D{r}=0),"sin margen calculable",IF(C{r}>=D{r},"GROUP","ARG"))')
        ws.cell(r, 12, c["reputacion_IT"])
        ws.cell(r, 13, c["reputacion_MT"])
        ws.cell(r, 14, c["skus_con_competidores"])
        ws.cell(r, 15, c["competidores_prom"]).number_format = "0.0"
        ws.cell(r, 16, c["skus_en_ambas"])
        ws.cell(r, 17, c["cuenta_actual"])
        ws.cell(r, 18, c["cuenta_propuesta"])
        ws.cell(r, 19, c["motivo"])
    dv = DataValidation(type="list", formula1='"GROUP,ARG"', allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"T2:T{max(len(cats) + 1, 2)}")
    ws.auto_filter.ref = f"A1:T{max(len(cats) + 1, 2)}"

    # ── Estructura final / Catálogo ──
    _tabla_simple(wb, SH["est"], [
        ("sku", "SKU", None, 24), ("categoria", "Categoría (de su mayor venta)", None, 30), ("cuentas_hoy", "Cuentas hoy", None, 14), ("cuenta_destino", "Cuenta destino", None, 12),
        ("movimiento", "Movimiento", None, 24), ("publicaciones", "Publicaciones", INT, 12), ("pub_GROUP", "Pub. GROUP", INT, 10), ("pub_ARG", "Pub. ARG", INT, 10),
        ("mantener", "Mantener", INT, 9), ("vincular_catalogo", "Vincular a catálogo", INT, 11), ("corregir", "Corregir", INT, 9), ("fusionar", "Fusionar", INT, 9),
        ("eliminar", "Eliminar", INT, 9), ("revisar", "Revisar", INT, 9), ("producto_catalogo", "Producto de catálogo", None, 18), ("catalogo_estado", "Estado de catálogo", None, 20),
        ("publicacion_principal", "Publicación principal sugerida", None, 18), ("ventas_365", "Unidades 365 días", INT, 12)], res["estructura"])
    _tabla_simple(wb, SH["cat"], [("tipo", "Tipo", None, 52), ("sku", "SKU", None, 24), ("id_publicacion", "ID publicación", None, 16), ("cuenta", "Cuenta", None, 9), ("detalle", "Detalle", None, 100)], res["catalogo"])

    # ── Reparto de trabajo (fórmulas) ──
    ws = wb.create_sheet(SH["rep"])
    ws.column_dimensions["A"].width = 30
    for i in range(2, 8):
        ws.column_dimensions[get_column_letter(i)].width = 14
    ws["A1"] = "Reparto de trabajo (se completa solo según la columna Responsable de «Limpieza»)"
    ws["A1"].font = Font(bold=True, size=12)
    ws.append([])
    ws.append(["Decisión", *RESPONSABLES, "Sin asignar", "Total"])
    for c in ws[3]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), HDR_FILL
    for d in DECISIONES:
        r = ws.max_row + 1
        ws.cell(r, 1, d)
        for j, who in enumerate(RESPONSABLES):
            ws.cell(r, 2 + j, f'=COUNTIFS({L("decision")},$A{r},{L("responsable")},"{who}")')
        ws.cell(r, 5, f"=F{r}-B{r}-C{r}")
        ws.cell(r, 6, f'=COUNTIFS({L("decision")},$A{r})')
    r0 = ws.max_row + 2
    ws.cell(r0, 1, "Pendientes por cuenta (excluye «mantener»)").font = Font(bold=True)
    ws.append(["Cuenta", *RESPONSABLES, "Sin asignar", "Total"])
    for c in ws[ws.max_row]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), HDR_FILL
    for cta in ("GROUP", "ARG"):
        r = ws.max_row + 1
        ws.cell(r, 1, cta)
        for j, who in enumerate(RESPONSABLES):
            ws.cell(r, 2 + j, f'=COUNTIFS({L("cuenta")},$A{r},{L("responsable")},"{who}",{L("estado_ejecucion")},"<>hecha",{L("decision")},"<>mantener")')
        ws.cell(r, 6, f'=COUNTIFS({L("cuenta")},$A{r},{L("estado_ejecucion")},"<>hecha",{L("decision")},"<>mantener")')
        ws.cell(r, 5, f"=F{r}-B{r}-C{r}")
    r0 = ws.max_row + 2
    ws.cell(r0, 1, "Avance por responsable").font = Font(bold=True)
    ws.append(["Estado", *RESPONSABLES])
    for c in ws[ws.max_row]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), HDR_FILL
    for e in ESTADOS_EJEC:
        r = ws.max_row + 1
        ws.cell(r, 1, e)
        for j, who in enumerate(RESPONSABLES):
            ws.cell(r, 2 + j, f'=COUNTIFS({L("estado_ejecucion")},$A{r},{L("responsable")},"{who}")')

    # ── Reportes (fórmulas) ──
    ws = wb.create_sheet(SH["inf"])
    ws.column_dimensions["A"].width = 46
    for i in range(2, 14):
        ws.column_dimensions[get_column_letter(i)].width = 13
    rep = res["reportes"]

    def titulo(t):
        r = ws.max_row + 2
        ws.cell(r, 1, t).font = Font(bold=True, size=12)

    def cab(vals):
        ws.append(vals)
        for c in ws[ws.max_row]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), HDR_FILL
    ws["A1"] = "Reportes de control — fase 1 (solo lectura)"
    ws["A1"].font = Font(bold=True, size=14)
    titulo("Calidad del cruce y del catálogo")
    est_rng = f"'{SH['est']}'!$%s$2:$%s${max(len(res['estructura']) + 1, 2)}"
    for t, f in (("Publicaciones analizadas", f'=COUNTA({L("id")})'), ("Publicaciones SIN match de SKU", f'=COUNTIF({L("estado_match")},"sin match")'),
                 ("Publicaciones con variantes sin resolver", f'=COUNTIF({L("estado_match")},"variante sin resolver")'),
                 ("SKUs sin producto de catálogo en ML (GTIN sin producto)", f'=COUNTIF({est_rng % ("P", "P")},"sin catálogo en ML")'),
                 ("SKUs no verificables en catálogo (sin GTIN)", f'=COUNTIF({est_rng % ("P", "P")},"no verificable")'),
                 ("SKUs con publicaciones en catálogos distintos", f'=COUNTIF({est_rng % ("P", "P")},"inconsistente")'),
                 ("SKUs publicados en AMBAS cuentas", f'=COUNTIF({est_rng % ("E", "E")},"unificar*")')):
        r = ws.max_row + 1
        ws.cell(r, 1, t)
        ws.cell(r, 2, f).number_format = INT
    titulo("Margen neto (cuenta del motor de rentabilidad del ERP)")
    for t, f, fmt in (("TC usado (editable en Parámetros)", f"={pc['tc']}", '"$"#,##0.00'), ("Fecha de referencia del TC", f"={pc['tc_fecha_referencia']}", None),
                      ("Origen de los criterios de ML", f"={pc['criterios_ml_origen']}", None),
                      ("Publicaciones con margen calculado", f'=COUNT({L("margen_monto")})', INT),
                      ("Publicaciones SIN margen calculable", f'=COUNTA({L("id")})-COUNT({L("margen_monto")})', INT),
                      ("Publicaciones con margen NEGATIVO (decisión propuesta: corregir precio)", f'=COUNTIF({L("margen_monto")},"<0")', INT),
                      ("Margen neto $ ponderado GROUP", f'=SUMIFS({L("margen_total_365")},{L("cuenta")},"GROUP")', MONEY),
                      ("Margen neto $ ponderado ARG", f'=SUMIFS({L("margen_total_365")},{L("cuenta")},"ARG")', MONEY),
                      ("Margen neto % ponderado GROUP", f'=IFERROR(SUMIFS({L("margen_total_365")},{L("cuenta")},"GROUP")/SUMIFS({L("venta_neta_365")},{L("cuenta")},"GROUP"),"")', "0.0%"),
                      ("Margen neto % ponderado ARG", f'=IFERROR(SUMIFS({L("margen_total_365")},{L("cuenta")},"ARG")/SUMIFS({L("venta_neta_365")},{L("cuenta")},"ARG"),"")', "0.0%")):
        r = ws.max_row + 1
        ws.cell(r, 1, t)
        c = ws.cell(r, 2, f)
        if fmt:
            c.number_format = fmt
        c.alignment = Alignment(horizontal="left")
    titulo("Por qué no se pudo calcular el margen (cantidad de publicaciones)")
    for motivo, n in sorted(rep["margen_sin_calcular"].items(), key=lambda x: -x[1]):
        r = ws.max_row + 1
        ws.cell(r, 1, motivo)
        ws.cell(r, 2, f'=COUNTIF({L("margen_motivo")},"*"&A{r})').number_format = INT
    titulo("Distribución de clases por cuenta")
    cab(["Cuenta", *CLASES, "Total"])
    for cta in ("GROUP", "ARG"):
        r = ws.max_row + 1
        ws.cell(r, 1, cta)
        for j, cl in enumerate(CLASES):
            ws.cell(r, 2 + j, f'=COUNTIFS({L("cuenta")},$A{r},{L("clase")},"{cl}")').number_format = INT
        ws.cell(r, 2 + len(CLASES), f"=SUM(B{r}:{get_column_letter(1 + len(CLASES))}{r})").number_format = INT
    titulo("Distribución de percentiles por cuenta (publicaciones fuera del período de gracia y con días activos)")
    cab(["Tramo de percentil", "GROUP", "ARG"])
    for lo in range(0, 100, 10):
        hi = lo + 10
        r = ws.max_row + 1
        ws.cell(r, 1, f"{lo} a {hi if hi < 100 else 100}")
        for j, cta in enumerate(("GROUP", "ARG")):
            top = f'{L("percentil")},"<="&{hi}' if hi == 100 else f'{L("percentil")},"<"&{hi}'
            ws.cell(r, 2 + j, f'=COUNTIFS({L("cuenta")},"{cta}",{L("percentil")},">="&{lo},{top})').number_format = INT
    r = ws.max_row + 1
    ws.cell(r, 1, "Sin percentil (gracia o sin días activos)")
    for j, cta in enumerate(("GROUP", "ARG")):
        ws.cell(r, 2 + j, f'=COUNTIFS({L("cuenta")},"{cta}")-COUNTIFS({L("cuenta")},"{cta}",{L("percentil")},">=0")').number_format = INT
    titulo("Cuantiles de tendencia y velocidad (valores del análisis, para elegir cortes)")
    cab(["Medida / cuenta", "p10", "p25", "p50", "p75", "p90", "Publicaciones con dato"])
    for cta, codigo in (("GROUP", "IT"), ("ARG", "MT")):
        for nombre, clave, fmt in (("Tendencia", "tendencia_q", PCT), ("Velocidad u./día", "velocidad_q", "0.000")):
            r = ws.max_row + 1
            ws.cell(r, 1, f"{nombre} — {cta}")
            for j, p in enumerate((10, 25, 50, 75, 90)):
                ws.cell(r, 2 + j, rep["distribucion"][codigo][clave][p]).number_format = fmt
            ws.cell(r, 7, rep["distribucion"][codigo]["n_con_percentil"])

    titulo("Reglas pedidas que el módulo de rentabilidad NO tiene o no resuelve por publicación (no se inventaron; ver decisión)")
    for nombre, texto in rep["faltantes_modulo"]:
        r = ws.max_row + 1
        ws.cell(r, 1, nombre).font = Font(bold=True)
        ws.cell(r, 2, texto)

    wb.move_sheet(SH["par"], offset=0)
    orden = [SH[k] for k in ("par", "res", "sec", "lim", "est", "rep", "cat", "inf")]
    wb._sheets = [wb[n] for n in orden]
    ruta_xlsx = os.path.join(carpeta, "reestructura_ml.xlsx")
    wb.save(ruta_xlsx)

    # ── CSV planos (valores, sin formato de moneda: son para migrar) ──
    out = {"xlsx": ruta_xlsx}

    def csv_de(nombre, cols, rows):
        ruta = os.path.join(carpeta, nombre)
        with open(ruta, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow([c[1] for c in cols])
            for row in rows:
                w.writerow([("" if row.get(k) is None else row[k]) for k, *_r in cols])
        out[nombre] = ruta

    limp_rows = [{**{k: _valor(f, k) for k, *_r in LIMPIEZA if k != "clase"}, "clase": f["clase"]} for f in filas]
    csv_de("limpieza.csv", LIMPIEZA, limp_rows)
    csv_de("estructura_final.csv", [(k, k, None, 0) for k in res["estructura"][0]] if res["estructura"] else [], res["estructura"])
    csv_de("catalogo.csv", [("tipo", "tipo", None, 0), ("sku", "sku", None, 0), ("id_publicacion", "id_publicacion", None, 0), ("cuenta", "cuenta", None, 0), ("detalle", "detalle", None, 0)], res["catalogo"])
    csv_de("sectorizacion.csv", [(k, k, None, 0) for k in res["sectorizacion"][0]] if res["sectorizacion"] else [], res["sectorizacion"])
    csv_de("parametros.csv", [("clave", "parametro", None, 0), ("valor", "valor", None, 0)], [{"clave": k, "valor": P[k]} for k in P])
    return out
