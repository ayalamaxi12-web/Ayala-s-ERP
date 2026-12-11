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
                    return {"tab": tab, "pagina": page, "id": o["id"], "owner": o.get("owner"), "customOrderId": str(o.get("customOrderId"))}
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


MAX_LLAMADAS = 160
_CLAVE_OTRAS = ("chAccountId", "ownerId", "packId")
# Campos de Ecom que dan «Internal server error» en toda orden (visto 11/12): ya no se piden.
_EXCLUIR = {"ownerDisplayId", "pickUpDate"}


def _gql_parcial(cliente, query: str, variables: dict) -> tuple[dict, list]:
    """Como `cliente.graphql` pero SIN levantar ante `errors`: devuelve (data parcial, errores). Solo lectura (una query)."""
    from rentabilidad.ingesta_ecom_api import _BASE_URL, _GRAPHQL_PATH, _parece_error_de_autenticacion
    if not cliente._cookie_vigente():
        cliente._login()
    resp = cliente._post(_BASE_URL + _GRAPHQL_PATH, {"query": query, "variables": variables}, cliente._cookie)
    if _parece_error_de_autenticacion(resp):
        cliente._login()
        resp = cliente._post(_BASE_URL + _GRAPHQL_PATH, {"query": query, "variables": variables}, cliente._cookie)
    if not isinstance(resp.body, dict):
        raise RuntimeError(f"respuesta no-JSON de Ecom (status {resp.status_code})")
    return resp.body.get("data") or {}, list(resp.body.get("errors") or [])


def especificaciones(esq: dict, solo: tuple[str, ...] | None = None) -> list[dict]:
    """Un campo por especificación: {nombre, sel (GraphQL), get(fila)}. `solo`: nombres de campo a incluir (None = todos los simples)."""
    out: list[dict] = []
    ok = lambda n: n not in _EXCLUIR and (solo is None or n in solo)  # noqa: E731
    for n in _simples(esq["Order"]["campos"]):
        if ok(n):
            out.append({"nombre": f"Order.{n}", "sel": n, "get": (lambda f, n=n: f.get(n))})
    for pt, t in (esq.get("ownerData_tipos") or {}).items():
        for n in _simples(t["campos"]):
            if ok(n):
                out.append({"nombre": f"ownerData[{pt}].{n}", "sel": f"ownerData {{ ... on {pt} {{ __typename {n} }} }}",
                            "get": (lambda f, n=n, pt=pt: (f.get("ownerData") or {}).get(n) if (f.get("ownerData") or {}).get("__typename") == pt else None)})
    for clave, campo in (("Payment", "payments"), ("Shipping", "shipping")):
        t = esq.get(clave)
        for n in _simples(t["campos"]) if t else []:
            if ok(n):
                def g(f, n=n, campo=campo):
                    v = f.get(campo)
                    return [x.get(n) for x in v] if isinstance(v, list) else (v or {}).get(n)
                out.append({"nombre": f"{campo}.{n}", "sel": f"{campo} {{ {n} }}", "get": g})
    return out


