"""Consultas de SOLO LECTURA para los informes C y D (precios mayoristas y costo de envío). Solo admin, sin X-ERP-Key (son GET).

- `GET /ml-consulta/publicacion?mla=MLA…&cuenta=IT|MT`: precios por escala (`GET /items/{id}/prices` con `show-all-prices`), datos de la publicación
  y una prueba de cotización de envío (`/items/{id}/shipping_options`). Devuelve lo que ML responde, sin tokens. No escribe nada en ML.
- `GET /ml-consulta/envio-real?dias=90&sku=…`: tabla de costo de envío real por SKU y tramo de UNIDADES de la orden, sobre las órdenes ya
  bajadas (`venta_ecom`). Cálculo puro en `tabla_envio_real` (sin base ni red, testeable).

Criterios de la tabla (pedido de Maxx):
- solo órdenes de Mercado Libre, de UN solo SKU (sin reparto entre líneas) y que NO sean Full (el Full va aparte);
- tramos por unidades de la orden: 1, 2-5, 6-11, 12+;
- mínimo 5 órdenes por tramo; se informa N, mediana, p25-p75, mínimo y máximo;
- outliers: regla de Tukey (fuera de [p25 − 1,5·IQR, p75 + 1,5·IQR]) y se informa cuántos se descartaron;
- el costo se toma de las órdenes con envío a cargo del vendedor (`costo_envio > 0`); las de costo 0 (lo pagó el comprador o no hubo cargo)
  se cuentan aparte (`sin_cargo`) para no bajar la mediana de lo que SÍ cobra ML.
"""
from __future__ import annotations

from datetime import date, timedelta
from statistics import median

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

router = APIRouter(prefix="/ml-consulta", tags=["ml-consulta"])

TRAMOS = [(1, 1, "1"), (2, 5, "2-5"), (6, 11, "6-11"), (12, None, "12+")]
MINIMO_ORDENES = 5
CUENTAS = ("IT", "MT")


def tramo_de(unidades: int) -> str | None:
    for desde, hasta, nombre in TRAMOS:
        if unidades >= desde and (hasta is None or unidades <= hasta):
            return nombre
    return None


def _cuantil(xs: list[float], q: float) -> float:
    """Interpolación lineal (igual que numpy.percentile por defecto)."""
    xs = sorted(xs)
    if len(xs) == 1:
        return float(xs[0])
    pos = q * (len(xs) - 1)
    i = int(pos)
    f = pos - i
    return float(xs[i] + (xs[min(i + 1, len(xs) - 1)] - xs[i]) * f)


def _sin_outliers(xs: list[float]) -> tuple[list[float], int]:
    if len(xs) < MINIMO_ORDENES:
        return list(xs), 0
    q1, q3 = _cuantil(xs, 0.25), _cuantil(xs, 0.75)
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    ok = [x for x in xs if lo <= x <= hi]
    return ok, len(xs) - len(ok)


def _es_ml(canal: str | None) -> bool:
    return "mercadolibre" in (canal or "").lower().replace(" ", "")


def _un_solo_sku(skus: str | None) -> str | None:
    toks = [t.strip().lower() for t in (skus or "").split(",") if t.strip()]
    return toks[0] if toks and len(set(toks)) == 1 and len(toks) == 1 else None


