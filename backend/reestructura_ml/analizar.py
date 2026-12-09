"""Análisis (puro, sin red): cruce publicación <-> SKU, métricas, percentiles, clasificación, catálogo y sectorización.

Una fila = una publicación (clave = ID de ML). Todo lo que sale de acá son PROPUESTAS: no se ejecuta nada.
"""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

from .ecom import _n, norm_sku
from . import pendientes as PEND
from .extraer import BORDES_VISITAS, Almacen
from .margen import FALTANTES, margen_de_fila, parametros_motor
from .params import cargar_params

CUENTAS = ("IT", "MT")
NOMBRE_CUENTA = {"IT": "GROUP", "MT": "ARG"}
CLASES = ("Estrella", "Estable", "Cayó", "Débil", "Muerta", "Sin clasificar")
TIPO_PUB = {"gold_pro": "Premium", "gold_special": "Clásica", "gold": "Oro", "silver": "Plata", "bronze": "Bronce", "free": "Gratuita"}
LOGISTICA = {"fulfillment": "Full", "cross_docking": "Colecta", "xd_drop_off": "Colecta + sucursal", "drop_off": "Sucursal", "self_service": "Flex",
             "default": "Acordar", "custom": "Propio"}


# ── carga ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def cargar(alm: Almacen) -> dict:
    meta = alm.leer_json("meta.json")
    ds = {"hoy": date.fromisoformat(meta["hoy"]), "items": {}, "ventas": {}, "visitas": {}}
    for c in CUENTAS:
        ds["items"][c] = {r["id"]: r for r in alm.leer_jsonl(f"items_{c}.jsonl")}
        v: dict[str, dict[str, list]] = {}
        vistas = set()
        for w in alm.leer_jsonl(f"ventas_{c}.jsonl"):
            if (w["desde"], w["hasta"]) in vistas:
                continue
            vistas.add((w["desde"], w["hasta"]))
            for iid, dias in w["datos"].items():
                for dia, (q, m) in dias.items():
                    x = v.setdefault(iid, {}).setdefault(dia, [0, 0.0])
                    x[0] += q
                    x[1] += m
        ds["ventas"][c] = v
        vis: dict[str, dict[int, int]] = {}
        for r in alm.leer_jsonl(f"visitas_{c}.jsonl"):
            for iid, n in r["visitas"].items():
                vis.setdefault(iid, {})[r["tramo"]] = n
        ds["visitas"][c] = vis
    ds["categorias"] = alm.leer_json("categorias.json", {})
    ds["catalogo_gtin"] = alm.leer_json("catalogo_gtin.json", {})
    ds["reputacion"] = alm.leer_json("reputacion.json", {})
    ds["fallos"] = alm.leer_jsonl("fallos.jsonl")
    ds["ids"] = {}
    for c in CUENTAS:
        g = alm.leer_json(f"ids_{c}.json", {}) or {}
        ds["ids"][c] = list(dict.fromkeys(i for e in g for i in g[e]))
    ds["vinculos"] = {c: {r["id"]: r for r in alm.leer_jsonl(f"vinculos_{c}.jsonl")} for c in CUENTAS}   # vinculación Ecom por publicación (etapa «vinculos»); vacío si no se bajó
    ds["pendientes"] = PEND.calcular(alm)
    return ds


def cargar_competencia(ruta: str | None) -> dict[str, dict]:
    """Opcional: export de la Base de Competencia ML con columnas sku, vendedores (cantidad), precio_min."""
    if not ruta:
        return {}
    out = {}
    with open(ruta, encoding="utf-8-sig", newline="") as f:
        muestra = f.read(2048)
        f.seek(0)
        for fila in csv.DictReader(f, delimiter=";" if muestra.count(";") > muestra.count(",") else ","):
            n = {_n(k): (v or "").strip() for k, v in fila.items() if k}
            if n.get("sku"):
                try:
                    out[norm_sku(n["sku"])] = {"vendedores": int(float(n.get("vendedores") or 0)), "precio_min": float((n.get("preciomin") or "0").replace(",", ".") or 0)}
                except ValueError:
                    pass
    return out


# ── paso 2: cruce publicación <-> SKU ───────────────────────────────────────────────────────────────────────────────────────────────
def _sku_de(d: dict) -> str | None:
    s = (d.get("seller_custom_field") or (d.get("attributes") or {}).get("SELLER_SKU") or "").strip()
    return s or None


def _variante_por_atributos(var: dict, madre_norm: str | None, inv: dict) -> str | None:
    """Cruza una variante de ML contra las variantes de Ecom del mismo SKU madre por atributos (color, talle, modelo…). Solo si el match es ÚNICO."""
    if not madre_norm:
        return None
    ml = {(_n(c["name"]), _n(c["value_name"])) for c in var.get("combinaciones") or [] if c.get("name") and c.get("value_name")}
    if not ml:
        return None
    cand = [k for k in inv["variantes_de"].get(madre_norm, []) if ml <= set(inv["por_sku"][k]["atributos"].items())]
    return inv["por_sku"][cand[0]]["sku"] if len(cand) == 1 else None