def leer_por_campo(cliente, tab: str, dia: date, pagina: int, specs: list[dict], cont: list[int]) -> dict:
    """Pide los campos en grupos y, si un grupo da error, lo parte a la mitad hasta aislar el campo que falla (un campo malo no tira a los demás).
    Devuelve {nombre: {"valores": {id de orden: valor}, "errores": {id de orden: texto}}} para TODAS las órdenes de esa página.
    Usa el dato parcial de GraphQL: un error de una fila no invalida las otras. `cont[0]` cuenta las consultas (tope `MAX_LLAMADAS`)."""
    base = _pagina(cliente, tab, dia, pagina, "id customOrderId owner")
    ids = [str(o["id"]) for o in base]
    a, b = _rango(dia)
    res: dict = {}

    def hoja(sp, data, errs):
        # Cada valor se asigna por el `id` que trae SU PROPIA fila, nunca por posición: entre una consulta y otra la página puede
        # reordenarse o correrse (entran órdenes nuevas) y por posición el valor de una orden terminaba en la vecina (1460682 → 1460683).
        filas = ((data.get("orders") or {}).get("find") or {}).get("data") or []
        errores: dict = {}
        for e in errs:
            ruta = e.get("path") or []
            msg = str(e.get("message") or "error")[:160]
            idx = ruta[ruta.index("data") + 1] if "data" in ruta and ruta.index("data") + 1 < len(ruta) and isinstance(ruta[ruta.index("data") + 1], int) else None
            if idx is None:
                errores = {i: msg for i in ids}
                break
            fila = filas[idx] if idx < len(filas) else None
            if fila and fila.get("id") is not None:
                errores[str(fila["id"])] = msg
            elif idx < len(ids):                                   # la fila vino nula (el error anuló la fila): no hay id propio, solo la posición
                errores[ids[idx]] = msg + " [fila ubicada por posición]"
        valores = {}
        for f in filas:
            if f and f.get("id") is not None and str(f["id"]) not in errores:
                try:
                    valores[str(f["id"])] = sp["get"](f)
                except Exception as e:  # noqa: BLE001
                    errores[str(f["id"])] = f"{type(e).__name__}"
        res[sp["nombre"]] = {"valores": valores, "errores": errores}

    def rec(grupo):
        if cont[0] >= MAX_LLAMADAS:
            for sp in grupo:
                res[sp["nombre"]] = {"valores": {}, "errores": {i: "no se probó (tope de consultas)" for i in ids}}
            return
        cont[0] += 1
        q = _Q_PAG % ("id " + " ".join(sorted({sp["sel"] for sp in grupo})))
        try:
            data, errs = _gql_parcial(cliente, q, {"page": pagina, "start": a, "end": b, "tab": tab})
        except Exception as e:  # noqa: BLE001
            data, errs = {}, [{"message": f"{type(e).__name__}: {str(e)[:120]}"}]
        if not errs:
            for sp in grupo:
                hoja(sp, data, [])
        elif len(grupo) > 1:
            m = len(grupo) // 2
            rec(grupo[:m])
            rec(grupo[m:])
        else:
            hoja(grupo[0], data, errs)
    for k in range(0, len(specs), 12):
        rec(specs[k:k + 12])
    return res


def _fila_de(res: dict, oid: str) -> dict:
    return {n: ({"estado": "error", "error": r["errores"][oid]} if oid in r["errores"] else {"estado": "ok", "valor": r["valores"].get(oid)}) for n, r in res.items()}


def probar_otras_fechas(cliente, fechas: list[date], esq: dict, por_dia: int = 3) -> list[dict]:
    """Los campos clave (chAccountId, ownerId, packId) en órdenes de ML de OTROS días: ¿el error depende de la orden? Solo lectura."""
    specs = especificaciones(esq, _CLAVE_OTRAS)
    out = []
    for dia in fechas:
        cont = [0]
        elegidas = 0
        for tab in TABS:
            if elegidas >= por_dia:
                break
            lote = _pagina(cliente, tab, dia, 1, "id customOrderId owner")
            ml = [o for o in lote if "ml" in str(o.get("owner") or "").lower()][:por_dia - elegidas]
            if not ml:
                continue
            campos = leer_por_campo(cliente, tab, dia, 1, specs, cont)
            for o in ml:
                out.append({"fecha": dia.isoformat(), "tab": tab, "orden": o.get("customOrderId"), "owner": o.get("owner"), "campos": _fila_de(campos, str(o["id"]))})
            elegidas += len(ml)
        if not elegidas:
            out.append({"fecha": dia.isoformat(), "aviso": "no encontré órdenes de ML en la primera página de ese día"})
    return out


_EXPORT = re.compile(r"(export|report|csv|xls|excel|download|descarg|file|bulk|extract)", re.I)


