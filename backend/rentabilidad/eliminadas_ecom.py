"""Órdenes ELIMINADAS en Ecom que siguen en el ERP o en el Sheet (rechequeo de existencia en Ecom). Pedido de Maxx, 2026-12-30: 1434565 y 1452119.

Ecom guarda las órdenes eliminadas en el tab `trash` («Eliminadas»); la ingesta solo mira `active` y `closed`, así que una orden eliminada DESPUÉS de haberse guardado en el ERP quedaba para siempre
(cobrada, con su facturación). Dos pasos, como el resto de las herramientas:

- `simular` (SOLO LECTURA en Ecom, ERP y Sheet; no escribe nada): pide a Ecom la papelera (`trash`) del rango de fechas de creación y la cruza con `venta_ecom` (órdenes que el ERP cuenta) y con
  los números de orden del Sheet. Además consulta puntualmente las órdenes que se le pidan (`ordenes`: por defecto 1434565, 1452119 y 1438200): en qué tab están en Ecom y con qué estado de pago;
  si Ecom las tiene con un estado de pago que no es Cobrado / Cobro Parcial y el ERP las tiene cobradas, salen en `estado_distinto_en_ecom` (solo informe: esta herramienta no las cambia).
- `aplicar` (solo el ERP): excluye las ventas eliminadas con motivo `ELIMINADA_ECOM` (no se borra nada; el estado anterior queda en `orden_eliminada_ecom`; `revertir` lo deshace). Dejan de contar
  en facturación y rentabilidad. La columna «Excluida en ERP» del Sheet se actualiza con el «Cierre ERP vs Sheet» (Simular/Aplicar), que ya sabe leer ese motivo («Eliminada en Ecom»).

No escribe en Ecom, Mercado Libre ni Mercado Pago.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from .db import sesion
from .models import MotivoExclusion, OrdenEliminadaEcom, VentaEcom
from .rechequeo_ecom import norm_orden

router = APIRouter(prefix="/eliminadas-ecom", tags=["eliminadas-ecom"])
TAB_ELIMINADAS = "trash"
TABS_DIAGNOSTICO = ("trash", "closed", "active", "inactive", "draft")
ORDENES_POR_DEFECTO = ("1434565", "1452119", "1438200")
ESTADOS_VALIDOS = ("Cobrado", "Cobro Parcial")
DIAS_POR_DEFECTO = 120
VIGENCIA_SEG = 3600
_simulaciones: dict[str, dict] = {}
_simulando: dict = {"job": None}
_SELECCION = "id customOrderId paymentStatus status"


def _cuenta(v) -> str:
    try:
        import mp_acreditacion as MA
        return MA.cuenta_de(v.usuario_integracion) or "otra"
    except Exception:  # noqa: BLE001
        return "otra"


# ───────────────────────── lectura de Ecom (solo lectura) ─────────────────────────
class LectorEcom:
    """Lo único que se le pide a Ecom. Inyectable en los tests."""

    def __init__(self, cliente=None):
        from .ingesta_ecom_api import EcomApiClient
        self.cliente = cliente or EcomApiClient()
        self._estados: dict | None = None

    def estados_de_pago(self) -> dict[str, str]:
        if self._estados is None:
            from .ingesta_ecom_api import _tabla_de_filtro
            self._estados = _tabla_de_filtro(self.cliente, "payment")
        return self._estados

    def tab(self, tab: str, desde: date, hasta: date, log=None) -> list[dict]:
        from .ingesta_ecom_api import _buscar_ordenes_de_tab, _limite_dias_de_rango
        return _buscar_ordenes_de_tab(self.cliente, desde, hasta, tab, _limite_dias_de_rango(self.cliente), log)

    def ubicar(self, numero: str, dia: date) -> dict | None:
        """En qué tab está la orden `numero` (creada ese día, ±1 por el huso): {tab, paymentStatus, status} o None."""
        from ecom_sonda import MAX_PAGINAS, _pagina
        for d in (dia, dia + timedelta(days=1), dia - timedelta(days=1)):
            for tab in TABS_DIAGNOSTICO:
                for page in range(1, MAX_PAGINAS + 1):
                    lote = _pagina(self.cliente, tab, d, page, _SELECCION)
                    if not lote:
                        break
                    for o in lote:
                        if str(o.get("customOrderId") or "") == numero:
                            return {"tab": tab, "paymentStatus": o.get("paymentStatus"), "status": o.get("status"), "id": o.get("id")}
        return None


def _nombre_estado(lector, codigo) -> str:
    return (lector.estados_de_pago().get(codigo or "", codigo or "") or "").strip()


# ───────────────────────── simulación ─────────────────────────
def simular(db: Session, lector, desde: date, hasta: date, hoja_numeros: set | None = None, ordenes: tuple | list = ORDENES_POR_DEFECTO, log=lambda t: None) -> dict:
    ventas = db.query(VentaEcom).all()
    por_orden: dict[str, list[VentaEcom]] = {}
    for v in ventas:
        por_orden.setdefault(norm_orden(v.numero_orden), []).append(v)
    log(f"Pidiendo a Ecom la papelera («Eliminadas») del {desde} al {hasta}…")
    papelera = lector.tab(TAB_ELIMINADAS, desde, hasta, log)
    en_papelera = {norm_orden(o.get("customOrderId") or o.get("id")): o for o in papelera}
    consultadas: list[dict] = []
    for n in dict.fromkeys(norm_orden(x) for x in ordenes if norm_orden(x)):
        vs = por_orden.get(n, [])
        fecha = next((v.fecha_creacion_venta for v in vs if v.fecha_creacion_venta), None)
        if fecha is None:
            consultadas.append({"numero_orden": n, "en_erp": False, "tab_ecom": None, "detalle": "no está en el ERP: no se sabe de qué día es para buscarla en Ecom"})
            continue
        log(f"Consultando la orden {n} en Ecom…")
        u = lector.ubicar(n, fecha)
        estado = _nombre_estado(lector, u["paymentStatus"]) if u else None
        c = {"numero_orden": n, "en_erp": True, "fecha": fecha.isoformat(), "estado_pago_erp": vs[0].estado_pago, "excluida_en_erp": all(v.excluido for v in vs),
             "tab_ecom": u["tab"] if u else None, "estado_pago_ecom": estado, "estado_ecom": (u or {}).get("status")}
        c["detalle"] = ("no se encontró en ningún tab de Ecom ese día" if not u else "ELIMINADA en Ecom (tab «Eliminadas»)" if u["tab"] == TAB_ELIMINADAS else
                        f"en Ecom: tab {u['tab']}, estado de pago «{estado}»" + (" — distinto del ERP" if estado and estado not in ESTADOS_VALIDOS and vs[0].estado_pago in ESTADOS_VALIDOS else ""))
        consultadas.append(c)
        if u and u["tab"] == TAB_ELIMINADAS:
            en_papelera.setdefault(n, {"customOrderId": n, "paymentStatus": u.get("paymentStatus"), "status": u.get("status")})
    a_excluir, ya, solo_sheet = [], [], []
    for n, o in sorted(en_papelera.items()):
        vs = por_orden.get(n)
        if not vs:
            if hoja_numeros is not None and n in hoja_numeros:
                solo_sheet.append({"numero_orden": n, "estado_pago_ecom": _nombre_estado(lector, o.get("paymentStatus"))})
            continue
        vivas = [v for v in vs if not v.excluido]
        base = {"numero_orden": n, "fecha": (vs[0].fecha_creacion_venta.isoformat() if vs[0].fecha_creacion_venta else None), "cuenta": _cuenta(vs[0]), "canal": vs[0].canal_de_venta,
                "estado_pago_erp": vs[0].estado_pago, "estado_pago_ecom": _nombre_estado(lector, o.get("paymentStatus")), "ventas": len(vs), "en_sheet": (n in hoja_numeros) if hoja_numeros is not None else None,
                "facturacion": float(sum((v.precio_final or 0) for v in vivas)), "rentabilidad": float(sum((v.rentabilidad or 0) for v in vivas)), "costo_sin_iva": float(sum((v.costo_sin_iva or 0) for v in vivas))}
        (a_excluir if vivas else ya).append(base)
    distinto = [c for c in consultadas if c.get("tab_ecom") not in (None, TAB_ELIMINADAS) and c.get("estado_pago_ecom") and c["estado_pago_ecom"] not in ESTADOS_VALIDOS and c.get("estado_pago_erp") in ESTADOS_VALIDOS and not c.get("excluida_en_erp")]
    por_cuenta: dict = {}
    por_mes: dict = {}
    for p in a_excluir:
        for dic, k in ((por_cuenta, p["cuenta"]), (por_mes, (p["fecha"] or "sin fecha")[:7])):
            d = dic.setdefault(k, {"ordenes": 0, "facturacion": 0.0, "rentabilidad": 0.0})
            d["ordenes"] += 1
            d["facturacion"] = round(d["facturacion"] + p["facturacion"], 2)
            d["rentabilidad"] = round(d["rentabilidad"] + p["rentabilidad"], 2)
    res = {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "sheet_leido": hoja_numeros is not None, "a_excluir": a_excluir, "ya_excluidas": ya, "solo_en_sheet": solo_sheet,
           "consultadas": consultadas, "estado_distinto_en_ecom": distinto,
           "resumen": {"ordenes_en_la_papelera_de_ecom": len(en_papelera), "a_excluir": len(a_excluir), "ya_excluidas": len(ya), "solo_en_el_sheet": len(solo_sheet), "estado_distinto_en_ecom": len(distinto),
                       "facturacion_que_sale": round(sum(p["facturacion"] for p in a_excluir), 2), "rentabilidad_que_sale": round(sum(p["rentabilidad"] for p in a_excluir), 2),
                       "por_cuenta": dict(sorted(por_cuenta.items())), "por_mes": dict(sorted(por_mes.items()))}}
    res["informe"] = informe(res)
    return res


def informe(r: dict) -> str:
    m = r["resumen"]
    L = [f"ÓRDENES ELIMINADAS EN ECOM — SIMULACIÓN, no se escribió nada. Papelera de Ecom del {r['desde']} al {r['hasta']}: {m['ordenes_en_la_papelera_de_ecom']} órdenes.",
         f"Siguen contando en el ERP: {m['a_excluir']} (facturación $ {m['facturacion_que_sale']:,.2f} · rentabilidad $ {m['rentabilidad_que_sale']:,.2f}). Ya excluidas: {m['ya_excluidas']}. Solo en el Sheet (no en el ERP): {m['solo_en_el_sheet']}"
         + ("" if r["sheet_leido"] else " (no se pudo leer el Sheet)") + ".", "", "Por cuenta:"]
    L += [f"  {k}: {v['ordenes']} órdenes · facturación {v['facturacion']:,.2f} · rentabilidad {v['rentabilidad']:,.2f}" for k, v in m["por_cuenta"].items()]
    L += ["", "Por mes:"] + [f"  {k}: {v['ordenes']} órdenes · facturación {v['facturacion']:,.2f} · rentabilidad {v['rentabilidad']:,.2f}" for k, v in m["por_mes"].items()]
    L += ["", "Órdenes consultadas una por una:"] + [f"  {c['numero_orden']}: {c['detalle']}" for c in r["consultadas"]]
    L += ["", "A excluir:"] + [f"  {p['numero_orden']} · {p['fecha']} · {p['cuenta']} · {p['estado_pago_erp']} · $ {p['facturacion']:,.2f} · costo {p['costo_sin_iva']:,.2f}" for p in r["a_excluir"]]
    L += ["", "Solo en el Sheet:"] + [f"  {p['numero_orden']}" for p in r["solo_en_sheet"]]
    return "\n".join(L)


# ───────────────────────── aplicar / revertir (solo ERP) ─────────────────────────
def aplicar(db: Session, plan: list[dict]) -> dict:
    lote = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    ahora = datetime.utcnow()
    hechas, salteadas = [], []
    for p in plan:
        n = p["numero_orden"]
        vs = [v for v in db.query(VentaEcom).filter(VentaEcom.numero_orden == n).all() if not v.excluido]
        if not vs:
            salteadas.append(n)
            continue
        previo = [{"id": v.id, "excluido": v.excluido, "motivo_exclusion": getattr(v.motivo_exclusion, "value", v.motivo_exclusion)} for v in vs]
        for v in vs:
            v.excluido = True
            v.motivo_exclusion = MotivoExclusion.ELIMINADA_ECOM
        a = db.query(OrdenEliminadaEcom).filter_by(numero_orden=n).first()
        estado = f"tab {TAB_ELIMINADAS} · pago {p.get('estado_pago_ecom') or '?'}"
        if a is None:
            db.add(OrdenEliminadaEcom(numero_orden=n, lote=lote, estado="aplicada", estado_ecom=estado, ventas_afectadas={"ventas": previo}, creado=ahora))
        else:
            a.lote, a.estado, a.estado_ecom, a.ventas_afectadas, a.creado = lote, "aplicada", estado, {"ventas": previo}, ahora
        hechas.append(n)
    db.flush()
    return {"lote": lote, "excluidas": hechas, "sin_ventas_vivas": salteadas}


def revertir(db: Session, numero_orden: str) -> dict:
    a = db.query(OrdenEliminadaEcom).filter_by(numero_orden=norm_orden(numero_orden), estado="aplicada").first()
    if a is None:
        raise HTTPException(404, "Esa orden no figura como excluida por «eliminada en Ecom».")
    previos = {x["id"]: x for x in (a.ventas_afectadas or {}).get("ventas", [])}
    for v in db.query(VentaEcom).filter(VentaEcom.id.in_(list(previos) or [""])).all():
        x = previos[v.id]
        v.excluido = bool(x["excluido"])
        v.motivo_exclusion = MotivoExclusion(x["motivo_exclusion"]) if x["motivo_exclusion"] else None
    a.estado = "revertida"
    db.flush()
    return {"numero_orden": a.numero_orden, "ventas_restauradas": len(previos)}


# ───────────────────────── endpoints ─────────────────────────
def _hoja_numeros():
    try:
        from . import correccion_costo_cero as CC
        return {norm_orden(n) for n in CC._hoja().numeros}
    except Exception:  # noqa: BLE001 -- sin credenciales del Sheet: se informa y se sigue
        return None


def _job(job_id: str, desde: date, hasta: date, ordenes: list[str]) -> None:
    j = _simulaciones[job_id]
    try:
        j["log"].append("Leyendo los números de orden del Sheet (solo lectura)…")
        numeros = _hoja_numeros()
        with sesion() as db:
            res = simular(db, LectorEcom(), desde, hasta, numeros, ordenes, log=j["log"].append)
            db.rollback()
        j.update(status="done", result=res, en=time.time())
        j["log"].append(f"Listo: {res['resumen']['a_excluir']} órdenes eliminadas en Ecom siguen contando en el ERP.")
    except Exception as e:  # noqa: BLE001
        j["status"] = "error"
        j["log"].append(f"Error: {type(e).__name__}: {str(e)[:200]}")
    finally:
        _simulando["job"] = None


@router.post("/simular")
def ep_simular(payload: dict | None = None) -> dict:
    """Simulación (no escribe nada). `{"desde": "2026-08-01", "hasta": "2026-12-30", "ordenes": ["1434565", ...]}`: todo opcional (por defecto los últimos 120 días y las órdenes de siempre)."""
    p = payload or {}
    try:
        hasta = date.fromisoformat(p["hasta"]) if p.get("hasta") else date.today()
        desde = date.fromisoformat(p["desde"]) if p.get("desde") else hasta - timedelta(days=DIAS_POR_DEFECTO)
    except ValueError:
        raise HTTPException(422, "Fechas: AAAA-MM-DD.")
    if desde > hasta:
        raise HTTPException(422, "«desde» no puede ser posterior a «hasta».")
    ordenes = [norm_orden(x) for x in (p.get("ordenes") or ORDENES_POR_DEFECTO)][:20]
    if _simulando["job"]:
        return {"job_id": _simulando["job"]}
    job_id = f"elim_{int(time.time() * 1000)}"
    _simulaciones[job_id] = {"status": "running", "log": [], "result": None, "en": time.time()}
    _simulando["job"] = job_id
    threading.Thread(target=_job, args=(job_id, desde, hasta, ordenes), daemon=True).start()
    return {"job_id": job_id}


@router.get("/simular/{job_id}")
def ep_estado(job_id: str) -> dict:
    return _simulaciones.get(job_id) or {"status": "not_found"}


@router.post("/aplicar")
def ep_aplicar(payload: dict) -> dict:
    """Excluye del ERP (motivo ELIMINADA_ECOM) lo que mostró UNA simulación (`revision_id`; vale 60 min). Solo ERP; el Sheet se actualiza con el cierre."""
    j = _simulaciones.get(str(payload.get("revision_id") or ""))
    if j is None or j.get("status") != "done" or time.time() - j.get("en", 0) > VIGENCIA_SEG:
        raise HTTPException(409, "Primero hay que simular (esa simulación no existe, ya se usó o pasó más de una hora): apretá «Simular».")
    plan = j["result"]["a_excluir"]
    if not plan:
        raise HTTPException(409, "No hay nada para excluir.")
    with sesion() as db:
        r = aplicar(db, plan)
        db.commit()
    _simulaciones.pop(str(payload["revision_id"]), None)
    return r


@router.post("/revertir")
def ep_revertir(payload: dict) -> dict:
    with sesion() as db:
        r = revertir(db, str(payload.get("numero_orden") or ""))
        db.commit()
    return r


@router.get("/excluidas")
def ep_excluidas() -> dict:
    with sesion() as db:
        filas = db.query(OrdenEliminadaEcom).order_by(OrdenEliminadaEcom.creado.desc()).limit(500).all()
        return {"filas": [{"numero_orden": a.numero_orden, "estado": a.estado, "lote": a.lote, "estado_ecom": a.estado_ecom, "creado": a.creado.isoformat() if a.creado else None} for a in filas]}


@router.get("/diagnostico")
def ep_diagnostico(orden: str, fecha: str | None = None) -> dict:
    """Solo lectura, una orden: lo que tiene el ERP (SKU, costo, Neto, estado, exclusión), lo que tiene Ecom (tab, estado de pago, líneas con SKU) y si está en el Sheet. Para entender por qué una fila quedó rara."""
    n = norm_orden(orden)
    with sesion() as db:
        vs = db.query(VentaEcom).filter(VentaEcom.numero_orden == n).all()
        erp = [{"id": v.id, "fecha": v.fecha_creacion_venta.isoformat() if v.fecha_creacion_venta else None, "cuenta": _cuenta(v), "canal": v.canal_de_venta, "skus_vendidos": v.skus_vendidos, "unidades": v.unidades,
                "item_ml": v.item_ml, "costo_sin_iva": float(v.costo_sin_iva or 0), "neto": float(v.neto) if v.neto is not None else None, "rentabilidad": float(v.rentabilidad) if v.rentabilidad is not None else None,
                "estado_pago": v.estado_pago, "excluido": v.excluido, "motivo_exclusion": getattr(v.motivo_exclusion, "value", v.motivo_exclusion), "origen_comision": v.origen_comision} for v in vs]
    try:
        dia = date.fromisoformat(fecha) if fecha else (date.fromisoformat(erp[0]["fecha"]) if erp and erp[0]["fecha"] else None)
    except ValueError:
        raise HTTPException(422, "fecha: AAAA-MM-DD.")
    out: dict = {"numero_orden": n, "erp": erp, "en_el_sheet": None, "ecom": None}
    numeros = _hoja_numeros()
    out["en_el_sheet"] = None if numeros is None else n in numeros
    if dia is None:
        out["ecom"] = {"detalle": "no se sabe el día: pasá ?fecha=AAAA-MM-DD"}
        return out
    try:
        lector = LectorEcom()
        u = lector.ubicar(n, dia)
        out["ecom"] = {"tab": u["tab"], "estado_pago": _nombre_estado(lector, u["paymentStatus"]), "status": u.get("status")} if u else {"detalle": "no se encontró en ningún tab de Ecom ese día (±1)"}
        if u:
            from .unidades_ecom import lineas_de_ordenes
            out["ecom"]["lineas"] = (lineas_de_ordenes(lector.cliente, {n: dia}) or {}).get(n)
    except Exception as e:  # noqa: BLE001
        out["ecom"] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
    return out