def _factor_ecom(row: dict | None):
    """La fila guardada de la etapa «vinculos» → el MISMO `FactorPack` que usa el módulo Full (`ml_full`). None = sin vincular en Ecom (o sin consulta)."""
    from ml_full import FactorPack
    return FactorPack(item_sku=dict(row["item_sku"]), variantes=list(row["variantes"])) if row and row.get("vinculada") else None


def _fila_ml(item: dict, cuenta: str, variacion: dict | None):
    from ml_full import ItemFullML
    attrs = {c["name"]: c["value_name"] for c in (variacion or {}).get("combinaciones") or [] if c.get("name") and c.get("value_name")} or None
    return ItemFullML(item_id=item["id"], cuenta=cuenta, sku=None, inventory_id=None, titulo=item.get("title") or "", variacion_attrs=attrs)


def resolver_sku(item: dict, inv: dict, vinc: dict[str, str], ecom: dict | None = None, cuenta: str = "") -> dict:
    """Prioridad: 1) seller_custom_field (publicación o variante), 2) Ecom (vínculo; variantes por atributos), 3) SKU madre + «variante sin resolver».
    Nunca se inventa un match."""
    iid = item["id"]
    sku_item = _sku_de(item)
    from ml_full import _resolver_vinculacion      # la resolución publicación/variación → (SKU, cantidad) del módulo Full: una sola lógica, no se duplica
    fp = _factor_ecom(ecom)
    pares_item, _vinculado, _inc = _resolver_vinculacion(_fila_ml(item, cuenta, None), fp) if fp else ([], False, None)
    ecom_item = [(sku, q) for sku, q, _p in pares_item] if fp and not (item.get("variations") and fp.variantes) else []
    madre = sku_item or vinc.get(iid.upper()) or (ecom_item[0][0] if len(ecom_item) == 1 else None)
    fuente_madre = "seller_custom_field" if sku_item else ("ecom" if madre else None)
    ecom_pares: dict[str, float] = {}               # {sku_norm: cantidad del pack según Ecom}
    kit = None
    variaciones = item.get("variations") or []
    skus: list[str] = []
    fuentes: set[str] = set()
    sin_resolver = 0
    if not variaciones:
        if madre:
            skus, fuentes = [madre], {fuente_madre}
        elif len(ecom_item) > 1:                    # Ecom vincula varios productos distintos a la publicación (kit): se usan todos, con su cantidad
            skus, fuentes = [x[0] for x in ecom_item], {"ecom"}
            kit = {norm_sku(sk): q for sk, q in ecom_item}
        ecom_pares = {norm_sku(sk): q for sk, q in ecom_item}
    else:
        for v in variaciones:
            s = _sku_de(v)
            if s:
                skus.append(s)
                fuentes.add("seller_custom_field")
                continue
            s = _variante_por_atributos(v, norm_sku(madre) if madre else None, inv)
            pv, vinculado, inc = (_resolver_vinculacion(_fila_ml(item, cuenta, v), fp) if fp and not s else ([], False, None))
            if not s and vinculado and pv:          # Ecom vinculó esta variación (por atributos) o, a nivel ítem, el producto de la publicación (como hace Full)
                skus.extend(x[0] for x in pv)
                fuentes.add("ecom (variante)" if inc is None else "ecom (a nivel ítem)")
                for sk, q, _p in pv:
                    ecom_pares[norm_sku(sk)] = q
                continue
            if s:
                skus.append(s)
                fuentes.add("ecom (atributos)")
            elif len(variaciones) == 1 and madre:
                skus.append(madre)
                fuentes.add(fuente_madre)
            else:
                sin_resolver += 1
        if sin_resolver and madre and not skus:
            skus, fuentes = [madre], {fuente_madre}
        elif sin_resolver and madre and madre not in skus:
            skus.append(madre)  # el madre queda además de las variantes que sí se resolvieron
    skus = list(dict.fromkeys(skus))
    if not skus:
        estado = "sin match"
    elif sin_resolver:
        estado = "variante sin resolver"
    else:
        estado = "ok"
    if madre and not ecom_pares and ecom_item:
        ecom_pares = {norm_sku(sk): q for sk, q in ecom_item}
    if not fp:
        vinculo = "sin consulta a Ecom" if ecom is None else "sin vincular en Ecom"
    elif ecom_pares and all(k in {norm_sku(x) for x in skus} for k in ecom_pares):
        vinculo = "coincide"
    else:
        vinculo = "distinto del SKU de ML"
    return {"skus": skus, "estado_match": estado, "variantes_sin_resolver": sin_resolver, "fuente_sku": " + ".join(sorted(f for f in fuentes if f)) or "", "sku_madre": madre,
            "ecom_pares": ecom_pares, "kit": kit, "vinculo_ecom": vinculo}