def tabla_envio_real(filas: list[dict], hoy: date, dias: int, minimo: int = MINIMO_ORDENES, factores: dict | None = None) -> dict:
    """`filas`: dicts con `skus_vendidos, unidades, costo_envio, es_full, canal_de_venta, fecha` (y `item_ml` si hay `factores`).
    `factores` (opcional): {item_ml: unidades base por unidad vendida de esa publicación (pack = su cantidad), None si no se pudo resolver}. Con `factores`, el tramo
    se mide en UNIDADES BASE (unidades × factor) y las órdenes cuya publicación no tiene vínculo se descartan (`sin_vinculo`). Devuelve
    {"ventana_dias", "descartadas": {motivo: n}, "tramos": [{sku, tramo, n_ordenes, n_usadas, outliers, sin_cargo, mediana, p25, p75, min, max, suficiente}]}."""
    desde = hoy - timedelta(days=dias)
    desc = {"fuera_de_ventana": 0, "no_ml": 0, "full_o_sin_dato": 0, "varios_sku": 0, "sin_unidades": 0}
    if factores is not None:
        desc["sin_vinculo"] = 0
    grupos: dict[tuple[str, str], list[float]] = {}
    sin_cargo: dict[tuple[str, str], int] = {}
    for f in filas:
        fecha = f.get("fecha")
        if not fecha or fecha < desde:
            desc["fuera_de_ventana"] += 1
            continue
        if not _es_ml(f.get("canal_de_venta")):
            desc["no_ml"] += 1
            continue
        if f.get("es_full") is not False:           # Full, o sin el dato: no se mezcla
            desc["full_o_sin_dato"] += 1
            continue
        sku = _un_solo_sku(f.get("skus_vendidos"))
        if not sku:
            desc["varios_sku"] += 1
            continue
        u = int(f.get("unidades") or 0)
        if factores is not None and u >= 1:
            fac = factores.get(f.get("item_ml"))
            if not fac:
                desc["sin_vinculo"] += 1
                continue
            u *= int(fac)
        t = tramo_de(u) if u >= 1 else None
        if not t:
            desc["sin_unidades"] += 1
            continue
        c = float(f.get("costo_envio") or 0)
        clave = (sku, t)
        if c > 0:
            grupos.setdefault(clave, []).append(c)
        else:
            sin_cargo[clave] = sin_cargo.get(clave, 0) + 1
            grupos.setdefault(clave, [])
    out = []
    for (sku, t), xs in sorted(grupos.items()):
        usadas, fuera = _sin_outliers(xs)
        ok = len(usadas) >= minimo
        out.append({
            "sku": sku, "tramo": t, "n_ordenes": len(xs) + sin_cargo.get((sku, t), 0), "con_cargo": len(xs), "n_usadas": len(usadas),
            "outliers": fuera, "sin_cargo": sin_cargo.get((sku, t), 0), "suficiente": ok,
            "mediana": round(median(usadas), 2) if usadas else None,
            "p25": round(_cuantil(usadas, 0.25), 2) if usadas else None, "p75": round(_cuantil(usadas, 0.75), 2) if usadas else None,
            "min": round(min(usadas), 2) if usadas else None, "max": round(max(usadas), 2) if usadas else None,
        })
    return {"ventana_dias": dias, "minimo_ordenes": minimo, "descartadas": desc, "tramos": out}


def comparar_ventanas(filas: list[dict], hoy: date, ventanas: tuple[int, int] = (90, 180), factores: dict | None = None) -> list[dict]:
    """Mediana por (sku, tramo) en las dos ventanas y su diferencia relativa (solo donde ambas tienen muestra suficiente)."""
    a, b = (tabla_envio_real(filas, hoy, d, factores=factores) for d in ventanas)
    idx_b = {(r["sku"], r["tramo"]): r for r in b["tramos"]}
    res = []
    for r in a["tramos"]:
        o = idx_b.get((r["sku"], r["tramo"]))
        if not o or not (r["suficiente"] and o["suficiente"]):
            continue
        dif = (r["mediana"] - o["mediana"]) / o["mediana"] * 100 if o["mediana"] else None
        res.append({"sku": r["sku"], "tramo": r["tramo"], f"mediana_{ventanas[0]}": r["mediana"], f"mediana_{ventanas[1]}": o["mediana"],
                    f"n_{ventanas[0]}": r["n_usadas"], f"n_{ventanas[1]}": o["n_usadas"], "dif_pct": None if dif is None else round(dif, 1)})
    return res


# ── Factor de pack (vínculo de Ecom) ──────────────────────────────────────────

_FACTOR_CACHE: dict[str, int | None] = {}      # item_ml -> unidades base por unidad vendida (None = sin vínculo resoluble); vive mientras corra el proceso


def factor_de_vinculo(fp, sku: str | None = None) -> int | None:
    """Unidades base por unidad vendida según la vinculación de Ecom (`FactorPack`): una sola cantidad posible → esa; si Ecom no vincula o hay varias
    cantidades distintas (variantes con cantidades diferentes y no se sabe cuál) → None (no se adivina)."""
    if fp is None:
        return None
    qs = {int(q) for q in (getattr(fp, "item_sku", None) or {}).values() if q}
    if not qs and getattr(fp, "variantes", None):
        qs = {int(v["qty"]) for v in fp.variantes if v.get("qty") and (not sku or str(v.get("sku") or "").strip().lower() == sku)}
    return qs.pop() if len(qs) == 1 else None