def buscar_exportacion(cliente) -> dict:
    """Solo NOMBRES de consultas de Ecom que parecen de exportación (no se llama a ninguna)."""
    out: dict = {}
    try:
        q = tipo(cliente, "Query")
        out["Query"] = [c["nombre"] for c in q["campos"] if _EXPORT.search(c["nombre"])]
        por = {c["nombre"]: c for c in q["campos"]}
        if por.get("orders", {}).get("tipo"):
            out["Query.orders"] = [c["nombre"] for c in tipo(cliente, por["orders"]["tipo"])["campos"] if _EXPORT.search(c["nombre"])]
    except Exception as e:  # noqa: BLE001
        out["aviso"] = f"no se pudo introspeccionar: {type(e).__name__}: {str(e)[:120]}"
    return out


ALTERNATIVAS = [
    "Si ownerDisplayId sigue fallando en la orden: pedirlo desde otra consulta de Ecom (por ejemplo orders.get/orders.findOne con el id interno, o ownerData en ChChannelOrder), porque el error suele ser de la resolución de esa fila, no del campo.",
    "Exportación del módulo de ventas: el Excel «# Operación Canal» sale de un endpoint de exportación del panel (se ve en la pestaña Red del navegador al exportar). Si lo pasás (solo la URL y los nombres de parámetros, sin cookies), lo replico en solo lectura.",
    "Plan B sin Ecom: ML ya trae el número de venta (GET /orders/search por cuenta, ya usado en Envíos reales); se cruza con la orden de Ecom por monto + SKU + fecha, con rótulo SUPUESTO y marca «revisar» si hay más de un candidato.",
    "Plan C: que Ecom pueda sumar ese campo al Excel/API que ya consume n8n; es un pedido a Ecom, no se escribe nada desde acá.",
]


def probar_mp(candidatos: list[tuple[str, str]], mp_get: Callable[[str, str], tuple[int, list[str]]], cuentas=("IT", "MT"), tope: int = 14) -> list[dict]:
    """GET /v1/payments/{id} de Mercado Pago por cada candidato [(número, origen)]: SOLO el código de respuesta y los NOMBRES de los campos que vienen (sin valores). Solo lectura."""
    out, vistos = [], set()
    for num, origen in candidatos:
        if num in vistos or not _ES_NUM.match(str(num)):
            continue
        vistos.add(num)
        if len(out) >= tope:
            out.append({"numero": num, "origen": origen, "aviso": "no se probó (tope de consultas)"})
            continue
        r = {}
        for cu in cuentas:
            try:
                cod, campos, *extra = mp_get(f"https://api.mercadopago.com/v1/payments/{num}", cu)
                r[cu] = {"codigo": cod, "campos": campos}
                if extra and extra[0]:
                    r[cu]["claves"] = extra[0]
            except Exception as e:  # noqa: BLE001
                r[cu] = {"codigo": None, "error": type(e).__name__}
        out.append({"numero": num, "origen": origen, "cuentas": r})
    return out


_MP_CLAVES = ("status", "money_release_status", "money_release_date", "net_received_amount", "date_approved")


def _mp_get_real():
    """GET a api.mercadopago.com. Credencial: `MP_ACCESS_TOKEN_<CUENTA>` (Railway) si existe; si no, el token de ML de esa cuenta. Nunca se muestra."""
    import os
    import time
    import requests
    from ml_full import MLFullClient
    ml = MLFullClient()

    def get(url: str, cuenta: str):
        time.sleep(0.25)
        tok = os.environ.get(f"MP_ACCESS_TOKEN_{cuenta}") or ml._token(cuenta)
        r = requests.get(url, headers={"Authorization": f"Bearer {tok}"}, timeout=15)
        try:
            j = r.json()
        except ValueError:
            j = None
        if not isinstance(j, dict):
            return r.status_code, []
        # Solo los campos de acreditación (no personales); el resto se informa por nombre.
        return r.status_code, sorted(j.keys()), {k: j.get(k) for k in _MP_CLAVES if k in j}
    return get


_LIB = ("money_release_date", "money_release_status", "date_approved", "status")