# ── paso 3: métricas, percentiles y clase ───────────────────────────────────────────────────────────────────────────────────────────
def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def metricas(item: dict, ventas: dict, visitas: dict | None, hoy: date, P: dict) -> dict:
    inicio = _d(item.get("start_time")) or _d(item.get("date_created")) or hoy
    activa = item.get("status") == "active" and (item.get("available_quantity") or 0) > 0
    fin = hoy if activa else min(_d(item.get("last_updated")) or hoy, hoy)
    por_off = {(hoy - _d(dia)).days: qm for dia, qm in ventas.items() if _d(dia)}

    def uni(a, b):
        return sum(q for off, (q, _m) in por_off.items() if a <= off < b)

    def activos(a, b):
        ini = max(hoy - timedelta(days=b - 1), inicio)
        f = min(hoy - timedelta(days=a), fin)
        return max(0, (f - ini).days + 1)

    def a90(unid, dias):
        return unid / dias * 90 if dias >= P["tendencia_dias_activos_min"] else None

    v90, v365, vyoy, vprev = uni(0, 90), uni(0, 365), uni(365, 455), uni(365, 730)
    act90, act365 = activos(0, 90), activos(0, 365)
    v90n = a90(v90, act90)
    base = a90(vprev, activos(365, 730))
    yoy = a90(vyoy, activos(365, 455))
    refs = [r for r in (base, yoy) if r is not None]
    pos = [r for r in refs if r > 0]
    tend = (v90n / min(pos)) if (v90n is not None and pos) else None
    if visitas and all(t in visitas for t in range(len(BORDES_VISITAS) - 1)):
        vis365 = sum(visitas[t] for t in range(4))
    else:
        vis365 = None
    ingresos365 = sum(m for off, (_q, m) in por_off.items() if off < 365)
    return {
        "edad_dias": (hoy - inicio).days, "ventas_90": v90, "ventas_365": v365, "ventas_yoy": vyoy, "ventas_prev": vprev, "ventas_monto_365": ingresos365,
        "dias_activos_365": act365, "velocidad_365": (v365 / act365) if act365 > 0 else None,
        "base90": base, "yoy90": yoy, "ref90_max": max(refs) if refs else None, "tendencia": tend,
        "visitas_365": vis365, "conversion": (v365 / vis365) if vis365 else None, "ultima_venta": max((_d(d) for d in ventas), default=None),
    }


def percentrank(x: float, grupo: list[float]) -> float:
    n = len(grupo)
    if n <= 1:
        return 50.0
    menos = sum(1 for g in grupo if g < x)
    iguales = sum(1 for g in grupo if g == x)
    return round((menos + (iguales - 1) / 2) / (n - 1) * 100, 1)


def clasificar(r: dict, P: dict) -> str:
    """Misma lógica que la fórmula de la columna «clase» de la planilla (leer `salida.formula_clase`): mantener ambas iguales."""
    if r["edad_dias"] < P["gracia_dias"]:
        return "Sin clasificar"
    if r["ventas_365"] == 0 and r["visitas_365"] is not None and r["visitas_365"] <= P["muerta_visitas_max"] and r["dias_activos_365"] >= P["muerta_dias_activos_min"]:
        return "Muerta"
    t, ref, p = r["tendencia"], r["ref90_max"], r["percentil"]
    if ref is not None and ref >= P["cayo_base90_min"] and t is not None and t <= P["cayo_tendencia_max"]:
        return "Cayó"
    if p is not None and p >= P["estrella_percentil_min"] and (t is None or t >= P["estrella_tendencia_min"]):
        return "Estrella"
    if p is not None and p >= P["estable_percentil_min"]:
        return "Estable"
    return "Estable" if (t is not None and t >= P["alza_tendencia"] and r["ventas_90"] >= P["alza_ventas90_min"]) else "Débil"


def asignar_percentiles(filas: list[dict], P: dict) -> None:
    """Percentil de velocidad (u./día con stock activo, 365 días) dentro de categoría y cuenta; categorías chicas se miden contra toda la cuenta."""
    def elegible(f):
        return f["edad_dias"] >= P["gracia_dias"] and f["velocidad_365"] is not None
    por_cat: dict[tuple, list[float]] = defaultdict(list)
    por_cta: dict[str, list[float]] = defaultdict(list)
    for f in filas:
        if elegible(f):
            por_cat[(f["cuenta_codigo"], f["categoria_id"])].append(f["velocidad_365"])
            por_cta[f["cuenta_codigo"]].append(f["velocidad_365"])
    for f in filas:
        f["percentil"], f["percentil_ambito"] = None, ""
        if not elegible(f):
            continue
        g = por_cat[(f["cuenta_codigo"], f["categoria_id"])]
        if len(g) >= P["percentil_min_publicaciones_categoria"]:
            f["percentil"], f["percentil_ambito"] = percentrank(f["velocidad_365"], g), "categoría"
        else:
            f["percentil"], f["percentil_ambito"] = percentrank(f["velocidad_365"], por_cta[f["cuenta_codigo"]]), "cuenta (categoría chica)"


