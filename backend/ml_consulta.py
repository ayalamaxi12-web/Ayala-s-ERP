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


def tabla_envio_real(filas: list[dict], hoy: date, dias: int, minimo: int = MINIMO_ORDENES) -> dict:
    """`filas`: dicts con `skus_vendidos, unidades, costo_envio, es_full, canal_de_venta, fecha`. Devuelve
    {"ventana_dias", "descartadas": {motivo: n}, "tramos": [{sku, tramo, n_ordenes, n_usadas, outliers, sin_cargo, mediana, p25, p75, min, max, suficiente}]}."""
    desde = hoy - timedelta(days=dias)
    desc = {"fuera_de_ventana": 0, "no_ml": 0, "full_o_sin_dato": 0, "varios_sku": 0, "sin_unidades": 0}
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


def comparar_ventanas(filas: list[dict], hoy: date, ventanas: tuple[int, int] = (90, 180)) -> list[dict]:
    """Mediana por (sku, tramo) en las dos ventanas y su diferencia relativa (solo donde ambas tienen muestra suficiente)."""
    a, b = (tabla_envio_real(filas, hoy, d) for d in ventanas)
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


# ── Lectura de una publicación ────────────────────────────────────────────────

def _precio_publico(p: dict) -> dict:
    c = p.get("conditions") or {}
    return {"id": p.get("id"), "tipo": p.get("type"), "monto": p.get("amount"), "regular": p.get("regular_amount"), "moneda": p.get("currency_id"),
            "min_unidades": c.get("min_purchase_unit"), "max_unidades": c.get("max_purchase_unit"), "contexto": c.get("context_restrictions"),
            "desde": c.get("start_time"), "hasta": c.get("end_time"), "mayorista": bool(c.get("min_purchase_unit"))}


def leer_publicacion(ml, mla: str, cuenta: str | None = None, zip_code: str = "1425") -> dict:
    """Solo lectura. Prueba la cuenta indicada (o IT y luego MT) hasta que ML deje leer la publicación (403 = no es de esa cuenta)."""
    errores = {}
    for c in ([cuenta] if cuenta else list(CUENTAS)):
        try:
            h = {"Authorization": f"Bearer {ml._token(c)}"}
            it = ml._get(f"https://api.mercadolibre.com/items/{mla}", {}, h) or {}
        except Exception as ex:                                   # noqa: BLE001 — se informa el tipo, nunca el token
            errores[c] = type(ex).__name__
            continue
        if not it:
            continue
        res = {"mla": mla, "cuenta": c, "titulo": it.get("title"), "precio": it.get("price"), "precio_original": it.get("original_price"),
               "tipo_publicacion": it.get("listing_type_id"), "tags": it.get("tags"), "stock": it.get("available_quantity"), "vendedor": it.get("seller_id"),
               "envio": {"gratis": (it.get("shipping") or {}).get("free_shipping"), "logistica": (it.get("shipping") or {}).get("logistic_type"),
                         "modo": (it.get("shipping") or {}).get("mode")}}
        try:
            precios = ml.precios_item(mla, c)
            res["precios"] = [_precio_publico(p) for p in precios]
            res["tiene_mayorista"] = any(p["mayorista"] for p in res["precios"])
        except Exception as ex:                                   # noqa: BLE001
            res["precios_error"] = type(ex).__name__
        try:
            so = ml._get(f"https://api.mercadolibre.com/items/{mla}/shipping_options", {"zip_code": zip_code}, h) or {}
            res["cotizacion_envio"] = [{"nombre": o.get("name"), "costo_comprador": o.get("cost"), "costo_lista": o.get("list_cost"), "moneda": o.get("currency_id"),
                                        "demora_h": (o.get("estimated_delivery_time") or {}).get("shipping")} for o in (so.get("options") or [])][:5]
            res["cotizacion_nota"] = "SUPUESTO sin verificar: ML cotiza para 1 unidad hacia el CP indicado; no recibe cantidad."
        except Exception as ex:                                   # noqa: BLE001
            res["cotizacion_error"] = type(ex).__name__
        return res
    raise LookupError(f"ML no dejó leer {mla} con ninguna cuenta propia ({errores or 'sin respuesta'}).")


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
    try:
        return await run_in_threadpool(lambda: leer_publicacion(ml_ofertas.MLOfertasClient(), mla, cuenta, cp))
    except LookupError as ex:
        raise HTTPException(status_code=404, detail=str(ex))


@router.get("/envio-real")
async def envio_real(request: Request, sku: str | None = None, minimo: int = MINIMO_ORDENES):
    """Tabla en las dos ventanas (90 y 180 días) + diferencia. Con `sku` filtra a ese SKU."""
    _admin(request)
    from rentabilidad import db as _db
    from rentabilidad.models import VentaEcom

    def _leer():
        hoy = date.today()
        with _db.sesion() as s:
            q = s.query(VentaEcom.skus_vendidos, VentaEcom.unidades, VentaEcom.costo_envio, VentaEcom.es_full, VentaEcom.canal_de_venta,
                        VentaEcom.fecha_creacion_venta).filter(VentaEcom.fecha_creacion_venta >= hoy - timedelta(days=180), VentaEcom.excluido.is_(False))
            if sku:
                q = q.filter(VentaEcom.skus_vendidos.ilike(sku.strip()))
            filas = [{"skus_vendidos": r[0], "unidades": r[1], "costo_envio": r[2], "es_full": r[3], "canal_de_venta": r[4], "fecha": r[5]} for r in q.all()]
        return {"ventana_90": tabla_envio_real(filas, hoy, 90, minimo), "ventana_180": tabla_envio_real(filas, hoy, 180, minimo),
                "comparacion": comparar_ventanas(filas, hoy), "ordenes_leidas": len(filas)}
    return await run_in_threadpool(_leer)