def _cargar(v):
    import json
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _buscar(obj, nombre):
    """Primer valor de la clave `nombre` en un JSON anidado (None si no está)."""
    if isinstance(obj, dict):
        if nombre in obj and not isinstance(obj[nombre], (dict, list)):
            return obj[nombre]
        for v in obj.values():
            r = _buscar(v, nombre)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _buscar(v, nombre)
            if r is not None:
                return r
    return None


def resumen_detalle(v) -> dict | None:
    """De `Payment.details` (JSON del pago crudo de MP): SOLO los nombres de clave y los 4 valores de acreditación; nada más (hay datos personales del pagador)."""
    d = _cargar(v)
    if not isinstance(d, (dict, list)):
        return None
    out = {"claves": sorted(d.keys()) if isinstance(d, dict) else ["(lista)"]}
    for k in _LIB:
        x = _buscar(d, k)
        if x is not None:
            out[k] = x
    return out


def ids_de_ml(campos: dict, pack_extra: str | None = None) -> dict:
    """Pack, envío y orden de ML que trae Ecom en ownerData (MlShipping / MlOrder) para una orden."""
    def val(n):
        c = campos.get(n) or {}
        return str(c["valor"]).strip() if c.get("estado") == "ok" and c.get("valor") not in (None, "") else None
    pack = {val("ownerData[MlShipping].packId"), val("ownerData[MlOrder].packId"), (pack_extra or None)}
    envio = {val("ownerData[MlShipping].id"), val("ownerData[MlOrder].mlShippingId")}
    orden = {val("ownerData[MlShipping].mlOrderId"), val("ownerData[MlOrder].id")}
    return {"pack": sorted(x for x in pack if x), "envio": sorted(x for x in envio if x), "orden": sorted(x for x in orden if x)}


def _paso(ml_get, url: str, cuenta: str):
    try:
        return {"estado": "ok"}, (ml_get(url, cuenta) or {})
    except Exception as e:  # noqa: BLE001 -- el motivo sale sin URL con ids ni tokens
        r = getattr(e, "response", None)
        return {"estado": "error", "codigo": getattr(r, "status_code", None) or getattr(e, "status_code", None), "motivo": type(e).__name__}, {}


def recorrer_ml(ids: dict, ml_get, mp_get=None, cuentas=("IT", "MT"), tope: int = 48) -> dict:
    """pack → GET /packs/{id}; envío → GET /shipments/{id} (order_id); orden → GET /orders/{id} (payments[].id); pago → GET /v1/payments/{id} de MP.
    Todo con IT y MT, solo lectura. Devuelve cada paso con su resultado."""
    pasos: list[dict] = []
    n = [0]

    def hacer(etapa, id_, url, cu, resumen):
        if n[0] >= tope:
            pasos.append({"etapa": etapa, "id": id_, "cuenta": cu, "estado": "no se probó (tope de consultas)"})
            return {}
        n[0] += 1
        est, d = _paso(ml_get, url, cu)
        paso = {"etapa": etapa, "id": id_, "cuenta": cu, **est}
        if est["estado"] == "ok":
            paso["detalle"] = resumen(d)
        pasos.append(paso)
        return d if est["estado"] == "ok" else {}
    ordenes = set(ids.get("orden") or [])
    for pk in ids.get("pack") or []:
        for cu in cuentas:
            d = hacer("pack", pk, f"https://api.mercadolibre.com/packs/{pk}", cu,
                      lambda d: {"estado": d.get("status"), "ordenes": [o.get("id") for o in d.get("orders") or []], "envio": (d.get("shipment") or {}).get("id")})
            ordenes |= {str(o.get("id")) for o in d.get("orders") or [] if o.get("id")}
    for sh in ids.get("envio") or []:
        for cu in cuentas:
            d = hacer("envío", sh, f"https://api.mercadolibre.com/shipments/{sh}", cu, lambda d: {"estado": d.get("status"), "order_id": d.get("order_id")})
            if d.get("order_id"):
                ordenes.add(str(d["order_id"]))
    pagos: dict[str, str] = {}
    for oid in sorted(ordenes)[:8]:
        for cu in cuentas:
            d = hacer("orden", oid, f"https://api.mercadolibre.com/orders/{oid}", cu,
                      lambda d: {"estado": d.get("status"), "pack_id": d.get("pack_id"), "envio": (d.get("shipping") or {}).get("id"),
                                 "pagos": [{"id": p.get("id"), "estado": p.get("status"), "monto": p.get("transaction_amount")} for p in d.get("payments") or []]})
            for p in d.get("payments") or []:
                if p.get("id"):
                    pagos[str(p["id"])] = cu
    if mp_get:
        for pid in list(pagos)[:8]:
            for cu in cuentas:
                if n[0] >= tope:
                    pasos.append({"etapa": "pago MP", "id": pid, "cuenta": cu, "estado": "no se probó (tope de consultas)"})
                    continue
                n[0] += 1
                try:
                    cod, campos, *extra = mp_get(f"https://api.mercadopago.com/v1/payments/{pid}", cu)
                    pasos.append({"etapa": "pago MP", "id": pid, "cuenta": cu, "estado": "ok" if cod == 200 else "error", "codigo": cod, "detalle": {"campos": campos, **({"claves": extra[0]} if extra and extra[0] else {})}})
                except Exception as e:  # noqa: BLE001
                    pasos.append({"etapa": "pago MP", "id": pid, "cuenta": cu, "estado": "error", "motivo": type(e).__name__})
    return {"pasos": pasos, "ordenes": sorted(ordenes), "pagos": sorted(pagos),
            "completo": bool(ids.get("pack") or ids.get("envio")) and any(p["etapa"] == "pago MP" and p.get("codigo") == 200 for p in pasos)}