# ── catálogo ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _gtin(item: dict) -> str | None:
    cands = [item["attributes"].get("GTIN") or item["attributes"].get("EAN")] + [(v["attributes"].get("GTIN") or v["attributes"].get("EAN")) for v in item["variations"]]
    cands = [re.sub(r"\D", "", c) for c in cands if c]
    return cands[0] if cands else None


def analizar_catalogo(filas: list[dict], ds: dict) -> list[dict]:
    """Un producto de catálogo por SKU; TODAS las publicaciones del SKU deben quedar vinculadas a él (aunque compitan entre sí: no se evalúa
    competencia interna). Devuelve el reporte plano de incidencias; los campos `catalogo_*` quedan en cada fila. La vinculación es ESCRITURA y
    no se hace acá: queda como «vincular a catálogo»."""
    por_sku: dict[str, list[dict]] = defaultdict(list)
    for f in filas:
        for k in f["skus_norm"]:
            por_sku[k].append(f)
    reporte: list[dict] = []
    for k, rows in por_sku.items():
        vinculados = Counter(r["catalogo_actual"] for r in rows if r["catalogo_actual"])
        sku_txt = next(s for r in rows for s, kn in zip(r["skus"], r["skus_norm"]) if kn == k)
        consenso = vinculados.most_common(1)[0][0] if vinculados else None
        hay_candidato = {}
        for r in rows:
            if not r["catalogo_actual"]:
                g = r["gtin"]
                cands = ds["catalogo_gtin"].get(g) if g else None
                hay_candidato[r["id"]] = cands
        destino = consenso or next((c[0] for c in hay_candidato.values() if c), None)
        for r in rows:
            if r["catalogo_actual"]:
                if len(vinculados) > 1:
                    est, mot = "inconsistente", f"vinculada a {r['catalogo_actual']} pero el SKU tiene {len(vinculados)} productos distintos: {', '.join(sorted(vinculados))}"
                    r["catalogo_destino"] = consenso
                else:
                    est, mot = "vinculada", ""
                    r["catalogo_destino"] = r["catalogo_actual"]
            else:
                cands = hay_candidato.get(r["id"])
                if consenso:
                    est, mot, r["catalogo_destino"] = "vincular a catálogo", f"otras publicaciones del SKU ya están en {consenso}", consenso
                elif cands:
                    est, mot, r["catalogo_destino"] = "vincular a catálogo", f"existe producto de catálogo para el GTIN: {', '.join(cands[:3])}", destino
                elif r["gtin"] and cands is not None:
                    est, mot = "sin catálogo en ML", f"el GTIN {r['gtin']} no tiene producto de catálogo activo"
                    r["catalogo_destino"] = None
                else:
                    est, mot = "no verificable", "sin GTIN en la publicación ni en sus variantes: faltan atributos para buscar el producto de catálogo"
                    r["catalogo_destino"] = None
            r["catalogo_estado"], r["catalogo_motivo"] = est, mot
        # reporte: una línea por SKU con problema + una por publicación no vinculada / inconsistente
        if not consenso and not destino:
            reporte.append({"tipo": "SKU sin producto de catálogo disponible", "sku": sku_txt, "id_publicacion": "", "cuenta": "", "detalle": f"{len(rows)} publicaciones; " + ("sin GTIN en ninguna" if all(not r["gtin"] for r in rows) else "los GTIN no tienen producto de catálogo")})
        for r in rows:
            if r["catalogo_estado"] == "inconsistente":
                reporte.append({"tipo": "Vinculada a un catálogo distinto al del resto del SKU", "sku": sku_txt, "id_publicacion": r["id"], "cuenta": r["cuenta"], "detalle": r["catalogo_motivo"]})
            elif r["catalogo_estado"] in ("vincular a catálogo", "sin catálogo en ML", "no verificable"):
                reporte.append({"tipo": "Publicación no vinculada a catálogo", "sku": sku_txt, "id_publicacion": r["id"], "cuenta": r["cuenta"], "detalle": f"{r['catalogo_estado']}: {r['catalogo_motivo']}"})
    return reporte


# ── armado de filas ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def motivos_incompletos(it: dict, f: dict, ventanas_falta: int, rechazo: dict | None) -> list[str]:
    """Qué datos le faltan a una publicación. Un dato faltante NUNCA es 0 ni motivo para eliminar: la fila queda marcada y va a «revisar»."""
    out = []
    if "price" not in it and "status" not in it:
        out.append(f"sin datos de ítem (precio, estado, stock, tipo, categoría, GTIN){': ML la rechazó (HTTP %s)' % rechazo.get('http') if rechazo else ''}")
    else:
        falta = [n for n, k in (("precio", "price"), ("estado", "status"), ("categoría", "category_id"), ("tipo de publicación", "listing_type_id")) if it.get(k) in (None, "")]
        if falta:
            out.append("ítem sin " + ", ".join(falta))
    if f["visitas_365"] is None:
        out.append("sin visitas completas (faltan tramos)")
    if ventanas_falta:
        out.append(f"ventas incompletas ({ventanas_falta} ventana(s) de la cuenta sin bajar: las ventas están subestimadas)")
    return out