def resolver_factores(item_ids: list[str], factor_fn, maximo: int = 120, cache: dict | None = None) -> dict:
    """Resuelve el factor de cada publicación con `factor_fn(item_id)` (una consulta a Ecom por publicación, solo lectura), con tope por llamada:
    lo resuelto queda en caché y una nueva llamada sigue donde quedó. Devuelve {"factores", "pendientes", "error"}."""
    cache = _FACTOR_CACHE if cache is None else cache
    hechos, error = 0, None
    for iid in item_ids:
        if iid in cache:
            continue
        if hechos >= maximo:
            break
        try:
            cache[iid] = factor_fn(iid)
        except Exception as ex:                           # noqa: BLE001 — se informa el tipo, nunca secretos
            error = type(ex).__name__
            break
        hechos += 1
    return {"factores": {i: cache[i] for i in item_ids if i in cache}, "pendientes": sum(1 for i in item_ids if i not in cache), "error": error}


# ── Lectura de una publicación ────────────────────────────────────────────────

def _precio_publico(p: dict) -> dict:
    c = p.get("conditions") or {}
    return {"id": p.get("id"), "tipo": p.get("type"), "monto": p.get("amount"), "regular": p.get("regular_amount"), "moneda": p.get("currency_id"),
            "min_unidades": c.get("min_purchase_unit"), "max_unidades": c.get("max_purchase_unit"), "contexto": c.get("context_restrictions"),
            "desde": c.get("start_time"), "hasta": c.get("end_time"), "mayorista": bool(c.get("min_purchase_unit"))}


CONFIRMADO, SUPUESTO = "CONFIRMADO", "SUPUESTO"
BASE = "https://api.mercadolibre.com"
AVISO_AJENA = "Las escalas de otros vendedores no se pueden leer por API."


def _intento(ml, via: str, ruta: str, params: dict, headers: dict) -> tuple[dict, dict | None]:
    """Una lectura GET a ML. Devuelve ({via, ruta, estado, ok}, cuerpo|None). Nunca levanta ni deja pasar el token: solo el código HTTP o el tipo de error."""
    try:
        d = ml._get(BASE + ruta, params, headers)
    except Exception as ex:                                   # noqa: BLE001
        st = getattr(getattr(ex, "response", None), "status_code", None)
        return {"via": via, "ruta": ruta, "estado": f"error {st}" if st else type(ex).__name__, "ok": False}, None
    return {"via": via, "ruta": ruta, "estado": "200 OK" if d else "200 vacío", "ok": bool(d)}, (d or None)


def _escalas(d: dict | None) -> list[dict]:
    return [p for p in ((d or {}).get("prices") or []) if (p.get("conditions") or {}).get("min_purchase_unit")]


def rotular_publicacion(res: dict) -> list[dict]:
    """Lista plana {dato, valor, estado, fuente} para la pantalla. CONFIRMADO = lo devolvió ML en ESTA consulta (respuesta real de la API, o el código con que
    respondió); SUPUESTO = no hay dato de la API: es una regla que se asume y hay que confirmar con una orden o publicación real."""
    D = []
    def c(dato, valor, fuente): D.append({"dato": dato, "valor": valor, "estado": CONFIRMADO, "fuente": fuente})
    def sp(dato, valor, fuente): D.append({"dato": dato, "valor": valor, "estado": SUPUESTO, "fuente": fuente})
    n = res.get("es_nuestra")
    if n is True:
        c("Es nuestra", f"sí (cuenta {res['cuenta']})", "seller_id de GET /items/{id} contra nuestras cuentas")
    elif n is False:
        c("Es nuestra", f"no (vendedor {res.get('vendedor')})", "seller_id de GET /items/{id} contra nuestras cuentas")
    else:
        c("Es nuestra", "sin determinar: ML no dejó leer la publicación por ninguna vía", "intentos de abajo")
    if res.get("titulo") is not None:
        c("Título", res.get("titulo"), "GET /items/{id}")
        c("Precio publicado (1 unidad)", res.get("precio"), "GET /items/{id}")
        c("Tipo de publicación", res.get("tipo_publicacion"), "GET /items/{id}")
        c("Stock publicado", res.get("stock"), "GET /items/{id}")
        e = res.get("envio") or {}
        c("Tipo de envío", f"gratis: {e.get('gratis')} · logística: {e.get('logistica')} · modo: {e.get('modo')}", "GET /items/{id} → shipping")
    may = [p for p in res.get("precios") or [] if p.get("mayorista")]
    if res.get("precios") is not None:
        c("Escalas de precio (mayorista)", [{"desde_unidades": p["min_unidades"], "precio": p["monto"]} for p in may] or "ninguna: ML no devolvió precios por cantidad",
          "GET /items/{id}/prices (respuesta real)")
        base = next((p["monto"] for p in res["precios"] if not p.get("mayorista") and p.get("monto")), res.get("precio"))
        for p in may:
            if base:
                c(f"Descuento de la escala ≥{p['min_unidades']} u.", f"{(1 - p['monto'] / base) * 100:.1f}% contra el precio de 1 unidad", "calculado con los precios devueltos por ML")
    elif n is not True:
        c("Escalas de precio (mayorista)", AVISO_AJENA if n is False else "no se pudieron leer por ninguna vía", "ninguna de las lecturas de abajo devolvió precios")
    for it in res.get("intentos") or []:
        c(f"Lectura: {it['via']} → {it['ruta']}", it["estado"] + (" · con escalas por cantidad" if it.get("escalas") else ""), "respuesta real de ML a esta consulta")
    if res.get("cotizacion_envio") is not None:
        c("Cotización de envío (1 unidad, CP de prueba)", res.get("cotizacion_envio") or "sin opciones", "GET /items/{id}/shipping_options (respuesta real)")
    sp("Costo de envío con más de 1 unidad", "la API cotiza 1 unidad: cuánto cuesta enviar N unidades no está confirmado", "se mide con órdenes reales (tabla de envío real)")
    sp("Quién puede comprar a precio mayorista", "se asume solo empresas con factura A", "sin dato de la API en esta consulta")
    sp("Quién financia el descuento por escala", "se asume que lo absorbe el vendedor", "sin dato de la API en esta consulta")
    sp("Comisión de ML sobre precio mayorista", "se asume el mismo % sobre el precio efectivamente pagado", "confirmar con una orden mayorista real")
    return D