def aviso_credencial_mp(pasos: list[dict]) -> str | None:
    cod = {p.get("codigo") for p in pasos if p.get("etapa") == "pago MP"}
    if cod & {401, 403} and 200 not in cod:
        return ("MP rechazó el token con el que se probó (401/403). Falta cargar en Railway la credencial de Mercado Pago de cada cuenta: "
                "MP_ACCESS_TOKEN_IT y MP_ACCESS_TOKEN_MT (access token de la aplicación de MP de esa cuenta, con permiso de lectura de pagos). No se pegan por chat.")
    return None


_Q_BLOQUE = ("query($page:Int,$start:Int!,$end:Int!,$tab:ID){ orders { find(page:$page, tab:$tab, dateRange:{field:\"MtOrder.created\", byDate:{start:$start,end:$end}}) "
             "{ pageInfo { page pageCount count } data { id owner ownerData { ... on MlShipping { __typename id mlOrderId packId } ... on MlOrder { __typename id packId mlShippingId accountId } } } } } }")


def verificar_bloque(cliente, dia: date) -> list[dict]:
    """¿orders.find devuelve ownerData[MlShipping|MlOrder] en bloque (una consulta por página, sin una por orden)? Cuenta filas con pack/envío/error. Solo lectura."""
    a, b = _rango(dia)
    out = []
    for tab in TABS:
        try:
            data, errs = _gql_parcial(cliente, _Q_BLOQUE, {"page": 1, "start": a, "end": b, "tab": tab})
        except Exception as e:  # noqa: BLE001
            out.append({"tab": tab, "error": f"{type(e).__name__}: {str(e)[:120]}"})
            continue
        f = (data.get("orders") or {}).get("find") or {}
        filas = f.get("data") or []
        malas = set()
        for e in errs:
            ruta = e.get("path") or []
            if "data" in ruta and ruta.index("data") + 1 < len(ruta) and isinstance(ruta[ruta.index("data") + 1], int):
                malas.add(ruta[ruta.index("data") + 1])
        ml = [o for o in filas if o and (o.get("ownerData") or {}).get("__typename") in ("MlShipping", "MlOrder")]
        pi = f.get("pageInfo") or {}
        out.append({"tab": tab, "filas_en_la_pagina": len(filas), "paginas": pi.get("pageCount"), "ordenes_en_el_dia": pi.get("count"),
                    "con_ownerData_de_ML": len(ml), "con_packId": sum(1 for o in ml if o["ownerData"].get("packId")),
                    "con_id_de_envio": sum(1 for o in ml if o["ownerData"].get("id") or o["ownerData"].get("mlShippingId")),
                    "filas_con_error": len(malas), "errores_distintos": sorted({str(e.get("message"))[:100] for e in errs})[:3],
                    "consultas_para_el_dia": pi.get("pageCount")})
    return out