def construir_filas(ds: dict, inv: dict, vinc: dict, P: dict, costos: dict | None = None, cantidades: dict | None = None) -> list[dict]:
    hoy = ds["hoy"]
    par = parametros_motor(P)
    costos = costos if costos is not None else {k: {"sku": v["sku"], "costo_usd": v["costo_usd"], "iva_factor": v["iva_factor"], "estado": "ok" if v["costo_usd"] else "sin_costo"} for k, v in inv["por_sku"].items()}
    filas = []
    for c in CUENTAS:
        ventanas_falta = len((ds.get("pendientes") or {}).get(c, {}).get("ventanas_faltantes") or [])
        rech = (ds.get("pendientes") or {}).get(c, {}).get("rechazadas") or {}
        sin_item = [i for i in ds.get("ids", {}).get(c, []) if i not in ds["items"][c]]
        for iid, it in list(ds["items"][c].items()) + [(i, {"id": i, "attributes": {}, "variations": []}) for i in sin_item]:
            m = metricas(it, ds["ventas"][c].get(iid, {}), ds["visitas"][c].get(iid), hoy, P)
            sku = resolver_sku(it, inv, vinc, ds.get("vinculos", {}).get(c, {}).get(iid), c)
            cat = ds["categorias"].get(it.get("category_id") or "", {})
            f = {
                "cuenta_codigo": c, "cuenta": NOMBRE_CUENTA[c], "id": iid, "titulo": it.get("title"), "estado_ml": it.get("status"), "precio": it.get("price"),
                "precio_tachado": it.get("original_price"), "tags": it.get("tags") or [],
                "stock": it.get("available_quantity") or 0, "categoria_id": it.get("category_id"), "categoria": cat.get("name") or it.get("category_id"),
                "categoria_ruta": cat.get("ruta") or "", "forma_venta": f"{TIPO_PUB.get(it.get('listing_type_id'), it.get('listing_type_id') or '?')} · {LOGISTICA.get(it.get('logistic_type'), it.get('logistic_type') or 'sin dato')}",
                "es_full": it.get("logistic_type") == "fulfillment", "skus": sku["skus"], "skus_norm": [norm_sku(s) for s in sku["skus"]], "sku": " | ".join(sku["skus"]),
                "estado_match": sku["estado_match"], "variantes_sin_resolver": sku["variantes_sin_resolver"], "fuente_sku": sku["fuente_sku"],
                "ecom_pares": sku["ecom_pares"], "kit": sku["kit"], "vinculo_ecom": sku["vinculo_ecom"],
                "catalogo_actual": it.get("catalog_product_id"), "gtin": _gtin(it), "permalink": it.get("permalink"), **m,
            }
            f["datos_incompletos"] = motivos_incompletos(it, f, ventanas_falta, rech.get(iid))
            margen_de_fila(f, costos, cantidades or {}, P, par)
            filas.append(f)
    asignar_percentiles(filas, P)
    for f in filas:
        f["clase"] = clasificar(f, P)
    return filas