def leer_publicacion(ml, mla: str, cuenta: str | None = None, zip_code: str = "1425") -> dict:
    """Solo lectura, nunca falla entera: devuelve lo que se pudo leer y cada intento con su resultado.
    1) GET /items/{id} con IT y con MT (o la cuenta indicada); si ML rechaza (403) o no devuelve nada, 2) sin token, como lectura pública.
    Si la publicación es nuestra: precios con el token de su cuenta (`show-all-prices`). Si es ajena o no se pudo leer: GET /items/{id}/prices sin token (con y sin
    `show-all-prices`) y con el token de cada cuenta, y se informa si alguna vía devuelve escalas por cantidad. No se prueba ningún otro método (sin scraping)."""
    from ml_full import SELLERS
    cuentas = list(CUENTAS)
    tokens = {}
    for c in cuentas:
        try:
            tokens[c] = {"Authorization": f"Bearer {ml._token(c)}"}
        except Exception:                                         # noqa: BLE001
            tokens[c] = None
    intentos, it, via_item = [], None, None
    for c in ([cuenta] if cuenta else cuentas):
        if tokens[c] is None:
            intentos.append({"via": f"cuenta {c}", "ruta": f"/items/{mla}", "estado": "sin token disponible", "ok": False})
            continue
        r, d = _intento(ml, f"cuenta {c}", f"/items/{mla}", {}, tokens[c])
        intentos.append(r)
        if d and it is None:
            it, via_item = d, c
    if it is None:
        r, d = _intento(ml, "sin token (público)", f"/items/{mla}", {}, {})
        intentos.append(r)
        it = d
    res = {"mla": mla, "cuenta": None, "es_nuestra": None}
    if it:
        vend = it.get("seller_id")
        dueña = next((c for c in CUENTAS if str(SELLERS.get(c)) == str(vend)), None)
        res.update({"titulo": it.get("title"), "precio": it.get("price"), "precio_original": it.get("original_price"), "tipo_publicacion": it.get("listing_type_id"),
                    "tags": it.get("tags"), "stock": it.get("available_quantity"), "vendedor": vend, "es_nuestra": dueña is not None, "cuenta": dueña,
                    "envio": {"gratis": (it.get("shipping") or {}).get("free_shipping"), "logistica": (it.get("shipping") or {}).get("logistic_type"),
                              "modo": (it.get("shipping") or {}).get("mode")}})
    # Precios por escala
    vias = []
    if res["es_nuestra"] and tokens.get(res["cuenta"]):
        vias = [(f"cuenta {res['cuenta']} + show-all-prices", tokens[res["cuenta"]], True)]
    else:
        vias = [("sin token (público)", {}, False), ("sin token + show-all-prices", {"show-all-prices": "true"}, True)] + \
               [(f"cuenta {c} + show-all-prices", dict(tokens[c], **{"show-all-prices": "true"}), True) for c in cuentas if tokens.get(c)]
    for via, h, _ in vias:
        if via.startswith("cuenta") and "show-all-prices" not in h:
            h = dict(h, **{"show-all-prices": "true"})
        r, d = _intento(ml, via, f"/items/{mla}/prices", {}, h)
        r["escalas"] = bool(_escalas(d))
        intentos.append(r)
        if d is not None and res.get("precios") is None and (d.get("prices") is not None):
            res["precios"] = [_precio_publico(p) for p in d["prices"]]
            res["tiene_mayorista"] = any(p["mayorista"] for p in res["precios"])
        if res.get("precios") is not None and res["es_nuestra"]:
            break
    res["escalas_leidas"] = any(i.get("escalas") for i in intentos)
    # Cotización de envío (1 unidad): con la cuenta dueña, o pública si es ajena
    h_cot = tokens.get(res["cuenta"]) if res["es_nuestra"] else {}
    if h_cot is not None and it:
        r, so = _intento(ml, "cuenta " + res["cuenta"] if res["es_nuestra"] else "sin token (público)", f"/items/{mla}/shipping_options", {"zip_code": zip_code}, h_cot)
        intentos.append(r)
        if so is not None:
            res["cotizacion_envio"] = [{"nombre": o.get("name"), "costo_comprador": o.get("cost"), "costo_lista": o.get("list_cost"), "moneda": o.get("currency_id"),
                                        "demora_h": (o.get("estimated_delivery_time") or {}).get("shipping")} for o in (so.get("options") or [])][:5]
    res["intentos"] = intentos
    res["datos"] = rotular_publicacion(res)
    return res