def comparar_liberacion(cliente, mp_get, esq: dict, desde: date, n: int = 5, cuentas=("IT", "MT")) -> list[dict]:
    """Para `n` órdenes de ML (de días de hace 15 a 30 días): money_release_* de Payment.details en Ecom contra el pago real en MP. Solo lectura; sin datos personales."""
    specs = [sp for sp in especificaciones(esq, ("ownerId", "operationNumber", "status", "details", "dateApproved", "netReceivedAmount")) if sp["nombre"].startswith("payments.")]
    out: list[dict] = []
    for atras in (15, 18, 21, 24, 27, 30):
        if len(out) >= n:
            break
        dia = desde - timedelta(days=atras)
        for tab in TABS:
            base = _pagina(cliente, tab, dia, 1, "id customOrderId owner")
            ml = [o for o in base if "ml" in str(o.get("owner") or "").lower()]
            if not ml:
                continue
            campos = leer_por_campo(cliente, tab, dia, 1, specs, [0])
            for o in ml[:2]:
                oid = str(o["id"])
                fila = _fila_de(campos, oid)
                oid_pagos = (fila.get("payments.ownerId") or {}).get("valor") or []
                dets = (fila.get("payments.details") or {}).get("valor") or []
                for k, pid in enumerate(oid_pagos[:1]):
                    if len(out) >= n or not pid:
                        continue
                    det = resumen_detalle(dets[k] if k < len(dets) else None) or {}
                    ec = {x: det.get(x) for x in _LIB} | {"claves_de_details": det.get("claves"), "status_ecom": (fila.get("payments.status") or {}).get("valor", [None])[k] if isinstance((fila.get("payments.status") or {}).get("valor"), list) else None}
                    mp = {}
                    for cu in cuentas:
                        try:
                            cod, _campos, *extra = mp_get(f"https://api.mercadopago.com/v1/payments/{pid}", cu)
                            mp[cu] = {"codigo": cod, **((extra[0] if extra else {}) or {})}
                        except Exception as e:  # noqa: BLE001
                            mp[cu] = {"codigo": None, "error": type(e).__name__}
                    real = next((v for v in mp.values() if v.get("codigo") == 200), None)
                    coin = {}
                    for campo in ("money_release_date", "money_release_status", "status", "date_approved"):
                        if real is None or ec.get(campo) is None or real.get(campo) is None:
                            coin[campo] = None
                        else:
                            coin[campo] = str(ec[campo])[:19] == str(real[campo])[:19]
                    out.append({"fecha": dia.isoformat(), "orden": o.get("customOrderId"), "pago": str(pid), "ecom": ec, "mp": mp, "coinciden": coin})
    return out