# ── sectorización ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def sectorizar(filas: list[dict], ds: dict, competencia: dict) -> tuple[list[dict], dict[str, str]]:
    """Por categoría: ventas, margen neto, reputación y competencia por cuenta. La cuenta se propone por MARGEN NETO $ (margen unitario del motor × unidades vendidas en 365 días,
    o sea ponderado por ventas), no por ventas en $. Si ninguna cuenta tiene margen calculable en la categoría no se propone con otro criterio: queda donde está."""
    skus_por_cuenta: dict[str, set] = {c: set() for c in CUENTAS}
    for f in filas:
        skus_por_cuenta[f["cuenta_codigo"]].update(f["skus_norm"])
    ambas = skus_por_cuenta["IT"] & skus_por_cuenta["MT"]
    for f in filas:
        f["sku_en_ambas"] = bool(set(f["skus_norm"]) & ambas)
    rep = {c: (lambda r: f"{r.get('level_id') or 'sin dato'} · {r.get('power_seller_status') or 'sin medalla'}")(ds["reputacion"].get(c, {})) for c in CUENTAS}
    cats: dict[str, dict] = {}
    for f in filas:
        k = f["categoria_id"] or "(sin categoría)"
        c = cats.setdefault(k, {"categoria_id": k, "categoria": f["categoria"], "ruta": f["categoria_ruta"], **{f"{x}_{c}": 0 for c in CUENTAS for x in ("pub", "ventas", "monto", "marg", "vn", "monto_m")}, "skus": set()})
        cc = f["cuenta_codigo"]
        c[f"pub_{cc}"] += 1
        c[f"ventas_{cc}"] += f["ventas_365"]
        c[f"monto_{cc}"] += f["ventas_monto_365"]
        if f["margen_total_365"] is not None:
            c[f"marg_{cc}"] += f["margen_total_365"]
            c[f"vn_{cc}"] += f["venta_neta_365"]
            c[f"monto_m_{cc}"] += f["ventas_monto_365"]
        c["skus"].update(f["skus_norm"])
    propuesta: dict[str, str] = {}
    out = []
    for k, c in cats.items():
        actual = "IT" if c["pub_IT"] >= c["pub_MT"] else "MT"
        cob = {x: (c[f"monto_m_{x}"] / c[f"monto_{x}"]) if c[f"monto_{x}"] else None for x in CUENTAS}
        pct = {x: (c[f"marg_{x}"] / c[f"vn_{x}"]) if c[f"vn_{x}"] else None for x in CUENTAS}
        if c["vn_IT"] == 0 and c["vn_MT"] == 0:
            prop, motivo = actual, "sin margen calculable en ninguna cuenta (falta costo/IVA o sin ventas): no se propone; queda donde tiene más publicaciones"
        else:
            mi, mm = c["marg_IT"], c["marg_MT"]
            prop = actual if mi == mm else ("IT" if mi > mm else "MT")
            otro = "MT" if prop == "IT" else "IT"
            txt = lambda x: f"{pct[x]:.1%}" if pct[x] is not None else "sin dato"  # noqa: E731
            motivo = (f"{NOMBRE_CUENTA[prop]}: margen neto ${c[f'marg_{prop}']:,.0f} ({txt(prop)}) vs {NOMBRE_CUENTA[otro]} ${c[f'marg_{otro}']:,.0f} ({txt(otro)}) en 365 días")
            parcial = [f"{NOMBRE_CUENTA[x]} {cob[x]:.0%}" for x in CUENTAS if cob[x] is not None and cob[x] < 0.999]
            if parcial:
                motivo += f"; margen calculado sobre parte de las ventas ({', '.join(parcial)})"
        propuesta[k] = prop
        skus_cat_it = {s for f in filas if f["categoria_id"] == k and f["cuenta_codigo"] == "IT" for s in f["skus_norm"]}
        skus_cat_mt = {s for f in filas if f["categoria_id"] == k and f["cuenta_codigo"] == "MT" for s in f["skus_norm"]}
        comp = [competencia[s] for s in c["skus"] if s in competencia]
        out.append({**{kk: vv for kk, vv in c.items() if kk != "skus"}, "cobertura_IT": cob["IT"], "cobertura_MT": cob["MT"], "cuenta_actual": NOMBRE_CUENTA["IT" if c["pub_IT"] >= c["pub_MT"] else "MT"],
                    "cuenta_propuesta": NOMBRE_CUENTA[prop], "motivo": motivo, "skus_en_ambas": len(skus_cat_it & skus_cat_mt),
                    "reputacion_IT": rep["IT"], "reputacion_MT": rep["MT"],
                    "skus_con_competidores": len(comp) if competencia else None, "competidores_prom": (sum(x["vendedores"] for x in comp) / len(comp)) if comp else None})
    out.sort(key=lambda x: -(x["marg_IT"] + x["marg_MT"]))
    return out, propuesta


