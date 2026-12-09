"""Qué quedó SIN datos después de una extracción, y cuáles fallos ya se resolvieron. Solo lectura (no pide nada a ML), sobre la interfaz de almacén (`AlmacenDB` o `Almacen`).

Una publicación puede quedar:
- **sin datos de ítem**: está en la lista de ids de la cuenta pero no se bajó su detalle (precio, estado, stock, tipo, categoría, GTIN…). Se separa en «pendiente» (ML no respondió o falló y se puede reintentar) y «rechazada por ML»
  (403/404 definitivo al pedirla sola: queda en `items_rechazados_<cuenta>`);
- **sin visitas** (ninguno de los 8 tramos) o con **visitas parciales** (faltan algunos);
- además, las **ventanas de ventas** (7 días) que no se bajaron: sin ellas las ventas de TODAS las publicaciones de la cuenta quedan subestimadas.

Un fallo (`rml_fallo`) está «resuelto» si lo que pidió ya está en la base. Los lotes de `/items` solo guardaron el primer id: se evalúa por ese id (aproximado, se aclara en el panel).
"""
from __future__ import annotations

import re
from datetime import date

from .extraer import BORDES_VISITAS, ESTADOS_DEFECTO, es_error_ventana_2_anios, ventanas_esperadas

CUENTAS = ("IT", "MT")
N_TRAMOS = len(BORDES_VISITAS) - 1
CAMPOS_ITEM = ("price", "status", "category_id", "listing_type_id")   # sin alguno de estos, la fila del ítem existe pero está incompleta


def ids_con_datos(alm, cuenta: str) -> set[str]:
    f = getattr(alm, "ids_items", None)
    return set(f(cuenta)) if f else {r["id"] for r in alm.leer_jsonl(f"items_{cuenta}.jsonl")}


def _visitas_por_item(alm, cuenta: str) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    for r in alm.leer_jsonl(f"visitas_{cuenta}.jsonl"):
        for iid in r["visitas"]:
            out.setdefault(iid, set()).add(r["tramo"])
    return out


def ventanas_hechas(alm, cuenta: str) -> set[tuple[str, str]]:
    return {(r["desde"], r["hasta"]) for r in alm.leer_jsonl(f"ventas_{cuenta}.jsonl")}


def _visitas_por_ventana_2_anios(alm, cuenta: str, parciales: list[str]) -> list[str]:
    """Publicaciones con visitas parciales cuyo faltante se debe al rechazo de ML «date_from must not be earlier than 2 years» (se anotó un fallo 400 con ese motivo)."""
    if not parciales:
        return []
    afectadas = set()
    for f in alm.leer_jsonl("fallos.jsonl"):
        if f.get("etapa") == "visitas" and (f.get("cuenta") or "") == cuenta and es_error_ventana_2_anios(f.get("http_status"), f.get("cuerpo") or ""):
            m = re.match(r"tramo \d+, (\S+)", str(f.get("detalle") or ""))
            if m:
                afectadas.add(m.group(1))
    return [i for i in parciales if i in afectadas]


def calcular(alm, cuentas=CUENTAS) -> dict:
    """-> {cuenta: {ids, con_datos, sin_datos[...], rechazadas{id:{http,motivo,estado}}, sin_visitas[...], visitas_parciales[...], ventanas_faltantes[(desde,hasta)], estados_sin_ids[...]}}.
    Las listas son para trabajar; `resumen()` deja solo los conteos."""
    meta = alm.leer_json("meta.json")
    hoy = date.fromisoformat(meta["hoy"]) if meta else None
    out = {}
    for c in cuentas:
        guardado = alm.leer_json(f"ids_{c}.json", {}) or {}
        ids = list(dict.fromkeys(i for e in guardado for i in guardado[e]))
        con = ids_con_datos(alm, c)
        rech = alm.leer_json(f"items_rechazados_{c}.json", {}) or {}
        vis = _visitas_por_item(alm, c)
        vinc = {r["id"] for r in alm.leer_jsonl(f"vinculos_{c}.jsonl")}
        hechas = ventanas_hechas(alm, c)
        falta_v = [(a.isoformat(), b.isoformat()) for a, b in ventanas_esperadas(hoy) if (a.isoformat(), b.isoformat()) not in hechas] if hoy else []
        parciales = [i for i in con if vis.get(i) and len(vis[i]) < N_TRAMOS]
        out[c] = {"visitas_ventana_2_anios": _visitas_por_ventana_2_anios(alm, c, parciales), "ids": len(ids), "con_datos": len(con), "sin_datos": [i for i in ids if i not in con and i not in rech], "rechazadas": rech,
                  "sin_vinculo": [i for i in con if i not in vinc], "sin_visitas": [i for i in con if not vis.get(i)], "visitas_parciales": [i for i in con if vis.get(i) and len(vis[i]) < N_TRAMOS],
                  "ventanas_faltantes": falta_v, "estados_sin_ids": [e for e in ESTADOS_DEFECTO if e not in guardado] if guardado or ids else list(ESTADOS_DEFECTO)}
    return out