def sondear(cliente, numero: str, dia: date, ml_get: Callable[[str, str], dict] | None = None, numeros: list[str] | None = None,
            otras_fechas: list[date] | None = None, mp_get=None, pagos: list[str] | None = None,
            pack: str | None = None, comparar: bool = False) -> dict:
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
    res.update(encontrada=True, owner=u["owner"], bloques={}, errores={}, candidatos=[],
               orden_verificada={"pedida": str(numero).strip(), "customOrderId_en_ecom": u["customOrderId"], "id_interno": str(u["id"]), "exacta": u["customOrderId"] == str(numero).strip()})
    cont = [0]
    por_campo = leer_por_campo(cliente, u["tab"], dia, u["pagina"], especificaciones(esq), cont)
    res["campos"] = _fila_de(por_campo, str(u["id"]))
    res["consultas_a_ecom"] = cont[0]
    res["errores"] = {n: v["error"] for n, v in res["campos"].items() if v["estado"] == "error"}
    for n, v in res["campos"].items():
        if v["estado"] != "ok" or v["valor"] is None:
            continue
        grupo, _, campo = n.partition(".")
        if grupo == "Order":
            res["bloques"].setdefault("orden", {})[campo] = v["valor"]
        elif grupo.startswith("ownerData["):
            res["bloques"].setdefault("ownerData", {})[campo] = v["valor"]
        elif isinstance(v["valor"], list):
            lst = res["bloques"].setdefault(grupo, [{} for _ in v["valor"]])
            for k, x in enumerate(v["valor"][:len(lst)]):
                lst[k][campo] = x
        else:
            res["bloques"].setdefault(grupo, {})[campo] = v["valor"]
        res["candidatos"] += recolectar(v["valor"], n)
    res["exportacion_en_ecom"] = buscar_exportacion(cliente)
    res["ids_ml"] = ids_de_ml(res["campos"], pack)
    res["pagos_ecom"] = [{**{k: v for k, v in p.items() if k != "details"}, "details": resumen_detalle(p.get("details"))} for p in res["bloques"].get("payments", []) if isinstance(p, dict)]
    if numeros:
        res["ubicados"] = ubicar_valores(res["bloques"], numeros)
    if ml_get:
        probar_en_ml(res["candidatos"], ml_get)
        res["recorrido"] = recorrer_ml(res["ids_ml"], ml_get, mp_get)
        res["credencial_mp"] = aviso_credencial_mp(res["recorrido"]["pasos"])
    res["resumen"] = [c for c in res["candidatos"] if c.get("ml") == "CONFIRMADO"]
    try:
        res["bloque"] = verificar_bloque(cliente, dia)
    except Exception as e:  # noqa: BLE001
        res["bloque"] = [{"error": f"{type(e).__name__}: {str(e)[:120]}"}]
    if otras_fechas:
        try:
            res["otras_fechas"] = probar_otras_fechas(cliente, otras_fechas, esq)
        except Exception as e:  # noqa: BLE001
            res["otras_fechas"] = [{"aviso": f"{type(e).__name__}: {str(e)[:120]}"}]
    if mp_get:
        def _ruta(c):
            r = str(c["ruta"])
            return 0 if r.startswith("payments.ownerId") else 1 if r.startswith("payments.operationNumber") else 3 if r.startswith("payments.details") else 2
        cands = [(x, "parámetro pagos") for x in pagos or []]
        cands += [(c["valor"], c["ruta"]) for c in sorted(res["candidatos"], key=_ruta) if _ruta(c) < 2]
        cands += [(x, "operaciones") for x in numeros or []]
        cands += [(c["valor"], c["ruta"]) for c in sorted(res["candidatos"], key=_ruta) if _ruta(c) >= 2]
        res["mp"] = probar_mp(cands, mp_get)
        res["credencial_mp"] = res.get("credencial_mp") or aviso_credencial_mp([{"etapa": "pago MP", "codigo": x["cuentas"][cu].get("codigo")} for x in res["mp"] if "cuentas" in x for cu in x["cuentas"]])
        if comparar:
            try:
                res["liberacion"] = comparar_liberacion(cliente, mp_get, esq, dia)
            except Exception as e:  # noqa: BLE001
                res["liberacion"] = [{"aviso": f"{type(e).__name__}: {str(e)[:120]}"}]
    # Lo crudo de Payment.details (pago de MP con datos del pagador) NO sale en la respuesta: solo claves y los 4 valores.
    for n_, v in res["campos"].items():
        if n_.endswith(".details") and v.get("estado") == "ok":
            v["valor"] = [resumen_detalle(x) for x in v["valor"]] if isinstance(v["valor"], list) else resumen_detalle(v["valor"])
    for p in res["bloques"].get("payments", []):
        if isinstance(p, dict) and "details" in p:
            p["details"] = resumen_detalle(p["details"])
    return res


