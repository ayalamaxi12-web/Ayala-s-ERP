"""Sonda de SOLO LECTURA: ¿en qué campo de Ecom viene el número de venta de Mercado Libre? Solo admin; no escribe nada en Ecom, ML ni el Sheet.

`GET /ml-consulta/ecom-venta-ml?orden=<Numero Orden de Ecom>&fecha=AAAA-MM-DD` (la fecha en que se creó la orden):
1. Introspección del esquema de Ecom (solo nombres y tipos de campo, sin datos): `Order`, los tipos posibles de `Order.ownerData`, `Payment` y `Shipping`.
2. Ubica esa orden (por `customOrderId`, en ese día) y lee, para ELLA sola, los campos simples (texto, número, JSON) de cada bloque, salteando los que por su nombre
   son datos personales del comprador.
3. Marca los valores que parecen un número de venta de ML (16 dígitos que empiezan con 2000…, o 10 a 16 dígitos) o un id de pago de MP, y cada uno se prueba con
   `GET /orders/{id}` de ML con el token de cada cuenta: si ML lo reconoce como orden de la cuenta, queda CONFIRMADO; si no, SUPUESTO.
Los tokens no se muestran: salen del mismo manejo de `ml_auth` que usa el resto del ERP."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

router = APIRouter(prefix="/ml-consulta", tags=["ml-consulta"])

_AR = timezone(timedelta(hours=-3))
TABS = ("closed", "active")
MAX_PAGINAS = 60
# Nombres de campo que son datos personales del comprador: no se piden.
_PERSONAL = re.compile(r"(mail|phone|tel[eé]|celu|address|direc|street|calle|city|ciudad|zip|postal|province|provincia|dni|cuit|cuil|document|buyer|compr|customer|client|surname|apellido|first_?name|last_?name|nickname|^name$|^nombre$)", re.I)
_TIPOS_SIMPLES = ("SCALAR", "ENUM")
_ES_ML16 = re.compile(r"^2\d{15}$")
_ES_NUM = re.compile(r"^\d{9,16}$")

_FRAG = "fragment T on __Type { name kind ofType { name kind ofType { name kind ofType { name kind } } } }"
_Q_TIPO = _FRAG + " query($n:String!){ __type(name:$n){ name kind fields { name args { name } type { ...T } } possibleTypes { name } } }"


def _base(t: dict | None) -> tuple[str | None, str | None]:
    while t and t.get("kind") in ("NON_NULL", "LIST") and t.get("ofType"):
        t = t["ofType"]
    return ((t or {}).get("name"), (t or {}).get("kind"))


def tipo(cliente, nombre: str) -> dict:
    t = (cliente.graphql(_Q_TIPO, {"n": nombre}) or {}).get("__type") or {}
    campos = []
    for f in t.get("fields") or []:
        n, k = _base(f.get("type"))
        campos.append({"nombre": f["name"], "tipo": n, "kind": k, "con_args": bool(f.get("args"))})
    return {"nombre": nombre, "kind": t.get("kind"), "campos": campos, "posibles": [p["name"] for p in t.get("possibleTypes") or []]}


def _simples(campos: list[dict]) -> list[str]:
    return [c["nombre"] for c in campos if c["kind"] in _TIPOS_SIMPLES and not c["con_args"] and not _PERSONAL.search(c["nombre"])]


def introspeccionar(cliente) -> dict:
    """Esquema que importa para ubicar el número de venta: sin datos, solo nombres."""
    orden = tipo(cliente, "Order")
    por_nombre = {c["nombre"]: c for c in orden["campos"]}
    out = {"Order": orden, "ownerData": None, "ownerData_tipos": {}, "Payment": None, "Shipping": None}
    od = por_nombre.get("ownerData")
    if od and od["tipo"]:
        t = tipo(cliente, od["tipo"])
        out["ownerData"] = {"tipo": od["tipo"], "kind": t["kind"], "posibles": t["posibles"]}
        for p in t["posibles"]:
            out["ownerData_tipos"][p] = tipo(cliente, p)
    for campo, clave in (("payments", "Payment"), ("shipping", "Shipping")):
        c = por_nombre.get(campo)
        if c and c["tipo"]:
            out[clave] = tipo(cliente, c["tipo"])
    return out


_Q_PAG = "query($page:Int,$start:Int!,$end:Int!,$tab:ID){ orders { find(page:$page, tab:$tab, dateRange:{field:\"MtOrder.created\", byDate:{start:$start,end:$end}}) { pageInfo { count } data { %s } } } }"


def _rango(dia: date) -> tuple[int, int]:
    a = datetime.combine(dia, time.min, tzinfo=_AR)
    return int(a.timestamp()), int((a + timedelta(days=1)).timestamp()) - 1


def _pagina(cliente, tab: str, dia: date, page: int, seleccion: str) -> list[dict]:
    a, b = _rango(dia)
    d = cliente.graphql(_Q_PAG % seleccion, {"page": page, "start": a, "end": b, "tab": tab})
    return d["orders"]["find"]["data"] or []


def ubicar(cliente, numero: str, dia: date) -> dict | None:
    """(tab, página, id interno) de la orden con ese `customOrderId` en ese día, o None."""
    numero = str(numero).strip()
    for tab in TABS:
        for page in range(1, MAX_PAGINAS + 1):
            lote = _pagina(cliente, tab, dia, page, "id customOrderId owner")
            if not lote:
                break
            for o in lote:
                if str(o.get("customOrderId") or "") == numero:
                    return {"tab": tab, "pagina": page, "id": o["id"], "owner": o.get("owner")}
    return None


def _bloques(esq: dict) -> list[tuple[str, str]]:
    """[(nombre del bloque, selección GraphQL)]: cada uno se pide aparte para que un campo que falle no tire a los demás."""
    bs = [("orden", " ".join(_simples(esq["Order"]["campos"])))]
    frag = []
    for p, t in (esq.get("ownerData_tipos") or {}).items():
        s = _simples(t["campos"])
        if s:
            frag.append(f"... on {p} {{ __typename {' '.join(s)} }}")
    if frag:
        bs.append(("ownerData", "ownerData { " + " ".join(frag) + " }"))
    for clave, campo in (("Payment", "payments"), ("Shipping", "shipping")):
        t = esq.get(clave)
        if t:
            s = _simples(t["campos"])
            if s:
                bs.append((campo, f"{campo} {{ {' '.join(s)} }}"))
    return bs


def _parece(v) -> str | None:
    s = str(v).strip()
    if _ES_ML16.match(s):
        return "16 dígitos que empiezan con 2: formato de número de venta de ML"
    if _ES_NUM.match(s):
        return f"{len(s)} dígitos: puede ser número de venta de ML o id de pago de MP"
    return None


def recolectar(obj, ruta: str = "") -> list[dict]:
    """Recorre un valor (dict/lista/JSON-texto) y devuelve los números que parecen un id de ML/MP, con su ruta."""
    import json
    out: list[dict] = []
    if isinstance(obj, str) and obj[:1] in "{[":
        try:
            obj = json.loads(obj)
        except ValueError:
            pass
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += recolectar(v, f"{ruta}.{k}" if ruta else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += recolectar(v, f"{ruta}[{i}]")
    elif obj is not None and not isinstance(obj, bool):
        texto = str(obj).strip()
        partes = [x for x in re.split(r"[,;\s]+", texto) if x] if isinstance(obj, str) and len(texto) > 16 else [texto]
        for parte in partes:
            motivo = _parece(parte)
            if motivo:
                out.append({"ruta": ruta, "valor": parte, "pinta": motivo + (" (viene dentro de una lista separada por comas)" if len(partes) > 1 else "")})
    return out


def probar_en_ml(candidatos: list[dict], ml_get: Callable[[str, str], dict], cuentas=("IT", "MT"), tope: int = 12) -> None:
    """Cada candidato de 10 a 16 dígitos se prueba con GET /orders/{id} en cada cuenta: si ML responde una orden, es CONFIRMADO. Solo lectura, con tope de consultas."""
    gastadas = 0
    vistos: dict[str, dict] = {}
    for c in candidatos:
        v = c["valor"]
        if v in vistos:
            c.update(vistos[v])
            continue
        res = {"ml": "SUPUESTO", "ml_detalle": "no se probó (tope de consultas)"}
        if gastadas < tope:
            detalle = []
            for cu in cuentas:
                gastadas += 1
                try:
                    d = ml_get(f"https://api.mercadolibre.com/orders/{v}", cu) or {}
                    if d.get("id"):
                        res = {"ml": "CONFIRMADO", "ml_detalle": f"ML la reconoce como orden de venta de la cuenta {cu} (estado {d.get('status')}, pack {d.get('pack_id') or '—'}, {len(d.get('payments') or [])} pago(s))",
                               "cuenta": cu, "pagos": [p.get("id") for p in d.get("payments") or []]}
                        break
                    detalle.append(f"{cu}: sin datos")
                except Exception as e:  # noqa: BLE001 -- 403/404 = no es de esa cuenta; el motivo se muestra sin tokens
                    detalle.append(f"{cu}: {type(e).__name__}")
            else:
                res = {"ml": "SUPUESTO", "ml_detalle": "ML no la reconoce como orden de ninguna cuenta (" + "; ".join(detalle) + "): puede ser un id de pago de MP u otro número"}
        vistos[v] = res
        c.update(res)


def numeros_de(texto: str | None) -> list[str]:
    return list(dict.fromkeys(x for x in re.split(r"[,;\s]+", texto or "") if x))


def ubicar_valores(bloques: dict, numeros: list[str]) -> list[dict]:
    """Dónde, en lo que devolvió Ecom para la orden, aparece cada número buscado (por el VALOR, no por el nombre del campo)."""
    import json
    out = []
    for nombre, fila in bloques.items():
        plano = json.dumps(fila, ensure_ascii=False, default=str)
        for n in numeros:
            if n in plano:
                rutas = [c["ruta"] for c in recolectar(fila, nombre) if c["valor"] == n]
                out.append({"numero": n, "bloque": nombre, "rutas": rutas or [nombre]})
    return out


def validar_operaciones(numeros: list[str], ml_get: Callable[[str, str], dict], pack_esperado: str | None = None, cuentas=("IT", "MT")) -> dict:
    """Prueba cada número con GET /orders/{id} (solo lectura) en cada cuenta y compara pack y pagos entre ellos: ¿son del mismo carrito y del mismo pago de MP?"""
    filas = []
    for n in numeros[:10]:
        fila = {"numero": n, "reconocida": False, "intentos": []}
        for cu in cuentas:
            try:
                d = ml_get(f"https://api.mercadolibre.com/orders/{n}", cu) or {}
            except Exception as e:  # noqa: BLE001 -- el motivo se muestra sin tokens
                fila["intentos"].append(f"{cu}: {type(e).__name__}")
                continue
            if not d.get("id"):
                fila["intentos"].append(f"{cu}: sin datos")
                continue
            pagos = [{"id": p.get("id"), "estado": p.get("status"), "monto": p.get("transaction_amount"), "total_pagado": p.get("total_paid_amount"),
                      "fecha_aprobado": p.get("date_approved")} for p in d.get("payments") or []]
            fila.update(reconocida=True, cuenta=cu, estado=d.get("status"), pack_id=str(d["pack_id"]) if d.get("pack_id") else None,
                        envio_id=str(((d.get("shipping") or {}).get("id")) or "") or None, total=d.get("total_amount"), pagado=d.get("paid_amount"),
                        fecha=d.get("date_closed") or d.get("date_created"), pagos=pagos, items=[(i.get("item") or {}).get("id") for i in d.get("order_items") or []])
            break
        filas.append(fila)
    ok = [f for f in filas if f["reconocida"]]
    packs = {f["pack_id"] for f in ok}
    pagos = [tuple(sorted(str(p["id"]) for p in f["pagos"])) for f in ok]
    res = {"filas": filas, "mismo_pack": len(ok) > 1 and len(packs) == 1 and None not in packs if len(ok) > 1 else None,
           "mismos_pagos": len(set(pagos)) == 1 if len(ok) > 1 else None, "mismo_envio": len({f["envio_id"] for f in ok}) == 1 if len(ok) > 1 else None}
    if pack_esperado:
        res["pack_esperado"] = {"valor": pack_esperado, "coincide": [f["numero"] for f in ok if f["pack_id"] == pack_esperado]}
    # a qué corresponde la «Operación» de MP: se compara con los ids de pago y con el pack
    res["operacion_mp"] = {"es_id_de_pago": any(str(p["id"]) == n for f in ok for p in f["pagos"] for n in numeros),
                           "es_pack": bool(pack_esperado) and pack_esperado in packs}
    return res


def sondear(cliente, numero: str, dia: date, ml_get: Callable[[str, str], dict] | None = None, numeros: list[str] | None = None) -> dict:
    esq = introspeccionar(cliente)
    res = {"orden": str(numero), "fecha": dia.isoformat(), "esquema": {
        "Order": [c["nombre"] + ":" + str(c["tipo"]) for c in esq["Order"]["campos"]],
        "ownerData": esq.get("ownerData"),
        "ownerData_tipos": {k: [c["nombre"] + ":" + str(c["tipo"]) for c in v["campos"]] for k, v in esq["ownerData_tipos"].items()},
        "Payment": [c["nombre"] + ":" + str(c["tipo"]) for c in (esq.get("Payment") or {}).get("campos", [])],
        "Shipping": [c["nombre"] + ":" + str(c["tipo"]) for c in (esq.get("Shipping") or {}).get("campos", [])],
        "omitidos_por_ser_datos_personales": sorted({c["nombre"] for c in esq["Order"]["campos"] if _PERSONAL.search(c["nombre"])}),
    }}
    u = ubicar(cliente, numero, dia)
    if not u:
        res.update(encontrada=False, aviso=f"No encontré la orden {numero} creada el {dia.isoformat()} en las pestañas {', '.join(TABS)}: revisá la fecha.")
        return res
    res.update(encontrada=True, owner=u["owner"], bloques={}, errores={}, candidatos=[])
    for nombre, sel in _bloques(esq):
        try:
            fila = next((o for o in _pagina(cliente, u["tab"], dia, u["pagina"], "id " + sel) if str(o["id"]) == str(u["id"])), None)
        except Exception as e:  # noqa: BLE001
            res["errores"][nombre] = str(e)[:200]
            continue
        if fila is None:
            res["errores"][nombre] = "la orden no vino en la misma página"
            continue
        fila = {k: v for k, v in fila.items() if k != "id"} if nombre == "orden" else fila.get(nombre if nombre != "ownerData" else "ownerData")
        res["bloques"][nombre] = fila
        res["candidatos"] += recolectar(fila, nombre)
    if numeros:
        res["ubicados"] = ubicar_valores(res["bloques"], numeros)
    if ml_get:
        probar_en_ml(res["candidatos"], ml_get)
    res["resumen"] = [c for c in res["candidatos"] if c.get("ml") == "CONFIRMADO"]
    return res


def _ml_get_real():
    from ml_full import MLFullClient
    ml = MLFullClient()

    def get(url: str, cuenta: str) -> dict:
        return ml._get(url, {}, {"Authorization": f"Bearer {ml._token(cuenta)}"}) or {}
    return get


@router.get("/ecom-venta-ml")
async def ecom_venta_ml(request: Request, orden: str | None = None, fecha: str | None = None, operaciones: str | None = None, pack: str | None = None):
    """`orden` + `fecha`: ubica en Ecom el campo que trae el número de venta (y lo busca por `operaciones`, el «# Operación Canal» del Excel, si se pasa).
    `operaciones` solo (sin orden): prueba esos números en ML (pack, envío, pagos) sin tocar Ecom. `pack`: el que se ve en la pantalla de ventas de ML."""
    import ml_consulta
    ml_consulta._admin(request)
    nums = numeros_de(operaciones)
    if any(not _ES_NUM.match(n) for n in nums):
        raise HTTPException(status_code=422, detail="operaciones: números de 9 a 16 dígitos separados por coma.")
    if pack and not _ES_NUM.match(pack.strip()):
        raise HTTPException(status_code=422, detail="pack: número de 9 a 16 dígitos.")
    if not orden and not nums:
        raise HTTPException(status_code=422, detail="Pasá la orden de Ecom con su fecha, o los números de operación.")
    res: dict = {}
    if orden:
        try:
            dia = date.fromisoformat(fecha or "")
        except ValueError:
            raise HTTPException(status_code=422, detail="fecha: AAAA-MM-DD (el día en que se creó la orden en Ecom).")
        if not re.fullmatch(r"[A-Za-z0-9-]{3,20}", orden.strip()):
            raise HTTPException(status_code=422, detail="orden: el «Numero Orden» de Ecom.")
        from rentabilidad.ingesta_ecom_api import EcomApiClient

        def correr():
            return sondear(EcomApiClient(), orden.strip(), dia, _ml_get_real(), nums)
        try:
            res = await run_in_threadpool(correr)
        except Exception as e:  # noqa: BLE001 -- sin credenciales de Ecom, Ecom caído, etc.: mensaje sin secretos
            raise HTTPException(status_code=502, detail=f"No se pudo consultar Ecom: {type(e).__name__}: {str(e)[:160]}")
    if nums:
        res["ml"] = await run_in_threadpool(validar_operaciones, nums, _ml_get_real(), (pack or "").strip() or None)
    return res