def resumen(p: dict) -> dict:
    """Solo conteos, para el panel."""
    return {c: {"ids": d["ids"], "con_datos": d["con_datos"], "sin_datos_pendientes": len(d["sin_datos"]), "sin_datos_rechazadas": len(d["rechazadas"]),
                "sin_vinculo_ecom": len(d["sin_vinculo"]), "sin_visitas": len(d["sin_visitas"]), "visitas_parciales": len(d["visitas_parciales"]), "visitas_ventana_2_anios": len(d["visitas_ventana_2_anios"]), "ventanas_faltantes": len(d["ventanas_faltantes"]),
                "estados_sin_ids": d["estados_sin_ids"]} for c, d in p.items()}


def faltantes(p: dict, pasos) -> list[str]:
    """Lo que sigue sin datos en las etapas que SÍ se corrieron (`pasos`), en palabras: sirve para decidir «completa» vs «completa con datos parciales». Las publicaciones que ML rechaza
    de forma definitiva no cuentan (no hay nada más que pedir)."""
    out = []
    for c, d in p.items():
        if "items" in pasos and (d["sin_datos"] or d["estados_sin_ids"]):
            out.append(f"items {c}: {len(d['sin_datos'])} sin datos")
        if "ventas" in pasos and d["ventanas_faltantes"]:
            out.append(f"ventas {c}: {len(d['ventanas_faltantes'])} ventanas sin bajar")
        if "visitas" in pasos and (d["sin_visitas"] or d["visitas_parciales"]):
            out.append(f"visitas {c}: {len(d['sin_visitas'])} sin visitas, {len(d['visitas_parciales'])} parciales")
        if "vinculos" in pasos and d["sin_vinculo"]:
            out.append(f"vínculos {c}: {len(d['sin_vinculo'])} sin consultar a Ecom")
    return out


def hay_pendientes(p: dict) -> bool:
    return any(d["sin_datos"] or d["sin_vinculo"] or d["sin_visitas"] or d["visitas_parciales"] or d["ventanas_faltantes"] or d["estados_sin_ids"] for d in p.values())


_RE_ID = re.compile(r"\b([A-Z]{3}\d{6,})\b")


def clasificar_fallos(filas: list[dict], alm, p: dict) -> dict:
    """Cada fallo -> 'resuelto' (lo que pidió ya está en la base), 'definitivo' (ML lo rechaza al pedirlo solo) o 'pendiente'. Devuelve conteos por tipo y por etapa."""
    cache: dict = {}

    def vis_pares(c):
        if c not in cache:
            cache[c] = {(r["tramo"], i) for r in alm.leer_jsonl(f"visitas_{c}.jsonl") for i in r["visitas"]}
        return cache[c]

    ventas = {c: ventanas_hechas(alm, c) for c in p}
    vinc_ids = {c: {r["id"] for r in alm.leer_jsonl(f"vinculos_{c}.jsonl")} for c in p}
    con = {c: ids_con_datos(alm, c) for c in p}
    cats, gt, rep = alm.leer_json("categorias.json", {}) or {}, alm.leer_json("catalogo_gtin.json", {}) or {}, alm.leer_json("reputacion.json", {}) or {}

    def estado(f: dict) -> str:
        e, c, d = f.get("etapa"), f.get("cuenta") or "", str(f.get("detalle") or "")
        if e == "items":
            m = _RE_ID.search(d)
            if m and c in p:
                return "resuelto" if m.group(1) in con[c] else "definitivo" if m.group(1) in p[c]["rechazadas"] else "pendiente"
        elif e == "visitas":
            m = re.match(r"tramo (\d+), (\S+)", d)
            if m and c in p:
                return "resuelto" if (int(m.group(1)), m.group(2)) in vis_pares(c) else "pendiente"
        elif e == "vinculos":
            return "resuelto" if d in vinc_ids.get(c, set()) else "pendiente"
        elif e == "ventas":
            m = re.match(r"(\d{4}-\d\d-\d\d)\.\.(\d{4}-\d\d-\d\d)", d)
            if m and c in p:
                return "resuelto" if (m.group(1), m.group(2)) in ventas[c] else "pendiente"
        elif e == "ids":
            m = re.match(r"estado=(\w+)", d)
            if m and c in p:
                return "pendiente" if m.group(1) in p[c]["estados_sin_ids"] else "resuelto"
        elif e == "categorias":
            return "resuelto" if d in cats else "pendiente"
        elif e == "catalogo":
            return "resuelto" if d in gt else "pendiente"
        elif e == "reputacion":
            return "resuelto" if c in rep else "pendiente"
        elif e == "tc":
            return "resuelto" if alm.leer_json("tc.json") else "pendiente"
        elif e == "ecom":
            return "resuelto" if alm.existe("ecom_catalogo.json") else "pendiente"
        return "pendiente"   # no se pudo asociar: se cuenta como pendiente (no se da por resuelto lo que no se puede comprobar)

    tot = {"resuelto": 0, "definitivo": 0, "pendiente": 0}
    por_etapa: dict[tuple, dict] = {}
    for f in filas:
        k = estado(f)
        tot[k] += 1
        x = por_etapa.setdefault((f.get("etapa", ""), f.get("cuenta", "")), {"resuelto": 0, "definitivo": 0, "pendiente": 0})
        x[k] += 1
    return {"total": len(filas), **tot, "por_etapa": [{"etapa": e, "cuenta": c, **v} for (e, c), v in sorted(por_etapa.items())]}