# ── decisión propuesta ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def proponer_decisiones(filas: list[dict], propuesta_cat: dict[str, str]) -> None:
    por_sku_cuenta: dict[tuple, list[dict]] = defaultdict(list)
    for f in filas:
        for k in f["skus_norm"]:
            por_sku_cuenta[(k, f["cuenta_codigo"])].append(f)
    for f in filas:
        cl, motivo = f["clase"], ""
        if f["estado_match"] == "sin match":
            dec, motivo = "revisar", "sin SKU: no se pudo cruzar con seller_custom_field ni con Ecom (revisión manual, no se elimina automáticamente)"
        elif f["estado_match"] == "variante sin resolver":
            dec, motivo = "revisar", f"{f['variantes_sin_resolver']} variante(s) sin resolver contra Ecom (revisión manual, no se elimina automáticamente)"
        elif cl == "Sin clasificar":
            dec, motivo = "mantener", f"período de gracia ({f['edad_dias']} días de vida)"
        elif cl == "Muerta":
            dec, motivo = "eliminar", f"sin ventas en 365 días con stock activo y {f['visitas_365']} visitas"
        elif cl == "Cayó":
            dec, motivo = "revisar", f"cayó: ventas 90 días al {f['tendencia']:.0%} de lo esperado (referencia {f['ref90_max']:.1f} u./90 días)"
        elif cl == "Débil":
            hermanas = [h for k in f["skus_norm"] for h in por_sku_cuenta[(k, f["cuenta_codigo"])] if h["id"] != f["id"] and h["clase"] in ("Estrella", "Estable")]
            if hermanas:
                dec, motivo = "fusionar", f"percentil {f['percentil']:.0f} y el SKU tiene otra publicación {hermanas[0]['clase']} en la misma cuenta ({hermanas[0]['id']})"
            else:
                dec, motivo = "revisar", f"percentil bajo ({f['percentil'] if f['percentil'] is not None else 'sin dato'}) y es la única publicación del SKU en la cuenta"
        else:
            dec, motivo = "mantener", f"{cl.lower()} (percentil {f['percentil']:.0f})"
        # catálogo: solo suma si la publicación sigue
        if dec == "mantener" and f["catalogo_estado"] == "vincular a catálogo":
            dec, motivo = "vincular a catálogo", motivo + f"; vincular a {f['catalogo_destino']}"
        elif dec == "mantener" and f["catalogo_estado"] == "inconsistente":
            dec, motivo = "corregir", motivo + "; " + f["catalogo_motivo"]
        # SKU en ambas cuentas: no se decide solo
        destino = propuesta_cat.get(f["categoria_id"] or "(sin categoría)")
        f["cuenta_destino"] = NOMBRE_CUENTA.get(destino, "")
        if f["sku_en_ambas"] and dec in ("mantener", "vincular a catálogo", "corregir", "fusionar") and destino and f["cuenta_codigo"] != destino:
            dec, motivo = "revisar", f"SKU publicado en ambas cuentas; la categoría se propone en {NOMBRE_CUENTA[destino]}. " + motivo
        # Margen neto negativo: se propone corregir el PRECIO, nunca eliminar solo por esto (pedido de Maxx). OJO: CRITERIOS_MARGEN §8 dice que vender a pérdida es una decisión
        # humana frecuente y válida (mercadería vieja, sacar stock): por eso es una propuesta a revisar, no un bloqueo.
        if f["margen_monto"] is not None and f["margen_monto"] < 0:
            dec, motivo = "corregir", f"margen neto negativo ({f['margen_pct']:.1%}, ${f['margen_monto']:,.0f} por unidad a ${f['precio']:,.0f}): corregir el precio. Antes: {dec}; {motivo}"
        if f.get("datos_incompletos"):
            dec, motivo = "revisar", "DATOS INCOMPLETOS: " + "; ".join(f["datos_incompletos"]) + ". No se decide con datos faltantes (nunca se elimina ni se toma como 0). Antes: " + dec + "; " + motivo
        f["decision"], f["motivo"] = dec, motivo


def estructura_final(filas: list[dict], propuesta_cat: dict[str, str]) -> list[dict]:
    """Una fila por SKU: cuenta destino y qué pasa con sus publicaciones (con las decisiones propuestas)."""
    por_sku: dict[str, list[dict]] = defaultdict(list)
    for f in filas:
        for k in f["skus_norm"]:
            por_sku[k].append(f)
    out = []
    for k, rows in por_sku.items():
        sku_txt = next(s for r in rows for s, kn in zip(r["skus"], r["skus_norm"]) if kn == k)
        dom = max(rows, key=lambda r: r["ventas_monto_365"])
        dest = propuesta_cat.get(dom["categoria_id"] or "(sin categoría)", dom["cuenta_codigo"])
        hoy_en = sorted({r["cuenta"] for r in rows})
        cont = Counter(r["decision"] for r in rows)
        prod = Counter(r["catalogo_destino"] for r in rows if r["catalogo_destino"])
        estados = {r["catalogo_estado"] for r in rows}
        cat_est = "inconsistente" if "inconsistente" in estados else ("vinculado" if estados == {"vinculada"} else ("vincular" if "vincular a catálogo" in estados else ("sin catálogo en ML" if "sin catálogo en ML" in estados else "no verificable")))
        mantener = [r for r in rows if r["decision"] not in ("eliminar",)]
        principal = max(mantener or rows, key=lambda r: (r["velocidad_365"] or 0, r["ventas_365"]))
        out.append({"sku": sku_txt, "categoria": dom["categoria"], "cuentas_hoy": " + ".join(hoy_en), "cuenta_destino": NOMBRE_CUENTA[dest],
                    "movimiento": "unificar (hoy en ambas)" if len(hoy_en) > 1 else ("queda" if hoy_en[0] == NOMBRE_CUENTA[dest] else f"migrar de {hoy_en[0]} a {NOMBRE_CUENTA[dest]}"),
                    "publicaciones": len(rows), "pub_GROUP": sum(r["cuenta_codigo"] == "IT" for r in rows), "pub_ARG": sum(r["cuenta_codigo"] == "MT" for r in rows),
                    "mantener": cont["mantener"], "vincular_catalogo": cont["vincular a catálogo"], "corregir": cont["corregir"], "fusionar": cont["fusionar"],
                    "eliminar": cont["eliminar"], "revisar": cont["revisar"], "producto_catalogo": prod.most_common(1)[0][0] if prod else "", "catalogo_estado": cat_est,
                    "publicacion_principal": principal["id"], "ventas_365": sum(r["ventas_365"] for r in rows)})
    out.sort(key=lambda x: -x["ventas_365"])
    return out