def _admin(request: Request) -> None:
    import usuarios_erp as UE
    from rentabilidad import db as _db
    h = request.headers.get("authorization") or ""
    token = h[7:].strip() if h.lower().startswith("bearer ") else ""
    try:
        if not token:
            if UE.estado(_db.sesion)["login_requerido"]:
                raise HTTPException(status_code=401, detail="Falta la sesión de administrador.")
            return
        UE.exigir_admin(_db.sesion, token)
    except UE.CredencialesInvalidas as ex:
        raise HTTPException(status_code=401, detail=str(ex))
    except UE.NoAutorizado as ex:
        raise HTTPException(status_code=403, detail=str(ex))


@router.get("/publicacion")
async def publicacion(request: Request, mla: str, cuenta: str | None = None, cp: str = "1425"):
    _admin(request)
    mla = mla.strip().upper()
    if not mla.startswith("MLA") or not mla[3:].isdigit():
        raise HTTPException(status_code=400, detail="Indicá una MLA con formato MLA123456789.")
    if cuenta and cuenta not in CUENTAS:
        raise HTTPException(status_code=400, detail="Cuenta inválida (IT o MT).")
    import ml_ofertas
    return await run_in_threadpool(lambda: leer_publicacion(ml_ofertas.MLOfertasClient(), mla, cuenta, cp))


def _filas_ventas(sku: str | None):
    from rentabilidad import db as _db
    from rentabilidad.models import VentaEcom
    hoy = date.today()
    with _db.sesion() as s:
        q = s.query(VentaEcom.skus_vendidos, VentaEcom.unidades, VentaEcom.costo_envio, VentaEcom.es_full, VentaEcom.canal_de_venta,
                    VentaEcom.fecha_creacion_venta, VentaEcom.item_ml).filter(VentaEcom.fecha_creacion_venta >= hoy - timedelta(days=180), VentaEcom.excluido.is_(False))
        if sku:
            q = q.filter(VentaEcom.skus_vendidos.ilike(sku.strip()))
        return hoy, [{"skus_vendidos": r[0], "unidades": r[1], "costo_envio": r[2], "es_full": r[3], "canal_de_venta": r[4], "fecha": r[5], "item_ml": r[6]} for r in q.all()]


