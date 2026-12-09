"""Etapa 2 de «Reestructura ML»: el análisis (cruce publicación–SKU con Ecom, clases, margen por publicación con el motor de rentabilidad, sectorización ARG/GROUP y estructura final)
corrido sobre la corrida guardada en la base. Reutiliza `analizar.analizar` y `salida.escribir`; acá solo se arma lo que sale de la base y se guarda el resultado.

SOLO LECTURA sobre Mercado Libre y Ecom: no pide nada a ninguno, trabaja con lo ya extraído (`rml_*`). El resultado queda en la base como checkpoints de la misma corrida:
`analisis_resumen.json` (chico, para el panel) y `analisis_filas.json` (una fila por publicación). El Excel se genera al pedirlo, desde lo guardado.

Del catálogo de Ecom del ERP salen costo, IVA y la relación madre → variantes. El cruce publicación → SKU y la cantidad del pack salen de la vinculación que Ecom tiene de cada MLA
(etapa de extracción «vinculos», la misma fuente y la misma resolución que el módulo Full: `EcomFullAdapter.factor_pack` + `_resolver_vinculacion`); `seller_custom_field` manda y Ecom lo
completa. Lo que no se puede resolver queda «sin match» / «variante sin resolver» (a revisar, nunca eliminado ni inventado). La clasificación no usa nada de esto."""
from __future__ import annotations

import json
import os
import tempfile
from collections import Counter

from .analizar import CUENTAS, analizar, cargar_tc
from .db_almacen import AlmacenDB
from .ecom import norm_sku
from .params import cargar_criterios_ml, cargar_params
from .salida import escribir

COLUMNAS_FILA = ("cuenta_codigo", "id", "titulo", "estado_ml", "sku", "estado_match", "categoria", "precio", "stock", "clase", "decision", "motivo", "cuenta_destino",
                 "ventas_90", "ventas_365", "visitas_365", "velocidad_365", "percentil", "tendencia", "margen_pct", "margen_monto", "margen_motivo", "datos_incompletos",
                 "catalogo_estado", "vinculo_ecom", "pack_qty", "permalink",
                 # «Limpieza ML» (fase 1): lo que ya calcula el análisis y no se guardaba (ordenar por ventas $, edad, forma de venta, catálogo en conflicto, SKU en ambas cuentas)
                 "categoria_id", "forma_venta", "es_full", "ventas_monto_365", "edad_dias", "catalogo_actual", "catalogo_destino", "catalogo_motivo", "gtin",
                 "skus_norm", "fuente_sku", "variantes_sin_resolver", "sku_en_ambas", "kit")


def inventario_de_catalogo(cat: dict | None) -> tuple[dict, dict]:
    """Del JSON del catálogo de Ecom (`costos`, `iva`, `ambiguos`, `sin_costo`, `hijas`) arma el inventario del análisis y los costos por SKU, con la MISMA lógica de costo/IVA
    del motor (`CatalogoCostos`: variantes heredan o quedan «ambiguo»/«sin_costo»). -> (inv, costos). Sin catálogo: vacíos (el margen no se calcula y se dice por qué)."""
    inv: dict = {"por_sku": {}, "variantes_de": {}}
    costos: dict = {}
    if not cat:
        return inv, costos
    from rentabilidad.costos_ecom import _armar
    cat = {"costos": {}, "iva": {}, "ambiguos": {}, "sin_costo": [], "hijas": {}, **cat}
    c = _armar(cat, 0.0)
    madre_de = {h: m for m, hs in (cat.get("hijas") or {}).items() for h in hs}
    for sku, _est, _iva in c.todos_los_skus():
        k = norm_sku(sku)
        costo, iva = c.costo(sku), c.factor_iva(sku)
        costos[k] = {"sku": sku, "costo_usd": float(costo) if costo is not None else None, "iva_factor": float(iva) if iva is not None else None, "estado": c.estado_costo(sku)}
        inv["por_sku"][k] = {"sku": sku, "sku_madre": madre_de.get(sku), "producto": "", "atributos": {}, "costo_usd": costos[k]["costo_usd"], "iva_factor": costos[k]["iva_factor"], "stock": None}
        if madre_de.get(sku) and norm_sku(madre_de[sku]) != k:
            inv["variantes_de"].setdefault(norm_sku(madre_de[sku]), []).append(k)
    for m, hs in (cat.get("hijas") or {}).items():             # artículo cuyas variantes tienen todas SKU propio: existe como madre, sin costo propio
        k = norm_sku(m)
        if k not in inv["por_sku"]:
            inv["por_sku"][k] = {"sku": m, "sku_madre": None, "producto": "", "atributos": {}, "costo_usd": None, "iva_factor": None, "stock": None}
        for h in hs:
            if norm_sku(h) != k and norm_sku(h) not in inv["variantes_de"].setdefault(k, []):
                inv["variantes_de"][k].append(norm_sku(h))
    return inv, costos


def _fila_plana(f: dict) -> dict:
    out = {k: f.get(k) for k in COLUMNAS_FILA}
    out["datos_incompletos"] = "; ".join(f.get("datos_incompletos") or [])
    return out