# ── reportes ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def reportes(filas: list[dict], estructura: list[dict], cat_rep: list[dict]) -> dict:
    r: dict = {"total": len(filas)}
    r["sin_match"] = [f["id"] for f in filas if f["estado_match"] == "sin match"]
    r["variantes_sin_resolver"] = [f["id"] for f in filas if f["estado_match"] == "variante sin resolver"]
    r["skus_sin_catalogo"] = [e["sku"] for e in estructura if e["catalogo_estado"] in ("sin catálogo en ML",)]
    r["skus_no_verificables"] = [e["sku"] for e in estructura if e["catalogo_estado"] == "no verificable"]
    r["skus_en_ambas"] = [e["sku"] for e in estructura if e["movimiento"].startswith("unificar")]
    r["clases"] = {c: Counter(f["clase"] for f in filas if f["cuenta_codigo"] == c) for c in CUENTAS}
    r["decisiones"] = Counter(f["decision"] for f in filas)
    dec = {}
    for c in CUENTAS:
        ps = sorted(f["percentil"] for f in filas if f["cuenta_codigo"] == c and f["percentil"] is not None)
        hist = [0] * 10
        for p in ps:
            hist[min(int(p // 10), 9)] += 1
        tend = sorted(f["tendencia"] for f in filas if f["cuenta_codigo"] == c and f["tendencia"] is not None)
        vel = sorted(f["velocidad_365"] for f in filas if f["cuenta_codigo"] == c and f["velocidad_365"] is not None)

        def q(xs, p):
            return xs[min(int(len(xs) * p), len(xs) - 1)] if xs else None
        dec[c] = {"histograma": hist, "n_con_percentil": len(ps), "tendencia_q": {p: q(tend, p / 100) for p in (10, 25, 50, 75, 90)}, "velocidad_q": {p: q(vel, p / 100) for p in (10, 25, 50, 75, 90)},
                  "sin_percentil": sum(1 for f in filas if f["cuenta_codigo"] == c and f["percentil"] is None)}
    r["distribucion"] = dec
    r["catalogo"] = Counter(x["tipo"] for x in cat_rep)
    r["margen_sin_calcular"] = Counter(f["margen_motivo"].split(":")[-1].strip() if f["margen_motivo"] and ":" in f["margen_motivo"] else f["margen_motivo"] for f in filas if f["margen_monto"] is None)
    r["margen_negativo"] = [f["id"] for f in filas if f["margen_monto"] is not None and f["margen_monto"] < 0]
    r["datos_incompletos"] = {c: sum(1 for f in filas if f["cuenta_codigo"] == c and f.get("datos_incompletos")) for c in CUENTAS}
    r["faltantes_modulo"] = FALTANTES
    return r


def cargar_tc(alm: Almacen, tc: float | None = None, tc_fecha: str | None = None) -> dict:
    """TC del margen: el que consultó `extraer` (BNA dólar billete venta, como el motor; si el BNA no respondió, el último guardado) o el que se pase a mano.
    Nunca se asume uno: sin TC no hay costo en pesos."""
    if tc:
        return {"tc": float(tc), "fecha": tc_fecha or "(sin fecha: cargado a mano)", "origen": "cargado a mano"}
    d = alm.leer_json("tc.json")
    if not d:
        raise SystemExit("Falta el TC: correr `extraer --pasos tc` (lo toma del BNA igual que el motor) o pasar --tc VALOR --tc-fecha AAAA-MM-DD.")
    return {"tc": float(d["tc"]), "fecha": d["fecha"], "origen": d["origen"]}


def analizar(alm: Almacen, inv: dict, vinc: dict, P: dict | None = None, competencia: dict | None = None, costos: dict | None = None,
             cantidades: dict | None = None, tc: dict | None = None, origen_criterios: str = "") -> dict:
    P = dict(P or cargar_params())
    tc = tc or cargar_tc(alm)
    P["tc"] = tc["tc"]
    ds = cargar(alm)
    filas = construir_filas(ds, inv, vinc, P, costos, cantidades)
    cat_rep = analizar_catalogo(filas, ds)
    sect, propuesta = sectorizar(filas, ds, competencia or {})
    proponer_decisiones(filas, propuesta)
    est = estructura_final(filas, propuesta)
    return {"P": P, "tc": tc, "origen_criterios": origen_criterios, "ds": ds, "filas": filas, "catalogo": cat_rep, "sectorizacion": sect, "estructura": est, "reportes": reportes(filas, est, cat_rep)}