def correr_envio_real(sku: str | None, minimo: int, packs: bool, maximo_consultas: int, factor_fn=None, filas_fn=_filas_ventas) -> dict:
    hoy, filas = filas_fn(sku)
    out = {"ordenes_leidas": len(filas), "unidad": "base" if packs else "orden", "minimo_ordenes": minimo}
    factores = None
    if packs:
        from collections import Counter
        cand = Counter(f["item_ml"] for f in filas if f.get("item_ml") and _es_ml(f.get("canal_de_venta")) and f.get("es_full") is False and _un_solo_sku(f.get("skus_vendidos")))
        ids = [i for i, _ in cand.most_common()]
        if factor_fn is None:
            def factor_fn(iid):
                from ml_full import EcomFullAdapter
                from rentabilidad.ingesta_ecom_api import EcomApiClient
                return factor_de_vinculo(_ADAPTADOR.setdefault("a", EcomFullAdapter(EcomApiClient())).factor_pack(iid))
        r = resolver_factores(ids, factor_fn, maximo_consultas)
        factores = r["factores"]
        out["vinculos"] = {"publicaciones": len(ids), "resueltas": sum(1 for v in factores.values() if v), "sin_vinculo": sum(1 for v in factores.values() if not v),
                           "pendientes": r["pendientes"], "error": r["error"]}
    out.update({"ventana_90": tabla_envio_real(filas, hoy, 90, minimo, factores), "ventana_180": tabla_envio_real(filas, hoy, 180, minimo, factores),
                "comparacion": comparar_ventanas(filas, hoy, factores=factores)})
    return out


_ADAPTADOR: dict = {}


@router.get("/envio-real")
async def envio_real(request: Request, sku: str | None = None, minimo: int = MINIMO_ORDENES, packs: bool = True, max_consultas: int = 120):
    """Tabla en las dos ventanas (90 y 180 días) + diferencia. `packs=true` mide en unidades base con el vínculo de Ecom (una consulta por publicación, con tope por llamada)."""
    _admin(request)
    return await run_in_threadpool(lambda: correr_envio_real(sku, minimo, packs, max(1, min(max_consultas, 500))))


def excel_envio_real(res: dict) -> bytes:
    from io import BytesIO
    from openpyxl import Workbook
    wb = Workbook()
    cols = ["sku", "tramo", "n_ordenes", "con_cargo", "n_usadas", "outliers", "sin_cargo", "mediana", "p25", "p75", "min", "max", "suficiente"]
    for nombre, clave in (("90 días", "ventana_90"), ("180 días", "ventana_180")):
        ws = wb.active if nombre == "90 días" else wb.create_sheet()
        ws.title = nombre
        ws.append([f"Unidad del tramo: {res['unidad']} · mínimo {res['minimo_ordenes']} órdenes · costo en $ por orden (órdenes con envío a cargo)"])
        ws.append(cols)
        for r in res[clave]["tramos"]:
            ws.append([r.get(c) for c in cols])
        ws.append([])
        ws.append(["Descartadas"] + [f"{k}: {v}" for k, v in res[clave]["descartadas"].items()])
    ws = wb.create_sheet("Comparación 90 vs 180")
    cmp_ = res["comparacion"]
    cabeza = list(cmp_[0].keys()) if cmp_ else ["sku", "tramo", "mediana_90", "mediana_180", "n_90", "n_180", "dif_pct"]
    ws.append(cabeza)
    for r in cmp_:
        ws.append([r.get(c) for c in cabeza])
    ws = wb.create_sheet("Criterios")
    for t in ["Solo órdenes de Mercado Libre, de un solo SKU, que no son Full.", "Tramos por unidades de la orden (base con el vínculo de Ecom cuando 'unidad' = base): 1, 2-5, 6-11, 12+.",
              "Mínimo de órdenes por tramo para considerar la muestra suficiente.", "Outliers: regla de Tukey (fuera de p25-1,5·IQR a p75+1,5·IQR).",
              "El costo sale de las órdenes con envío a cargo del vendedor (costo > 0); las de costo 0 se cuentan aparte (sin_cargo).",
              "Es una tabla de consulta: no cambia ningún cálculo del motor."]:
        ws.append([t])
    b = BytesIO()
    wb.save(b)
    return b.getvalue()


@router.get("/envio-real.xlsx")
async def envio_real_xlsx(request: Request, sku: str | None = None, minimo: int = MINIMO_ORDENES, packs: bool = True, max_consultas: int = 120):
    from fastapi import Response
    _admin(request)
    res = await run_in_threadpool(lambda: correr_envio_real(sku, minimo, packs, max(1, min(max_consultas, 500))))
    data = await run_in_threadpool(lambda: excel_envio_real(res))
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": 'attachment; filename="envio_real.xlsx"'})