def _resumen(res: dict, corrida_id: str, hoy: str) -> dict:
    r = res["reportes"]
    f = res["filas"]
    return {
        "corrida": corrida_id, "hoy": hoy, "total": r["total"], "tc": res["tc"], "origen_criterios": res["origen_criterios"],
        "por_cuenta": {c: {"publicaciones": sum(1 for x in f if x["cuenta_codigo"] == c), "clases": dict(r["clases"][c]),
                           "datos_incompletos": r["datos_incompletos"][c],
                           "decisiones": dict(Counter(x["decision"] for x in f if x["cuenta_codigo"] == c))} for c in CUENTAS},
        "vinculo_ecom": dict(Counter(x["vinculo_ecom"] for x in f)), "fuente_sku": dict(Counter(x["fuente_sku"] or "sin SKU" for x in f)),
        "packs": sum(1 for x in f if (x.get("pack_qty") or 1) > 1), "kits": sum(1 for x in f if x.get("kit")),
        "decisiones": dict(r["decisiones"]), "sin_match": len(r["sin_match"]), "variantes_sin_resolver": len(r["variantes_sin_resolver"]), "skus_en_ambas": len(r["skus_en_ambas"]),
        "skus_sin_catalogo": len(r["skus_sin_catalogo"]), "skus_no_verificables": len(r["skus_no_verificables"]), "margen_negativo": len(r["margen_negativo"]),
        "margen_calculado": r["total"] - sum(r["margen_sin_calcular"].values()), "margen_sin_calcular": dict(r["margen_sin_calcular"]),
        "sectorizacion": res["sectorizacion"][:200], "estructura_filas": len(res["estructura"]), "faltantes_modulo": r["faltantes_modulo"],
        "distribucion": r["distribucion"],
    }


def ejecutar_analisis(sesion_fn, corrida_id: str, criterios_db: bool = True, tc: dict | None = None) -> dict:
    """Corre el análisis sobre la corrida y guarda el resumen y las filas. Devuelve el resumen. No toca ML ni Ecom."""
    alm = AlmacenDB(sesion_fn, corrida_id)
    if not alm.existe("meta.json"):
        raise ValueError("La corrida no tiene datos extraídos todavía.")
    try:
        origen = cargar_criterios_ml(criterios_db)
    except Exception as e:                                       # sin base de criterios: se sigue con los valores del código, y se dice
        origen = cargar_criterios_ml(False) + f" (no se pudo leer la página de criterios: {type(e).__name__})"
    inv, costos = inventario_de_catalogo(alm.leer_json("ecom_catalogo.json"))
    res = analizar(alm, inv, {}, cargar_params(), None, costos, {}, tc or cargar_tc(alm), origen)
    resumen = _resumen(res, corrida_id, alm.leer_json("meta.json")["hoy"])
    alm.escribir_json("analisis_resumen.json", resumen)
    alm.escribir_json("analisis_filas.json", [_fila_plana(f) for f in res["filas"]])
    return resumen


def leer_resumen(sesion_fn, corrida_id: str) -> dict | None:
    return AlmacenDB(sesion_fn, corrida_id).leer_json("analisis_resumen.json")


def leer_filas(sesion_fn, corrida_id: str, cuenta: str | None = None, decision: str | None = None, clase: str | None = None, texto: str = "",
               pagina: int = 1, por_pagina: int = 50) -> dict:
    filas = AlmacenDB(sesion_fn, corrida_id).leer_json("analisis_filas.json") or []
    t = (texto or "").strip().lower()
    sel = [f for f in filas if (not cuenta or f["cuenta_codigo"] == cuenta) and (not decision or f["decision"] == decision) and (not clase or f["clase"] == clase)
           and (not t or t in f"{f['id']} {f['sku'] or ''} {f['titulo'] or ''}".lower())]
    por_pagina = max(1, min(int(por_pagina), 200))
    i = (max(1, int(pagina)) - 1) * por_pagina
    return {"total": len(sel), "pagina": pagina, "por_pagina": por_pagina, "filas": sel[i:i + por_pagina]}


def excel(sesion_fn, corrida_id: str, criterios_db: bool = True) -> str:
    """Rearma el análisis (determinístico, sobre lo guardado) y escribe la planilla con fórmulas vivas en una carpeta temporal. Devuelve la ruta del .xlsx de la estructura."""
    alm = AlmacenDB(sesion_fn, corrida_id)
    inv, costos = inventario_de_catalogo(alm.leer_json("ecom_catalogo.json"))
    try:
        origen = cargar_criterios_ml(criterios_db)
    except Exception:
        origen = cargar_criterios_ml(False)
    res = analizar(alm, inv, {}, cargar_params(), None, costos, {}, cargar_tc(alm), origen)
    carpeta = tempfile.mkdtemp(prefix="rml_")
    archivos = escribir(res, carpeta)
    ruta = next((p for p in archivos.values() if p.endswith(".xlsx")), None)
    if not ruta or not os.path.exists(ruta):
        raise RuntimeError("No se pudo generar la planilla.")
    return ruta