def _ml_get_real():
    from ml_full import MLFullClient
    ml = MLFullClient()

    def get(url: str, cuenta: str) -> dict:
        return ml._get(url, {}, {"Authorization": f"Bearer {ml._token(cuenta)}"}) or {}
    return get


@router.get("/ecom-venta-ml")
async def ecom_venta_ml(request: Request, orden: str | None = None, fecha: str | None = None, operaciones: str | None = None, pack: str | None = None,
                    otras_fechas: str | None = None, pagos: str | None = None, envio: str | None = None, comparar: str | None = None):
    """`orden` + `fecha`: ubica en Ecom el campo que trae el número de venta (y lo busca por `operaciones`, el «# Operación Canal» del Excel, si se pasa).
    `operaciones` solo (sin orden): prueba esos números en ML (pack, envío, pagos) sin tocar Ecom. `pack`: el que se ve en la pantalla de ventas de ML.
    `otras_fechas` (AAAA-MM-DD separadas por coma, hasta 5): repite los campos clave en órdenes de ML de esos días. `pagos`: números a probar en MP (GET /v1/payments/{id}: solo código y nombres de campos)."""
    import ml_consulta
    ml_consulta._admin(request)
    nums = numeros_de(operaciones)
    if any(not _ES_NUM.match(n) for n in nums):
        raise HTTPException(status_code=422, detail="operaciones: números de 9 a 16 dígitos separados por coma.")
    if pack and not _ES_NUM.match(pack.strip()):
        raise HTTPException(status_code=422, detail="pack: número de 9 a 16 dígitos.")
    if envio and not _ES_NUM.match(envio.strip()):
        raise HTTPException(status_code=422, detail="envio: número de 9 a 16 dígitos.")
    extra_pagos = numeros_de(pagos)
    if any(not _ES_NUM.match(n) for n in extra_pagos):
        raise HTTPException(status_code=422, detail="pagos: números de 9 a 16 dígitos separados por coma.")
    try:
        fechas_otras = [date.fromisoformat(x.strip()) for x in (otras_fechas or "").split(",") if x.strip()][:5]
    except ValueError:
        raise HTTPException(status_code=422, detail="otras_fechas: AAAA-MM-DD separadas por coma.")
    if not orden and not nums and not extra_pagos and not (pack or "").strip() and not (envio or "").strip():
        raise HTTPException(status_code=422, detail="Pasá la orden de Ecom con su fecha, o los números de operación / pagos.")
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
            return sondear(EcomApiClient(), orden.strip(), dia, _ml_get_real(), nums, fechas_otras, _mp_get_real(), extra_pagos, (pack or "").strip() or None, bool(comparar))
        try:
            res = await run_in_threadpool(correr)
        except Exception as e:  # noqa: BLE001 -- sin credenciales de Ecom, Ecom caído, etc.: mensaje sin secretos
            raise HTTPException(status_code=502, detail=f"No se pudo consultar Ecom: {type(e).__name__}: {str(e)[:160]}")
    if nums:
        res["ml"] = await run_in_threadpool(validar_operaciones, nums, _ml_get_real(), (pack or "").strip() or None)
    if "recorrido" not in res and ((pack or "").strip() or (envio or "").strip()):
        ids = {"pack": [x for x in [(pack or "").strip()] if x], "envio": [x for x in [(envio or "").strip()] if x], "orden": []}
        res["recorrido"] = await run_in_threadpool(recorrer_ml, ids, _ml_get_real(), _mp_get_real())
        res["credencial_mp"] = aviso_credencial_mp(res["recorrido"]["pasos"])
    if "mp" not in res and (nums or extra_pagos):
        cands = [(x, "parámetro pagos") for x in extra_pagos] + [(x, "operaciones") for x in nums]
        cands += [(str(p.get("id")), "pago de ML /orders") for f in (res.get("ml") or {}).get("filas", []) for p in f.get("pagos", [])]
        res["mp"] = await run_in_threadpool(probar_mp, cands, _mp_get_real())
    return res
