"""
Ayala's ERP - Backend API
"""
from pydantic import BaseModel
from fastapi import FastAPI, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
import requests, re, time, os, gspread
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from starlette.concurrency import run_in_threadpool
from google.oauth2.service_account import Credentials
import io
import json

import ml_full
import ml_reposicion
import ml_ofertas
import ayala_core
import competencia_db
from erp_auth import ClaveERPMiddleware
import ml_auth
from ml_auth import APP_ID, CLIENT_SECRET, ML_TOKEN, get_ml_token, get_ml_token_2, ml_headers
from rentabilidad.adapters import CostoVigenteProvider, IvaProvider
from rentabilidad import costos_ecom
from rentabilidad.api import migrar_y_sembrar, router as rentabilidad_router
from rentabilidad.config import ConfiguracionFaltante
from proyeccion_snapshot import router as proyeccion_router
import criterios as criterios_mod
import ml_ofertas_foto
import ml_ofertas_excel
import ml_consulta
import ml_campanas_participar
import ml_full_candidatos
import ml_posventa
import ml_respuestas
from ml_full_foto import router as ml_full_foto_router
from proyeccion_transito import router as transito_router

app = FastAPI(title="Ayala's ERP API", version="1.0.0")
# Orden: el último en agregarse es el más externo. CORS va por fuera de la clave
# para que el 401 también lleve headers CORS y el navegador pueda leerlo.
app.add_middleware(ClaveERPMiddleware)
# CORS cerrado al front en GitHub Pages. CORS_ORIGINS (separados por coma)
# reemplaza la lista, p. ej. para sumar http://localhost:5500 en desarrollo.
# Ojo: CORS solo frena a otros sitios web, no a curl -- la protección real es
# la clave X-ERP-Key (erp_auth.py).
_CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "https://ayalamaxi12-web.github.io").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Proyeccion-Version"])
app.include_router(rentabilidad_router)
app.include_router(proyeccion_router)
app.include_router(ml_full_foto_router)
app.include_router(ml_ofertas_foto.router)
app.include_router(ml_consulta.router)
import ml_sin_permiso
app.include_router(ml_sin_permiso.router)
import ecom_sonda
app.include_router(ecom_sonda.router)
import mp_acreditacion
app.include_router(mp_acreditacion.router)
import ml_costo_envio
app.include_router(ml_costo_envio.router)
import ml_censo_envio
app.include_router(ml_censo_envio.router)
from rentabilidad import comparar_erp_sheet
app.include_router(comparar_erp_sheet.router)
from rentabilidad import correccion_costo_cero
app.include_router(correccion_costo_cero.router)
from rentabilidad import costo_cero_publicaciones
app.include_router(costo_cero_publicaciones.router)
from rentabilidad import correccion_costo_envio_flex
app.include_router(correccion_costo_envio_flex.router)
from rentabilidad import correccion_iva_cargos
app.include_router(correccion_iva_cargos.router)
from rentabilidad import correccion_cargos_fravega
app.include_router(correccion_cargos_fravega.router)
from rentabilidad import desglose_neto, leyenda_sheet
app.include_router(desglose_neto.router)
app.include_router(leyenda_sheet.router)
from rentabilidad import cierre_erp_sheet
app.include_router(cierre_erp_sheet.router)
from rentabilidad import fechas_sheet
app.include_router(fechas_sheet.router)
from rentabilidad import eliminadas_ecom
app.include_router(eliminadas_ecom.router)
from rentabilidad import estado_pago_ecom
app.include_router(estado_pago_ecom.router)
from rentabilidad import devolucion_fravega
app.include_router(devolucion_fravega.router)
from rentabilidad import fravega_planes, fravega_sync_sheet
app.include_router(fravega_sync_sheet.router)
app.include_router(fravega_planes.router)
from reestructura_ml.api import router as reestructura_ml_router  # noqa: E402
app.include_router(reestructura_ml_router)
from limpieza_ml.api import router as limpieza_ml_router  # noqa: E402
app.include_router(limpieza_ml_router)
import fravega_api
app.include_router(fravega_api.router)
app.include_router(transito_router)


# Starlette no agrega los headers de CORSMiddleware a una excepción que se
# escapa sin manejar (ServerErrorMiddleware, que sí devuelve el 500, corre
# POR FUERA de CORSMiddleware) — el navegador nunca llega a leer ese 500 y
# lo reporta como "Failed to fetch", sin mostrar el error real. Encontrado
# en vivo (2026-08-11) probando /rentabilidad/tactica/periodo sin
# RENT_TACTICA_SQL_* configurado. Estos handlers devuelven una Response
# normal, que sí pasa por el middleware con los headers correctos.
@app.exception_handler(ConfiguracionFaltante)
async def _configuracion_faltante_handler(request: Request, exc: ConfiguracionFaltante):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def _error_no_manejado_handler(request: Request, exc: Exception):
    print(f"Error no manejado en {request.url.path}: {exc!r}")
    return JSONResponse(status_code=500, content={"detail": f"Error interno: {exc}"})


@app.on_event("startup")
def _criterios_startup():
    """Deja al día los criterios de Mercado Libre apenas arranca (antes de que corra cualquier cálculo o job)."""
    try:
        _tarifas_actuales()
    except Exception as e:  # noqa: BLE001 -- sin base se usan los valores del código
        print(f"Criterios: no se pudieron cargar en el arranque: {e}")


@app.on_event("startup")
def _ofertas_foto_diaria_startup():
    """Lectura automática de las ofertas (ver `ml_ofertas_foto`): se apaga con OFERTAS_AUTO=0. Solo lectura."""
    ml_ofertas_foto.iniciar_programador(tc_bna_requerido)


@app.on_event("startup")
def _rentabilidad_startup():
    # Crea el esquema (Alembic) y siembra las tablas paramétricas. No debe
    # tumbar el resto del ERP si la base de Rentabilidad no está disponible
    # todavía (ej. RENT_DATABASE_URL sin configurar en un deploy nuevo).
    try:
        migrar_y_sembrar()
    except Exception as e:
        print(f"Rentabilidad: no se pudo migrar/sembrar en el arranque: {e}")
    # El catálogo de costos de Ecom se guarda en la base (una foto por refresco). Acá solo se carga a memoria
    # (milisegundos) y, si no hay una foto de las últimas 24 h, se baja una nueva en este hilo aparte (~80 s).
    import threading
    threading.Thread(target=costos_ecom.precalentar, daemon=True).start()


@app.on_event("startup")
def _envios_reales_startup():
    """Envíos reales de ML: tarea diaria incremental de la madrugada (ver `ml_envios`). Se apaga con ENVIOS_AUTO=0. Solo lectura."""
    import ml_envios
    ml_envios.iniciar_programador()


@app.on_event("startup")
def _mp_acreditacion_startup():
    """Acreditación de Mercado Pago: corrida diaria de la madrugada SOLO con MP_ACRED_AUTO=1 y MP_ACRED_ESCRITURA=1 (ver `mp_acreditacion`). Apagada por defecto."""
    import mp_acreditacion
    mp_acreditacion.iniciar_programador()


@app.on_event("startup")
def _reestructura_ml_startup():
    """Reestructura ML: si el servicio se reinició con una extracción en curso, un vigilante la retoma (lo ya bajado está en la base). Se apaga con RML_AUTO=0."""
    from reestructura_ml import servicio as _rml
    _rml.iniciar_vigilante()

SPREADSHEET_ID = '15b9kMzQFHdBOE5_7vWgriiiulHI6Yc9upJBUBBiXepY'
# "VENTAS POR CANALES MATIAS" -- Excel real de Matías donde vive el control
# de precios de las planchas de sublimación (Ayala Core), pestaña "ERP
# AYALA". Ver ayala_core_precios_excel más abajo.
EXCEL_MATIAS_ID = '1aCQx9iQoLDoT0G-P0vRfRJ-MV9rH7hBeRxXyacWtdXk'
EXCEL_MATIAS_TAB = 'ERP AYALA'

job_status = {}

def get_gs():
    creds_json = os.getenv('GOOGLE_CREDENTIALS_JSON')
    if creds_json:
        creds = Credentials.from_service_account_info(json.loads(creds_json),
            scopes=['https://www.googleapis.com/auth/spreadsheets','https://www.googleapis.com/auth/drive'])
    else:
        creds = Credentials.from_service_account_file('credentials.json',
            scopes=['https://www.googleapis.com/auth/spreadsheets','https://www.googleapis.com/auth/drive'])
    return gspread.authorize(creds)

def extract_ids(url):
    ids = {'item_id': None, 'product_id': None}
    for pat, key in [
        (r'item_id:(ML[A-Z]+\d+)', 'item_id'),
        (r'[?&#]wid=(ML[A-Z]+\d+)', 'item_id'),
        (r'/(MLA\d{8,})', 'item_id'),
        (r'searchVariation=(ML[A-Z]+\d+)', 'product_id'),
        (r'/p/(ML[A-Z]+\d+)', 'product_id'),
        (r'/up/(ML[A-Z]+\d+)', 'product_id'),
    ]:
        m = re.search(pat, url, re.I)
        if m and not ids[key]:
            ids[key] = m.group(1)
    return ids

# ══════════════════════════════════════════════════════
# IDENTIDAD ML — capa F0 (Data Quality)
# Aislada: todavía no la usa ningún endpoint/job. No reemplaza a
# extract_mla/extract_ids en producción hasta que se apruebe ese paso.
# ══════════════════════════════════════════════════════

_ML_PATH_ITEM_RE = re.compile(r'/(ML[A-Z]+-?\d{8,})')
_ML_PATH_PRODUCT_P_RE = re.compile(r'/p/(ML[A-Z]+-?\d+)', re.I)
_ML_PATH_PRODUCT_UP_RE = re.compile(r'/up/(ML[A-Z]+-?\d+)', re.I)
_ML_PARAM_ITEM_ID_RE = re.compile(r'item_id:(ML[A-Z]+-?\d+)', re.I)
_ML_PARAM_WID_RE = re.compile(r'[?&#]wid=(ML[A-Z]+-?\d+)', re.I)
_ML_PARAM_SEARCHVAR_RE = re.compile(r'searchVariation=(ML[A-Z]+-?\d+)', re.I)

def _split_url_zones(link):
    """Separa la URL en (path, resto) donde resto = todo desde el primer '?' o '#' en adelante."""
    s = str(link) if link is not None else ''
    for sep in ('?', '#'):
        idx = s.find(sep)
        if idx != -1:
            return s[:idx], s[idx:]
    return s, ''

def _normalize_ml_id(raw_id):
    """Colapsa variantes con/sin separador ('MLA-123' y 'MLA123') a una forma canónica."""
    return re.sub(r'[^A-Z0-9]', '', raw_id.upper())

def resolve_ml_identity(link):
    """
    Contrato de identidad ML aprobado para F0 (Data Quality — Competitors).
    Devuelve dict {estado, tipo, identificador, link_origen}.
    estado: 'Sin Link' | 'Sin Identificador' | 'Identificador Válido'
    tipo:   'item_id' | 'product_id' | None
    No lanza excepciones ante entradas vacías, None o sin formato de URL.
    """
    origen = link
    s = str(link).strip() if link is not None else ''
    if not s:
        return {'estado': 'Sin Link', 'tipo': None, 'identificador': None, 'link_origen': origen}

    path, _resto = _split_url_zones(s)

    # item_id tiene prioridad: primero el permalink de path (zona más confiable),
    # luego los marcadores nombrados (item_id:/wid=, ya auto-anclados por su propio
    # literal, por eso se buscan sobre el string completo y no solo sobre "resto")
    for pat, zona in ((_ML_PATH_ITEM_RE, path), (_ML_PARAM_ITEM_ID_RE, s), (_ML_PARAM_WID_RE, s)):
        m = pat.search(zona)
        if m:
            return {'estado': 'Identificador Válido', 'tipo': 'item_id',
                    'identificador': _normalize_ml_id(m.group(1)), 'link_origen': origen}

    # product_id: solo si no se encontró item_id
    for pat, zona in ((_ML_PATH_PRODUCT_P_RE, path), (_ML_PATH_PRODUCT_UP_RE, path), (_ML_PARAM_SEARCHVAR_RE, s)):
        m = pat.search(zona)
        if m:
            return {'estado': 'Identificador Válido', 'tipo': 'product_id',
                    'identificador': _normalize_ml_id(m.group(1)), 'link_origen': origen}

    return {'estado': 'Sin Identificador', 'tipo': None, 'identificador': None, 'link_origen': origen}

def fetch_item(item_id):
    r = requests.get(f'https://api.mercadolibre.com/items/{item_id}', headers=ml_headers(), timeout=10)
    return r.json() if r.status_code == 200 else None

def fetch_product(product_id):
    if product_id.upper().startswith('MLAU'): return None
    r = requests.get(f'https://api.mercadolibre.com/products/{product_id}', headers=ml_headers(), timeout=10)
    if r.status_code != 200: return None
    data = r.json()
    if not data.get('buy_box_winner'):
        r2 = requests.get(f'https://api.mercadolibre.com/products/{product_id}/items?limit=1', headers=ml_headers(), timeout=10)
        if r2.status_code == 200:
            results = r2.json().get('results', [])
            if results:
                first = results[0]
                if isinstance(first, dict) and first.get('price', 0) > 0:
                    first['title'] = first.get('title') or data.get('name', '')
                    return first
                elif isinstance(first, str):
                    item = fetch_item(first)
                    if item:
                        item['title'] = item.get('title') or data.get('name', '')
                        return item
    return data

def fetch_seller(seller_id):
    if not seller_id: return ''
    r = requests.get(f'https://api.mercadolibre.com/users/{seller_id}', headers=ml_headers(), timeout=10)
    return r.json().get('nickname', '') if r.status_code == 200 else ''

def parse_item(data, tipo='item'):
    if not data: return None
    if tipo == 'product':
        w = data.get('buy_box_winner') or {}
        title = data.get('name') or data.get('title', '')
        price = w.get('price', 0) or data.get('price', 0)
        orig = w.get('original_price') or data.get('original_price')
        seller = w.get('seller_id') or data.get('seller_id')
        inst = w.get('installments') or data.get('installments')
        nick = ''
    else:
        title = data.get('title', '')
        price = data.get('price', 0)
        orig = data.get('original_price')
        seller = data.get('seller_id')
        nick = (data.get('seller') or {}).get('nickname', '')
        inst = data.get('installments')
    discount = f"{round((1-price/orig)*100)}%" if orig and orig > price else ''
    cuotas = 'Sin cuotas'
    if inst and inst.get('quantity', 1) > 1:
        m = f"${round(inst['amount']):,}".replace(',', '.')
        s = ' sin interés' if inst.get('rate', 1) == 0 else ''
        cuotas = f"{inst['quantity']}x {m}{s}"
    return {'title': title, 'price': price, 'orig_price': orig,
            'discount': discount, 'cuotas': cuotas, 'seller_id': seller, 'seller_nick': nick}

@app.get("/")
def root():
    return {"app": "Ayala's ERP", "version": "1.0.0", "status": "online"}

@app.get("/health")
def health():
    # `commit`: versión desplegada (Railway la informa), para saber si un arreglo ya está en producción. No es secreto.
    return {"status": "ok", "time": datetime.now().isoformat(), "commit": (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "")[:10] or None}

@app.post("/auth/check")
def auth_check():
    """Para que el front verifique su clave sin efectos: es POST, así que el
    middleware exige X-ERP-Key (401 si es mala). `clave_activa` dice si el
    backend ya la está exigiendo (ERP_API_KEY definida) o sigue permisivo."""
    return {"ok": True, "clave_activa": bool(os.environ.get("ERP_API_KEY", "").strip())}

# ══════════════════════════════════════════════════════
# ML TOKEN
# ══════════════════════════════════════════════════════

@app.get("/ml/token")
async def ml_get_token(account: str = "IT"):
    """Get fresh ML token for IT or MT account"""
    if account == "MT":
        return {"token": get_ml_token_2(), "account": "MT", "seller_id": "34801784"}
    return {"token": get_ml_token(), "account": "IT", "seller_id": "115764017"}

# ══════════════════════════════════════════════════════
# ML PROXY
# ══════════════════════════════════════════════════════

@app.get("/ml-proxy")
async def ml_proxy_get(request: Request, path: str):
    token = request.headers.get("x-vk-token", "")
    headers = {"Authorization": f"Bearer {token}"} if token else ml_headers()
    try:
        from ml_items_compat import recortar, sin_attributes_en_url
        url, campos = sin_attributes_en_url(f"https://api.mercadolibre.com/{path.lstrip('/')}")   # `/items?ids=&attributes=` → 403 en ML: se saca y se recorta acá
        r = requests.get(url, headers=headers, timeout=20)
        return recortar(r.json(), campos)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/ml-proxy/{mla}")
async def ml_proxy_put(mla: str, request: Request):
    token = request.headers.get("x-vk-token", "")
    auth = f"Bearer {token}" if token else ml_headers()["Authorization"]
    body = await request.json()
    try:
        r = requests.put(f"https://api.mercadolibre.com/items/{mla}",
            headers={"Authorization": auth, "Content-Type": "application/json"},
            json=body, timeout=20)
        return r.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/ml-proxy")
async def ml_proxy_post(request: Request):
    """Generic ML proxy for PUT/POST/DELETE operations"""
    body = await request.json()
    token = request.headers.get("x-vk-token", "")
    if not token:
        token = get_ml_token()
    method = body.get("method", "PUT").upper()
    path = body.get("path", "")
    payload = body.get("body", {})
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    url = f"https://api.mercadolibre.com/{path}"
    try:
        if method == "PUT":
            r = requests.put(url, headers=headers, json=payload, timeout=15)
        elif method == "POST":
            r = requests.post(url, headers=headers, json=payload, timeout=15)
        elif method == "DELETE":
            r = requests.delete(url, headers=headers, timeout=15)
        else:
            raise HTTPException(status_code=400, detail=f"Method {method} not supported")
        try:
            return r.json()
        except:
            return {"status": r.status_code, "body": r.text[:500]}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/ml-proxy/all-ids/{seller_id}")
async def ml_proxy_all_ids(seller_id: str, request: Request, token: str = ""):
    if not token:
        token = request.headers.get("x-vk-token", "")
    headers = {"Authorization": f"Bearer {token}"} if token else ml_headers()
    ids = []; total = 0; seen = set()
    def fetch_range(sort_order="desc"):
        for offset in range(0, 1000, 100):
            url = f"https://api.mercadolibre.com/users/{seller_id}/items/search?status=active&limit=100&offset={offset}&sort=start_time_{sort_order}"
            r = requests.get(url, headers=headers, timeout=20)
            d = r.json()
            nonlocal total
            if "paging" in d: total = d["paging"].get("total", total)
            results = d.get("results", [])
            if not results: break
            for rid in results:
                if rid not in seen: seen.add(rid); ids.append(rid)
            if len(results) < 100: break
    try:
        fetch_range("desc"); fetch_range("asc")
        for offset in range(0, 1000, 100):
            if len(ids) >= total: break
            url = f"https://api.mercadolibre.com/users/{seller_id}/items/search?status=active&limit=100&offset={offset}&sort=price_desc"
            r = requests.get(url, headers=headers, timeout=20)
            d = r.json(); results = d.get("results", [])
            if not results: break
            for rid in results:
                if rid not in seen: seen.add(rid); ids.append(rid)
            if len(results) < 100: break
        return {"ids": ids, "total": total, "fetched": len(ids)}
    except Exception as e:
        return {"ids": ids, "total": total, "fetched": len(ids), "error": str(e)}

@app.get("/ml-proxy/visits")
async def ml_proxy_visits(ids: str, request: Request):
    token = request.headers.get("x-vk-token", "")
    headers = {"Authorization": f"Bearer {token}"} if token else ml_headers()
    try:
        r = requests.get(f"https://api.mercadolibre.com/items/visits?ids={ids}", headers=headers, timeout=15)
        return r.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ══════════════════════════════════════════════════════
# ML AUTH
# ══════════════════════════════════════════════════════

ML_REDIRECT_URI = "https://ayalamaxi12-web.github.io/Ayala-s-ERP/"

@app.get("/ml/auth/login")
async def ml_auth_login():
    """Reautorizar una cuenta: abre la pantalla de autorización de ML (se entra con la cuenta IT o MT en el navegador). No expone secretos (el client_id va en cualquier URL de OAuth)."""
    if not APP_ID:
        raise HTTPException(status_code=500, detail="Falta ML_APP_ID en el backend")
    from urllib.parse import urlencode
    return RedirectResponse("https://auth.mercadolibre.com.ar/authorization?" + urlencode({"response_type": "code", "client_id": APP_ID, "redirect_uri": ML_REDIRECT_URI}))

@app.get("/ml/auth/estado")
async def ml_auth_estado():
    """Estado de las dos cuentas (protegido con X-ERP-Key; sin tokens): si hay fila en la base, cuándo vence el access token, última renovación y último rechazo de ML."""
    return {"cuentas": await run_in_threadpool(ml_auth.estado)}

@app.post("/ml/exchange")
async def ml_exchange(request: Request):
    """Canjea el `code` de autorización de ML y guarda el par de tokens en la base (fila de la cuenta dueña del token, según el `user_id` que devuelve ML).
    NO devuelve los tokens: la respuesta solo dice qué cuenta quedó autorizada."""
    body = await request.json()
    code = body.get("code", "")
    if not code:
        raise HTTPException(status_code=400, detail="code requerido")
    try:
        r = requests.post("https://api.mercadolibre.com/oauth/token", data={
            "grant_type": "authorization_code", "client_id": APP_ID,
            "client_secret": CLIENT_SECRET, "code": code,
            "redirect_uri": ML_REDIRECT_URI,
        }, timeout=15)
        d = r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo hablar con ML ({type(e).__name__})")
    if r.status_code != 200:
        raise HTTPException(status_code=400, detail=f"ML rechazó el código ({d.get('error') or r.status_code}): se usa una sola vez y vence en minutos; pedí uno nuevo")
    try:
        cuenta = await run_in_threadpool(ml_auth.guardar_autorizacion, d)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ML autorizó pero no se pudo guardar en la base ({type(e).__name__}): repetí la autorización con un código nuevo")
    return {"ok": True, "cuenta": cuenta, "seller_id": ml_auth.SELLERS[cuenta]}

# ══════════════════════════════════════════════════════
# ML TRACKER
# ══════════════════════════════════════════════════════

@app.post("/ml/tracker/run")
async def run_tracker(background_tasks: BackgroundTasks):
    job_id = f"tracker_{int(time.time())}"
    job_status[job_id] = {"status": "running", "started": datetime.now().isoformat(), "log": []}
    background_tasks.add_task(tracker_job, job_id)
    return {"job_id": job_id, "status": "started"}

def tracker_job(job_id):
    log = job_status[job_id]["log"]
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        try:
            sheet = ss.worksheet('ML Competencia')
        except:
            sheet = ss.add_worksheet('ML Competencia', 500, 10)
            sheet.append_row(['Link ML','Título','Vendedor','Precio Real ($)','Precio Tachado ($)','Descuento %','Cuotas','Último Update'])
        all_values = sheet.get_all_values()
        filas_datos = all_values[1:]
        ok = errors = 0; batch = []; lecturas_hist = []
        for i, row in enumerate(filas_datos):
            job_status[job_id]["progress"] = {"current": i, "total": len(filas_datos), "label": "Consultando links"}
            url = row[0].strip() if row else ''
            if not url: continue
            row_num = i + 2
            try:
                ids = extract_ids(url)
                data = None
                if ids['item_id']: data = fetch_item(ids['item_id'])
                if not data and ids['product_id']: data = fetch_product(ids['product_id'])
                tipo = 'item' if ids['item_id'] and data else 'product'
                parsed = parse_item(data, tipo)
                if not parsed:
                    batch.append({'range': f'B{row_num}', 'values': [['❌ Sin datos']]}); errors += 1; continue
                nick = parsed['seller_nick'] or (fetch_seller(parsed['seller_id']) if parsed['seller_id'] else '')
                now = datetime.now().strftime('%d/%m/%Y %H:%M')
                batch.append({'range': f'B{row_num}:H{row_num}', 'values': [[
                    parsed['title'], nick, parsed['price'],
                    parsed['orig_price'] or '', parsed['discount'] or 'Sin descuento',
                    parsed['cuotas'], now]]})
                lecturas_hist.append({'link': url, 'entidad': nick, 'precio': parsed['price'],
                                      'tachado': parsed['orig_price'] or '', 'descuento': parsed['discount'] or '',
                                      'cuotas': parsed['cuotas'], 'estado': 'OK', 'metodo': 'API'})
                ok += 1; time.sleep(0.5)
            except Exception as e:
                log.append(f"❌ Fila {row_num}: {e}"); errors += 1
        if batch: sheet.batch_update(batch)
        competencia_db.registrar_lecturas_seguro(ss, lecturas_hist, 'ML Competencia (tracker)', log)
        job_status[job_id] = {"status": "done", "ok": ok, "errors": errors, "log": log, "finished": datetime.now().isoformat()}
    except Exception as e:
        job_status[job_id] = {"status": "error", "message": str(e), "log": log}

@app.get("/ml/tracker/status/{job_id}")
def tracker_status(job_id: str):
    return job_status.get(job_id, {"status": "not_found"})

# ══════════════════════════════════════════════════════
# ML FULL — conciliación de stock (docs/business/COMERCIAL/canales/
# mercadolibre/03_MODULO_FULL.md). Solo lectura, ninguna escritura al
# canal ni a Ecom. Job propio en ml_full.py (no comparte job_status con
# el resto para no acoplar ese módulo a main.py).
# ══════════════════════════════════════════════════════

@app.post("/ml-full/conciliar/run")
async def ml_full_conciliar_run(background_tasks: BackgroundTasks):
    job_id = f"mlfull_{int(time.time())}"
    background_tasks.add_task(ml_full.iniciar_job, job_id)
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-full/conciliar/status/{job_id}")
async def ml_full_conciliar_status(job_id: str):
    return ml_full.estado_job(job_id) or {"status": "not_found"}

# ══════════════════════════════════════════════════════
# ML FULL — simulador de reposición (mismo doc, §5 y §10 puntos 5/12).
# Sigue siendo de solo lectura: calcula y muestra cuánto convendría
# enviar, no crea el envío real en Mercado Libre. Job propio en
# ml_reposicion.py, no compartido con ml_full.py ni con main.py.
# ══════════════════════════════════════════════════════

@app.post("/ml-full/reposicion/run")
async def ml_full_reposicion_run(
    background_tasks: BackgroundTasks, fecha_llegada: date, dias_ventas: int = 30, semanas_objetivo: float = 3,
):
    job_id = f"mlrepo_{int(time.time())}"
    background_tasks.add_task(
        ml_reposicion.iniciar_job, job_id, None, None, dias_ventas, semanas_objetivo, fecha_llegada,
    )
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-full/reposicion/status/{job_id}")
async def ml_full_reposicion_status(job_id: str):
    return ml_reposicion.estado_job(job_id) or {"status": "not_found"}

def _reposicion_pdf_sync(contenido: bytes) -> dict:
    return {"pendientes_por_inventory": ml_reposicion.parsear_pdf_envio_pendiente(contenido)}

@app.post("/ml-full/reposicion/pdf-envio-pendiente")
async def ml_full_reposicion_pdf(archivo: UploadFile = File(...)):
    """Sube el PDF "Instrucciones de preparación" de un envío Full en
    preparación (lo descarga Maxx a mano del panel de Full de ML -- ver
    docstring de `parsear_pdf_envio_pendiente`, no hay API pública para
    esto). Devuelve `{inventory_id: unidades}` para que el frontend
    complete "Envíos pendientes (paq.)" -- no escribe nada, solo lectura."""
    contenido = await archivo.read()
    return await run_in_threadpool(_reposicion_pdf_sync, contenido)

# ══════════════════════════════════════════════════════
# CAMPAÑAS ML (Excel de la Central de Promociones)
# ══════════════════════════════════════════════════════
import campanas_ml_xlsx

def _campanas_leer_sync(contenido: bytes) -> dict:
    try:
        r = campanas_ml_xlsx.leer_promociones(contenido)
    except campanas_ml_xlsx.ExcelInvalido as e:
        raise HTTPException(status_code=422, detail=str(e))
    f = r["filas"]
    return {"campana": r["campana"], "hojas": r["hojas"], "filas": len(f), "tipo": r["tipo"],
            "col_editable": r["col_editable"], "avisos": r["avisos"],
            "editables": sum(1 for x in f if x["editable"]),
            "con_aporte_ml": sum(1 for x in f if x.get("MELI_PERCENTAGE")),
            "sin_sku": sum(1 for x in f if not x.get("SKU")), "muestra": f[:3]}

@app.post("/campanas-ml/leer")
async def campanas_ml_leer(archivo: UploadFile = File(...)):
    """Lee el Excel de una campaña (solo lectura, no guarda nada)."""
    return await run_in_threadpool(_campanas_leer_sync, await archivo.read())

def _campanas_probar_hoja_sync(contenido: bytes) -> tuple[bytes, dict]:
    try:
        r = campanas_ml_xlsx.leer_promociones(contenido)
        filas = [[x["ITEM_ID"], x.get("SKU"), x.get("ORIGINAL_PRICE"), x.get("SELLER_PERCENTAGE"),
                  (x.get("SELLER_PERCENTAGE"), "copiar"), "prueba C0"] for x in r["filas"]]
        nuevo, info = campanas_ml_xlsx.agregar_hoja(
            contenido, "ERP Prueba", ["ITEM_ID", "SKU", "PRECIO ORIGINAL", "% ACTUAL", "VALOR A COPIAR", "NOTA"], filas)
    except campanas_ml_xlsx.ExcelInvalido as e:
        raise HTTPException(status_code=422, detail=str(e))
    return nuevo, {**info, **campanas_ml_xlsx.verificar_integridad(contenido, nuevo, info["hoja"])}

@app.post("/campanas-ml/probar-hoja")
async def campanas_ml_probar_hoja(archivo: UploadFile = File(...)):
    """C0: devuelve el MISMO xlsx con una hoja de prueba agregada, para verificar
    que ML lo acepta al subirlo. El informe de integridad va en `X-Integridad`."""
    from fastapi.responses import Response
    nuevo, rep = await run_in_threadpool(_campanas_probar_hoja_sync, await archivo.read())
    return Response(nuevo, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"X-Integridad": json.dumps({"ok": rep["ok"], "problemas": rep["problemas"]}),
                             "Access-Control-Expose-Headers": "X-Integridad",
                             "Content-Disposition": 'attachment; filename="campana_con_hoja_prueba.xlsx"'})

def _campanas_contexto(db_fn):
    from rentabilidad import motor_precios
    from rentabilidad.api import _datos_sku_fn, _resolver_tc
    from rentabilidad.cierre_ecom_diario import ayer_en_argentina
    from datetime import timedelta
    return motor_precios, _datos_sku_fn, _resolver_tc, ayer_en_argentina() + timedelta(days=1)

_CAMP_CTX = {"t": 0.0, "datos": None, "avisos": []}

def _campanas_datos(datos_sku_fn, avisos: list, ttl: int = 300):
    """Costo/IVA/PM por SKU de Ecom + GRAL CATEGORIAS: armarlo (catálogo y Sheet) es lo caro de cada pedido, así que se
    reutiliza 5 minutos. Los avisos de la carga se repiten en cada respuesta."""
    if _CAMP_CTX["datos"] is not None and time.time() - _CAMP_CTX["t"] < ttl:
        avisos.extend(_CAMP_CTX["avisos"])
        return _CAMP_CTX["datos"]
    av: list = []
    datos = datos_sku_fn(av)
    _CAMP_CTX.update(t=time.time(), datos=datos, avisos=av)
    avisos.extend(av)
    return datos

_CAMP_ECOM = {"c": None}


def _campanas_datos_con_respaldo(datos):
    """Costo de respaldo desde Ecom para los SKU sin costo vigente (ver cyber_input.datos_con_respaldo_ecom). Si Ecom no responde, queda como estaba."""
    try:
        if _CAMP_ECOM["c"] is None:
            from ml_full import EcomFullAdapter
            from rentabilidad.ingesta_ecom_api import EcomApiClient
            _CAMP_ECOM["c"] = EcomFullAdapter(EcomApiClient())
        return cyber_input.datos_con_respaldo_ecom(datos, _CAMP_ECOM["c"])
    except Exception:  # noqa: BLE001
        return datos


def _campanas_objetivo(margen_objetivo: str | None):
    try:
        return Decimal(margen_objetivo) / 100 if margen_objetivo else None
    except Exception:
        raise HTTPException(status_code=422, detail=f"margen_objetivo no numérico: {margen_objetivo!r}")

def _motivos_sin_envio(ids: list[str]) -> dict:
    """Por qué las publicaciones sin envío real no lo tienen: sin venta pagada en 60 días · sin shipping_id (carrito o pack) · falló la consulta (con el código) · pendiente. Todo de la base."""
    import ml_envios
    m = ml_envios.clasificar(ids)
    return {"sin_venta_60d": m["sin_venta"], "sin_shipping": m["sin_shipping"], "fallo": m["fallo"], "pendiente": m["pendiente"]}

def _campanas_envios_reales(filas: list[dict], umbral) -> tuple[dict, dict]:
    """Envío real de la última venta (ventana de 60 días) de las publicaciones que lo pagan el vendedor (precio ≥ umbral). Sale de la base, donde lo deja la tarea diaria
    «Envíos reales» (`ml_envios`); no pide nada a ML salvo las filas con el envío pendiente. `estado.motivos` separa por qué no hay dato."""
    from concurrent.futures import ThreadPoolExecutor
    import ml_envios
    from ml_full import MLFullClient
    pedidos = [(f["ITEM_ID"], f.get("cuenta")) for f in filas
               if f.get("ORIGINAL_PRICE") is not None and Decimal(str(f["ORIGINAL_PRICE"])) >= umbral]
    est = {"requeridos": len(pedidos), "resueltos": 0, "sin_venta": 0, "barrido_hecho": bool(ml_ofertas._ultima_venta_cache) or ml_envios.hay_datos()}
    if not pedidos or not est["barrido_hecho"]:
        return {}, est
    ml = MLFullClient()
    def una(p):
        item, cuenta = p
        try:
            e = ml_ofertas._ultima_venta_cache.get(item) or ml_envios.buscar(item)       # sin venta pagada en 60 días: no hay nada que consultar
            r = ml_ofertas.costo_envio_real_item(ml, item, cuenta or (e or {}).get("cuenta") or "IT") if e else None
            return item, (Decimal(str(r["costo_envio_real"])) if r else None)
        except Exception:  # noqa: BLE001 -- la consulta en vivo falló: queda sin dato (el motivo sale de la base)
            return item, None
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = dict(ex.map(una, pedidos))
    envios = {k: v for k, v in res.items() if v is not None}
    est["resueltos"], est["sin_venta"] = len(envios), len(pedidos) - len(envios)
    est["motivos"] = _motivos_sin_envio([k for k, v in res.items() if v is None])
    return envios, est

def _campanas_analizar_sync(contenido: bytes, tc: str | None, margen_objetivo: str | None, plan_objetivo: str = "contado",
                            cuenta: str | None = None) -> dict:
    from ml_auth import SELLERS
    from rentabilidad import campanas_ml
    from rentabilidad.db import sesion
    import campanas_ml_comision
    import campanas_ml_cuentas
    motor_precios, datos_sku_fn, resolver_tc, fecha = _campanas_contexto(None)
    try:
        leido = campanas_ml_xlsx.leer_promociones(contenido)
    except campanas_ml_xlsx.ExcelInvalido as e:
        raise HTTPException(status_code=422, detail=str(e))
    objetivo, avisos, avisos_detalle = _campanas_objetivo(margen_objetivo), [], []
    if cuenta and cuenta not in SELLERS:
        raise HTTPException(status_code=422, detail=f"Cuenta desconocida: {cuenta!r} (opciones: {list(SELLERS)})")
    filas = leido["filas"]
    ids = [f["ITEM_ID"] for f in filas]
    try:
        det, av = campanas_ml_cuentas.detectar(ids, detalle=avisos_detalle)
        avisos += av
    except Exception as e:  # sin token / ML caído: se sigue sin cuenta
        det = {}
        avisos.append(f"No se pudo detectar la cuenta ni completar SKUs desde ML ({type(e).__name__}: {e}).")
    # Comisión REAL de cada publicación (Cargo por vender), por par categoría/tipo de ML; si falla, tabla por categoría.
    comisiones_ml: dict = {}
    try:
        comisiones_ml, av = campanas_ml_comision.comisiones(
            {f["ITEM_ID"]: {"category_id": (det.get(f["ITEM_ID"]) or {}).get("category_id"),
                            "listing_type_id": (det.get(f["ITEM_ID"]) or {}).get("listing_type_id"),
                            "precio": f.get("ORIGINAL_PRICE")} for f in filas}, detalle=avisos_detalle)
        avisos += av
    except Exception as e:  # noqa: BLE001
        avisos.append(f"No se pudo leer la comisión real de ML ({type(e).__name__}: {e}): se usa la tabla por categoría.")
    completados = 0
    for f in filas:
        d = det.get(f["ITEM_ID"]) or {}
        c = comisiones_ml.get(f["ITEM_ID"])
        if c:
            f["comision_real"], f["comision_origen"] = c["pct"], "ml"
        f["cuenta"] = cuenta or d.get("cuenta")      # la cuenta elegida a mano manda sobre la detectada
        if not f.get("SKU") and d.get("sku_ml"):
            f["SKU"], f["sku_origen"], completados = d["sku_ml"], "ml", completados + 1
    if completados:
        avisos.append(f"{completados} filas sin SKU en el Excel se completaron con el SKU de la publicación en ML.")
    if cuenta:
        otras = [f["ITEM_ID"] for f in filas if (det.get(f["ITEM_ID"]) or {}).get("cuenta") not in (None, cuenta)]
        if otras:
            avisos.append(f"Elegiste la cuenta {cuenta}, pero {len(otras)} publicaciones son de la otra cuenta (ej. {otras[0]}): revisalas.")
    tc_valor = resolver_tc(tc)
    datos = _campanas_datos_con_respaldo(_campanas_datos(datos_sku_fn, avisos))
    with sesion() as db:
        par = motor_precios.cargar_parametros(db, fecha)
        envios, envios_estado = _campanas_envios_reales(filas, par.valor("ML", "umbral_envio_gratis"))
        r = campanas_ml.analizar(db, filas, fecha, tc_valor, datos, par, envios=envios,
                                 margen_objetivo=objetivo, plan_objetivo=plan_objetivo)
    r["envios_estado"] = envios_estado
    # Clase del SKU (REY, MEDIO, REVENTAR, COLA, PREVENTA) del último snapshot de Proyección 2027, para filtrar en pantalla.
    try:
        import proyeccion_snapshot
        with sesion() as db:
            clases, info = proyeccion_snapshot.clases_por_sku(db)
    except Exception as e:  # noqa: BLE001
        clases, info = {}, {}
        avisos.append(f"No se pudo leer la clase de los SKU de Proyección ({type(e).__name__}: {e}).")
    from rentabilidad.pricing_pm import norm_sku as _norm
    for fila in r["filas"]:
        comps = [c["sku"] for c in (fila.get("combo") or [])] or [fila.get("sku") or ""]
        fila["clase"] = next((clases[_norm(c)] for c in comps if _norm(c) in clases), None)
    r["clases_info"] = info
    if not clases:
        avisos.append("No hay clases de SKU: todavía no se cargó una foto de Proyección 2027 (sin eso no se puede filtrar por clase).")
    resumen = campanas_ml_cuentas.resumen_cuentas(det, ids)
    if cuenta:
        resumen = {**resumen, "sugerida": cuenta, "elegida": True}
    return {**r, "campana": leido["campana"], "tipo": leido["tipo"], "col_editable": leido["col_editable"],
            "avisos": leido["avisos"] + avisos, "avisos_detalle": avisos_detalle, "cuentas": resumen,
            "comisiones_ml": sorted({(c["categoria"], c["tipo"], float(c["pct"]) * 100) for c in comisiones_ml.values()})}

@app.post("/campanas-ml/analizar")
async def campanas_ml_analizar(archivo: UploadFile = File(...), tc: str | None = None, margen_objetivo: str | None = None,
                               plan_objetivo: str = "contado", cuenta: str | None = None):
    """C1/C2: cruza cada fila del Excel con el PM y el costo de Ecom, detecta la cuenta (IT/MT) por ITEM_ID
    y devuelve el margen a precio de oferta (contado/3/6/9/12) con la regla del aporte de ML. Solo lectura.
    `margen_objetivo` (en %, ej. 20) agrega el mayor % entero de descuento que lo cumple para `plan_objetivo`."""
    return await run_in_threadpool(_campanas_analizar_sync, await archivo.read(), tc, margen_objetivo, plan_objetivo, cuenta)

class _SimularIn(BaseModel):
    filas: list[dict]
    tc: str | None = None
    margen_objetivo: str | None = None
    plan_objetivo: str = "contado"

def _campanas_simular_sync(body: "_SimularIn") -> dict:
    """Recalcula filas con el descuento TOTAL que se está jugando (`descuento_pct`, entero 5–80). ML mantiene su aporte
    (`meli_pct` / `meli_monto`) y el vendedor pone el resto. Cada fila: item_id, sku, precio_original, descuento_pct,
    meli_pct, meli_monto, editable, titulo."""
    from rentabilidad import campanas_ml
    from rentabilidad.db import sesion
    motor_precios, datos_sku_fn, resolver_tc, fecha = _campanas_contexto(None)
    if len(body.filas) > 3000:
        raise HTTPException(status_code=422, detail="Demasiadas filas en un pedido (máx. 3000).")
    def fila(f):
        # Lo que se juega es el descuento TOTAL (entero); ML mantiene su aporte y el vendedor pone el resto.
        orig = f["precio_original"]
        meli = f.get("meli_pct") or 0
        if f.get("meli_monto"):
            meli = f["meli_monto"] / orig * 100
        total = f.get("descuento_pct")
        seller = f.get("seller_pct") if total is None else total - meli
        return {"fila": f.get("fila"), "ITEM_ID": f.get("item_id"), "SKU": f.get("sku"), "TITLE": f.get("titulo"),
                "ORIGINAL_PRICE": orig, "SELLER_PERCENTAGE": seller, "MELI_PERCENTAGE": meli or None,
                "DISCOUNT_PERCENTAGE": total, "editable": f.get("editable", True), "cuenta": f.get("cuenta"),
                "comision_real": f.get("comision"), "comision_origen": f.get("comision_origen")}
    filas = [fila(f) for f in body.filas if f.get("item_id") and f.get("precio_original")]
    avisos = []
    tc_valor, objetivo = resolver_tc(body.tc), _campanas_objetivo(body.margen_objetivo)
    datos = _campanas_datos_con_respaldo(_campanas_datos(datos_sku_fn, avisos))
    with sesion() as db:
        r = campanas_ml.analizar(db, filas, fecha, tc_valor, datos, motor_precios.cargar_parametros(db, fecha),
                                 margen_objetivo=objetivo, plan_objetivo=body.plan_objetivo)
    return {**r, "avisos": avisos}

@app.post("/campanas-ml/simular")
async def campanas_ml_simular(body: _SimularIn):
    return await run_in_threadpool(_campanas_simular_sync, body)

def _campanas_exportar_sync(contenido: bytes, payload: str) -> tuple[bytes, dict]:
    """C3: el MISMO Excel de ML con la hoja "ERP Análisis" agregada (todas las filas, VALOR A COPIAR). Todo lo que se escribe sale del
    análisis del backend con los descuentos que mandó la pantalla; `Promociones` no se toca."""
    import campanas_ml_export
    from rentabilidad import campanas_ml
    from rentabilidad.db import sesion
    try:
        p = json.loads(payload)
        enviadas = {int(f["fila"]): f for f in p["filas"]}
    except Exception:
        raise HTTPException(status_code=422, detail="El detalle de filas a exportar no es válido.")
    try:
        leido = campanas_ml_xlsx.leer_promociones(contenido)
    except campanas_ml_xlsx.ExcelInvalido as e:
        raise HTTPException(status_code=422, detail=str(e))
    motor_precios, datos_sku_fn, resolver_tc, fecha = _campanas_contexto(None)
    originales = {f["fila"]: f for f in leido["filas"]}
    filas, avisos = [], []
    for f in leido["filas"]:
        e = enviadas.get(f["fila"])
        if e is not None and e.get("item_id") != f["ITEM_ID"]:
            raise HTTPException(status_code=422, detail=f"La fila {f['fila']} no coincide con el Excel (¿es otro archivo?).")
        orig = f["ORIGINAL_PRICE"]
        meli = (e or {}).get("meli_monto") or f.get("MELI_AMOUNT") or 0
        total = (e or {}).get("descuento_pct")
        fila = dict(f)
        if e is not None and total is not None and orig:
            fila.update(SELLER_PERCENTAGE=total - meli / orig * 100, SELLER_AMOUNT=None, MELI_AMOUNT=meli or None,
                        MELI_PERCENTAGE=meli / orig * 100 if meli else None, DISCOUNT_PERCENTAGE=total)
        if e is not None:
            fila.update(cuenta=e.get("cuenta"), comision_real=e.get("comision"), comision_origen=e.get("comision_origen"))
            if not fila.get("SKU") and e.get("sku"):
                fila["SKU"] = e["sku"]
        filas.append(fila)
    tc_valor = resolver_tc(p.get("tc"))
    datos = _campanas_datos(datos_sku_fn, avisos)
    with sesion() as db:
        analisis = campanas_ml.analizar(db, filas, fecha, tc_valor, datos, motor_precios.cargar_parametros(db, fecha))
    enc, cuerpo = campanas_ml_export.construir(analisis, leido["tipo"], originales)
    try:
        nuevo, info = campanas_ml_xlsx.agregar_hoja(contenido, campanas_ml_export.NOMBRE_HOJA, enc, cuerpo)
    except campanas_ml_xlsx.ExcelInvalido as e:
        raise HTTPException(status_code=422, detail=str(e))
    return nuevo, {**info, **campanas_ml_xlsx.verificar_integridad(contenido, nuevo, info["hoja"]), "filas": len(cuerpo), "tipo": leido["tipo"]}

@app.post("/campanas-ml/ml/diagnostico")
async def campanas_ml_ml_diagnostico(request: Request):
    """SOLO LECTURA: cómo ve ML la campaña (tipo real, estado) y unas pocas publicaciones de muestra. Se corre antes de participar."""
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    promos = {str(k): [str(i) for i in v] for k, v in (b.get("promos") or {}).items()}
    if not promos:
        raise HTTPException(status_code=422, detail="Faltan las campañas a diagnosticar.")
    job_id = f"mlcamp_d_{int(time.time() * 1000)}"
    ml_campanas_participar.lanzar(job_id, lambda prog: ml_campanas_participar.diagnosticar(ml_ofertas.MLOfertasClient(), cuenta, promos))
    return {"job_id": job_id}


@app.post("/campanas-ml/cyber/rangos")
async def campanas_ml_cyber_rangos(request: Request):
    """SOLO LECTURA: el rango de precio que ML permite en la campaña para cada publicación y el envío histórico de su SKU. Alimenta «Aplicar reglas del Cyber»."""
    import cyber_precios
    from rentabilidad.db import sesion
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    items = [{"item_id": str(i["item_id"]), "promo_id": str(i["promo_id"]), "sku": i.get("sku") or "", "categoria": i.get("categoria")} for i in (b.get("items") or []) if i.get("item_id") and i.get("promo_id")]
    if not items:
        raise HTTPException(status_code=422, detail="No hay publicaciones con campaña para consultar.")

    def hacer(prog):
        with sesion() as db:
            envios = cyber_input.envios_historicos(db, date.today())
        return cyber_precios.rangos_y_envios(ml_ofertas.MLOfertasClient(), cuenta, items, envios, prog)
    job_id = f"mlcamp_r_{int(time.time() * 1000)}"
    ml_campanas_participar.lanzar(job_id, hacer)
    return {"job_id": job_id}


def _cyber_monitoreo_calcular(fecha_txt: str | None, inicio_txt: str | None, fin_txt: str | None, con_stock: bool = True) -> dict:
    """Arma el monitoreo del Cyber para un día (por defecto, ayer en hora argentina). Solo lectura."""
    import cyber_monitoreo
    import cyber_precios
    from rentabilidad.cierre_ecom_diario import ayer_en_argentina
    from rentabilidad.db import sesion
    inicio = date.fromisoformat(inicio_txt) if inicio_txt else date(2026, 11, 2)
    fin = date.fromisoformat(fin_txt) if fin_txt else date(2026, 11, 12)
    fecha = date.fromisoformat(fecha_txt) if fecha_txt else ayer_en_argentina()
    if fecha < inicio:
        raise HTTPException(status_code=422, detail=f"El Cyber empieza el {inicio.isoformat()}: {fecha.isoformat()} es anterior.")
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    lista = cyber_precios.leer_precios(ss)
    stock_fn = None
    if con_stock:
        try:
            from ml_full import EcomFullAdapter
            from rentabilidad.ingesta_ecom_api import EcomApiClient
            ecom = EcomFullAdapter(EcomApiClient())
            stock_fn = lambda sku: cyber_input.stock_de_ecom(ecom, sku)       # noqa: E731
        except Exception:  # noqa: BLE001
            stock_fn = None
    from rentabilidad.ventas_hoy import hoy_en_argentina
    hoy = hoy_en_argentina()
    with sesion() as db:
        # Lo guardado llega hasta ayer; el día de hoy se lee EN VIVO de Ecom (como «Ventas de hoy») y no se guarda.
        ventas_cyber = cyber_monitoreo.ventas_del_periodo(db, inicio, min(fecha, hoy - timedelta(days=1)))
        previas = cyber_monitoreo.ventas_del_periodo(db, inicio - timedelta(days=cyber_monitoreo.DIAS_BASE), inicio - timedelta(days=1))
    en_vivo = fecha >= hoy
    if en_vivo:
        from rentabilidad import api as rapi
        tc = rapi._resolver_tc(None)
        ingesta = rapi.EcomApiAdapter().periodo(hoy, hoy, tc)
        iva = rapi.IvaProvider(consultar=rapi._consultar_catalogo_tactica_con_cache())
        with sesion() as db:
            filas_hoy = rapi.construir_filas_ecom(db, ingesta, iva, **rapi._providers_ecom(rapi._fetch_fn_con_cache())).filas
            ventas_cyber += [v for v in cyber_monitoreo.ventas_de_filas(filas_hoy) if v["fecha"] == hoy]
    base = cyber_monitoreo.ritmo_base(previas)
    dia = [v for v in ventas_cyber if v["fecha"] == fecha]
    r = cyber_monitoreo.analizar_dia(fecha, inicio, fin, lista, dia, ventas_cyber, base, stock_fn)
    r["asunto"], r["texto"] = cyber_monitoreo.texto_mail(r)
    r["en_vivo"] = en_vivo
    return r


@app.get("/cyber/monitoreo/dia")
async def cyber_monitoreo_dia(fecha: str | None = None, inicio: str | None = None, fin: str | None = None):
    """SOLO LECTURA: el monitoreo del Cyber de un día (ventas, precio cobrado vs el del Cyber, margen, ritmo vs histórico, stock, alertas y candidatas)."""
    return await run_in_threadpool(_cyber_monitoreo_calcular, fecha, inicio, fin)

@app.post("/picking/escanear")
async def picking_escanear(request: Request):
    """Registra el pickeo de una etiqueta de ML (QR) en el Sheet de picking. Clave propia: `X-Picking-Key` = env `PICKING_KEY` (solo sirve para esto). Ver `picking.py`."""
    import hmac
    import picking
    esperada = os.getenv("PICKING_KEY", "").strip()
    if not esperada:
        raise HTTPException(503, "El picking no está habilitado (falta PICKING_KEY en Railway).")
    recibida = request.headers.get("x-picking-key", "")
    if not recibida or not hmac.compare_digest(recibida.encode("utf-8"), esperada.encode("utf-8")):
        raise HTTPException(401, "Clave de picking incorrecta.")
    b = await request.json()
    from ml_auth import SELLERS, ml_headers
    import requests as _rq

    def _get(url, headers):
        return _rq.get(url, headers=headers, timeout=15)

    def _correr():
        ss = get_gs().open_by_key(picking.SHEET_ID)
        return picking.escanear(ss, str(b.get("codigo") or ""), str(b.get("operador") or ""), SELLERS, ml_headers, _get)

    try:
        return await run_in_threadpool(_correr)
    except picking.PickingError as e:
        return {"estado": "error", "mensaje": str(e)}

@app.get("/tactica/pedidos/explorar")
async def tactica_pedidos_explorar(tabla: str | None = None):
    """Paso 1 de la alerta de pedidos pendientes de Táctica: informe de solo lectura (tablas de pedidos/ítems/pagos, estados con su cantidad, fechas).
    Protegido con `X-ERP-Key`. Solo SELECT con NOLOCK; ver `tactica_pedidos.py`."""
    import tactica_pedidos
    try:
        return await run_in_threadpool(tactica_pedidos.informe_exploracion, tabla)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"No se pudo consultar Táctica (¿túnel Tailscale / VPN / subnet router caído?): {e}")

@app.get("/tactica/pedidos/valores")
async def tactica_pedidos_valores(columna: str = "Escenario"):
    """Valores distintos de una columna de `pedidos` (p. ej. «Escenario») con su cantidad y un número de pedido de ejemplo. Solo lectura, NOLOCK; protegido con `X-ERP-Key`."""
    import tactica_pedidos
    try:
        return await run_in_threadpool(tactica_pedidos.informe_valores, columna)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"No se pudo consultar Táctica (¿túnel Tailscale / VPN / subnet router caído?): {e}")

@app.post("/tactica/pendientes/correr")
async def tactica_pendientes_correr():
    """Corrida diaria de la alerta de pedidos pendientes de Táctica: consulta (solo lectura, NOLOCK) y GUARDA el resultado del día con historial por pedido.
    Si Táctica no responde devuelve 200 con estado «error» (así el flujo de n8n sigue y el mail avisa que no hubo datos). Ver `tactica_pendientes.py`."""
    import tactica_pedidos
    import tactica_pendientes
    from rentabilidad.db import sesion

    def _correr():
        hoy = tactica_pendientes.hoy_art()
        try:
            con, cur = tactica_pedidos.conectar()
            try:
                pedidos, total = tactica_pendientes.consultar_pendientes(cur, hoy)
            finally:
                con.close()
        except Exception as e:  # noqa: BLE001
            with sesion() as db:
                tactica_pendientes.registrar_error(db, hoy, f"No se pudo consultar Táctica: {e}")
            return {"estado": "error", "mensaje": f"No se pudo consultar Táctica (¿PC, túnel o VPN caídos?): {e}"}
        with sesion() as db:
            return tactica_pendientes.guardar_corrida(db, hoy, pedidos, total)

    return await run_in_threadpool(_correr)


@app.get("/tactica/pendientes/mail")
async def tactica_pendientes_mail(fecha: str | None = None):
    """Asunto y texto del mail de las 8:00 (primero «cerrar o anular», después «activar», por días parado). Si no hay corrida buena del día, devuelve el aviso de que no llegaron datos."""
    import tactica_pendientes
    from datetime import date as _date
    from rentabilidad.db import sesion
    try:
        f = _date.fromisoformat(fecha) if fecha else None
    except ValueError:
        raise HTTPException(400, "fecha debe ser AAAA-MM-DD")
    def _pm_por_sku():
        """SKU -> PM desde la planilla de categorías (una sola lectura; si falla, el mail sale sin la sección de PM)."""
        from rentabilidad import api as rapi
        prov = rapi.ClasificacionProvider(fetch_fn=rapi._fetch_fn_con_cache())
        return lambda sku: prov.clasificacion_ecom(sku).get("pm")
    def _armar():
        with sesion() as db:
            return tactica_pendientes.armar_mail(db, f, _pm_por_sku())
    return await run_in_threadpool(_armar)


@app.get("/tactica/pendientes/historial")
async def tactica_pendientes_historial(pedido: int):
    """Historial de un pedido pendiente: en qué corridas apareció y cuántos días llevaba parado."""
    import tactica_pendientes
    from rentabilidad.db import sesion
    with sesion() as db:
        return {"pedido": pedido, "historial": tactica_pendientes.historial_pedido(db, pedido)}



@app.post("/cyber/monitoreo/publicar")
async def cyber_monitoreo_publicar(request: Request):
    """Calcula el monitoreo del día y AGREGA filas (nunca borra ni pisa): alertas en la pestaña «Maca» de «Historial Automatizaciones», detalle en «Monitoreo Cyber» y candidatas
    en «Cyber_Candidatas» del Sheet del ERP. Idempotente: repetir el mismo día no duplica. Devuelve además `asunto` y `texto` para el mail (n8n)."""
    import cyber_monitoreo
    b = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
    r = await run_in_threadpool(_cyber_monitoreo_calcular, b.get("fecha"), b.get("inicio"), b.get("fin"))
    gc = get_gs()
    avisos = []
    try:
        r["publicado_maca"] = await run_in_threadpool(cyber_monitoreo.publicar_alertas_maca, gc, r["alertas"])
    except Exception as e:  # noqa: BLE001
        r["publicado_maca"] = None
        avisos.append(f"No se pudieron escribir las alertas en «Maca»: {e}")
    try:
        r["publicado_monitoreo"] = await run_in_threadpool(cyber_monitoreo.publicar_monitoreo, gc.open_by_key(SPREADSHEET_ID), r)
    except Exception as e:  # noqa: BLE001
        r["publicado_monitoreo"] = None
        avisos.append(f"No se pudo escribir «Monitoreo Cyber»: {e}")
    r["avisos"] = avisos
    return r


@app.get("/cyber/precios/otra-cuenta")
async def cyber_precios_otra_cuenta(cuenta: str):
    """Precios del Cyber ya definidos para esos SKU en la OTRA cuenta (mismo precio en GROUP y ARG)."""
    import cyber_precios
    cuenta = _cuenta_valida(cuenta)
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return {"precios": await run_in_threadpool(cyber_precios.precios_otra_cuenta, ss, cuenta)}


@app.post("/campanas-ml/cyber/desde-ml")
async def campanas_ml_cyber_desde_ml(request: Request):
    """SOLO LECTURA: las publicaciones de la cuenta que ya están dentro de la campaña del Cyber según ML, con su precio de oferta."""
    import cyber_precios
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    promo = str(b.get("promotion_id") or "").strip() or None
    job_id = f"mlcamp_c_{int(time.time() * 1000)}"
    ml_campanas_participar.lanzar(job_id, lambda prog: cyber_precios.items_cyber_en_ml(ml_ofertas.MLOfertasClient(), cuenta, promo))
    return {"job_id": job_id}


@app.post("/cyber/precios/agregar-desde-ml")
async def cyber_precios_agregar_desde_ml(request: Request):
    """Agrega a `Cyber_Precios` las publicaciones leídas de ML que no figuran para esa cuenta (no toca las existentes)."""
    import cyber_precios
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return await run_in_threadpool(cyber_precios.agregar_faltantes, ss, cuenta, [f for f in (b.get("filas") or []) if isinstance(f, dict)])


@app.post("/cyber/precios/guardar")
async def cyber_precios_guardar(request: Request):
    """Guarda en la pestaña `Cyber_Precios` del Sheet del ERP los precios definidos de esa cuenta (la lista oficial del Cyber, que usa el monitoreo)."""
    import cyber_precios
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return await run_in_threadpool(cyber_precios.guardar_precios, ss, cuenta, [f for f in (b.get("filas") or []) if isinstance(f, dict)])


@app.post("/campanas-ml/ml/participar")
async def campanas_ml_ml_participar(request: Request):
    """ESCRIBE en Mercado Libre: suma las publicaciones a la campaña (card del evento). `solo_probar=true` hace UNA sola y la verifica."""
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    promotion_id = str(b.get("promotion_id") or "").strip()
    filas = [{"item_id": str(f["item_id"]), "sku": f.get("sku", ""), "deal_price": f.get("deal_price"), "cambiado": bool(f.get("cambiado"))} for f in (b.get("filas") or []) if f.get("item_id")]
    if not promotion_id or not filas:
        raise HTTPException(status_code=422, detail="Falta la campaña o no hay publicaciones para sumar.")
    job_id = f"mlcamp_p_{int(time.time() * 1000)}"
    ml_campanas_participar.lanzar(job_id, lambda prog: ml_campanas_participar.participar(
        ml_ofertas.MLOfertasEscritura(), cuenta, promotion_id, filas, bool(b.get("solo_probar")), prog, _registrar_historial_oferta_lote, b.get("operador", "")))
    return {"job_id": job_id, "total": 1 if b.get("solo_probar") else len(filas)}


@app.post("/campanas-ml/ml/estados")
async def campanas_ml_ml_estados(request: Request):
    """SOLO LECTURA: qué publicaciones ya están dentro de la campaña según ML (para marcar las que faltan subir)."""
    b = await request.json()
    cuenta = _cuenta_valida(b.get("cuenta", ""))
    items = [{"item_id": str(i["item_id"]), "promo_id": str(i["promo_id"])} for i in (b.get("items") or []) if i.get("item_id") and i.get("promo_id")]
    if not items:
        raise HTTPException(status_code=422, detail="No hay publicaciones con campaña para consultar.")
    job_id = f"mlcamp_e_{int(time.time() * 1000)}"
    ml_campanas_participar.lanzar(job_id, lambda prog: ml_campanas_participar.estados_en_campana(ml_ofertas.MLOfertasClient(), cuenta, items, prog))
    return {"job_id": job_id}


@app.get("/campanas-ml/ml/status/{job_id}")
async def campanas_ml_ml_status(job_id: str):
    return ml_campanas_participar.estado_job(job_id) or {"status": "not_found"}


@app.post("/campanas-ml/exportar-corregido")
async def campanas_ml_exportar_corregido(archivo: UploadFile = File(...), decisiones: str = Form(...)):
    """El MISMO Excel de propuestas de ML con lo decidido en el ERP: `FINAL_PRICE` y `ACTION` («Aplicar propuesta» / «No aplicar») de las filas
    que cambian. Es el archivo que se vuelve a subir a Mercado Libre. No escribe en ML ni en ningún Sheet."""
    try:
        lista = json.loads(decisiones)
        if not isinstance(lista, list):
            raise ValueError("decisiones tiene que ser una lista")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"Decisiones inválidas: {e}")
    contenido = await archivo.read()

    def _hacer():
        try:
            return campanas_ml_xlsx.aplicar_decisiones(contenido, lista)
        except campanas_ml_xlsx.ExcelInvalido as e:
            raise HTTPException(status_code=422, detail=str(e))

    nuevo, informe = await run_in_threadpool(_hacer)
    return Response(nuevo, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"X-Informe": json.dumps(informe), "Access-Control-Expose-Headers": "X-Informe",
                             "Content-Disposition": 'attachment; filename="campana_para_subir_a_ml.xlsx"'})

@app.post("/campanas-ml/exportar")
async def campanas_ml_exportar(archivo: UploadFile = File(...), payload: str = Form(...)):
    """C3: devuelve el mismo Excel con la hoja "ERP Análisis" (columna VALOR A COPIAR). `payload` = JSON {tc, filas:[{fila,
    item_id, descuento_pct, meli_monto, comision, comision_origen, cuenta, sku}]} con el descuento total que se jugó en cada fila."""
    from fastapi.responses import Response
    nuevo, rep = await run_in_threadpool(_campanas_exportar_sync, await archivo.read(), payload)
    if not rep["ok"]:
        raise HTTPException(status_code=500, detail=f"El Excel generado no pasó la verificación de integridad: {rep['problemas']}")
    return Response(nuevo, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"X-Integridad": json.dumps({"ok": rep["ok"], "problemas": rep["problemas"], "filas": rep["filas"], "hoja": rep["hoja"]}),
                             "Access-Control-Expose-Headers": "X-Integridad",
                             "Content-Disposition": 'attachment; filename="campana_con_ERP_Analisis.xlsx"'})

# ══════════════════════════════════════════════════════
# CALENDARIO DE CAMPAÑAS (aviso diario, lo llama n8n)
# ══════════════════════════════════════════════════════

def _campanas_calendario_sync(hoy: str | None, dias_aviso: int, con_elegibles: bool, incluir_finalizadas: bool) -> dict:
    import campanas_calendario
    from datetime import timedelta
    from rentabilidad.cierre_ecom_diario import ayer_en_argentina
    try:
        dia = date.fromisoformat(hoy) if hoy else ayer_en_argentina() + timedelta(days=1)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"hoy debe ser AAAA-MM-DD: {hoy!r}")
    if not 0 <= dias_aviso <= 60:
        raise HTTPException(status_code=422, detail="dias_aviso debe estar entre 0 y 60.")
    return campanas_calendario.calendario(ml_ofertas.MLOfertasClient(), dia, dias_aviso, con_elegibles, incluir_finalizadas=incluir_finalizadas)

@app.get("/campanas/calendario")
async def campanas_calendario_endpoint(hoy: str | None = None, dias_aviso: int = 5, con_elegibles: bool = True,
                                       incluir_finalizadas: bool = False):
    """Aviso diario de campañas de ML (n8n). Protegido con X-ERP-Key. Consulta IT y MT, separa eventos especiales de cupones/operativas,
    calcula los días que faltan (al límite de adhesión si lo tiene, si no al inicio), en cuántos ítems es elegible cada cuenta y marca las
    que están a EXACTAMENTE `dias_aviso` días (5) en `a_5_dias`. La misma campaña en IT y MT sale una sola vez con las dos cuentas.
    `hoy` (AAAA-MM-DD) permite probar con otra fecha; `con_elegibles=false` evita las ~2 llamadas por campaña."""
    return await run_in_threadpool(_campanas_calendario_sync, hoy, dias_aviso, con_elegibles, incluir_finalizadas)

# ══════════════════════════════════════════════════════
# ML VENDEDOR (scraper)
# ══════════════════════════════════════════════════════

@app.post("/ml/vendedor/run")
async def run_vendedor(background_tasks: BackgroundTasks):
    job_id = f"vendedor_{int(time.time())}"
    job_status[job_id] = {"status": "running", "started": datetime.now().isoformat(), "log": []}
    background_tasks.add_task(vendedor_job, job_id)
    return {"job_id": job_id, "status": "started"}

def vendedor_job(job_id):
    log = job_status[job_id]["log"]
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        try:
            cfg = ss.worksheet('Vendedores')
        except:
            job_status[job_id] = {"status": "error", "message": "No existe pestaña Vendedores", "log": log}; return
        rows = cfg.get_all_values()
        vendedores = [{'nombre': r[0].strip(), 'url': r[1].strip(), 'row': i+2}
                      for i, r in enumerate(rows[1:]) if len(r) > 1 and r[0].strip() and r[1].strip()]
        if not vendedores:
            job_status[job_id] = {"status": "done", "log": ["Sin vendedores"]}; return
        options = Options()
        options.add_argument('--headless=new'); options.add_argument('--no-sandbox')
        options.add_argument('--disable-dev-shm-usage')
        options.add_argument('--disable-blink-features=AutomationControlled')
        options.add_argument('--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
        options.add_argument('--window-size=1920,1080')
        try:
            from selenium.webdriver.chrome.service import Service
            from webdriver_manager.chrome import ChromeDriverManager
            driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)
        except:
            driver = webdriver.Chrome(options=options)
        def parse_price(t):
            if not t: return 0
            n = re.sub(r'[^\d]', '', t); return int(n) if n else 0
        def scroll(drv):
            last = drv.execute_script("return document.body.scrollHeight")
            for _ in range(15):
                drv.execute_script("window.scrollTo(0, document.body.scrollHeight);"); time.sleep(1.2)
                new = drv.execute_script("return document.body.scrollHeight")
                if new == last: break
                last = new
        def scrape(drv):
            items = []
            cards = drv.find_elements(By.CSS_SELECTOR, '.poly-card') or drv.find_elements(By.CSS_SELECTOR, '.ui-search-result__wrapper')
            for card in cards:
                try:
                    title = ''
                    for sel in ['.poly-component__title', '.ui-search-item__title']:
                        try:
                            title = card.find_element(By.CSS_SELECTOR, sel).text.strip()
                            if title: break
                        except: pass
                    link = ''
                    try:
                        h = card.find_element(By.CSS_SELECTOR, 'a').get_attribute('href')
                        link = h.split('?')[0] if h else ''
                    except: pass
                    orig = 0
                    try: orig = parse_price(card.find_element(By.CSS_SELECTOR, 's.andes-money-amount--previous .andes-money-amount__fraction').text)
                    except: pass
                    price = 0
                    try: price = parse_price(card.find_element(By.CSS_SELECTOR, '.poly-price__current .andes-money-amount__fraction').text)
                    except: pass
                    if not price:
                        try:
                            for f in reversed(card.find_elements(By.CSS_SELECTOR, '.andes-money-amount__fraction')):
                                v = parse_price(f.text)
                                if v > 0: price = v; break
                        except: pass
                    disc = ''
                    try: disc = card.find_element(By.CSS_SELECTOR, '.andes-money-amount__discount').text.strip()
                    except: pass
                    cuotas = 'Sin cuotas'
                    try: cuotas = card.find_element(By.CSS_SELECTOR, '.poly-component__installments').text.strip()
                    except: pass
                    if title and price:
                        items.append({'title': title, 'price': price, 'orig_price': orig or '',
                                      'discount': disc, 'cuotas': cuotas, 'link': link})
                except: continue
            return items
        def click_next(drv):
            for sel in ['.andes-pagination__button--next a', 'a[title="Siguiente"]']:
                try:
                    el = drv.find_element(By.CSS_SELECTOR, sel)
                    if 'disabled' in el.find_element(By.XPATH, '..').get_attribute('class'): return False
                    el.click(); time.sleep(2); return True
                except: pass
            return False
        try:
            for idx_v, v in enumerate(vendedores):
                job_status[job_id]["progress"] = {"current": idx_v, "total": len(vendedores), "label": f"Escaneando {v['nombre']}"}
                log.append(f"Procesando: {v['nombre']}")
                all_items = []; page = 1; seen = set()
                driver.get(v['url']); time.sleep(2.5)
                while True:
                    cur = driver.current_url
                    if cur in seen: break
                    seen.add(cur)
                    try: WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.CSS_SELECTOR, '.poly-card, .ui-search-result')))
                    except: break
                    scroll(driver); items = scrape(driver)
                    if not items: break
                    all_items.extend(items)
                    log.append(f"  Pág {page}: {len(items)} items | Total: {len(all_items)}")
                    if not click_next(driver): break
                    page += 1; time.sleep(1)
                seen_t = set()
                unique = [item for item in all_items if item['title'] not in seen_t and not seen_t.add(item['title'])]
                sn = f'V - {v["nombre"]}'[:50]
                existing_sheets = [s.title for s in ss.worksheets()]
                if sn in existing_sheets:
                    log.append(f"⏭ {v['nombre']}: pestaña ya existe, saltando scraping")
                    cfg.update(values=[[datetime.now().strftime('%d/%m/%Y %H:%M')]], range_name=f'C{v["row"]}')
                    time.sleep(0.3); continue
                try:
                    ws = ss.worksheet(sn); ws.clear()
                except:
                    ws = ss.add_worksheet(title=sn, rows=5000, cols=10)
                ws.update(values=[['Titulo','Precio ($)','Precio Tachado ($)','Descuento','Cuotas','Ventas','Link','SKU','Cantidad']], range_name='A1:I1')
                rows_d = [[i['title'],i['price'],i['orig_price'],i['discount'],i['cuotas'],'',i['link'],'',''] for i in unique]
                for ci in range(0, len(rows_d), 500):
                    chunk = rows_d[ci:ci+500]; s = ci+2
                    ws.update(values=chunk, range_name=f'A{s}:I{s+len(chunk)-1}'); time.sleep(0.3)
                cfg.update(values=[[datetime.now().strftime('%d/%m/%Y %H:%M')]], range_name=f'C{v["row"]}')
                log.append(f"✅ {v['nombre']}: {len(unique)} productos (nueva pestaña)"); time.sleep(1)
        finally:
            driver.quit()
        job_status[job_id] = {"status": "done", "log": log, "finished": datetime.now().isoformat()}
    except Exception as e:
        job_status[job_id] = {"status": "error", "message": str(e), "log": log}

@app.get("/ml/vendedor/status/{job_id}")
def vendedor_status(job_id: str):
    return job_status.get(job_id, {"status": "not_found"})

@app.get("/jobs")
def list_jobs():
    return {k: {**v, "log": v.get("log", [])[-5:]} for k, v in job_status.items()}

@app.get("/jobs/{job_id}/log")
def job_log(job_id: str):
    job = job_status.get(job_id, {})
    return {"log": job.get("log", []), "status": job.get("status")}

# ══════════════════════════════════════════════════════
# ECOM PROXY
# ══════════════════════════════════════════════════════
import httpx
from urllib.parse import urlencode, quote

ECOM_BASE = "app.ecomexperts.com"
ECOM_API_BASE = "api.ecomexperts.com"

async def ecom_request(method, hostname, path, headers, body=None):
    url = f"https://{hostname}{path}"
    if "Cookie" in headers:
        headers["Cookie"] = headers["Cookie"].strip()
    async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
        resp = await client.request(method, url, headers=headers, content=body)
        try:
            return {"statusCode": resp.status_code, "headers": dict(resp.headers), "body": resp.json()}
        except:
            return {"statusCode": resp.status_code, "headers": dict(resp.headers), "body": resp.text}

async def ecom_login(email, password):
    payload = json.dumps({"User": {"email_address": email, "password": password}}).encode()
    res = await ecom_request("POST", ECOM_API_BASE, "/users/users/doLogin.json",
        {"Content-Type": "application/json", "Accept": "application/json"}, payload)
    set_cookie = res["headers"].get("set-cookie", "")
    if res["statusCode"] == 200 and set_cookie:
        parts = [c.split(";")[0] for c in set_cookie.split(",") if "CAKEPHP=" in c and "deleted" not in c]
        cookie = parts[-1] if parts else set_cookie.split(";")[0]
        return {"success": True, "cookie": cookie}
    return {"success": False, "statusCode": res["statusCode"]}

async def ecom_find_listing(cookie, mla):
    path = f"/api/mt_listings?search_term={quote(mla)}&tab=tabmercadolibre&filter_m_status=active&filter_status=active&page=1"
    res = await ecom_request("GET", ECOM_BASE, path,
        {"Cookie": cookie, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
    data = res["body"].get("data", []) if isinstance(res["body"], dict) else []
    match = next((i for i in data if (i.get("MlItem", {}) or {}).get("id") == mla), None)
    if match:
        return {"found": True, "listingId": match.get("MtListing", {}).get("id"),
                "mla": mla, "priceRuleId": match.get("MtListing", {}).get("mt_listing_price_rule_id"),
                "catalogListing": (match.get("MlItem") or {}).get("catalog_listing")}
    return {"found": False, "error": f"MLA no encontrado: {mla}"}

async def ecom_fetch_price_html(cookie, sku_madre):
    path = f"/gestion/mt_products/MtProducts/prices_index?tab=tabactive&search_term={quote(sku_madre)}&filter_payment=1&order=nuevos&active_search_fields[]="
    res = await ecom_request("GET", ECOM_BASE, path,
        {"Cookie": cookie, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
    if isinstance(res["body"], dict):
        return res["body"].get("html", "")
    return ""

def ecom_parse_variants(html):
    variants = []; variant_order = []; seen = set()
    for m in re.finditer(r'name="data\[MtProductVariant\]\[(\d+)\]\[MtProductPrice\]\[', html):
        if m.group(1) not in seen:
            seen.add(m.group(1)); variant_order.append(m.group(1))
    table_match = re.search(r'class="[^"]*mt-editable-table[^"]*">(.*?)</table>', html, re.DOTALL)
    price_names = []
    if table_match:
        table_html = table_match.group(1)
        price_names = [re.sub(r'<[^>]+>', '', m.group(1)).strip()
                       for m in re.finditer(r'<th[^>]*>(.*?)</th>', table_html, re.DOTALL)]
    else:
        price_names = [re.sub(r'<[^>]+>', '', m.group(1)).strip()
                       for m in re.finditer(r'<th[^>]*>(.*?)</th>', html, re.DOTALL)]
    price_map = {}
    for m in re.finditer(
        r'name="data\[MtProductVariant\]\[(\d+)\]\[MtProductPrice\]\[(\d+)\]\[price\]"[^>]*value="([\d.]*)"', html):
        vId, pId, price_str = m.group(1), m.group(2), m.group(3)
        price_val = float(price_str) if price_str else 0.0
        if vId not in price_map: price_map[vId] = []
        price_map[vId].append({"priceId": pId, "currentPrice": price_val})
    vp_map = {}
    for m in re.finditer(
        r'name="data\[MtProductVariant\]\[(\d+)\]\[MtProductPrice\]\[(\d+)\]\[variant_price_id\]"\s+value="(\d*)"', html):
        vp_map[f"{m.group(1)}_{m.group(2)}"] = m.group(3)
    for i, vId in enumerate(variant_order):
        prices = []
        for pi, p in enumerate(price_map.get(vId, [])):
            prices.append({"name": price_names[pi] if pi < len(price_names) else f"Lista {pi+1}",
                           "priceId": p["priceId"], "currentPrice": p["currentPrice"],
                           "variantPriceId": vp_map.get(f"{vId}_{p['priceId']}", "")})
        variants.append({"variantId": vId, "position": i+1, "prices": prices})
    return variants

async def ecom_update_price(cookie, sku, sku_madre, variant_position, price, price_name):
    name_map = {
        'mercado libre': 'Mercado Libre', 'ml': 'Mercado Libre',
        'precio web': 'Precio Web', 'web': 'Precio Web',
        'precio web 2': 'Precio Web 2', 'web2': 'Precio Web 2',
        'fravega': 'Fravega', 'frave': 'Fravega',
        'lista 1 tactica con iva': 'Lista 1 Tactica Con IVA', 'lista 1': 'Lista 1 Tactica Con IVA',
        'lista 2 tactica con iva': 'Lista 2 Tactica Con IVA', 'lista 2': 'Lista 2 Tactica Con IVA',
    }
    name = name_map.get((price_name or '').lower().strip(), price_name or 'Mercado Libre')
    search_sku = sku_madre if sku_madre and sku_madre != sku else sku
    html = await ecom_fetch_price_html(cookie, search_sku)
    if not html:
        return {"success": False, "error": "Sin respuesta HTML de Ecom"}
    variants = ecom_parse_variants(html)
    if not variants:
        return {"success": False, "error": f"SKU no encontrado: {search_sku}"}
    target = variants
    if len(variants) > 1 and sku_madre and sku_madre != sku:
        pos = variant_position if isinstance(variant_position, int) else -1
        if 0 <= pos < len(variants):
            target = [variants[pos]]
        else:
            return {"success": False, "error": f"Se requiere variantPosition. Variantes: {len(variants)}"}
    results = []
    for variant in target:
        entry = next((p for p in variant["prices"]
                      if name.lower() in p["name"].lower() or p["name"].lower() in name.lower()), None)
        if not entry: continue
        params = {
            f"data[MtProductVariant][{variant['variantId']}][MtProductPrice][{entry['priceId']}][price]": str(price),
            f"data[MtProductVariant][{variant['variantId']}][MtProductPrice][{entry['priceId']}][variant_price_id]": entry["variantPriceId"],
            f"data[MtProductVariant][{variant['variantId']}][MtProductPrice][{entry['priceId']}][old_price]": str(entry["currentPrice"]),
        }
        body = urlencode(params).encode()
        res = await ecom_request("POST", ECOM_BASE, "/gestion/mt_products/MtProductPrices/save_prices",
            {"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie,
             "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
             "Referer": f"https://{ECOM_BASE}/gestion/mt_products/MtProducts/prices_index"}, body)
        ok = (res["body"].get("success") if isinstance(res["body"], dict) else False) or res["statusCode"] == 200
        results.append({"variantId": variant["variantId"], "ok": ok})
    return {"success": all(r["ok"] for r in results) if results else False,
            "sku": sku, "price": price, "results": results}

async def ecom_apply_price_rule(cookie, listing_id):
    res = await ecom_request("POST", ECOM_BASE,
        f"/mt_listings/MtListings/apply_price_rule_on_listing/{listing_id}.json",
        {"Cookie": cookie, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest", "Content-Length": "0"})
    return res["body"]

async def ecom_set_price_rule(cookie, listing_id, price_rule_id):
    payload = json.dumps({"listing_price_rule_id": str(price_rule_id), "apply": True}).encode()
    res = await ecom_request("PUT", ECOM_BASE, f"/api/listings/setPriceRule/{listing_id}",
        {"Content-Type": "application/json", "Cookie": cookie,
         "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}, payload)
    return {"success": res["statusCode"] == 200, "response": res["body"]}

@app.post("/ecom/login")
async def ecom_login_endpoint(request: Request):
    body = await request.json()
    return await ecom_login(body.get("email"), body.get("password"))

@app.post("/ecom/update-price")
async def ecom_update_price_endpoint(request: Request):
    body = await request.json()
    result = await ecom_update_price(
        body.get("cookie"), body.get("sku"), body.get("skuMadre"),
        body.get("variantPosition"), body.get("price"), body.get("priceName", "Mercado Libre"))
    print(f"UPDATE PRICE: sku={body.get('sku')} price={body.get('price')} result={result}")
    return result

_ORIGEN_ENVIAR_ECOM = "Análisis de Competencia"
_LISTA_ECOM_ML = "Mercado Libre"


def _precio_en_lista(variants: list, lista: str):
    """(entrada de la lista, cantidad de variantes). Mismo criterio de nombre que `ecom_update_price`."""
    for v in variants:
        for p in v["prices"]:
            if lista.lower() in p["name"].lower() or p["name"].lower() in lista.lower():
                return p, len(variants)
    return None, len(variants)


@app.post("/competencia/enviar-precio-ecom")
async def competencia_enviar_precio_ecom(request: Request, background_tasks: BackgroundTasks):
    """«Enviar a Ecom» de «Jugar mi precio»: cambia el precio del SKU en la lista «Mercado Libre» de Ecom. Reemplaza al «✏ Ecom» de Competidores ML, con más cuidado:
    operador obligatorio, un SKU con varias variantes NO se toca (Ecom las cambiaría todas; eso se hace desde Verificar Ecom, que elige la variante) y el cambio se da por bueno
    solo si una lectura aparte de Ecom lo confirma. Se registra con operador y hora en `Historial Ofertas ML` (solo si Ecom lo aceptó)."""
    body = await request.json()
    cookie, sku = body.get("cookie"), str(body.get("sku", "")).strip()
    operador = str(body.get("operador", "")).strip()
    try:
        precio = Decimal(str(body.get("precio")))
    except Exception:
        raise HTTPException(status_code=422, detail="Precio no válido.")
    if not operador:
        raise HTTPException(status_code=422, detail="Falta el operador: sin operador no se cambia ningún precio.")
    if not cookie or not sku or precio <= 0:
        raise HTTPException(status_code=422, detail="Faltan la conexión a Ecom, el SKU o un precio mayor a 0.")
    html = await ecom_fetch_price_html(cookie, sku)
    variants = ecom_parse_variants(html) if html else []
    if not variants:
        return {"ok": False, "error": f"No se encontró el SKU {sku} en Ecom (¿venció la conexión? conectá Ecom de nuevo)."}
    entrada, n_variantes = _precio_en_lista(variants, _LISTA_ECOM_ML)
    if n_variantes > 1:
        return {"ok": False, "error": f"{sku} tiene {n_variantes} variantes en Ecom: no se cambia desde acá porque se modificarían todas. Hacelo desde Verificar Ecom."}
    if entrada is None:
        return {"ok": False, "error": f"El SKU {sku} no tiene la lista «{_LISTA_ECOM_ML}» en Ecom."}
    anterior = entrada["currentPrice"]
    r = await ecom_update_price(cookie, sku, sku, None, float(precio), _LISTA_ECOM_ML)
    if not r.get("success"):
        return {"ok": False, "error": r.get("error") or "Ecom no aplicó el cambio."}
    html2 = await ecom_fetch_price_html(cookie, sku)
    nueva, _ = _precio_en_lista(ecom_parse_variants(html2) if html2 else [], _LISTA_ECOM_ML)
    real = nueva["currentPrice"] if nueva else None
    if real is None or abs(real - float(precio)) > 0.5:
        return {"ok": False, "error": f"Ecom respondió éxito pero la lectura aparte no confirma el precio (real: {real!r}, pedido: {float(precio)})."}
    background_tasks.add_task(_registrar_historial_oferta, {
        "Fecha": date.today().isoformat(), "Cuenta": "Ecom", "Item ID": "", "SKU": sku,
        "Accion": "Enviar precio a Ecom", "Tipo/Promocion": f"Lista {_LISTA_ECOM_ML} (Ecom)",
        "Precio Anterior": anterior, "Precio Nuevo": real, "Margen % Resultante": body.get("margen_pct", ""),
        "Bajo Umbral": "Sí" if body.get("bajo_umbral") else "No", "Operador": operador, "Origen": _ORIGEN_ENVIAR_ECOM,
    })
    return {"ok": True, "precio_anterior": anterior, "precio_nuevo": real}


@app.post("/ecom/find-listing")
async def ecom_find_listing_endpoint(request: Request):
    body = await request.json()
    return await ecom_find_listing(body.get("cookie"), body.get("mla"))

@app.post("/ecom/apply-price-rule")
async def ecom_apply_price_rule_endpoint(request: Request):
    body = await request.json()
    return await ecom_apply_price_rule(body.get("cookie"), body.get("listingId"))

@app.post("/ecom/set-price-rule")
async def ecom_set_price_rule_endpoint(request: Request):
    body = await request.json()
    return await ecom_set_price_rule(body.get("cookie"), body.get("listingId"), body.get("priceRuleId"))

@app.post("/ecom/debug-html")
async def ecom_debug_html(request: Request):
    body = await request.json()
    try:
        html = await ecom_fetch_price_html(body.get("cookie", "").strip(), body.get("sku", ""))
        variants = ecom_parse_variants(html)
        return {"html_length": len(html), "html_snippet": html[:8000],
                "variants_found": len(variants), "variants": variants[:3]}
    except Exception as e:
        return {"error": str(e)}

# ══════════════════════════════════════════════════════
# COMPETIDORES — Refresh histórico
# ══════════════════════════════════════════════════════

HIST_SHEET_NAME = "Historial Competidores"
MAX_HISTORY_DATES = 10

@app.post("/competidores/refresh")
async def refresh_competidores(request: Request):
    body = await request.json()
    ml_token = body.get("token", ML_TOKEN)
    job_id = f"refresh_{int(time.time())}"
    job_status[job_id] = {"status": "running", "log": [], "started": datetime.now().isoformat()}
    import threading
    threading.Thread(target=refresh_job, args=(job_id, ml_token), daemon=True).start()
    return {"job_id": job_id, "status": "started"}

def extract_mla(link):
    m = re.search(r'(MLA\d+)', str(link), re.I)
    return m.group(1).upper() if m else None

def refresh_job(job_id, ml_token):
    log = job_status[job_id]["log"]
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        today = datetime.now().strftime('%d/%m/%Y')
        all_sheets = ss.worksheets()
        vendor_sheets = [ws for ws in all_sheets if ws.title.startswith('V - ')]
        log.append(f"📋 {len(vendor_sheets)} pestañas de competidores encontradas")
        if not vendor_sheets:
            job_status[job_id] = {"status": "error", "message": "No hay pestañas V - Vendedor", "log": log}; return
        all_items = []
        id_stats = {'sin_link': 0, 'sin_identificador': 0, 'product_id_excluido': 0, 'item_id_usado': 0}
        id_examples = {'sin_identificador': [], 'product_id_excluido': []}
        for idx_ws, ws in enumerate(vendor_sheets):
            job_status[job_id]["progress"] = {"current": idx_ws, "total": len(vendor_sheets), "label": "Leyendo competidores"}
            vendedor = ws.title[3:]
            try:
                rows = ws.get_all_values()
                if len(rows) < 2: continue
                hdrs = rows[0]
                link_idx = next((i for i,h in enumerate(hdrs) if 'link' in h.lower()), 6)
                title_idx = next((i for i,h in enumerate(hdrs) if 'titulo' in h.lower() or 'title' in h.lower()), 0)
                sku_idx = next((i for i,h in enumerate(hdrs) if h.lower() == 'sku'), 7)
                qty_idx = next((i for i,h in enumerate(hdrs) if 'cantidad' in h.lower()), 8)
                for row in rows[1:]:
                    if len(row) <= link_idx:
                        id_stats['sin_link'] += 1
                        continue
                    identidad = resolve_ml_identity(row[link_idx])
                    if identidad['estado'] == 'Sin Link':
                        id_stats['sin_link'] += 1
                        continue
                    if identidad['estado'] == 'Sin Identificador':
                        id_stats['sin_identificador'] += 1
                        if len(id_examples['sin_identificador']) < 5:
                            id_examples['sin_identificador'].append(f"{vendedor}: {row[link_idx]}")
                        continue
                    if identidad['tipo'] == 'product_id':
                        id_stats['product_id_excluido'] += 1
                        if len(id_examples['product_id_excluido']) < 5:
                            id_examples['product_id_excluido'].append(f"{vendedor}: {row[link_idx]} -> {identidad['identificador']}")
                        continue
                    id_stats['item_id_usado'] += 1
                    all_items.append({'vendedor': vendedor,
                        'titulo': row[title_idx] if len(row) > title_idx else '',
                        'link': row[link_idx],
                        'sku': row[sku_idx] if len(row) > sku_idx else '',
                        'cantidad': row[qty_idx] if len(row) > qty_idx else '',
                        'mla': identidad['identificador'],
                        'estado': identidad['estado']})
            except Exception as e:
                log.append(f"⚠ Error leyendo {ws.title}: {e}")
        log.append(f"🔗 {len(all_items)} links encontrados con MLA")
        log.append(f"📊 Identidad ML — item_id usados: {id_stats['item_id_usado']} · "
                    f"product_id excluidos: {id_stats['product_id_excluido']} · "
                    f"sin identificador: {id_stats['sin_identificador']} · "
                    f"sin link: {id_stats['sin_link']}")
        for _cat, _ejemplos in id_examples.items():
            if _ejemplos:
                log.append(f"   ↳ ejemplos {_cat}: " + " | ".join(_ejemplos))
        headers = {'Authorization': f'Bearer {ml_token}', 'User-Agent': 'Mozilla/5.0'}
        mla_prices = {}
        mlas = list(set(item['mla'] for item in all_items))
        for i in range(0, len(mlas), 20):
            job_status[job_id]["progress"] = {"current": i, "total": len(mlas), "label": "Consultando precios ML"}
            batch = mlas[i:i+20]
            try:
                r = requests.get(f"https://api.mercadolibre.com/items?ids={','.join(batch)}", headers=headers, timeout=15)   # sin `attributes` (ML: 403 ResourceDeprecated); se recorta abajo
                if r.status_code != 200:
                    log.append(f"   ⚠ ML respondió {r.status_code} al consultar precios de un lote: esos precios quedan sin actualizar")
                if r.status_code == 200:
                    for item in r.json():
                        if item.get('code') == 200 and item.get('body'):
                            b = item['body']
                            orig = b.get('original_price') or b.get('price', 0)
                            price = b.get('price', 0)
                            disc = f"{round((1-price/orig)*100)}% OFF" if orig and orig > price else ''
                            inst = b.get('installments') or {}
                            cuotas = 'Sin cuotas'
                            if inst.get('quantity', 1) > 1:
                                m_str = f"${round(inst['amount']):,}".replace(',', '.')
                                s_str = ' sin interés' if inst.get('rate', 1) == 0 else ''
                                cuotas = f"{inst['quantity']}x {m_str}{s_str}"
                            mla_prices[b['id']] = {'precio': price, 'tachado': orig if orig and orig > price else '',
                                                    'descuento': disc, 'cuotas': cuotas}
                if r.status_code == 200:
                    log.append(f"✅ Lote {i//20+1}: {len(batch)} MLAs consultados")
                time.sleep(0.3)
            except Exception as e:
                log.append(f"❌ Error lote {i//20+1}: {e}")
        log.append(f"💰 Precios obtenidos: {len(mla_prices)}/{len(mlas)} MLAs")
        try:
            hist_ws = ss.worksheet(HIST_SHEET_NAME)
        except:
            hist_ws = ss.add_worksheet(title=HIST_SHEET_NAME, rows=50000, cols=12)
            log.append("📋 Pestaña Historial Competidores creada")

        HIST_HEADERS = ['Vendedor','Titulo','Precio ($)','Precio Tachado ($)','Descuento','Cuotas',
                        'Link','SKU','Cantidad','Fecha Refresh','Item ID','Estado Identidad']
        existing = hist_ws.get_all_values()
        if not existing or existing[0] != HIST_HEADERS:
            hist_ws.update(values=[HIST_HEADERS], range_name='A1:L1')
            existing = hist_ws.get_all_values()
            log.append("🔧 Header de Historial Competidores actualizado a 12 columnas (Item ID, Estado Identidad)")

        if len(existing) > 1:
            fecha_idx = 9
            existing_dates = list(dict.fromkeys(row[fecha_idx] for row in existing[1:] if len(row) > fecha_idx and row[fecha_idx]))
            if today in existing_dates:
                existing_dates.remove(today)
                keep_rows = [existing[0]] + [r for r in existing[1:] if len(r) > fecha_idx and r[fecha_idx] != today]
                hist_ws.clear()
                if keep_rows: hist_ws.update(values=keep_rows, range_name=f'A1:L{len(keep_rows)}')
                existing_dates_clean = existing_dates
            else:
                existing_dates_clean = existing_dates
            while len(existing_dates_clean) >= MAX_HISTORY_DATES:
                oldest = existing_dates_clean[0]; existing_dates_clean.pop(0)
                all_vals = hist_ws.get_all_values()
                keep = [all_vals[0]] + [r for r in all_vals[1:] if len(r) > fecha_idx and r[fecha_idx] != oldest]
                hist_ws.clear(); hist_ws.update(values=keep, range_name=f'A1:L{len(keep)}')
                log.append(f"🗑 Fecha más vieja eliminada: {oldest}"); time.sleep(0.5)
        new_rows = []
        for item in all_items:
            p = mla_prices.get(item['mla'], {})
            new_rows.append([item['vendedor'], item['titulo'], p.get('precio',''), p.get('tachado',''),
                             p.get('descuento',''), p.get('cuotas',''), item['link'],
                             item['sku'], item['cantidad'], today, item['mla'], item['estado']])
        for i in range(0, len(new_rows), 500):
            hist_ws.append_rows(new_rows[i:i+500], value_input_option='RAW'); time.sleep(0.3)
        log.append(f"✅ {len(new_rows)} filas agregadas al historial con fecha {today}")
        competencia_db.registrar_lecturas_seguro(ss, [
            {'link': item['link'], 'entidad': item['vendedor'], 'precio': mla_prices[item['mla']]['precio'],
             'tachado': mla_prices[item['mla']]['tachado'], 'descuento': mla_prices[item['mla']]['descuento'],
             'cuotas': mla_prices[item['mla']]['cuotas'], 'estado': 'OK', 'metodo': 'API'}
            for item in all_items if item['mla'] in mla_prices], 'Refresh competidores', log)
        job_status[job_id] = {"status": "done", "log": log, "rows_added": len(new_rows),
                               "prices_fetched": len(mla_prices), "finished": datetime.now().isoformat()}
    except Exception as e:
        import traceback
        job_status[job_id] = {"status": "error", "message": str(e), "log": log + [traceback.format_exc()]}

@app.get("/competidores/refresh/status/{job_id}")
def refresh_status(job_id: str):
    return job_status.get(job_id, {"status": "not_found"})


# ══════════════════════════════════════════════════════
# TIPO DE CAMBIO — BNA scraper
# ══════════════════════════════════════════════════════

def obtener_tc_bna() -> dict:
    """TC venta del dólar billete del BNA -- delega en el ÚNICO scraper
    (`rentabilidad/tc_bna.py`, 2026-10): BNA del día; si no responde, el
    último TC guardado (`source: "ultimo_guardado"`). Si no hay ninguno,
    `tc: 0` + error: quien llama NO debe seguir con 1 ni con un valor fijo."""
    from rentabilidad import tc_bna
    try:
        info = tc_bna.obtener_tc_bna_info()
    except tc_bna.TcBnaError as e:
        return {"tc": 0, "error": str(e), "source": "error"}
    out = {"tc": float(info["tc"]), "source": info["source"]}
    if info.get("fecha"):
        out["fecha"] = info["fecha"].astimezone().strftime('%d/%m/%Y %H:%M')
    if info["source"] == "ultimo_guardado":
        out["aviso"] = "El BNA no respondió: se usa el último TC guardado."
    return out


def tc_info_rapido() -> dict:
    """TC para pantallas que no deben esperar a la red (Motor de Precios): memoria o último guardado, y se refresca solo en un hilo aparte."""
    from rentabilidad import tc_bna
    try:
        info = tc_bna.obtener_tc_bna_info_rapido()
    except tc_bna.TcBnaError:
        raise HTTPException(status_code=503, detail="No hay TC del BNA ni un TC guardado: no se puede calcular el margen.")
    if not info.get("tc") or info["tc"] <= 0:
        raise HTTPException(status_code=503, detail="No hay TC del BNA ni un TC guardado: no se puede calcular el margen.")
    return info


def tc_rapido_requerido() -> Decimal:
    return Decimal(str(tc_info_rapido()["tc"]))


def tc_bna_requerido() -> Decimal:
    """TC para cálculos de margen: nunca 1, nunca 0 -- sin TC corta con 503."""
    tc = obtener_tc_bna().get("tc") or 0
    if tc <= 0:
        raise HTTPException(status_code=503, detail="No hay TC del BNA ni un TC guardado: no se puede calcular el margen.")
    return Decimal(str(tc))


@app.get("/tc/bna")
async def get_tc_bna():
    return obtener_tc_bna()


# ══════════════════════════════════════════════════════
# DISTRIBUCION — inicialización de pestañas
# ══════════════════════════════════════════════════════

DISTRIB_SHEETS = {
    'Distribuidores': ['Distribuidor','Provincia','Localidad','Estado','Seller_ID','Responsable','Tolerancia_PVP','Fecha_Alta','Fecha_Ultima_Revision','Observaciones','Link_ML'],
    'Distribuidor_SKU': ['Distribuidor','SKU','Descripcion','Activo','PVP_Override','PVP_Oficial'],
    'Distribucion_Auditoria': ['Distribuidor','SKU','Fecha','Precio_Detectado','Cumple','Diferencia_%'],
}

@app.post("/distribucion/init")
def init_distribucion():
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        existing = {ws.title for ws in ss.worksheets()}
        result = {}
        for name, headers in DISTRIB_SHEETS.items():
            if name in existing:
                result[name] = 'ya existía'
                continue
            sheet = ss.add_worksheet(title=name, rows=1000, cols=len(headers))
            sheet.append_row(headers)
            result[name] = 'creada'
        return {"status": "ok", "sheets": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════
# DISTRIBUCION — monitor de precio en vivo (MVP, sin comparación PVP)
# ══════════════════════════════════════════════════════

MONITOR_HEADERS = ['Distribuidor','SKU','Link','Precio_Detectado','Fecha_Hora','Estado','Metodo','Detalle_Error','Seller_ID','Official_Store_ID']

def _monitor_extract_ids(link):
    """
    A diferencia de resolve_ml_identity (que devuelve un único tipo con prioridad
    item_id > product_id), acá necesitamos product_id y wid AL MISMO TIEMPO: un link
    de catálogo trae ambos, y el wid identifica la oferta puntual dentro del catálogo.
    Reutiliza los mismos regex/helpers de la capa de identidad ML (F0).
    """
    s = str(link) if link is not None else ''
    path, _resto = _split_url_zones(s)
    product_id = None
    for pat in (_ML_PATH_PRODUCT_P_RE, _ML_PATH_PRODUCT_UP_RE):
        m = pat.search(path)
        if m:
            product_id = _normalize_ml_id(m.group(1)); break
    wid = None
    m = _ML_PARAM_WID_RE.search(s)
    if m:
        wid = _normalize_ml_id(m.group(1))
    item_id = None
    if not product_id:
        m = _ML_PATH_ITEM_RE.search(path) or _ML_PARAM_ITEM_ID_RE.search(s)
        if m:
            item_id = _normalize_ml_id(m.group(1))
        elif wid:
            item_id = wid  # sin product_id de catálogo, el wid es el item individual a mirar
    return {'product_id': product_id, 'wid': wid, 'item_id': item_id}

def _monitor_leer_catalogo(product_id, wid):
    """Publicación de catálogo (/p/, /up/): la oferta puntual del distribuidor se identifica
    por wid dentro de /products/{id}/items — endpoint público, no gateado por ownership."""
    if not wid:
        return {'precio': None, 'estado': 'Error', 'metodo': 'API', 'seller_id': None, 'official_store_id': None,
                'detalle_error': 'Link de catálogo sin wid= — no se puede identificar la oferta puntual del distribuidor'}
    try:
        offers = []; offset = 0
        while True:
            r = requests.get(f"https://api.mercadolibre.com/products/{product_id}/items",
                headers=ml_headers(), params={'limit': 100, 'offset': offset}, timeout=15)
            if r.status_code != 200:
                try:
                    msg = r.json().get('message', r.text[:120])
                except Exception:
                    msg = r.text[:120]
                return {'precio': None, 'estado': 'Error', 'metodo': 'API', 'seller_id': None, 'official_store_id': None,
                        'detalle_error': f'API {r.status_code} en /products/{product_id}/items: {msg}'}
            data = r.json()
            results = data.get('results', [])
            offers.extend(results)
            total = data.get('paging', {}).get('total', len(offers))
            offset += len(results)
            if not results or offset >= total:
                break
        match = next((o for o in offers if o.get('item_id') == wid), None)
        if not match:
            return {'precio': None, 'estado': 'Error', 'metodo': 'API', 'seller_id': None, 'official_store_id': None,
                    'detalle_error': f'wid {wid} no encontrado entre las {len(offers)} ofertas de {product_id} (¿vendedor no coincide o publicación eliminada?)'}
        return {'precio': match.get('price'), 'estado': 'OK', 'metodo': 'API',
                'seller_id': match.get('seller_id'), 'official_store_id': match.get('official_store_id'),
                'detalle_error': ''}
    except Exception as e:
        return {'precio': None, 'estado': 'Error', 'metodo': 'API', 'seller_id': None, 'official_store_id': None,
                'detalle_error': f'API error: {e}'}

def _monitor_try_api_item(item_id):
    """Intento rápido por API para item individual (no catálogo).
    Devuelve (precio, seller_id, official_store_id, detalle) o (None, None, None, detalle)."""
    try:
        r = requests.get(f"https://api.mercadolibre.com/items/{item_id}", headers=ml_headers(), timeout=10)
        if r.status_code == 200:
            data = r.json()
            price = data.get('price')
            if price:
                return price, data.get('seller_id'), data.get('official_store_id'), ''
            return None, None, None, 'API 200 pero sin precio en la respuesta'
        try:
            msg = r.json().get('message', r.text[:120])
        except Exception:
            msg = r.text[:120]
        return None, None, None, f'API {r.status_code}: {msg}'
    except Exception as e:
        return None, None, None, f'API error: {e}'

def _monitor_try_selenium(driver, link):
    """Visita la publicación puntual (sin scroll/paginación) y lee el precio del DOM."""
    from selenium.webdriver.common.by import By
    try:
        driver.get(link); time.sleep(2.5)
        page_text = driver.find_element(By.TAG_NAME, 'body').text.lower()
        if 'pausada' in page_text or 'pausado' in page_text:
            return None, "Selenium: la publicación aparece pausada"
        if 'ya no está disponible' in page_text or 'no encontramos la página' in page_text or 'esta publicación ya no' in page_text:
            return None, "Selenium: la publicación ya no está disponible"
        price = 0
        for sel in ['.ui-pdp-price__second-line .andes-money-amount__fraction',
                    '.ux-price__second-line .andes-money-amount__fraction',
                    '.andes-money-amount__fraction']:
            try:
                txt = driver.find_element(By.CSS_SELECTOR, sel).text
                v = int(re.sub(r'[^\d]', '', txt) or 0)
                if v: price = v; break
            except Exception:
                continue
        if price:
            return price, ''
        return None, 'Selenium: no se encontró precio en la página'
    except Exception as e:
        return None, f'Selenium error: {e}'

def _monitor_launch_driver():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    options = Options()
    options.add_argument('--headless=new'); options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_argument('--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
    options.add_argument('--window-size=1920,1080')
    try:
        from selenium.webdriver.chrome.service import Service
        from webdriver_manager.chrome import ChromeDriverManager
        return webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)
    except Exception:
        return webdriver.Chrome(options=options)

def leer_precio_publicacion(link, driver_holder):
    ids = _monitor_extract_ids(link)

    if ids['product_id']:
        return _monitor_leer_catalogo(ids['product_id'], ids['wid'])

    if ids['item_id']:
        price, seller_id, official_store_id, api_detail = _monitor_try_api_item(ids['item_id'])
        if price:
            return {'precio': price, 'estado': 'OK', 'metodo': 'API',
                    'seller_id': seller_id, 'official_store_id': official_store_id, 'detalle_error': ''}
        if driver_holder['driver'] is None:
            driver_holder['driver'] = _monitor_launch_driver()
        price2, sel_detail = _monitor_try_selenium(driver_holder['driver'], link)
        if price2:
            return {'precio': price2, 'estado': 'OK', 'metodo': 'Selenium',
                    'seller_id': None, 'official_store_id': None, 'detalle_error': ''}
        return {'precio': None, 'estado': 'Error', 'metodo': 'Selenium',
                'seller_id': None, 'official_store_id': None, 'detalle_error': f"{api_detail} | {sel_detail}"}

    return {'precio': None, 'estado': 'Error', 'metodo': '', 'seller_id': None, 'official_store_id': None,
            'detalle_error': 'Link no reconocido (sin product_id ni item_id)'}

def _registrar_lecturas_monitor(ss, results, fuente):
    """Doble escritura a Historial_Precios (Etapa 1 competencia). Los históricos viejos siguen escribiéndose
    porque el front todavía los lee; esto nunca rompe el monitor. Catálogo sin wid = 'Sin lectura', no se guarda."""
    lecturas = []
    for r in results:
        estado, guardar = competencia_db.normalizar_resultado(
            {'precio': r.get('precio_detectado'), 'detalle_error': r.get('detalle_error', '')}, r['link'])
        if guardar:
            lecturas.append({'link': r['link'], 'entidad': r.get('entidad_nombre') or r.get('distribuidor', ''),
                             'precio': r.get('precio_detectado'), 'estado': estado, 'metodo': r.get('metodo', '')})
    return competencia_db.registrar_lecturas_seguro(ss, lecturas, fuente)

@app.post("/distribucion/monitor/run")
def run_monitor():
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        try:
            sku_ws = ss.worksheet('Distribuidor_SKU')
        except Exception:
            raise HTTPException(status_code=400, detail="No existe la pestaña Distribuidor_SKU")

        headers = sku_ws.row_values(1)
        if 'Link_Publicacion' not in headers:
            col = len(headers) + 1
            if col > sku_ws.col_count:
                sku_ws.add_cols(col - sku_ws.col_count)
            sku_ws.update_cell(1, col, 'Link_Publicacion')
            headers.append('Link_Publicacion')

        idx = {h: i for i, h in enumerate(headers)}
        rows = sku_ws.get_all_values()[1:]
        targets = []
        for r in rows:
            link = r[idx['Link_Publicacion']].strip() if len(r) > idx['Link_Publicacion'] else ''
            if not link:
                continue
            targets.append({
                'distribuidor': r[idx['Distribuidor']] if len(r) > idx.get('Distribuidor', -1) else '',
                'sku': r[idx['SKU']] if len(r) > idx.get('SKU', -1) else '',
                'link': link,
            })

        try:
            mon_ws = ss.worksheet('Monitor_Lecturas')
        except Exception:
            mon_ws = ss.add_worksheet(title='Monitor_Lecturas', rows=2000, cols=len(MONITOR_HEADERS))
            mon_ws.append_row(MONITOR_HEADERS)

        driver_holder = {'driver': None}
        results = []
        try:
            for t in targets:
                res = leer_precio_publicacion(t['link'], driver_holder)
                fecha_hora = datetime.now().strftime('%d/%m/%Y %H:%M')
                results.append({
                    'distribuidor': t['distribuidor'], 'sku': t['sku'], 'link': t['link'],
                    'precio_detectado': res['precio'], 'fecha_hora': fecha_hora,
                    'estado': res['estado'], 'metodo': res['metodo'], 'detalle_error': res['detalle_error'],
                    'seller_id': res.get('seller_id'), 'official_store_id': res.get('official_store_id'),
                })
                mon_ws.append_row([t['distribuidor'], t['sku'], t['link'], res['precio'] or '',
                                    fecha_hora, res['estado'], res['metodo'], res['detalle_error'],
                                    res.get('seller_id') or '', res.get('official_store_id') or ''])
        finally:
            if driver_holder['driver']:
                driver_holder['driver'].quit()
        _registrar_lecturas_monitor(ss, results, 'Monitor distribuidores')

        return {"status": "ok", "count": len(results), "results": results}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════
# INTELIGENCIA COMERCIAL — esquema unificado (fusión Distribución + Competencia ML)
# Entidades/Referencias_Mercado/Discovery_Sugerencias/Intel_Config son tablas nuevas.
# Monitor_Lecturas se EXTIENDE (no se duplica): se le agregan columnas al final,
# run_monitor()/init_distribucion() siguen sin tocarse.
# ══════════════════════════════════════════════════════

INTEL_SHEETS = {
    'Entidades': ['Entidad_ID','Nombre','Tipo','Provincia','Localidad','Estado','Responsable','Tolerancia_Default_Pct','Fecha_Alta','Fecha_Ultima_Revision','Observaciones','Link_ML','Seller_ID'],
    'Referencias_Mercado': ['Referencia_ID','SKU','Tipo','Entidad_ID','Entidad_Nombre','Link_Publicacion','PVP_Oficial','PVP_Override','Tolerancia_Pct','Activo','Seller_ID_Esperado','Fecha_Alta','Origen','Observaciones'],
    'Discovery_Sugerencias': ['Sugerencia_ID','Entidad_Origen','Titulo_Detectado','Link_Detectado','Precio_Detectado','SKU_Sugerido','Fecha_Deteccion','Estado_Revision','Referencia_ID_Generada'],
    'Intel_Config': ['Tipo','Tolerancia_Default_Pct'],
    # Etapa 1 competencia: histórico único en formato largo + huérfanos de la migración (competencia_db.py)
    competencia_db.HISTORIAL_SHEET: competencia_db.HISTORIAL_HEADERS,
    competencia_db.HUERFANOS_SHEET: competencia_db.HUERFANOS_HEADERS,
}

MONITOR_HEADERS_EXT = ['Referencia_ID','Tipo','Entidad','PVP_Comparado','Diferencia_Pct','Cumple']

@app.post("/intel-comercial/init")
def init_intel_comercial():
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        existing = {ws.title for ws in ss.worksheets()}
        result = {}
        for name, headers in INTEL_SHEETS.items():
            if name not in existing:
                sheet = ss.add_worksheet(title=name, rows=1000, cols=len(headers))
                sheet.append_row(headers)
                result[name] = 'creada'
                continue
            sheet = ss.worksheet(name)
            current_headers = sheet.row_values(1)
            faltantes = [h for h in headers if h not in current_headers]
            if not faltantes:
                result[name] = 'ya existía'
                continue
            col = len(current_headers) + 1
            if col + len(faltantes) - 1 > sheet.col_count:
                sheet.add_cols(col + len(faltantes) - 1 - sheet.col_count)
            for i, h in enumerate(faltantes):
                sheet.update_cell(1, col + i, h)
            result[name] = f'extendida (+{len(faltantes)} columnas)'

        try:
            mon_ws = ss.worksheet('Monitor_Lecturas')
            headers = mon_ws.row_values(1)
            faltantes = [h for h in MONITOR_HEADERS_EXT if h not in headers]
            if not faltantes:
                result['Monitor_Lecturas'] = 'ya extendida'
            else:
                col = len(headers) + 1
                if col + len(faltantes) - 1 > mon_ws.col_count:
                    mon_ws.add_cols(col + len(faltantes) - 1 - mon_ws.col_count)
                for i, h in enumerate(faltantes):
                    mon_ws.update_cell(1, col + i, h)
                result['Monitor_Lecturas'] = f'extendida (+{len(faltantes)} columnas)'
        except Exception:
            headers_full = MONITOR_HEADERS + MONITOR_HEADERS_EXT
            mon_ws = ss.add_worksheet(title='Monitor_Lecturas', rows=2000, cols=len(headers_full))
            mon_ws.append_row(headers_full)
            result['Monitor_Lecturas'] = 'creada (esquema completo)'

        return {"status": "ok", "sheets": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════
# INTELIGENCIA COMERCIAL — bridges (Fase 1, solo lectura de origen, no editan
# Distribuidores/Distribuidor_SKU/Monitor_Lecturas; idempotentes por clave)
# ══════════════════════════════════════════════════════

def _next_seq_id(existing_ids, prefix):
    max_n = 0
    pat = re.compile(rf'^{prefix}-(\d+)$')
    for v in existing_ids:
        m = pat.match(str(v).strip())
        if m:
            n = int(m.group(1))
            if n > max_n:
                max_n = n
    return max_n

def _bridge_entidades_distribuidores(ss):
    try:
        dist_ws = ss.worksheet('Distribuidores')
    except Exception:
        raise HTTPException(status_code=400, detail="No existe la pestaña Distribuidores")
    try:
        ent_ws = ss.worksheet('Entidades')
    except Exception:
        raise HTTPException(status_code=400, detail="No existe la pestaña Entidades — correr /intel-comercial/init primero")

    dist_rows = dist_ws.get_all_records()
    ent_values = ent_ws.get_all_values()
    ent_headers = ent_values[0] if ent_values else INTEL_SHEETS['Entidades']
    eidx = {h: i for i, h in enumerate(ent_headers)}

    existing_keys = set()
    existing_ids = []
    for r in ent_values[1:]:
        nombre = r[eidx['Nombre']].strip() if len(r) > eidx.get('Nombre', -1) else ''
        tipo = r[eidx['Tipo']].strip() if len(r) > eidx.get('Tipo', -1) else ''
        existing_keys.add((nombre, tipo))
        if len(r) > eidx.get('Entidad_ID', -1) and r[eidx['Entidad_ID']]:
            existing_ids.append(r[eidx['Entidad_ID']])

    seq = _next_seq_id(existing_ids, 'ENT')
    creadas = 0
    ya_existian = 0
    nuevas = []
    for row in dist_rows:
        nombre = str(row.get('Distribuidor', '')).strip()
        if not nombre:
            continue
        key = (nombre, 'Distribuidor')
        if key in existing_keys:
            ya_existian += 1
            continue
        seq += 1
        nuevas.append([
            f'ENT-{seq:06d}', nombre, 'Distribuidor',
            row.get('Provincia', ''), row.get('Localidad', ''), row.get('Estado', ''),
            row.get('Responsable', ''), row.get('Tolerancia_PVP', ''),
            row.get('Fecha_Alta', ''), row.get('Fecha_Ultima_Revision', ''),
            row.get('Observaciones', ''), row.get('Link_ML', ''),
        ])
        existing_keys.add(key)
        creadas += 1
    if nuevas:
        ent_ws.append_rows(nuevas)
    return {"creadas": creadas, "ya_existian": ya_existian}

@app.post("/intel-comercial/entidades/bridge-distribuidores")
def bridge_entidades_distribuidores():
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        res = _bridge_entidades_distribuidores(ss)
        return {"status": "ok", **res}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def _bridge_referencias_distribuidor_sku(ss):
    # Asegura que Entidades esté al día antes de resolver Entidad_ID por nombre.
    ent_result = _bridge_entidades_distribuidores(ss)

    try:
        sku_ws = ss.worksheet('Distribuidor_SKU')
    except Exception:
        raise HTTPException(status_code=400, detail="No existe la pestaña Distribuidor_SKU")
    try:
        ref_ws = ss.worksheet('Referencias_Mercado')
    except Exception:
        raise HTTPException(status_code=400, detail="No existe la pestaña Referencias_Mercado — correr /intel-comercial/init primero")
    ent_ws = ss.worksheet('Entidades')

    ent_values = ent_ws.get_all_values()
    ent_headers = ent_values[0] if ent_values else INTEL_SHEETS['Entidades']
    eidx = {h: i for i, h in enumerate(ent_headers)}
    entidad_id_by_key = {}
    for r in ent_values[1:]:
        nombre = r[eidx['Nombre']].strip() if len(r) > eidx.get('Nombre', -1) else ''
        tipo = r[eidx['Tipo']].strip() if len(r) > eidx.get('Tipo', -1) else ''
        eid = r[eidx['Entidad_ID']] if len(r) > eidx.get('Entidad_ID', -1) else ''
        if nombre:
            entidad_id_by_key[(nombre, tipo)] = eid

    sku_rows = sku_ws.get_all_records()

    ref_values = ref_ws.get_all_values()
    ref_headers = ref_values[0] if ref_values else INTEL_SHEETS['Referencias_Mercado']
    ridx = {h: i for i, h in enumerate(ref_headers)}
    existing_keys = set()
    existing_ids = []
    for r in ref_values[1:]:
        ent_nombre = r[ridx['Entidad_Nombre']].strip() if len(r) > ridx.get('Entidad_Nombre', -1) else ''
        sku = r[ridx['SKU']].strip() if len(r) > ridx.get('SKU', -1) else ''
        link = r[ridx['Link_Publicacion']].strip() if len(r) > ridx.get('Link_Publicacion', -1) else ''
        existing_keys.add((ent_nombre, sku, link))
        if len(r) > ridx.get('Referencia_ID', -1) and r[ridx['Referencia_ID']]:
            existing_ids.append(r[ridx['Referencia_ID']])

    seq = _next_seq_id(existing_ids, 'REF')
    creadas = 0
    ya_existian = 0
    sin_entidad = 0
    hoy = datetime.now().strftime('%d/%m/%Y')
    nuevas = []
    for row in sku_rows:
        distribuidor = str(row.get('Distribuidor', '')).strip()
        sku = str(row.get('SKU', '')).strip()
        if not distribuidor or not sku:
            continue
        link = str(row.get('Link_Publicacion', '')).strip()
        key = (distribuidor, sku, link)
        if key in existing_keys:
            ya_existian += 1
            continue
        entidad_id = entidad_id_by_key.get((distribuidor, 'Distribuidor'), '')
        if not entidad_id:
            sin_entidad += 1
            continue
        seq += 1
        nuevas.append([
            f'REF-{seq:06d}', sku, 'Distribuidor', entidad_id, distribuidor,
            link, row.get('PVP_Oficial', ''), row.get('PVP_Override', ''),
            '', row.get('Activo', ''), '', hoy, 'Manual', row.get('Descripcion', ''),
        ])
        existing_keys.add(key)
        creadas += 1
    if nuevas:
        ref_ws.append_rows(nuevas)
    return {"creadas": creadas, "ya_existian": ya_existian, "sin_entidad": sin_entidad, "entidades": ent_result}

@app.post("/intel-comercial/referencias/bridge-distribuidor-sku")
def bridge_referencias_distribuidor_sku():
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        res = _bridge_referencias_distribuidor_sku(ss)
        return {"status": "ok", **res}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════
# INTELIGENCIA COMERCIAL — monitor unificado (Fase 2, validación inicial)
# Reusa leer_precio_publicacion/_monitor_launch_driver sin modificarlos. Itera
# Referencias_Mercado (no Distribuidor_SKU) y agrega filas a Monitor_Lecturas
# (histórico append-only, igual que run_monitor). No toca run_monitor,
# init_distribucion, Distribuidor_SKU, Distribuidores.
#
# Validación inicial deliberadamente excluye Tipo=Distribuidor (ver
# MONITOR_UNIFICADO_TIPOS) para no mezclar escrituras con run_monitor todavía.
# ══════════════════════════════════════════════════════

MONITOR_UNIFICADO_TIPOS = ['Competencia', 'Cuenta Propia', 'Mayorista']

_ACTIVO_TRUTHY = {'si', 'sí', 'true', '1', 'activo'}


def _es_activo(valor):
    """vacío = activo (compat. con comportamiento actual); si/sí/true/1/activo = activo; cualquier otro valor = inactivo."""
    v = str(valor or '').strip().lower()
    if not v:
        return True
    return v in _ACTIVO_TRUTHY


def _monitor_calc_comparacion(precio, pvp_comparado, tolerancia_pct):
    """Diferencia_Pct = (precio - pvp_comparado) / pvp_comparado; Cumple = dentro de tolerancia (simétrico).
    Backend no decide qué significa "cumplir" para cada Tipo — eso lo interpreta el frontend."""
    try:
        precio_f = float(precio) if precio not in (None, '') else None
        pvp_f = float(pvp_comparado) if pvp_comparado not in (None, '') else None
    except (TypeError, ValueError):
        return None, None
    if precio_f is None or pvp_f is None or pvp_f == 0:
        return None, None
    diferencia_pct = (precio_f - pvp_f) / pvp_f
    try:
        tol_f = float(tolerancia_pct) if tolerancia_pct not in (None, '') else None
    except (TypeError, ValueError):
        tol_f = None
    if tol_f is None:
        tol_f = 0.05
    cumple = abs(diferencia_pct) <= tol_f
    return diferencia_pct, cumple


def _resolver_tolerancia(referencia_tolerancia_pct, entidad_tolerancia_pct, tipo, intel_config_by_tipo):
    for v in (referencia_tolerancia_pct, entidad_tolerancia_pct):
        try:
            if v not in (None, ''):
                return float(v)
        except (TypeError, ValueError):
            pass
    cfg = intel_config_by_tipo.get(tipo)
    if cfg not in (None, ''):
        try:
            return float(cfg)
        except (TypeError, ValueError):
            pass
    return 0.05


def _referencias_targets(ss):
    ref_ws = ss.worksheet('Referencias_Mercado')
    ent_ws = ss.worksheet('Entidades')
    try:
        cfg_ws = ss.worksheet('Intel_Config')
        cfg_rows = cfg_ws.get_all_records()
    except Exception:
        cfg_rows = []
    intel_config_by_tipo = {}
    for r in cfg_rows:
        tipo = str(r.get('Tipo', '')).strip()
        if tipo:
            intel_config_by_tipo[tipo] = r.get('Tolerancia_Default_Pct', '')

    ent_by_id = {}
    for r in ent_ws.get_all_records():
        eid = str(r.get('Entidad_ID', '')).strip()
        if eid:
            ent_by_id[eid] = r

    targets = []
    for r in ref_ws.get_all_records():
        tipo = str(r.get('Tipo', '')).strip()
        if tipo not in MONITOR_UNIFICADO_TIPOS:
            continue
        if not _es_activo(r.get('Activo', '')):
            continue
        link = str(r.get('Link_Publicacion', '')).strip()
        if not link:
            continue
        referencia_id = str(r.get('Referencia_ID', '')).strip()
        sku = str(r.get('SKU', '')).strip()
        entidad_id = str(r.get('Entidad_ID', '')).strip()
        entidad_nombre = str(r.get('Entidad_Nombre', '')).strip()
        pvp_override = r.get('PVP_Override', '')
        pvp_oficial = r.get('PVP_Oficial', '')
        pvp_comparado = pvp_override if pvp_override not in (None, '') else pvp_oficial
        entidad = ent_by_id.get(entidad_id, {})
        tolerancia_pct = _resolver_tolerancia(
            r.get('Tolerancia_Pct', ''),
            entidad.get('Tolerancia_Default_Pct', ''),
            tipo,
            intel_config_by_tipo,
        )
        targets.append({
            'referencia_id': referencia_id, 'sku': sku, 'tipo': tipo,
            'entidad_nombre': entidad_nombre, 'link': link,
            'pvp_comparado': pvp_comparado, 'tolerancia_pct': tolerancia_pct,
        })
    return targets


@app.post("/intel-comercial/monitor/run")
def run_monitor_unificado():
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        try:
            targets = _referencias_targets(ss)
        except Exception:
            raise HTTPException(status_code=400, detail="No existen las pestañas Referencias_Mercado/Entidades — correr /intel-comercial/init y los bridges primero")

        try:
            mon_ws = ss.worksheet('Monitor_Lecturas')
        except Exception:
            headers_full = MONITOR_HEADERS + MONITOR_HEADERS_EXT
            mon_ws = ss.add_worksheet(title='Monitor_Lecturas', rows=2000, cols=len(headers_full))
            mon_ws.append_row(headers_full)

        driver_holder = {'driver': None}
        results = []
        try:
            for t in targets:
                res = leer_precio_publicacion(t['link'], driver_holder)
                fecha_hora = datetime.now().strftime('%d/%m/%Y %H:%M')
                diferencia_pct, cumple = _monitor_calc_comparacion(res['precio'], t['pvp_comparado'], t['tolerancia_pct'])
                results.append({
                    'referencia_id': t['referencia_id'], 'sku': t['sku'], 'tipo': t['tipo'],
                    'entidad_nombre': t['entidad_nombre'], 'link': t['link'],
                    'precio_detectado': res['precio'], 'fecha_hora': fecha_hora,
                    'estado': res['estado'], 'metodo': res['metodo'], 'detalle_error': res['detalle_error'],
                    'seller_id': res.get('seller_id'), 'official_store_id': res.get('official_store_id'),
                    'pvp_comparado': t['pvp_comparado'], 'diferencia_pct': diferencia_pct, 'cumple': cumple,
                })
                mon_ws.append_row([
                    t['entidad_nombre'], t['sku'], t['link'], res['precio'] or '',
                    fecha_hora, res['estado'], res['metodo'], res['detalle_error'],
                    res.get('seller_id') or '', res.get('official_store_id') or '',
                    t['referencia_id'], t['tipo'], t['entidad_nombre'],
                    t['pvp_comparado'] if t['pvp_comparado'] not in (None, '') else '',
                    diferencia_pct if diferencia_pct is not None else '',
                    cumple if cumple is not None else '',
                ])
        finally:
            if driver_holder['driver']:
                driver_holder['driver'].quit()
        _registrar_lecturas_monitor(ss, results, 'Monitor unificado')

        return {"status": "ok", "count": len(results), "results": results}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════
# INTELIGENCIA COMERCIAL — CRUD (Fase 3, backend)
# Helpers genéricos por-fila-por-ID, reutilizables para cualquier pestaña con
# columna ID (Entidades, Referencias_Mercado, y futuras tablas similares).
# No toca run_monitor, leer_precio_publicacion, init_distribucion, los
# bridges de Fase 1 ni el monitor unificado de Fase 2.
# ══════════════════════════════════════════════════════

REFERENCIA_TIPOS_VALIDOS = ['Distribuidor', 'Competencia', 'Cuenta Propia', 'Mayorista']


def _find_row_by_id(ws, id_col_name, id_value):
    """Busca una fila por valor exacto de columna id_col_name.
    Devuelve (row_index 1-based de la hoja, dict {header: valor}) o (None, None) si no existe."""
    headers = ws.row_values(1)
    if id_col_name not in headers:
        return None, None
    id_idx = headers.index(id_col_name)
    rows = ws.get_all_values()[1:]
    for i, row in enumerate(rows, start=2):
        val = row[id_idx] if len(row) > id_idx else ''
        if str(val).strip() == str(id_value).strip():
            record = {headers[j]: (row[j] if j < len(row) else '') for j in range(len(headers))}
            return i, record
    return None, None


def _update_row_fields(ws, row_index, headers, updates):
    """Escribe solo las columnas presentes en updates (dict header->valor) en la fila row_index."""
    for key, value in updates.items():
        if key not in headers:
            continue
        col = headers.index(key) + 1
        ws.update_cell(row_index, col, value)


def _delete_row(ws, row_index):
    ws.delete_rows(row_index)


def _append_row_from_dict(ws, headers, values_dict):
    """Arma una fila en el orden de headers a partir de un dict parcial y la agrega al final."""
    row = {h: '' for h in headers}
    for k, v in values_dict.items():
        if k in row:
            row[k] = v
    ws.append_row([row[h] for h in headers])


@app.post("/intel-comercial/entidades")
async def crear_entidad(request: Request):
    try:
        body = await request.json()
        nombre = str(body.get('Nombre', '')).strip()
        tipo = str(body.get('Tipo', '')).strip()
        if not nombre:
            raise HTTPException(status_code=400, detail="Nombre es obligatorio")
        if not tipo:
            raise HTTPException(status_code=400, detail="Tipo es obligatorio")

        ss = get_gs().open_by_key(SPREADSHEET_ID)
        ent_ws = ss.worksheet('Entidades')
        headers = ent_ws.row_values(1)
        id_idx = headers.index('Entidad_ID')
        existing_ids = [r[id_idx] for r in ent_ws.get_all_values()[1:] if len(r) > id_idx and r[id_idx]]
        seq = _next_seq_id(existing_ids, 'ENT') + 1
        entidad_id = f'ENT-{seq:06d}'

        _append_row_from_dict(ent_ws, headers, {
            'Entidad_ID': entidad_id, 'Nombre': nombre, 'Tipo': tipo,
            'Provincia': body.get('Provincia', ''), 'Localidad': body.get('Localidad', ''),
            'Estado': body.get('Estado', ''), 'Responsable': body.get('Responsable', ''),
            'Tolerancia_Default_Pct': body.get('Tolerancia_Default_Pct', ''),
            'Fecha_Alta': datetime.now().strftime('%d/%m/%Y'),
            'Observaciones': body.get('Observaciones', ''), 'Link_ML': body.get('Link_ML', ''),
            'Seller_ID': body.get('Seller_ID', ''),
        })
        return {"status": "ok", "entidad_id": entidad_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/intel-comercial/entidades/{entidad_id}")
async def editar_entidad(entidad_id: str, request: Request):
    try:
        body = await request.json()
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        ent_ws = ss.worksheet('Entidades')
        headers = ent_ws.row_values(1)
        row_index, record = _find_row_by_id(ent_ws, 'Entidad_ID', entidad_id)
        if row_index is None:
            raise HTTPException(status_code=404, detail=f"No existe Entidad_ID {entidad_id}")

        updates = {}
        for campo in ('Nombre', 'Tipo', 'Provincia', 'Localidad', 'Estado', 'Responsable',
                      'Tolerancia_Default_Pct', 'Fecha_Ultima_Revision', 'Observaciones', 'Link_ML'):
            if campo in body:
                updates[campo] = body[campo]

        if 'Nombre' in updates and not str(updates['Nombre']).strip():
            raise HTTPException(status_code=400, detail="Nombre no puede quedar vacío")
        if 'Tipo' in updates and not str(updates['Tipo']).strip():
            raise HTTPException(status_code=400, detail="Tipo no puede quedar vacío")

        _update_row_fields(ent_ws, row_index, headers, updates)
        return {"status": "ok", "entidad_id": entidad_id, "actualizado": list(updates.keys())}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/intel-comercial/referencias")
async def crear_referencia(request: Request):
    try:
        body = await request.json()
        sku = str(body.get('SKU', '')).strip()
        tipo = str(body.get('Tipo', '')).strip()
        entidad_id = str(body.get('Entidad_ID', '')).strip()
        link = str(body.get('Link_Publicacion', '')).strip()

        if not sku:
            raise HTTPException(status_code=400, detail="SKU es obligatorio")
        if tipo not in REFERENCIA_TIPOS_VALIDOS:
            raise HTTPException(status_code=400, detail=f"Tipo inválido: '{tipo}'. Valores permitidos: {', '.join(REFERENCIA_TIPOS_VALIDOS)}")
        if not link:
            raise HTTPException(status_code=400, detail="Link_Publicacion es obligatorio")
        if not entidad_id:
            raise HTTPException(status_code=400, detail="Entidad_ID es obligatorio")

        ss = get_gs().open_by_key(SPREADSHEET_ID)
        ent_ws = ss.worksheet('Entidades')
        _, entidad = _find_row_by_id(ent_ws, 'Entidad_ID', entidad_id)
        if entidad is None:
            raise HTTPException(status_code=400, detail=f"No existe Entidad_ID {entidad_id}")

        ref_ws = ss.worksheet('Referencias_Mercado')
        headers = ref_ws.row_values(1)
        id_idx = headers.index('Referencia_ID')
        existing_ids = [r[id_idx] for r in ref_ws.get_all_values()[1:] if len(r) > id_idx and r[id_idx]]
        seq = _next_seq_id(existing_ids, 'REF') + 1
        referencia_id = f'REF-{seq:06d}'

        _append_row_from_dict(ref_ws, headers, {
            'Referencia_ID': referencia_id, 'SKU': sku, 'Tipo': tipo,
            'Entidad_ID': entidad_id, 'Entidad_Nombre': entidad.get('Nombre', ''),
            'Link_Publicacion': link,
            'PVP_Oficial': body.get('PVP_Oficial', ''), 'PVP_Override': body.get('PVP_Override', ''),
            'Tolerancia_Pct': body.get('Tolerancia_Pct', ''), 'Activo': body.get('Activo', ''),
            'Seller_ID_Esperado': body.get('Seller_ID_Esperado', ''),
            'Fecha_Alta': datetime.now().strftime('%d/%m/%Y'),
            'Origen': body.get('Origen', 'Manual'), 'Observaciones': body.get('Observaciones', ''),
        })
        return {"status": "ok", "referencia_id": referencia_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/intel-comercial/referencias/{referencia_id}")
async def editar_referencia(referencia_id: str, request: Request):
    try:
        body = await request.json()
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        ref_ws = ss.worksheet('Referencias_Mercado')
        headers = ref_ws.row_values(1)
        row_index, record = _find_row_by_id(ref_ws, 'Referencia_ID', referencia_id)
        if row_index is None:
            raise HTTPException(status_code=404, detail=f"No existe Referencia_ID {referencia_id}")

        updates = {}
        for campo in ('SKU', 'Tipo', 'Entidad_ID', 'Link_Publicacion', 'PVP_Oficial', 'PVP_Override',
                      'Tolerancia_Pct', 'Activo', 'Seller_ID_Esperado', 'Observaciones'):
            if campo in body:
                updates[campo] = body[campo]

        if 'SKU' in updates and not str(updates['SKU']).strip():
            raise HTTPException(status_code=400, detail="SKU no puede quedar vacío")
        if 'Tipo' in updates and str(updates['Tipo']).strip() not in REFERENCIA_TIPOS_VALIDOS:
            raise HTTPException(status_code=400, detail=f"Tipo inválido: '{updates['Tipo']}'. Valores permitidos: {', '.join(REFERENCIA_TIPOS_VALIDOS)}")
        if 'Link_Publicacion' in updates and not str(updates['Link_Publicacion']).strip():
            raise HTTPException(status_code=400, detail="Link_Publicacion no puede quedar vacío")

        if 'Entidad_ID' in updates:
            nuevo_entidad_id = str(updates['Entidad_ID']).strip()
            ent_ws = ss.worksheet('Entidades')
            _, entidad = _find_row_by_id(ent_ws, 'Entidad_ID', nuevo_entidad_id)
            if entidad is None:
                raise HTTPException(status_code=400, detail=f"No existe Entidad_ID {nuevo_entidad_id}")
            updates['Entidad_Nombre'] = entidad.get('Nombre', '')

        _update_row_fields(ref_ws, row_index, headers, updates)
        return {"status": "ok", "referencia_id": referencia_id, "actualizado": list(updates.keys())}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/intel-comercial/referencias/{referencia_id}")
def eliminar_referencia(referencia_id: str):
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        ref_ws = ss.worksheet('Referencias_Mercado')
        row_index, record = _find_row_by_id(ref_ws, 'Referencia_ID', referencia_id)
        if row_index is None:
            raise HTTPException(status_code=404, detail=f"No existe Referencia_ID {referencia_id}")
        _delete_row(ref_ws, row_index)
        return {"status": "ok", "referencia_id": referencia_id, "eliminado": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════
# INTELIGENCIA COMERCIAL — "Mix" (Fase 5): carga masiva de links.
# Por cada {sku, link}: resuelve/crea la Entidad por Seller_ID (no por nombre),
# bloquea duplicados por (SKU, id de publicación normalizado) y no por URL cruda
# (la URL de ML trae params de tracking que cambian en cada copia), y dispara el
# mismo scraper (API primero, Selenium de fallback) que ya usa el monitor unificado.
# No calcula rentabilidad acá — el frontend ya tiene compMargenAt()+S.pmData.
# ══════════════════════════════════════════════════════

@app.post("/intel-comercial/mix/cargar")
async def mix_cargar(request: Request):
    try:
        body = await request.json()
        items = body.get('items', [])
        if not isinstance(items, list) or not items:
            raise HTTPException(status_code=400, detail="items debe ser una lista no vacía de {sku, link}")

        ss = get_gs().open_by_key(SPREADSHEET_ID)
        ent_ws = ss.worksheet('Entidades')
        ref_ws = ss.worksheet('Referencias_Mercado')
        ent_headers = ent_ws.row_values(1)
        ref_headers = ref_ws.row_values(1)

        ent_id_idx = ent_headers.index('Entidad_ID')
        ent_seq = _next_seq_id(
            [r[ent_id_idx] for r in ent_ws.get_all_values()[1:] if len(r) > ent_id_idx and r[ent_id_idx]], 'ENT')

        ref_id_idx = ref_headers.index('Referencia_ID')
        ref_rows = ref_ws.get_all_values()[1:]
        ref_seq = _next_seq_id(
            [r[ref_id_idx] for r in ref_rows if len(r) > ref_id_idx and r[ref_id_idx]], 'REF')

        sku_idx = ref_headers.index('SKU')
        link_idx = ref_headers.index('Link_Publicacion')
        existentes = set()
        for r in ref_rows:
            sku_v = (r[sku_idx].strip().lower() if len(r) > sku_idx else '')
            link_v = (r[link_idx] if len(r) > link_idx else '')
            ids_v = _monitor_extract_ids(link_v)
            pub_key = ids_v.get('product_id') or ids_v.get('item_id')
            if sku_v and pub_key:
                existentes.add((sku_v, str(pub_key)))

        driver_holder = {'driver': None}
        resultados = []
        try:
            for it in items:
                sku = str(it.get('sku', '')).strip()
                link = str(it.get('link', '')).strip()
                if not sku or not link:
                    resultados.append({'sku': sku, 'link': link, 'estado': 'Error',
                                        'detalle': 'SKU y Link son obligatorios'})
                    continue

                ids = _monitor_extract_ids(link)
                pub_key = ids.get('product_id') or ids.get('item_id')
                if not pub_key:
                    resultados.append({'sku': sku, 'link': link, 'estado': 'Error',
                                        'detalle': 'Link no reconocido (sin product_id ni item_id)'})
                    continue

                dup_key = (sku.lower(), str(pub_key))
                if dup_key in existentes:
                    resultados.append({'sku': sku, 'link': link, 'estado': 'Duplicado',
                                        'detalle': 'Ya existe una referencia con ese SKU y esa publicación'})
                    continue

                res = leer_precio_publicacion(link, driver_holder)

                entidad_id, entidad_nombre = '', ''
                seller_id = res.get('seller_id')
                if seller_id:
                    _, entidad_existente = _find_row_by_id(ent_ws, 'Seller_ID', str(seller_id))
                    if entidad_existente:
                        entidad_id = entidad_existente.get('Entidad_ID', '')
                        entidad_nombre = entidad_existente.get('Nombre', '')
                    else:
                        ent_seq += 1
                        entidad_id = f'ENT-{ent_seq:06d}'
                        entidad_nombre = fetch_seller(seller_id) or f'Vendedor {seller_id}'
                        _append_row_from_dict(ent_ws, ent_headers, {
                            'Entidad_ID': entidad_id, 'Nombre': entidad_nombre, 'Tipo': 'Competencia',
                            'Fecha_Alta': datetime.now().strftime('%d/%m/%Y'), 'Seller_ID': str(seller_id),
                        })

                ref_seq += 1
                referencia_id = f'REF-{ref_seq:06d}'
                _append_row_from_dict(ref_ws, ref_headers, {
                    'Referencia_ID': referencia_id, 'SKU': sku, 'Tipo': 'Competencia',
                    'Entidad_ID': entidad_id, 'Entidad_Nombre': entidad_nombre,
                    'Link_Publicacion': link, 'Seller_ID_Esperado': str(seller_id) if seller_id else '',
                    'Fecha_Alta': datetime.now().strftime('%d/%m/%Y'), 'Origen': 'Mix',
                })
                existentes.add(dup_key)

                resultados.append({
                    'sku': sku, 'link': link, 'estado': res.get('estado', 'Error'),
                    'precio_detectado': res.get('precio'), 'metodo': res.get('metodo', ''),
                    'entidad_id': entidad_id, 'entidad_nombre': entidad_nombre,
                    'referencia_id': referencia_id, 'detalle': res.get('detalle_error', ''),
                })
        finally:
            if driver_holder['driver'] is not None:
                try:
                    driver_holder['driver'].quit()
                except Exception:
                    pass

        return {"status": "ok", "resultados": resultados}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ══════════════════════════════════════════════════════
# COMPETENCIA — migración de la Etapa 1 (a los históricos/links unificados)
# Una sola vez. Dry-run (default) o real; la real exige el plan_hash del informe aprobado
# y corre en un hilo (el worker es único, no se bloquea el resto). Ver competencia_migracion.py.
# Protegido SIEMPRE con X-ERP-Key, incluso si ERP_API_KEY no está definida (aquí falla cerrado,
# a diferencia del modo permisivo del middleware).
# ══════════════════════════════════════════════════════

import threading
_migracion_lock = threading.Lock()


def _exigir_clave_estricta(request: Request):
    esperada = os.environ.get("ERP_API_KEY", "").strip()
    if not esperada:
        raise HTTPException(status_code=503, detail="ERP_API_KEY no está definida en el servidor: "
                                                    "la migración no corre sin clave.")
    from erp_auth import HEADER_CLAVE, clave_valida
    if not clave_valida(esperada, request.headers.get(HEADER_CLAVE)):
        raise HTTPException(status_code=401, detail="X-ERP-Key inválida o ausente")


def _migracion_competencia_job(job_id, ejecutar_real, plan_hash):
    import competencia_migracion
    log = job_status[job_id]["log"]
    try:
        ss = get_gs().open_by_key(SPREADSHEET_ID)
        res = competencia_migracion.correr(ss, plan_hash, ejecutar_real, log=log.append, archivo_local=False)
        job_status[job_id] = {"status": "done", "log": log, "resultado": res, "finished": datetime.now().isoformat()}
    except Exception as e:
        job_status[job_id] = {"status": "error", "message": str(e), "log": log}
    finally:
        _migracion_lock.release()


# ── Análisis de Competencia (Etapa 3): datos para la pantalla unificada. Solo lectura, con caché; protegido por X-ERP-Key (erp_auth).
def _analisis_leer_filas():
    import competencia_db as cdb
    import competencia_migracion as cm
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    titulos = {ws.title for ws in ss.worksheets()}
    v = lambda n: cm._valores(ss, n, titulos)  # noqa: E731
    # Tiendas_Estado puede tener decenas de miles de filas: no se baja entera, solo se cuenta (una columna) para avisar si crece de más.
    estado_filas = max(len(ss.worksheet("Tiendas_Estado").col_values(1)) - 1, 0) if "Tiendas_Estado" in titulos else 0
    return {"refs": v("Referencias_Mercado"), "hist": v(cdb.HISTORIAL_SHEET), "eventos": v("Eventos_Competencia"),
            "conteo": v("Tiendas_Conteo"), "categorias": v("Categoria_Competidores"), "estado_filas": estado_filas}


_analisis_cache = None


@app.get("/competencia/analisis")
async def competencia_analisis(dias: int = 30, refrescar: bool = False):
    """Datos de la pantalla Análisis de Competencia: por referencia (SKU x competidor) último precio, anterior, desde cuándo rige, precio ganador y
    serie de `dias` días; eventos; conteo de tiendas; mapa de categorías. Caché 10 min (`refrescar=true` relee, máx. 1 cada 30 s)."""
    global _analisis_cache
    import competencia_analisis
    if _analisis_cache is None:
        _analisis_cache = competencia_analisis.CacheAnalisis(_analisis_leer_filas)
    try:
        return await run_in_threadpool(_analisis_cache.obtener, dias, refrescar)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo leer el Sheet de competencia: {e}")


@app.get("/competencia/publicaciones-propias")
async def competencia_publicaciones_propias(sku: str):
    """NUESTRAS publicaciones de ML (cuentas IT y MT) de un SKU: para actuar (oferta / precio) desde la pantalla de competencia. Solo lectura; X-ERP-Key (erp_auth)."""
    import competencia_publicaciones
    try:
        return await run_in_threadpool(competencia_publicaciones.publicaciones_por_sku, sku)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


_ECOM_PRECIO_ML = {"a": None}


def _ecom_para_precio_ml():
    """Adaptador de Ecom (el de Full) para ver packs y combos; si no se puede armar, None y la lista queda como antes."""
    try:
        if _ECOM_PRECIO_ML["a"] is None:
            from ml_full import EcomFullAdapter
            from rentabilidad.ingesta_ecom_api import EcomApiClient
            _ECOM_PRECIO_ML["a"] = EcomFullAdapter(EcomApiClient())
        return _ECOM_PRECIO_ML["a"]
    except Exception:  # noqa: BLE001
        return None


@app.get("/competencia/precio-ml")
async def competencia_precio_ml(sku: str, refrescar: bool = False):
    """Precio REAL (con la oferta aplicada) de NUESTRAS publicaciones de ML de un SKU, por cuenta. Solo lectura; X-ERP-Key; caché de 5 min por SKU."""
    import competencia_publicaciones
    try:
        return await run_in_threadpool(lambda: competencia_publicaciones.precio_real_cacheado(sku, refrescar, ecom=_ecom_para_precio_ml()))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.post("/competencia/migracion/run")
async def competencia_migracion_run(request: Request):
    """Body: {"ejecutar": false|true, "plan_hash": "<hash del dry-run aprobado>"}. Sin `ejecutar` = dry-run."""
    _exigir_clave_estricta(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    ejecutar_real = bool(body.get("ejecutar", False))
    plan_hash = str(body.get("plan_hash", "")).strip()
    if ejecutar_real and not plan_hash:
        raise HTTPException(status_code=400, detail="ejecutar=true requiere plan_hash")
    if not _migracion_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una migración/dry-run en curso")
    job_id = f"migcomp_{int(time.time())}"
    job_status[job_id] = {"status": "running", "log": [], "started": datetime.now().isoformat(),
                          "modo": "ejecutar" if ejecutar_real else "dry-run"}
    threading.Thread(target=_migracion_competencia_job, args=(job_id, ejecutar_real, plan_hash), daemon=True).start()
    return {"job_id": job_id, "status": "started", "modo": job_status[job_id]["modo"]}


@app.get("/competencia/migracion/status/{job_id}")
def competencia_migracion_status(job_id: str, request: Request):
    _exigir_clave_estricta(request)
    return job_status.get(job_id, {"status": "not_found"})


# ── Cambios masivos y reversibles sobre Referencias_Mercado (Etapa 2): desactivar las referencias de una entidad
# (Global Electronics: somos nosotros). Dry-run por defecto; la real exige la cantidad esperada. Misma clave estricta.

def _desactivar_entidad_sync(entidad, ejecutar, esperado):
    import competencia_referencias
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return competencia_referencias.desactivar_entidad(ss, entidad, ejecutar, esperado, operador="endpoint")


def _revertir_lote_sync(lote, ejecutar):
    import competencia_referencias
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return competencia_referencias.revertir_lote(ss, lote, ejecutar)


async def _cambio_referencias(request: Request, fn):
    _exigir_clave_estricta(request)
    if not _migracion_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Hay una migración/cambio masivo en curso")
    try:
        return await run_in_threadpool(fn)
    except Exception as e:
        if e.__class__.__name__ == "CambioError":
            raise HTTPException(status_code=400, detail=str(e))
        raise
    finally:
        _migracion_lock.release()


@app.post("/competencia/referencias/desactivar-entidad")
async def competencia_desactivar_entidad(request: Request):
    """Body: {"entidad": "GLOBAL ELECTRONICS GROUP", "ejecutar": false, "esperado": 1927}. Sin `ejecutar` = dry-run."""
    body = await request.json()
    entidad = str(body.get("entidad", "")).strip()
    ejecutar = bool(body.get("ejecutar", False))
    esperado = body.get("esperado")
    if ejecutar and esperado is None:
        raise HTTPException(status_code=400, detail="ejecutar=true requiere `esperado` (la cantidad que mostró el dry-run)")
    return await _cambio_referencias(request, lambda: _desactivar_entidad_sync(entidad, ejecutar, esperado))


def _borrar_lecturas_sync(entidad, ejecutar, esperado):
    import competencia_referencias
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return competencia_referencias.borrar_lecturas_entidad(ss, entidad, ejecutar, esperado, operador="endpoint")


def _borrar_respaldo_sync(nombre, ejecutar, confirmar):
    import competencia_referencias
    ss = get_gs().open_by_key(SPREADSHEET_ID)
    return competencia_referencias.borrar_pestana_respaldo(ss, nombre, ejecutar, confirmar, operador="endpoint")


@app.post("/competencia/historial/borrar-lecturas-entidad")
async def competencia_borrar_lecturas_entidad(request: Request):
    """Body: {"entidad": "GLOBAL ELECTRONICS GROUP", "ejecutar": false, "esperado": 7073}. IRREVERSIBLE: dry-run primero;
    no correrlo mientras el scraper está escribiendo."""
    body = await request.json()
    entidad, ejecutar, esperado = str(body.get("entidad", "")).strip(), bool(body.get("ejecutar", False)), body.get("esperado")
    if ejecutar and esperado is None:
        raise HTTPException(status_code=400, detail="ejecutar=true requiere `esperado` (la cantidad que mostró el dry-run)")
    return await _cambio_referencias(request, lambda: _borrar_lecturas_sync(entidad, ejecutar, esperado))


@app.post("/competencia/pestanas/borrar-respaldo")
async def competencia_borrar_respaldo(request: Request):
    """Body: {"nombre": "Respaldo_Hist_Competidores_20261005", "ejecutar": false, "confirmar": "<mismo nombre>"}. Solo borra
    pestañas con ese patrón de nombre."""
    body = await request.json()
    nombre, ejecutar, confirmar = str(body.get("nombre", "")).strip(), bool(body.get("ejecutar", False)), body.get("confirmar")
    if ejecutar and not confirmar:
        raise HTTPException(status_code=400, detail="ejecutar=true requiere `confirmar` con el nombre exacto de la pestaña")
    return await _cambio_referencias(request, lambda: _borrar_respaldo_sync(nombre, ejecutar, confirmar))


@app.post("/competencia/referencias/revertir-lote")
async def competencia_revertir_lote(request: Request):
    """Body: {"lote": "LOTE-...", "ejecutar": false}. Deshace un cambio masivo registrado en Cambios_Referencias."""
    body = await request.json()
    lote, ejecutar = str(body.get("lote", "")).strip(), bool(body.get("ejecutar", False))
    if not lote:
        raise HTTPException(status_code=400, detail="Falta `lote`")
    return await _cambio_referencias(request, lambda: _revertir_lote_sync(lote, ejecutar))

# ══════════════════════════════════════════════════════
# ML OFERTAS — dashboard de ofertas/promos activas (docs/business/
# COMERCIAL/canales/mercadolibre/REQ_MODULO_OFERTAS_ML.md). Fases 1 y 2
# (lectura + alertas) más Fase 3 (activar/sacar UNA oferta puntual,
# habilitada 2026-08-27 -- ver 00_LEEME.md §5 "Excepción — módulo de
# Ofertas ML"). Job propio en ml_ofertas.py para lectura, no comparte
# job_status con el resto; las acciones de escritura son síncronas
# (una publicación por vez, a propósito -- no hay endpoint masivo acá).
# ══════════════════════════════════════════════════════

@app.post("/ml-ofertas/run")
async def ml_ofertas_run(background_tasks: BackgroundTasks, incluir_propias: bool = False):
    tc = float(tc_bna_requerido())
    if incluir_propias:
        # La lectura completa se guarda para todos (foto de «Precios y ofertas ML») y no se repite si ya hay una corriendo.
        return ml_ofertas_foto.lanzar(background_tasks.add_task, tc, "manual")
    job_id = f"mlofertas_{int(time.time())}"
    background_tasks.add_task(ml_ofertas.iniciar_job, job_id, None, incluir_propias, tc)
    return {"job_id": job_id, "status": "started"}

@app.post("/ml-ofertas/foto/actualizar")
async def ml_ofertas_foto_actualizar(background_tasks: BackgroundTasks):
    """«Actualizar ahora»: la lectura completa de las ofertas, guardada para todos. Solo lectura; una sola a la vez."""
    return ml_ofertas_foto.lanzar(background_tasks.add_task, float(tc_bna_requerido()), "manual")

@app.get("/ml-ofertas/status/{job_id}")
async def ml_ofertas_status(job_id: str):
    return ml_ofertas.estado_job(job_id) or {"status": "not_found"}

@app.post("/ml-ofertas/relampago/run")
async def ml_ofertas_relampago_run(background_tasks: BackgroundTasks, cuenta: str):
    """MLA que ML ofrece para ofertas relámpago (solo lectura): por cada campaña relámpago pendiente o en curso, sus candidatos con precio sugerido, stock pedido y datos de la publicación."""
    _cuenta_valida(cuenta)
    job_id = f"mlrelampago_{int(time.time() * 1000)}"
    background_tasks.add_task(ml_ofertas.iniciar_job_relampago, job_id, cuenta)
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-ofertas/relampago/status/{job_id}")
async def ml_ofertas_relampago_status(job_id: str):
    return ml_ofertas.estado_job(job_id) or {"status": "not_found"}

@app.post("/ml-ofertas/alertas/run")
async def ml_ofertas_alertas_run(
    background_tasks: BackgroundTasks, cuenta: str, item_ids_con_oferta: str,
    dias_ventas: int = 30, min_ventas: int = 5,
):
    """`item_ids_con_oferta` viaja como string separado por comas (el
    dashboard ya tiene esa lista en memoria tras `/ml-ofertas/run`, así
    evitamos volver a pedirla acá)."""
    job_id = f"mlofertasalertas_{int(time.time())}"
    ids = [i for i in item_ids_con_oferta.split(",") if i]
    background_tasks.add_task(ml_ofertas.iniciar_job_alertas, job_id, cuenta, ids, dias_ventas, min_ventas)
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-ofertas/alertas/status/{job_id}")
async def ml_ofertas_alertas_status(job_id: str):
    return ml_ofertas.estado_job(job_id) or {"status": "not_found"}

@app.post("/ml-full/candidatos/run")
async def ml_full_candidatos_run(background_tasks: BackgroundTasks, cuenta: str, dias_ventas: int = 30, min_ventas: int = 5):
    """Candidatos a Full (solo lectura): publicaciones activas que no son de Full y vendieron al menos `min_ventas` en `dias_ventas`."""
    _cuenta_valida(cuenta)
    job_id = f"mlfullcand_{int(time.time() * 1000)}"
    background_tasks.add_task(ml_full_candidatos.iniciar_job, job_id, cuenta, dias_ventas, min_ventas)
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-full/candidatos/status/{job_id}")
async def ml_full_candidatos_status(job_id: str):
    return ml_full_candidatos.estado_job(job_id) or {"status": "not_found"}

@app.post("/ml-posventa/run")
async def ml_posventa_run(background_tasks: BackgroundTasks, cuenta: str, desde: str, hasta: str):
    """Posventa ML (solo lectura): ventas, canceladas, reclamos/mediaciones/devoluciones y reputación de la cuenta, en el rango [desde, hasta] (YYYY-MM-DD)."""
    _cuenta_valida(cuenta)
    try:
        d, h = date.fromisoformat(desde), date.fromisoformat(hasta)
    except ValueError:
        raise HTTPException(status_code=422, detail="Fechas inválidas (usar AAAA-MM-DD).")
    if h < d or (h - d).days > 190:
        raise HTTPException(status_code=422, detail="Rango inválido (hasta ≥ desde, máximo ~6 meses).")
    job_id = f"mlposventa_{int(time.time() * 1000)}"
    background_tasks.add_task(ml_posventa.iniciar_job, job_id, cuenta, desde, hasta)
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-posventa/status/{job_id}")
async def ml_posventa_status(job_id: str):
    return ml_posventa.estado_job(job_id) or {"status": "not_found"}

@app.post("/ml-respuestas/run")
async def ml_respuestas_run(background_tasks: BackgroundTasks, cuenta: str, desde: str, hasta: str, mensajes: bool = True, desde2: str | None = None, hasta2: str | None = None):
    """Métricas de respuesta ML (solo lectura): preguntas y mensajes de posventa por mes (tiempos y % respondidas)."""
    _cuenta_valida(cuenta)
    try:
        d, h = date.fromisoformat(desde), date.fromisoformat(hasta)
        if bool(desde2) != bool(hasta2):
            raise ValueError
        if desde2:
            date.fromisoformat(desde2), date.fromisoformat(hasta2)
    except ValueError:
        raise HTTPException(status_code=422, detail="Fechas inválidas (usar AAAA-MM-DD; el período 2 necesita desde y hasta).")
    if h < d or (h - d).days > 400:
        raise HTTPException(status_code=422, detail="Rango inválido (hasta ≥ desde, máximo ~13 meses).")
    job_id = f"mlrespuestas_{int(time.time() * 1000)}"
    background_tasks.add_task(ml_respuestas.iniciar_job, job_id, cuenta, desde, hasta, mensajes, desde2, hasta2)
    return {"job_id": job_id, "status": "started"}

@app.get("/ml-respuestas/foto")
async def ml_respuestas_foto(cuenta: str, desde: str, hasta: str, mensajes: bool = True, desde2: str | None = None, hasta2: str | None = None):
    """Foto guardada de ese período (no lee ML). `existe: false` si todavía no se corrió."""
    _cuenta_valida(cuenta)
    return ml_respuestas.leer_foto(cuenta, desde, hasta, mensajes, desde2, hasta2)

@app.get("/ml-respuestas/fotos")
async def ml_respuestas_fotos(cuenta: str):
    _cuenta_valida(cuenta)
    return {"fotos": ml_respuestas.listar_fotos(cuenta)}

@app.get("/ml-respuestas/status/{job_id}")
async def ml_respuestas_status(job_id: str):
    return ml_respuestas.estado_job(job_id) or {"status": "not_found"}

@app.post("/ml-ofertas/costos-envio/run")
async def ml_ofertas_costos_envio_run(background_tasks: BackgroundTasks, dias: int = 60):
    """Congela `shipping_id` de la venta más reciente de cada publicación
    (ambas cuentas) -- pedido de Maxx 2026-09-01: correrlo cada tanto,
    no en vivo por ítem. El costo real de envío en sí se resuelve recién
    por ítem puntual (`resolver_item_para_gestion`), no acá."""
    import ml_envios
    return ml_envios.lanzar_manual(lambda jid, reg: ml_ofertas._jobs.__setitem__(jid, reg))   # misma tarea que la diaria (incremental, guardada en la base); `dias` ya no hace falta: la ventana es de 60

@app.get("/ml-envios/estado")
async def ml_envios_estado():
    """Estado de la tarea diaria de envíos reales (solo lectura, no pide nada a ML): última actualización, publicaciones con envío real / sin dato por motivo, aviso rojo si falló o tiene más de 48 h."""
    import ml_envios
    return await run_in_threadpool(ml_envios.estado)

@app.get("/ml-ofertas/costos-envio/status/{job_id}")
async def ml_ofertas_costos_envio_status(job_id: str):
    return ml_ofertas.estado_job(job_id) or {"status": "not_found"}

# ── Fase 3 — escritura (activar/sacar UNA oferta, UNA publicación por
# vez). Historial en la pestaña "Historial Ofertas ML" del mismo Sheet que
# usa el resto del ERP (SPREADSHEET_ID) -- mismo patrón que "Historial
# Competidores" más arriba: se crea sola la primera vez que hace falta. ──

HIST_OFERTAS_SHEET_NAME = "Historial Ofertas ML"
HIST_OFERTAS_HEADERS = ["Fecha", "Cuenta", "Item ID", "SKU", "Accion", "Tipo/Promocion",
                         "Precio Anterior", "Precio Nuevo", "Margen % Resultante", "Bajo Umbral", "Operador", "Hora", "Origen"]

_ORIGEN_PONER_PRECIO = "Precios y ofertas ML"


def _hora_argentina() -> str:
    return datetime.now(timezone(timedelta(hours=-3))).strftime("%H:%M:%S")


def _registrar_historial_oferta(fila: dict):
    fila = {"Hora": _hora_argentina(), **fila}       # el registro lleva fecha Y hora (quién y cuándo)
    gs = get_gs()
    ss = gs.open_by_key(SPREADSHEET_ID)
    try:
        ws = ss.worksheet(HIST_OFERTAS_SHEET_NAME)
    except Exception:
        ws = ss.add_worksheet(title=HIST_OFERTAS_SHEET_NAME, rows=20000, cols=len(HIST_OFERTAS_HEADERS))
        ws.append_row(HIST_OFERTAS_HEADERS)
    ws.append_row([fila.get(h, "") for h in HIST_OFERTAS_HEADERS])

# Los 4 endpoints de acá abajo hacen red/SQL bloqueante de verdad (ML +
# Táctica, esta última por el túnel Tailscale de `entrypoint.sh`, ya de por
# sí más lento/frágil que una conexión directa). Uvicorn corre un solo
# worker (ver `entrypoint.sh`) -- si el código bloqueante corre directo
# adentro de un `async def`, congela el event loop ENTERO mientras dura,
# así que ningún otro pedido concurrente se atiende (ni el polling de
# `/ml-ofertas/status/{id}` de un job en curso, ni otro click del usuario).
# Confirmado en producción 2026-08-27: mientras corría el escaneo de
# ofertas propias, un buscador puntual tiró "Failed to fetch" -- exactamente
# el síntoma de esto. `run_in_threadpool` saca el trabajo bloqueante del
# hilo del event loop.

def _promociones_item_sync(item_id: str, cuenta: str) -> dict:
    ml = ml_ofertas.MLOfertasClient()
    return {"promociones": ml_ofertas.listar_promociones_item(ml, cuenta, item_id)}

@app.get("/ml-ofertas/item/{item_id}/promociones")
async def ml_ofertas_item_promociones(item_id: str, cuenta: str):
    return await run_in_threadpool(_promociones_item_sync, item_id, cuenta)

def _costo_envio_item_sync(item_id: str, cuenta: str) -> dict:
    """Liviano a propósito -- solo resuelve UN ítem contra la cache que
    `iniciar_job_costos_envio` congeló (un dict-lookup + a lo sumo UNA
    llamada a /shipments/{id}), nunca el catálogo entero. Se llama en
    paralelo con /promociones cada vez que se abre el panel de gestión
    (misma cuenta/MLA que ya se está pidiendo ahí), tanto desde la tabla
    principal como desde el buscador puntual -- por eso vive aparte y no
    adentro de `_armar_fila`/`ofertas_activas` (eso sí es masivo, cientos
    de ítems por corrida, y encarecería esa corrida sin necesidad)."""
    ml = ml_ofertas.MLOfertasClient()
    return {"costo_envio_real": ml_ofertas.costo_envio_real_item(ml, item_id, cuenta)}

def _costos_envio_lote_sync(items: list[dict]) -> dict:
    """Envío real de la ÚLTIMA VENTA de cada publicación pedida (solo lectura), para sumarlo al precio del PM en las ofertas de $33.000 o más. Sale de la base (tarea diaria «Envíos reales»,
    `ml_envios`). Mismo criterio que Campañas ML (`_campanas_envios_reales`). `estado.motivos` separa por qué no hay dato."""
    from concurrent.futures import ThreadPoolExecutor
    import ml_envios
    pedidos = [(str(i.get("item_id") or ""), i.get("cuenta")) for i in items if i.get("item_id")]
    est = {"requeridos": len(pedidos), "resueltos": 0, "sin_venta": 0, "barrido_hecho": bool(ml_ofertas._ultima_venta_cache) or ml_envios.hay_datos()}
    if not pedidos or not est["barrido_hecho"]:
        return {"costos": {}, "estado": est}
    ml = ml_ofertas.MLOfertasClient()

    def una(p):
        item, cuenta = p
        e = ml_ofertas._ultima_venta_cache.get(item) or ml_envios.buscar(item)
        if not e:
            return item, None
        try:
            r = ml_ofertas.costo_envio_real_item(ml, item, cuenta or e.get("cuenta") or "IT", ml_ofertas._costo_por_envio)
        except Exception:  # noqa: BLE001  (una que falla no tira el resto: queda sin referencia)
            return item, None
        return item, ({"cost_type": r["cost_type"], "costo_envio_real": r["costo_envio_real"], "fecha_venta": r.get("fecha_venta")} if r else None)
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = dict(ex.map(una, pedidos))
    costos = {k: v for k, v in res.items() if v is not None}
    est["resueltos"], est["sin_venta"] = len(costos), len(pedidos) - len(costos)
    est["motivos"] = _motivos_sin_envio([k for k, v in res.items() if v is None])
    return {"costos": costos, "estado": est}

@app.post("/ml-ofertas/costos-envio/lote")
async def ml_ofertas_costos_envio_lote(request: Request):
    """Body: {"items": [{"item_id": "MLA…", "cuenta": "IT"}]} (hasta 1.000). Devuelve {"costos": {item_id: {cost_type, costo_envio_real, fecha_venta}}, "estado": {...}}."""
    cuerpo = await request.json()
    items = cuerpo.get("items") or []
    if not isinstance(items, list) or len(items) > 1000:
        raise HTTPException(status_code=422, detail="items: lista de hasta 1000 publicaciones.")
    return await run_in_threadpool(_costos_envio_lote_sync, items)

@app.get("/ml-ofertas/item/{item_id}/costo-envio")
async def ml_ofertas_item_costo_envio(item_id: str, cuenta: str):
    return await run_in_threadpool(_costo_envio_item_sync, item_id, cuenta)

def _buscar_item_sync(item_id: str, cuenta: str) -> dict:
    """Buscador puntual -- para activar una oferta en un MLA que hoy NO
    tiene nada activo (no aparece en el escaneo de campañas de /ml-ofertas/
    run, que por diseño solo trae publicaciones que ya tienen algo)."""
    ml = ml_ofertas.MLOfertasClient()
    tc = tc_bna_requerido()
    _ecom = {}

    def _adaptador():
        if "a" not in _ecom:
            from rentabilidad.ingesta_ecom_api import EcomApiClient
            _ecom["a"] = ml_full.EcomFullAdapter(EcomApiClient())
        return _ecom["a"]
    try:
        r = ml_ofertas.resolver_item_para_gestion(ml, *costos_ecom.proveedores_de_costo_e_iva(), item_id, cuenta, tc,
                                                  vinculacion_fn=lambda iid: _adaptador().factor_pack(iid),      # lo que Ecom tiene vinculado a ese MLA
                                                  variantes_vivo_fn=lambda sku: _adaptador().variantes_con_costo(sku))   # variantes del madre leídas de Ecom en el momento
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo consultar Mercado Libre: {e}")
    if not r.get("encontrado"):
        raise HTTPException(status_code=404, detail="Publicación no encontrada en esa cuenta")
    r.pop("encontrado")
    r["costo_sin_iva"] = float(r["costo_sin_iva"]) if r["costo_sin_iva"] is not None else None
    r["iva_factor"] = float(r["iva_factor"]) if r["iva_factor"] is not None else None
    r["tc"] = float(r["tc"])
    r["variantes_madre"] = [{"sku": v["sku"], "costo_usd": float(v["costo_usd"]) if v["costo_usd"] is not None else None} for v in r.get("variantes_madre") or []]
    return r

@app.get("/ml-ofertas/item/{item_id}/buscar")
async def ml_ofertas_item_buscar(item_id: str, cuenta: str):
    return await run_in_threadpool(_buscar_item_sync, item_id, cuenta)

def _activar_item_sync(item_id: str, cuenta: str, precio: Decimal, precio_tachado: Decimal) -> dict:
    ml = ml_ofertas.MLOfertasEscritura()
    return ml.activar_oferta_propia(item_id, cuenta, precio, precio_tachado)

@app.post("/ml-ofertas/item/{item_id}/activar")
async def ml_ofertas_item_activar(item_id: str, request: Request, background_tasks: BackgroundTasks):
    """El registro en "Historial Ofertas ML" va por `background_tasks`, NO
    antes de responder -- confirmado en real (2026-08-27) que la primera
    escritura en una pestaña nueva del Sheet (crearla + header + fila) son
    varias llamadas seguidas a la API de Sheets, lentas la primera vez, y
    empujaban la respuesta más allá del timeout del navegador/Railway: la
    oferta SÍ se sacaba en ML pero el frontend recibía "Failed to fetch"
    igual, sin saber que había funcionado."""
    body = await request.json()
    cuenta = body["cuenta"]
    precio = Decimal(str(body["precio"]))
    precio_tachado = Decimal(str(body["precio_tachado"]))
    r = await run_in_threadpool(_activar_item_sync, item_id, cuenta, precio, precio_tachado)
    if r.get("ok"):
        background_tasks.add_task(_registrar_historial_oferta, {
            "Fecha": date.today().isoformat(), "Cuenta": cuenta, "Item ID": item_id, "SKU": body.get("sku", ""),
            "Accion": "Activar", "Tipo/Promocion": "PRICE_DISCOUNT",
            "Precio Anterior": body.get("precio_anterior", ""), "Precio Nuevo": f"{precio} (tachado {precio_tachado})",
            "Margen % Resultante": body.get("margen_pct", ""), "Bajo Umbral": "Sí" if body.get("bajo_umbral") else "No",
            "Operador": body.get("operador", ""),
        })
    return r

def _sacar_item_sync(item_id: str, cuenta: str, promotion_type: str, promotion_id: str | None) -> dict:
    ml = ml_ofertas.MLOfertasEscritura()
    return ml.sacar_de_promocion(item_id, cuenta, promotion_type, promotion_id)

@app.post("/ml-ofertas/item/{item_id}/sacar")
async def ml_ofertas_item_sacar(item_id: str, request: Request, background_tasks: BackgroundTasks):
    """Mismo motivo que `/activar` para diferir el historial -- ver su docstring."""
    body = await request.json()
    cuenta = body["cuenta"]
    promotion_type = body["promotion_type"]
    promotion_id = body.get("promotion_id")
    r = await run_in_threadpool(_sacar_item_sync, item_id, cuenta, promotion_type, promotion_id)
    if r.get("ok"):
        background_tasks.add_task(_registrar_historial_oferta, {
            "Fecha": date.today().isoformat(), "Cuenta": cuenta, "Item ID": item_id, "SKU": body.get("sku", ""),
            "Accion": "Sacar", "Tipo/Promocion": promotion_type + (f" ({promotion_id})" if promotion_id else ""),
            "Precio Anterior": body.get("precio_anterior", ""), "Precio Nuevo": "",
            "Margen % Resultante": "", "Bajo Umbral": "", "Operador": body.get("operador", ""),
        })
    return r

def _activar_campana_sync(item_id: str, cuenta: str, precio_pm: Decimal, descuento_pct: Decimal, promotion_id: str | None, sacar_mayorista: bool = False) -> dict:
    ml = ml_ofertas.MLOfertasEscritura()
    return ml_ofertas.activar_en_campana_con_mayorista(ml, cuenta, item_id, precio_pm, sacar_mayorista, descuento_pct=descuento_pct, promotion_id=promotion_id)

@app.post("/ml-ofertas/item/{item_id}/activar-campana")
async def ml_ofertas_item_activar_campana(item_id: str, request: Request, background_tasks: BackgroundTasks):
    """"Oferta Tradicional" -- flujo real de Maxx confirmado 2026-08-28
    (80% de su uso): fija el tachado en el valor que, con `descuento_pct`
    de descuento (25% default -- el mismo % que se aplica en la sección
    de Promociones de ML), da `precio_pm` como precio final. Ver
    `activar_en_campana_tradicional` por la fórmula corregida 2026-08-28
    (no es "inflar el mismo %", ver su docstring). Dos escrituras reales
    de ML por dentro (`fijar_precio_base` + `meter_en_campana`, ver sus
    docstrings) -- mismo motivo que /activar para diferir el historial."""
    body = await request.json()
    cuenta = body["cuenta"]
    precio_pm = Decimal(str(body["precio_pm"]))
    descuento_pct = Decimal(str(body.get("descuento_pct", 25)))
    promotion_id = body.get("promotion_id")
    r = await run_in_threadpool(_activar_campana_sync, item_id, cuenta, precio_pm, descuento_pct, promotion_id, bool(body.get("sacar_mayorista")))
    if r.get("mayoristas_sacados"):
        background_tasks.add_task(_registrar_historial_oferta, {
            "Fecha": date.today().isoformat(), "Cuenta": cuenta, "Item ID": item_id, "SKU": body.get("sku", ""),
            "Accion": "Sacar precio mayorista", "Tipo/Promocion": "standard_price_by_quantity",
            "Precio Anterior": ml_ofertas._texto_mayoristas(r["mayoristas_sacados"]), "Precio Nuevo": "", "Operador": body.get("operador", ""),
        })
    if r.get("ok"):
        background_tasks.add_task(_registrar_historial_oferta, {
            "Fecha": date.today().isoformat(), "Cuenta": cuenta, "Item ID": item_id, "SKU": body.get("sku", ""),
            "Accion": "Activar en campaña", "Tipo/Promocion": f"SELLER_CAMPAIGN ({r.get('nombre_campana') or r.get('promotion_id')})",
            "Precio Anterior": body.get("precio_anterior", ""),
            "Precio Nuevo": f"{r.get('precio')} (tachado {r.get('original_price') or r.get('precio_tachado_pedido')})",
            "Margen % Resultante": body.get("margen_pct", ""), "Bajo Umbral": "Sí" if body.get("bajo_umbral") else "No",
            "Operador": body.get("operador", ""),
        })
    return r


# ── Carga de ofertas por Excel (un Excel por cuenta; ver ml_ofertas_excel.py). El análisis es solo lectura; "aplicar" escribe en ML. ──

def _registrar_historial_oferta_lote(filas: list[dict]):
    """Una sola escritura al Sheet para todo el lote (60 appends sueltos pasarían la cuota de la API de Sheets)."""
    gs = get_gs()
    ss = gs.open_by_key(SPREADSHEET_ID)
    try:
        ws = ss.worksheet(HIST_OFERTAS_SHEET_NAME)
    except Exception:
        ws = ss.add_worksheet(title=HIST_OFERTAS_SHEET_NAME, rows=20000, cols=len(HIST_OFERTAS_HEADERS))
        ws.append_row(HIST_OFERTAS_HEADERS)
    hora = _hora_argentina()
    ws.append_rows([[{"Hora": hora, **f}.get(h, "") for h in HIST_OFERTAS_HEADERS] for f in filas])


def _cuenta_valida(cuenta: str) -> str:
    if cuenta not in ml_ofertas.SELLERS:
        raise HTTPException(status_code=422, detail=f"Cuenta inválida: {cuenta!r} (IT o MT).")
    return cuenta


@app.get("/ml-ofertas/excel/plantilla")
async def ml_ofertas_excel_plantilla():
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Ofertas"
    ws.append(["SKU", "MLA", "Precio tachado", "Precio final"])
    ws.append(["PLANCHA-SUB-GORRA", "MLA123456789", 20000, 15000])
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="plantilla_ofertas_ml.xlsx"'})


@app.post("/ml-ofertas/excel/analizar")
async def ml_ofertas_excel_analizar(background_tasks: BackgroundTasks, archivo: UploadFile = File(...), cuenta: str = Form(...)):
    """Lee el Excel y lanza el análisis (SOLO LECTURA): alertas por fila y campañas con cuántos MLA pueden participar."""
    _cuenta_valida(cuenta)
    leido = ml_ofertas_excel.leer_excel(await archivo.read())
    if leido["errores"]:
        raise HTTPException(status_code=422, detail=" ".join(leido["errores"]))
    try:
        costo_provider, iva_provider = costos_ecom.proveedores_de_costo_e_iva()
        tc = tc_bna_requerido()
    except Exception:
        costo_provider = iva_provider = tc = None       # sin costo/TC no hay margen, el resto del análisis sigue
    job_id = f"mlexcel_a_{int(time.time() * 1000)}"
    ml_ofertas_excel.lanzar(ml_ofertas_excel.iniciar_analisis, job_id, cuenta, leido["filas"], costo_provider, iva_provider, tc)
    return {"job_id": job_id, "total": len(leido["filas"])}


@app.get("/ml-ofertas/excel/status/{job_id}")
async def ml_ofertas_excel_status(job_id: str):
    return ml_ofertas_excel.estado_job(job_id) or {"status": "not_found"}


@app.post("/ml-ofertas/excel/aplicar")
async def ml_ofertas_excel_aplicar(request: Request):
    """ESCRIBE en Mercado Libre: mete en la campaña elegida las filas del análisis con el tachado y el final del Excel."""
    body = await request.json()
    cuenta = _cuenta_valida(body.get("cuenta", ""))
    promotion_id = str(body.get("promotion_id") or "").strip()
    filas = body.get("filas") or []
    if not promotion_id or not filas:
        raise HTTPException(status_code=422, detail="Falta elegir la campaña o no hay filas para aplicar.")
    job_id = f"mlexcel_b_{int(time.time() * 1000)}"
    ml_ofertas_excel.lanzar(ml_ofertas_excel.iniciar_aplicacion, job_id, cuenta, promotion_id, filas, body.get("operador", ""),
                            bool(body.get("sacar_mayorista")), _registrar_historial_oferta_lote)
    return {"job_id": job_id, "total": len(filas)}


# ══════════════════════════════════════════════════════
# AYALA CORE — motor de precios propio, Etapa 1 (solo lectura). Ver
# docs/business/COMERCIAL/canales/mercadolibre/AYALA_CORE.md (constitución
# del módulo). Esta etapa NO escribe nada a ML -- sirve para validar el
# motor (`ayala_core.py`) contra el ejemplo real de la planilla de Maxx
# antes de habilitar corrección de precio (Etapa 2).
# ══════════════════════════════════════════════════════

@app.get("/ayala-core/skus")
async def ayala_core_skus():
    return {"skus": ayala_core.SKUS_PILOTO}

def _renta_base_valida(renta_base: str) -> str:
    if renta_base not in ayala_core.RENTA_BASES:
        raise HTTPException(status_code=422, detail=f"renta_base debe ser uno de {', '.join(ayala_core.RENTA_BASES)} (vino {renta_base!r}).")
    return renta_base


def _ayala_core_renta_dict(
    renta_contado: float, renta_reducida: float, renta_3: float, renta_6: float, renta_9: float, renta_12: float,
    renta_18: float | None = None, renta_24: float | None = None,
) -> dict[str | int, Decimal]:
    """Arma el dict de renta por condición que pide `calcular_precios_
    todas_condiciones` a partir de los 6 query params planos (uno por
    condición, ver `ayala_core.RENTA_POR_CONDICION_DEFAULT` -- reemplaza
    la cascada Contado/diferencial, pedido de Maxx 2026-09-04)."""
    out = {
        "contado": Decimal(str(renta_contado)), "reducida": Decimal(str(renta_reducida)),
        3: Decimal(str(renta_3)), 6: Decimal(str(renta_6)), 9: Decimal(str(renta_9)), 12: Decimal(str(renta_12)),
    }
    # 18 y 24 cuotas solo existen en la Web (Mercado Pago); sin valor propio, la renta de 12 cuotas. Mercado Libre ignora estas claves.
    out[18] = Decimal(str(renta_18)) if renta_18 is not None else out[12]
    out[24] = Decimal(str(renta_24)) if renta_24 is not None else out[12]
    return out

import mercados as mercados_mod
_TARIFAS_CACHE: dict = {"en": 0.0, "payload": None, "info": None}


def _tarifas_actuales() -> tuple[dict, dict]:
    """Tarifas de la pestaña «Mercados» (foto guardada; sin foto, los valores iniciales del código). Memoria de 60 s para no ir a la base en cada cálculo."""
    from rentabilidad import db as _db
    if _TARIFAS_CACHE["payload"] is None or time.time() - _TARIFAS_CACHE["en"] > 60:
        p, info = mercados_mod.foto_o_iniciales(_db.sesion)
        p = {**p, "filas": criterios_mod.completar(p["filas"])}
        _TARIFAS_CACHE.update(en=time.time(), payload=p, info=info)
        mercados_mod.aplicar_criterios_ml(p["filas"])     # Mercado Libre usa los mismos criterios que se editan en la página
    return _TARIFAS_CACHE["payload"], _TARIFAS_CACHE["info"]


def _preparar_mercado(mercado: str, usar_costo_orden=None, usar_cheque=None, usar_iibb=None, costo_orden=None, cheque_pct=None, iibb_pct=None, recargo_cuotas=None) -> dict | None:
    """Parámetros del mercado pedido, o None si es Mercado Libre sin ningún cambio (entonces corre la cuenta de siempre, sin tocar nada)."""
    if mercado not in mercados_mod.MERCADOS:
        raise HTTPException(status_code=422, detail=f"Mercado desconocido: {mercado!r}.")
    cambios = any(x is not None for x in (usar_costo_orden, usar_cheque, usar_iibb, costo_orden, cheque_pct, iibb_pct))
    payload, info = _tarifas_actuales()       # también deja al día los criterios de Mercado Libre
    if mercado == "ml" and not cambios:
        return None
    filas = payload["filas"]
    com = mercados_mod.comunes(filas)
    par = mercados_mod.parametros_mercado(mercado, filas, recargo_cuotas=Decimal(str(recargo_cuotas)) if recargo_cuotas is not None else None)
    v = {k: val for k, (val, _origen) in mercados_mod.valores_canal(filas, mercado).items()}     # el propio del canal, o el común
    act = mercados_mod.ACTIVOS_POR_DEFECTO[mercado]
    usados = {
        "orden": act["orden"] if usar_costo_orden is None else bool(usar_costo_orden), "cheque": act["cheque"] if usar_cheque is None else bool(usar_cheque),
        "iibb": act["iibb"] if usar_iibb is None else bool(usar_iibb),
        "costo_orden": Decimal(str(costo_orden)) if costo_orden is not None else v["costo_orden"],
        "cheque_pct": Decimal(str(cheque_pct)) if cheque_pct is not None else v["cheque_pct"],
        "iibb_pct": Decimal(str(iibb_pct)) if iibb_pct is not None else v["iibb_pct"],
    }
    return {"mercado": mercado, "par": par, "usados": usados, "avisos": par["avisos"] + com["avisos"], "tarifas": info}


def _mercado_respuesta(m: dict, envio_manual) -> dict:
    """Lo que la pantalla necesita para mostrar el mercado: condiciones, comisión desglosada (base + cuotas + recargo), descuentos usados y avisos."""
    par, u = m["par"], m["usados"]
    f = lambda x: None if x is None else float(x)
    return {
        "mercado": m["mercado"], "mercado_nombre": par["nombre"], "condiciones": par["condiciones"], "etiqueta_contado": par["etiqueta_contado"],
        "envio_estimado_como_ml": envio_manual is None and m["mercado"] != "ml",
        "parametros": {"comision_pct": f(par["comision_pct"]), "financiero": {k: f(v) for k, v in par["financiero"].items()}, "recargo_cuotas": f(par["recargo_cuotas"]),
                       "desglose": {k: {kk: f(vv) for kk, vv in d.items()} for k, d in par["desglose"].items()},
                       "costo_orden": f(u["costo_orden"]) if u["orden"] else 0, "cheque_pct": f(u["cheque_pct"]) if u["cheque"] else 0, "iibb_pct": f(u["iibb_pct"]) if u["iibb"] else 0,
                       "usa": {"orden": u["orden"], "cheque": u["cheque"], "iibb": u["iibb"]}},
        "avisos_mercado": [a["texto"] for a in m["avisos"]], "notas_mercado": [n["texto"] for n in m["par"]["notas"]],
    }


def _iva_manual(iva: float | None) -> Decimal | None:
    """«IVA del SKU» cargado a mano: solo 10,5 % o 21 % (las dos alícuotas del ERP). Devuelve el factor (1,105 / 1,21)."""
    if iva is None:
        return None
    if round(iva, 3) == 21:
        return Decimal("1.21")
    if round(iva, 3) == 10.5:
        return Decimal("1.105")
    raise HTTPException(status_code=422, detail="El IVA del SKU tiene que ser 10,5 o 21.")


def _cantidad_valida(cantidad) -> int:
    """Unidades por publicación (pack): entero de 1 a 999."""
    try:
        n = int(cantidad)
    except (TypeError, ValueError):
        n = 0
    if n < 1 or n > 999 or n != cantidad:
        raise HTTPException(status_code=422, detail="La cantidad por publicación tiene que ser un entero entre 1 y 999.")
    return n

def _motivo_sin_costo(costo_p, sku: str) -> str:
    """El motivo en texto de por qué un SKU no tiene costo, leído de la foto que ya usa el proveedor (nunca baja nada de Ecom)."""
    try:
        return costo_p._catalogo_fn().motivo_sin_costo(sku)
    except Exception:
        return "no figura en el catálogo de costos de Ecom"


def _ayala_core_motor_sync(
    sku: str, renta_por_condicion: dict[str | int, Decimal],
    envio_real: Decimal | None, envio_full: bool, item_id: str | None, cuenta: str | None,
    tc_override: Decimal | None = None, costo_override: Decimal | None = None,
    _proveedores=None, _tc: Decimal | None = None, cantidad: int = 1, _mercado: dict | None = None,
    iva_manual: Decimal | None = None, iva_solo_si_falta: bool = False,
    renta_base: str = "con_iva",
) -> dict:
    # Pedido de Maxx 2026-09-16: mismo criterio que el TC manual -- poder
    # pisar el costo sin IVA (USD) a mano para simular. Sin
    # `costo`, viene del catálogo de Ecom (y falla SIN_COSTO si el SKU
    # no está ahí). Con `costo`, ni siquiera se
    # consulta Ecom -- también sirve para simular un SKU que todavía no
    # tiene costo cargado ahí.
    costo_p, iva_p = _proveedores or costos_ecom.proveedores_de_costo_e_iva()
    if costo_override is not None:
        costo_usd = costo_override
    else:
        costo_usd = costo_p.obtener(sku)
        if costo_usd is None and costos_ecom.refrescar_por_faltante():     # tal vez es un artículo tocado después de la última foto: se refresca UNA vez (máx. cada 10 min)
            costo_usd = costo_p.obtener(sku)
        if costo_usd is None:
            raise HTTPException(status_code=404, detail=f"SIN_COSTO para SKU {sku!r}: {_motivo_sin_costo(costo_p, sku)}")
    # IVA: el de siempre (Táctica, con respaldo del artículo en Ecom). `iva_manual` pisa solo si lo pidió la persona (SKU puntual) o, en un lote, solo si el SKU no tiene IVA en ninguna fuente.
    iva_factor = None if (iva_manual is not None and not iva_solo_si_falta) else iva_p.factor(sku)
    if iva_factor is None and iva_manual is None and costos_ecom.refrescar_por_faltante():
        iva_factor = iva_p.factor(sku)
    if iva_factor is None and iva_manual is not None:
        iva_factor = iva_manual
    if iva_factor is None:
        raise HTTPException(status_code=404, detail=f"SIN_IVA para SKU {sku!r}: sin IVA en Ecom ni en Táctica: corregilo en Ecom o cargalo a mano (campo «IVA del SKU» en Opciones avanzadas)")
    # Pedido de Maxx 2026-09-15: poder pisar el TC de BNA a mano para
    # simular con un valor propio -- sin `tc`, se sigue usando el TC en
    # vivo como siempre.
    tc = tc_override if tc_override is not None else (_tc if _tc is not None else tc_rapido_requerido())
    # Pack (Bloque 2, PR 3): el costo de la publicación es el del SKU × la cantidad de unidades que trae. La cuenta de precios no cambia; con cantidad=1 todo da igual que antes.
    cantidad = _cantidad_valida(cantidad)
    costo_sin_iva = costo_usd * tc * cantidad

    item_info = None
    envio_usado = envio_real
    if item_id:
        if not cuenta:
            raise HTTPException(status_code=422, detail="Falta 'cuenta' para resolver item_id")
        ml = ml_ofertas.MLOfertasClient()
        d = ml.detalle_item_completo(item_id, cuenta) or {}
        if not d.get("id"):
            raise HTTPException(status_code=404, detail="Publicación no encontrada en esa cuenta")
        condicion_detectada = ayala_core.resolver_condicion_pago(ml, d, cuenta)
        if envio_usado is None:
            envio_info = ml_ofertas.costo_envio_real_item(ml, item_id, cuenta)
            # Mismo bug/fix que ayala_core.descubrir_publicaciones: la clave
            # real es "costo_envio_real", no "list_cost".
            envio_usado = Decimal(str(envio_info["costo_envio_real"])) if envio_info else Decimal(0)
        # Corregido 2026-09-15: ver ayala_core.resolver_precio_real -- con
        # una campaña/oferta activa, d['price'] es el tachado, no lo que
        # cobra el vendedor.
        precio_actual, tachado_actual = ayala_core.resolver_precio_real(ml, d["id"], cuenta, d)
        item_info = {
            "item_id": d["id"], "titulo": d.get("title", ""), "precio_actual": precio_actual,
            "condicion_detectada": condicion_detectada,
            "precio_tachado_actual": tachado_actual,
        }
    if envio_usado is None:
        envio_usado = Decimal(0)

    errores_condicion: dict = {}
    desglose_m: dict = {}
    if _mercado is None:
        precios = ayala_core.calcular_precios_todas_condiciones(
            costo_sin_iva=costo_sin_iva, iva_factor=iva_factor, envio_real=envio_usado,
            renta_por_condicion=renta_por_condicion, envio_full=envio_full, renta_base=renta_base,
        )
    else:
        u = _mercado["usados"]
        precios, errores_condicion = mercados_mod.calcular_mercado(
            _mercado["par"], costo_sin_iva=costo_sin_iva, iva_factor=iva_factor, envio_real=envio_usado,
            renta_por_condicion={str(k): v for k, v in renta_por_condicion.items()}, envio_full=envio_full,
            costo_orden=u["costo_orden"] if u["orden"] else Decimal(0), cheque_pct=u["cheque_pct"] if u["cheque"] else Decimal(0),
            iibb_pct=u["iibb_pct"] if u["iibb"] else Decimal(0), renta_base=renta_base)
        desglose_m = {c: {k: float(v) for k, v in mercados_mod.desglose(
            precios[c], costo_sin_iva=costo_sin_iva, iva_factor=iva_factor, envio_real=envio_usado, comision_pct=_mercado["par"]["comision_pct"],
            financiero_pct=_mercado["par"]["financiero"][c], iibb_pct=u["iibb_pct"] if u["iibb"] else Decimal(0), cheque_pct=u["cheque_pct"] if u["cheque"] else Decimal(0),
            costo_orden=u["costo_orden"] if u["orden"] else Decimal(0), envio_full=envio_full, iva_servicios=mercados_mod.iva_servicios(_mercado["mercado"]),
            costo_fijo_tramos=_mercado["par"].get("costo_fijo_tramos")).items()} for c in precios}
    # «Ver cuenta»: la cuenta línea por línea de cada condición (solo mostrar). Mercado Libre sin cambios usa los parámetros de siempre.
    if _mercado is None:
        cp = {"comision": ayala_core.PARAMS_ML["comision"], "iibb": ayala_core.PARAMS_ML["iibb"], "cheque": ayala_core.PARAMS_ML["cheque"], "orden": ayala_core.PARAMS_ML["orden"], "tramos": ayala_core.PARAMS_ML["tramos"]}
        fin = lambda c: ayala_core._financiero_pct(int(c) if c.isdigit() else c)
    else:
        u = _mercado["usados"]
        cp = {"comision": _mercado["par"]["comision_pct"], "iibb": u["iibb_pct"] if u["iibb"] else Decimal(0), "cheque": u["cheque_pct"] if u["cheque"] else Decimal(0),
              "orden": u["costo_orden"] if u["orden"] else Decimal(0), "tramos": _mercado["par"].get("costo_fijo_tramos")}
        fin = lambda c: _mercado["par"]["financiero"][c]
    cuentas_m = {}
    for c, pr in precios.items():
        cu = mercados_mod.cuenta_paso_a_paso(pr, costo_sin_iva=costo_sin_iva, iva_factor=iva_factor, envio_real=envio_usado, comision_pct=cp["comision"], financiero_pct=fin(c),
                                             iibb_pct=cp["iibb"], cheque_pct=cp["cheque"], costo_orden=cp["orden"], envio_full=envio_full, costo_fijo_tramos=cp["tramos"],
                                             iva_servicios=mercados_mod.iva_servicios(_mercado["mercado"] if _mercado else "ml"))
        cuentas_m[c] = {"lineas": [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in ln.items()} for ln in cu["lineas"]], "renta": float(cu["renta"]),
                        "renta_pct_con_iva": float(cu["renta_pct_con_iva"]), "renta_pct_sin_iva": float(cu["renta_pct_sin_iva"])}
    if item_info is not None:
        item_info["precio_calculado"] = precios.get(str(item_info["condicion_detectada"]))

    iva_origen = "ECOM" if getattr(iva_p, "tactica_caida", False) else "TACTICA"
    return {
        "sku": sku, "cantidad": cantidad, "costo_sin_iva_usd": float(costo_usd), "iva_factor": float(iva_factor), "iva_origen": iva_origen,
        "tc": float(tc), "costo_sin_iva_ars": float(costo_sin_iva), "envio_real": float(envio_usado),
        "envio_full": envio_full,
        "renta_por_condicion": {str(k): float(v) for k, v in renta_por_condicion.items()},
        "precios": {k: float(v) for k, v in precios.items()},
        "precios_unitarios": {k: round(float(v) / cantidad, 2) for k, v in precios.items()},
        "item": item_info,
        **(_mercado_respuesta(_mercado, envio_real) if _mercado is not None else {"mercado": "ml", "condiciones": list(mercados_mod.MERCADOS["ml"]["condiciones"]), "comision_pct": float(ayala_core.PARAMS_ML["comision"]),
           # Lo que ML descuenta en la cuenta de siempre, para que la tarjeta lo muestre (antes decía «sin costo por orden» aunque el precio ya lo incluía).
           "parametros": {"comision_pct": float(ayala_core.PARAMS_ML["comision"]), "costo_orden": float(ayala_core.PARAMS_ML["orden"]),
                          "cheque_pct": float(ayala_core.PARAMS_ML["cheque"]), "iibb_pct": float(ayala_core.PARAMS_ML["iibb"])}}),
        "errores_condicion": errores_condicion,
        "desglose_mercado": desglose_m,
        "renta_base": renta_base,
        "cuentas": cuentas_m,
    }

# ══════════════════════════════════════════════════════
# MERCADOS — tarifas de la pestaña «Mercados» del Sheet del ERP (Bloque 2, PR 4). Solo lectura de ML/Ecom; lo único que se escribe es la creación de las
# pestañas «Mercados» y «Envios» en el Sheet del ERP (permitido), y solo si no existen.
# ══════════════════════════════════════════════════════

def _info_mercados() -> dict:
    return {k: {"nombre": v["nombre"], "condiciones": v["condiciones"], "etiqueta_contado": v["etiqueta_contado"], "usa_por_defecto": mercados_mod.ACTIVOS_POR_DEFECTO[k]}
            for k, v in mercados_mod.MERCADOS.items()}

# ── Sheet de las tarifas de mercados ──
# La pestaña «Mercados» (y «Envios») vive en el Sheet que indica la variable de entorno `MERCADOS_SHEET_ID` (el ID de la URL del Sheet, entre `/d/` y `/edit`). Sin esa variable
# no se lee ni se escribe ningún Sheet: las tarifas salen de los valores iniciales del código y la pantalla oculta «Crear pestañas». La cuenta de servicio de Google tiene que
# ser Editora de ese Sheet.
MERCADOS_SHEET_VARIABLE = "MERCADOS_SHEET_ID"
_SHEET_NOMBRE_CACHE: dict = {"id": None, "nombre": None, "en": 0.0}


def _mercados_sheet_id() -> str:
    return (os.environ.get(MERCADOS_SHEET_VARIABLE) or "").strip()


def _mercados_sheet_info() -> dict:
    sid = _mercados_sheet_id()
    if not sid:
        return {"configurado": False, "nombre": None, "variable": MERCADOS_SHEET_VARIABLE}
    c = _SHEET_NOMBRE_CACHE
    if c["id"] != sid or time.time() - c["en"] > 3600:
        try:
            nombre = get_gs().open_by_key(sid).title
        except Exception:  # noqa: BLE001 -- sin acceso: se informa sin nombre, nunca se cae la pantalla
            nombre = None
        c.update(id=sid, nombre=nombre, en=time.time())
    return {"configurado": True, "nombre": c["nombre"], "variable": MERCADOS_SHEET_VARIABLE}


def _exigir_mercados_sheet() -> str:
    sid = _mercados_sheet_id()
    if not sid:
        raise HTTPException(status_code=409, detail=f"Falta configurar la variable de entorno {MERCADOS_SHEET_VARIABLE} (el ID del Sheet de configuración) en el servidor.")
    return sid


def _estado_tarifas() -> dict:
    payload, info = _tarifas_actuales()
    filas = payload["filas"]
    com = mercados_mod.comunes(filas)
    avisos = []
    # Sin leer del Sheet es información (se usan los valores iniciales del código), no un aviso de configuración.
    informacion = ["Usando los valores iniciales del código (la pestaña «Mercados» todavía no se leyó del Sheet)."] if info["origen"] == "codigo" else []
    if info.get("error_msg"):
        avisos.append({"tipo": "error", "texto": f"Falló la última lectura de tarifas ({info['error_msg']}); se muestran las de {info.get('obtenido_en') or 'los valores iniciales'}."})
    por_mercado, notas_por_mercado = {}, {}
    for k in mercados_mod.MERCADOS:
        par = mercados_mod.parametros_mercado(k, filas)
        por_mercado[k] = [a["texto"] for a in par["avisos"]]
        notas_por_mercado[k] = [n["texto"] for n in par["notas"]]
    web = mercados_mod.parametros_mercado("web", filas)
    return {"tarifas": info, "comunes": {**{k: float(v) for k, v in com["valores"].items()}, "recargo_cuotas": float(web["recargo_cuotas"] or 0)}, "avisos": avisos + com["avisos"], "informacion": informacion, "notas_por_mercado": notas_por_mercado, "avisos_por_mercado": por_mercado,
            "mercados": _info_mercados(), "filas": len(filas), "sheet": _mercados_sheet_info()}

@app.get("/mercados/tarifas")
async def mercados_tarifas():
    """«Tarifas: hace X · Actualizar»: la foto guardada de la pestaña «Mercados» (sin foto, los valores iniciales del código, con aviso)."""
    return await run_in_threadpool(_estado_tarifas)

def _actualizar_tarifas_sync() -> dict:
    from rentabilidad import db as _db
    sid = _exigir_mercados_sheet()
    try:
        mercados_mod.actualizar_foto(_db.sesion, lambda: mercados_mod.leer_hoja(get_gs(), sid))
    except Exception as e:
        _TARIFAS_CACHE.update(en=0.0)
        raise HTTPException(status_code=502, detail=f"No se pudo leer la pestaña «Mercados»: {mercados_mod.ml_foto.mensaje_para_usuario(e)}")
    _TARIFAS_CACHE.update(en=0.0)
    return _estado_tarifas()

@app.post("/mercados/tarifas/actualizar")
async def mercados_tarifas_actualizar():
    return await run_in_threadpool(_actualizar_tarifas_sync)

@app.post("/mercados/init")
async def mercados_init():
    """Crea las pestañas «Mercados» (con los valores iniciales) y «Envios» (vacía, con encabezados) en el Sheet del ERP si no existen. No pisa nada."""
    sid = _exigir_mercados_sheet()
    try:
        return {"sheet": _mercados_sheet_info(), "pestanas": await run_in_threadpool(lambda: mercados_mod.crear_pestanas(get_gs(), sid))}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudieron crear las pestañas: {mercados_mod.ml_foto.mensaje_para_usuario(e)}")

# ── Criterios de precio por canal (página «Criterios de precio»): ver `criterios.py` ──
def _criterios_cambiaron() -> None:
    _TARIFAS_CACHE.update(en=0.0)
    _tarifas_actuales()      # recarga y deja al día los criterios de Mercado Libre


@app.get("/criterios")
async def criterios_vista():
    from rentabilidad import db as _db
    return await run_in_threadpool(lambda: criterios_mod.vista(_db.sesion))


@app.get("/criterios/ml")
async def criterios_ml():
    """Los criterios vigentes de Mercado Libre, en el formato que usan las pantallas (Ofertas ML, Análisis de Competencia): una sola fuente."""
    await run_in_threadpool(_tarifas_actuales)
    P = ayala_core.PARAMS_ML
    f = float
    return {"comision": f(P["comision"]), "iibb": f(P["iibb"]), "cheque": f(P["cheque"]), "orden": f(P["orden"]), "reducida": f(P["reducida"]),
            "tramos": [[None if t is None else f(t), f(m)] for t, m in P["tramos"]], "cuotas": {str(k): f(v) for k, v in sorted(P["cuotas"].items())}}


@app.put("/criterios/valor")
async def criterios_valor(request: Request):
    """Cambia un criterio. Operador obligatorio; queda en el historial (quién, cuándo, antes y después)."""
    from rentabilidad import db as _db
    b = await request.json()
    try:
        e = await run_in_threadpool(lambda: criterios_mod.editar(_db.sesion, str(b.get("mercado", "")), str(b.get("concepto", "")), str(b.get("cuotas", "")), b.get("valor"), str(b.get("operador", ""))))
    except criterios_mod.CriterioInvalido as ex:
        raise HTTPException(status_code=422, detail=str(ex))
    await run_in_threadpool(_criterios_cambiaron)
    return {"ok": True, "cambio": e}


@app.post("/criterios/volver-al-comun")
async def criterios_volver_al_comun(request: Request):
    from rentabilidad import db as _db
    b = await request.json()
    try:
        e = await run_in_threadpool(lambda: criterios_mod.volver_al_comun(_db.sesion, str(b.get("mercado", "")), str(b.get("concepto", "")), str(b.get("operador", ""))))
    except criterios_mod.CriterioInvalido as ex:
        raise HTTPException(status_code=422, detail=str(ex))
    await run_in_threadpool(_criterios_cambiaron)
    return {"ok": True, "cambio": e}


# ── Usuarios y accesos por módulo (ver usuarios_erp.py). /auth/* tiene su propia autenticación (sesión), por eso no pide X-ERP-Key. ──
def _token_de(request: Request) -> str:
    h = request.headers.get("authorization") or ""
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


async def _auth(request: Request, fn, *args, solo_admin: bool = False):
    import usuarios_erp as UE
    from rentabilidad import db as _db
    try:
        if solo_admin:
            await run_in_threadpool(lambda: UE.exigir_admin(_db.sesion, _token_de(request)))
        return await run_in_threadpool(lambda: fn(_db.sesion, *args))
    except UE.UsuarioInvalido as ex:
        raise HTTPException(status_code=422, detail=str(ex))
    except UE.CredencialesInvalidas as ex:
        raise HTTPException(status_code=401, detail=str(ex))
    except UE.NoAutorizado as ex:
        raise HTTPException(status_code=403, detail=str(ex))
    except UE.Bloqueado as ex:
        raise HTTPException(status_code=429, detail=str(ex))
    except UE.SesionNoConfigurada as ex:
        raise HTTPException(status_code=503, detail=str(ex))


@app.get("/auth/estado")
async def auth_estado(request: Request):
    import usuarios_erp as UE
    return await _auth(request, UE.estado)


@app.get("/auth/modulos")
async def auth_modulos():
    import usuarios_erp as UE
    return {"modulos": [{"id": i, "nombre": n, "seccion": s} for i, n, s in UE.MODULOS]}


@app.post("/auth/login")
async def auth_login(request: Request):
    import usuarios_erp as UE
    b = await request.json()
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    return await _auth(request, lambda sf, *a: UE.login(sf, str(b.get("usuario", "")), str(b.get("clave", "")), ip))


@app.get("/auth/yo")
async def auth_yo(request: Request):
    import usuarios_erp as UE
    return await _auth(request, lambda sf: UE.usuario_de_token(sf, _token_de(request)))


@app.post("/auth/cambiar-clave")
async def auth_cambiar_clave(request: Request):
    import usuarios_erp as UE
    b = await request.json()
    return await _auth(request, lambda sf: UE.cambiar_clave(sf, UE.usuario_de_token(sf, _token_de(request))["usuario"], str(b.get("actual", "")), str(b.get("nueva", ""))))


@app.get("/auth/usuarios")
async def auth_usuarios(request: Request):
    import usuarios_erp as UE
    return {"usuarios": await _auth(request, UE.listar, solo_admin=True)}


@app.post("/auth/usuarios")
async def auth_usuarios_crear(request: Request):
    import usuarios_erp as UE
    b = await request.json()
    return {"ok": True, "usuario": await _auth(request, lambda sf: UE.crear(sf, str(b.get("usuario", "")), str(b.get("nombre", "")), str(b.get("clave", "")), b.get("modulos") or [], str(b.get("rol") or "usuario")),
                                               solo_admin=True)}


@app.put("/auth/usuarios/{usuario}")
async def auth_usuarios_editar(usuario: str, request: Request):
    import usuarios_erp as UE
    b = await request.json()
    return {"ok": True, "usuario": await _auth(request, lambda sf: UE.editar(sf, usuario, b.get("nombre"), b.get("modulos"), b.get("activo"), b.get("clave") or None, b.get("rol")), solo_admin=True)}


@app.get("/criterios/skus-aging")
async def criterios_skus_aging():
    """Listado de SKUs de aging (stock a liquidar, se vende a pérdida a propósito), con el historial de cambios. Lo usa Ventas y Rentabilidad."""
    import skus_aging
    from rentabilidad import db as _db
    return await run_in_threadpool(lambda: skus_aging.leer(_db.sesion))


@app.post("/criterios/skus-aging")
async def criterios_skus_aging_agregar(request: Request):
    """Suma SKUs al listado de aging de un PM. Operador y PM obligatorios; queda en el historial."""
    import skus_aging
    from rentabilidad import db as _db
    b = await request.json()
    try:
        return {"ok": True, **await run_in_threadpool(lambda: skus_aging.agregar(_db.sesion, b.get("skus"), str(b.get("pm", "")), str(b.get("motivo", "")), str(b.get("operador", ""))))}
    except skus_aging.SkuAgingInvalido as ex:
        raise HTTPException(status_code=422, detail=str(ex))


@app.post("/criterios/skus-aging/quitar")
async def criterios_skus_aging_quitar(request: Request):
    import skus_aging
    from rentabilidad import db as _db
    b = await request.json()
    try:
        return {"ok": True, **await run_in_threadpool(lambda: skus_aging.quitar(_db.sesion, str(b.get("sku", "")), str(b.get("operador", ""))))}
    except skus_aging.SkuAgingInvalido as ex:
        raise HTTPException(status_code=422, detail=str(ex))


@app.get("/ayala-core/catalogo-skus")
async def ayala_core_catalogo_skus():
    """TODOS los SKU de la foto de costos de Ecom (miles), para el selector del Motor: se carga una sola vez y se busca en el navegador. `[sku, estado_costo, tiene_iva_en_ecom]`;
    `estado_costo`: ok, sin_costo, ambiguo. Solo lee la foto en memoria/base: no consulta Ecom."""
    try:
        cat = await run_in_threadpool(costos_ecom.obtener_catalogo)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"No hay catálogo de costos de Ecom ({type(e).__name__}).")
    skus = cat.todos_los_skus()
    return {"obtenido_en": cat.obtenido_en, "total": len(skus), "skus": [[s, e, iva] for s, e, iva in skus]}


@app.get("/ayala-core/catalogo-skus/diagnostico")
async def ayala_core_catalogo_diagnostico():
    """Los SKU del catálogo que hoy NO calculan y por qué (sin costo, variantes con costos distintos, sin IVA en Ecom ni en Táctica). Solo lectura: no toca ningún SKU."""
    def _calc():
        cat = costos_ecom.obtener_catalogo()
        prov = costos_ecom.IvaConRespaldoEcom()
        try:
            prov.precargar()
        except Exception:
            pass
        filas = []
        for sku, estado, _iva in cat.todos_los_skus():
            if estado != "ok":
                filas.append({"sku": sku, "motivo": estado, "detalle": cat.motivo_sin_costo(sku)})
                continue
            f, _o = prov.factor_con_origen(sku)
            if f is None:
                filas.append({"sku": sku, "motivo": "sin_iva", "detalle": "sin IVA en Ecom ni en Táctica: corregilo en Ecom o cargalo a mano"})
        resumen: dict[str, int] = {}
        for r in filas:
            resumen[r["motivo"]] = resumen.get(r["motivo"], 0) + 1
        return {"obtenido_en": cat.obtenido_en, "total_catalogo": len(cat.todos_los_skus()), "no_calculan": len(filas), "resumen": resumen, "filas": filas, "tactica_caida": prov.tactica_caida}
    try:
        return await run_in_threadpool(_calc)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"No hay catálogo de costos de Ecom ({type(e).__name__}).")


@app.get("/ayala-core/motor-lote")
async def ayala_core_motor_lote(
    skus: str = "",
    renta_contado: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT["contado"]),
    renta_reducida: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT["reducida"]),
    renta_3: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[3]),
    renta_6: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[6]),
    renta_9: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[9]),
    renta_12: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[12]),
    envio_real: float | None = None,
    envio_full: bool = False,
    tc: float | None = None,
    cantidad: int = 1,
    mercado: str = "ml",
    usar_costo_orden: bool | None = None,
    usar_cheque: bool | None = None,
    usar_iibb: bool | None = None,
    costo_orden: float | None = None,
    cheque_pct: float | None = None,
    iibb_pct: float | None = None,
    recargo_cuotas: float | None = None,
    renta_18: float | None = None,
    renta_24: float | None = None,
    iva: float | None = None,
    renta_base: str = "con_iva",
):
    """Los SKU pedidos (coma-separados; vacío = todos los piloto) en UNA sola respuesta, con la MISMA cuenta que `/ayala-core/sku/{sku}/motor`
    (`_ayala_core_motor_sync`, ningún cambio de fórmula). Los costos de Ecom, el IVA de Táctica y el TC salen de las fotos que ya están en memoria:
    este endpoint no lee Ecom, Táctica ni el BNA en vivo. Devuelve además con qué datos se calculó (edad de cada foto) y cuánto tardó cada parte."""
    renta_por_condicion = _ayala_core_renta_dict(renta_contado, renta_reducida, renta_3, renta_6, renta_9, renta_12, renta_18, renta_24)
    lista = [x.strip() for x in skus.split(",") if x.strip()] or list(ayala_core.SKUS_PILOTO)
    return await run_in_threadpool(
        _ayala_core_motor_lote_sync, lista, renta_por_condicion,
        Decimal(str(envio_real)) if envio_real is not None else None, envio_full, Decimal(str(tc)) if tc is not None else None, cantidad,
        (mercado, usar_costo_orden, usar_cheque, usar_iibb, costo_orden, cheque_pct, iibb_pct, recargo_cuotas), _iva_manual(iva), _renta_base_valida(renta_base),
    )

def _ayala_core_motor_lote_sync(
    skus: list[str], renta_por_condicion: dict[str | int, Decimal], envio_real: Decimal | None, envio_full: bool, tc_override: Decimal | None,
    cantidad: int = 1, mk: tuple | None = None, iva_manual: Decimal | None = None, renta_base: str = "con_iva",
) -> dict:
    cantidad = _cantidad_valida(cantidad)
    m = _preparar_mercado(*mk) if mk else None
    t0 = time.perf_counter()
    prov = costos_ecom.proveedores_de_costo_e_iva()
    try:
        prov[0].precargar()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"No hay catálogo de costos de Ecom ({type(e).__name__}).")
    prov[1].precargar()
    t1 = time.perf_counter()
    info_tc = tc_info_rapido()
    tc = tc_override if tc_override is not None else info_tc["tc"]
    t2 = time.perf_counter()
    resultados = []
    for sku in skus:
        try:
            resultados.append(_ayala_core_motor_sync(sku, renta_por_condicion, envio_real, envio_full, None, None, tc_override=None, _proveedores=prov, _tc=tc, cantidad=cantidad, _mercado=m, iva_manual=iva_manual, iva_solo_si_falta=True, renta_base=renta_base))
        except HTTPException as e:
            resultados.append({"sku": sku, "error": e.detail})
    t3 = time.perf_counter()
    est = costos_ecom.estado()
    iva = costos_ecom.estado_iva_tactica()
    return {
        "resultados": resultados,
        "calculado_con": {
            "costos_obtenido_en": est.get("obtenido_en"), "costos_antiguedad_seg": est.get("antiguedad_seg"),
            "iva": "ECOM" if prov[1].tactica_caida else "TACTICA", "iva_tactica_antiguedad_seg": iva.get("antiguedad_seg"),
            "iva_tactica_error": iva.get("ultimo_error") if prov[1].tactica_caida else None,
            "tc": float(tc), "tc_origen": "manual" if tc_override is not None else info_tc["source"],
            "mercado": (m or {}).get("mercado", "ml"), "tarifas": (m or {}).get("tarifas"), "avisos_mercado": [a["texto"] for a in (m or {}).get("avisos", [])],
            "notas_mercado": [n["texto"] for n in ((m or {}).get("par") or {}).get("notas", [])],
        },
        "tiempos_ms": {"fotos": round((t1 - t0) * 1000, 1), "tc": round((t2 - t1) * 1000, 1), "calculo": round((t3 - t2) * 1000, 1), "total": round((t3 - t0) * 1000, 1)},
    }

@app.get("/ayala-core/sku/{sku}/motor")
async def ayala_core_sku_motor(
    sku: str,
    renta_contado: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT["contado"]),
    renta_reducida: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT["reducida"]),
    renta_3: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[3]),
    renta_6: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[6]),
    renta_9: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[9]),
    renta_12: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[12]),
    envio_real: float | None = None,
    envio_full: bool = False,
    item_id: str | None = None,
    cuenta: str | None = None,
    tc: float | None = None,
    costo: float | None = None,
    cantidad: int = 1,
    mercado: str = "ml",
    usar_costo_orden: bool | None = None,
    usar_cheque: bool | None = None,
    usar_iibb: bool | None = None,
    costo_orden: float | None = None,
    cheque_pct: float | None = None,
    iibb_pct: float | None = None,
    recargo_cuotas: float | None = None,
    renta_18: float | None = None,
    renta_24: float | None = None,
    iva: float | None = None,
    renta_base: str = "con_iva",
):
    renta_por_condicion = _ayala_core_renta_dict(renta_contado, renta_reducida, renta_3, renta_6, renta_9, renta_12, renta_18, renta_24)
    m = _preparar_mercado(mercado, usar_costo_orden, usar_cheque, usar_iibb, costo_orden, cheque_pct, iibb_pct, recargo_cuotas)
    return await run_in_threadpool(
        _ayala_core_motor_sync, sku, renta_por_condicion,
        Decimal(str(envio_real)) if envio_real is not None else None, envio_full, item_id, cuenta,
        Decimal(str(tc)) if tc is not None else None,
        Decimal(str(costo)) if costo is not None else None,
        None, None, cantidad, m, _iva_manual(iva), renta_base=_renta_base_valida(renta_base),
    )


@app.post("/ayala-core/publicaciones/run")
async def ayala_core_publicaciones_run(
    background_tasks: BackgroundTasks, cuentas: str = "", skus: str = "",
    renta_contado: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT["contado"]),
    renta_reducida: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT["reducida"]),
    renta_3: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[3]),
    renta_6: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[6]),
    renta_9: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[9]),
    renta_12: float = float(ayala_core.RENTA_POR_CONDICION_DEFAULT[12]),
    tc: float | None = None,
    renta_base: str = "con_iva",
):
    """Escaneo caro (recorre TODO el catálogo activo de las cuentas
    pedidas) -- por eso corre en background, mismo patrón que
    `/ml-ofertas/run`. `cuentas` y `skus` viajan como string separado por
    comas; vacío = las dos cuentas / los 5 SKU piloto. `tc` opcional --
    pedido de Maxx 2026-09-15: pisar el TC de BNA a mano, sin el parámetro
    sigue siendo el TC en vivo."""
    job_id = f"ayalacore_pub_{int(time.time())}"
    _tarifas_actuales()      # los criterios de Mercado Libre al día antes de leer las publicaciones
    tc = tc if tc is not None else float(tc_bna_requerido())
    lista_cuentas = [c for c in cuentas.split(",") if c] or None
    lista_skus = [s for s in skus.split(",") if s] or None
    renta_por_condicion = _ayala_core_renta_dict(renta_contado, renta_reducida, renta_3, renta_6, renta_9, renta_12)
    background_tasks.add_task(
        ayala_core.iniciar_job_publicaciones, job_id, lista_cuentas, tc, renta_por_condicion, lista_skus, _renta_base_valida(renta_base),
    )
    return {"job_id": job_id, "status": "started"}

@app.get("/ayala-core/publicaciones/status/{job_id}")
async def ayala_core_publicaciones_status(job_id: str):
    return ayala_core.estado_job(job_id) or {"status": "not_found"}

@app.post("/ayala-core/base-mla/run")
async def ayala_core_base_mla_run(background_tasks: BackgroundTasks, cuentas: str = "", skus: str = ""):
    """Job liviano (sin Táctica) para la pestaña "Base MLA" del Excel de
    Matías -- pedido de Maxx 2026-09-16, ver ayala_core.descubrir_
    publicaciones_base. Mismo formato de cuentas/skus separados por coma
    que /ayala-core/publicaciones/run."""
    job_id = f"ayalacore_basemla_{int(time.time())}"
    lista_cuentas = [c for c in cuentas.split(",") if c] or None
    lista_skus = [s for s in skus.split(",") if s] or None
    background_tasks.add_task(ayala_core.iniciar_job_base_mla, job_id, lista_cuentas, lista_skus)
    return {"job_id": job_id, "status": "started"}

@app.get("/ayala-core/base-mla/status/{job_id}")
async def ayala_core_base_mla_status(job_id: str):
    return ayala_core.estado_job(job_id) or {"status": "not_found"}

def _ayala_core_precio_vivo_sync(item_ids: list[str], cuenta: str) -> dict:
    ml = ml_ofertas.MLOfertasClient()
    return {"resultados": ayala_core.precio_vivo_mlas(ml, item_ids, cuenta)}

MERCADOS_MARGEN = ("ml", "web", "fravega")


def _margenes_precio_sync(items: list[dict], condiciones: dict[str, str]) -> dict:
    """Margen real de cada SKU al PRECIO PUESTO en cada canal (solo lectura): con la misma cuenta que el Motor (`mercados.desglose`: comisión, cuotas de la condición
    elegida, IIBB, cheque, costo por orden), costo de Ecom × TC y el IVA del SKU. El margen en $ es sobre el precio SIN IVA y el % también. El envío lo trae cada fila."""
    prov = costos_ecom.proveedores_de_costo_e_iva()
    try:
        prov[0].precargar()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"No hay catálogo de costos de Ecom ({type(e).__name__}).")
    prov[1].precargar()
    tc = tc_info_rapido()["tc"]
    mk = {m: _preparar_mercado(m, usar_cheque=mercados_mod.ACTIVOS_POR_DEFECTO[m]["cheque"]) for m in MERCADOS_MARGEN}
    out: dict[str, dict] = {}
    for it in items:
        sku = str(it.get("sku") or "").strip()
        if not sku:
            continue
        costo_usd = prov[0].obtener(sku)
        iva = prov[1].factor(sku)
        if costo_usd is None or iva is None:
            out[sku] = {"error": "sin costo en Ecom" if costo_usd is None else "sin IVA"}
            continue
        costo = Decimal(str(costo_usd)) * Decimal(str(tc))
        fila: dict = {}
        for m in MERCADOS_MARGEN:
            precio = Decimal(str(it.get(m) or 0))
            if precio <= 0:
                continue
            par, u, cond = mk[m]["par"], mk[m]["usados"], str(condiciones.get(m) or "contado")
            if cond not in par["financiero"] or par["comision_pct"] is None:
                fila[m] = {"error": f"falta dato de {cond} en {par['nombre']}"}
                continue
            d = mercados_mod.desglose(
                precio, costo_sin_iva=costo, iva_factor=iva, envio_real=Decimal(str((it.get("envio") or {}).get(m) or 0)), comision_pct=par["comision_pct"],
                financiero_pct=par["financiero"][cond], iibb_pct=u["iibb_pct"] if u["iibb"] else Decimal(0), cheque_pct=u["cheque_pct"] if u["cheque"] else Decimal(0),
                costo_orden=u["costo_orden"] if u["orden"] else Decimal(0), envio_full=False, iva_servicios=mercados_mod.iva_servicios(m),
                costo_fijo_tramos=par.get("costo_fijo_tramos"))
            renta, sin_iva = d["renta"], precio / iva
            fila[m] = {"renta": float(round(renta, 2)), "pct": float(round(renta / sin_iva * 100, 2)) if sin_iva else None, "condicion": cond}
        out[sku] = fila
    return {"margenes": out, "tc": float(tc), "condiciones": condiciones}

@app.post("/ayala-core/margenes-precio")
async def ayala_core_margenes_precio(request: Request):
    """Body: {"condiciones": {"ml": "contado", "web": "3", "fravega": "contado"}, "items": [{"sku": "...", "ml": 27449, "web": 31259, "fravega": 35949, "envio": {"ml": 0, "fravega": 0}}]}.
    Devuelve el margen (en $ y % sobre el precio sin IVA) de cada SKU al precio indicado en cada canal. Solo lectura."""
    try:
        cuerpo = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Body JSON inválido.")
    items = cuerpo.get("items") or []
    if not isinstance(items, list) or len(items) > 6000:
        raise HTTPException(status_code=422, detail="items: lista de hasta 6000 SKU.")
    cond = {m: str((cuerpo.get("condiciones") or {}).get(m) or ("3" if m == "web" else "contado")) for m in MERCADOS_MARGEN}
    for m, c in cond.items():
        if c not in mercados_mod.MERCADOS[m]["condiciones"]:
            raise HTTPException(status_code=422, detail=f"Condición inválida para {m}: {c!r}.")
    return await run_in_threadpool(_margenes_precio_sync, items, cond)

@app.get("/ayala-core/mla/precio-vivo")
async def ayala_core_mla_precio_vivo(item_ids: str, cuenta: str):
    """Precio real en vivo (no tachado) de una o varias publicaciones
    puntuales -- pedido de Maxx 2026-09-16 (control de planchas de
    sublimación en su Excel vía Apps Script). `item_ids` separados por
    coma: sirve tanto para "una sola" (el MLA que elegiste en el
    desplegable) como para "ver todas" (todos los MLA de una condición+
    cuenta). Síncrono, no background job -- pensado para listas chicas
    (una publicación puntual, o a lo sumo las ~14 de una condición),
    nunca el catálogo completo (eso es /ayala-core/base-mla/run)."""
    ids = [i.strip() for i in item_ids.split(",") if i.strip()]
    if not ids:
        raise HTTPException(status_code=422, detail="Falta 'item_ids'")
    return await run_in_threadpool(_ayala_core_precio_vivo_sync, ids, cuenta)

def _leer_precios_excel_matias() -> dict:
    """Precios por SKU+condición que Maxx define a mano en el Excel real
    ("VENTAS POR CANALES MATIAS", pestaña "ERP AYALA") -- pedido 2026-09-16:
    mientras maneje los precios ahí en vez del motor de Ayala Core, la
    pantalla "Motor de Precios" los precarga en el campo "Manual" (sin
    tildar "Usar" -- eso lo sigue decidiendo él, mismo mecanismo de
    "precio forzado" que ya existía). El parseo en sí (puro, testeable) vive
    en `ayala_core.parsear_precios_excel_matias` -- acá solo la lectura."""
    return _leer_excel_matias()["precios"]


def _leer_excel_matias() -> dict:
    """Una sola lectura de la pestaña: `precios` (SKU con algún precio cargado) y `skus` (TODOS los SKU de la pestaña, con o sin precio)."""
    ss = get_gs().open_by_key(EXCEL_MATIAS_ID)
    ws = ss.worksheet(EXCEL_MATIAS_TAB)
    filas = ws.get_all_values()
    return {"precios": ayala_core.parsear_precios_excel_matias(filas), "skus": ayala_core.listar_skus_excel_matias(filas)}

@app.get("/ayala-core/precios-excel")
async def ayala_core_precios_excel():
    try:
        return await run_in_threadpool(_leer_excel_matias)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error leyendo el Excel: {e}")

def _ayala_core_competencia_sync(product_id: str, cuenta: str) -> dict:
    ml = ml_ofertas.MLOfertasClient()
    return {"ofertas": ayala_core.resolver_competencia_por_producto(ml, product_id, cuenta)}

@app.get("/ayala-core/producto/{product_id}/competencia")
async def ayala_core_competencia(product_id: str, cuenta: str = "IT"):
    """Ofertas de la competencia real para una ficha de catálogo --
    pedido de Maxx 2026-09-03 para comparar "en las mismas condiciones"
    contra una referencia real, no solo contra el costo. `product_id` es
    el ID de la ficha (el que aparece después de `/p/` en la página de
    "Opciones de compra" de ML), NO el `item_id` de un vendedor puntual --
    `GET /items/{id}` está gateado por ownership para publicaciones
    ajenas, confirmado en vivo 2026-09-03 (ver docstring de
    `resolver_competencia_por_producto`)."""
    return await run_in_threadpool(_ayala_core_competencia_sync, product_id, cuenta)

def _ayala_core_aplicar_precio_sync(item_id: str, cuenta: str, precio: Decimal, precio_tachado: Decimal | None) -> dict:
    """Etapa 2 (escritura), una publicación por vez -- pedido de Maxx
    2026-09-03, confirmado el diseño ("me sirve así el tilde": tildar
    varias, un solo botón, pero por dentro se escribe de a una, cada una
    con su propio resultado, nunca un lote silencioso).

    **`precio_tachado` opcional sumado 2026-09-04** (pedido de Maxx: "que
    me deje poner el precio tachado"). Sin tachado sigue igual que antes:
    `fijar_precio_base` (mismo PUT verificado con GET aparte que ya usa
    Ofertas ML), precio de lista directo. Con tachado usa
    `activar_oferta_propia` en vez -- es el ÚNICO camino confirmado en
    vivo (ver su docstring, `ml_ofertas.py`) para que ML acepte
    `original_price`: un PUT que solo manda `price` (sin otro atributo)
    ahora siempre devuelve 400, y ML puede aceptar el PUT con 200 OK sin
    aplicar el tachado igual (reputación no verde, ítem no nuevo,
    descuento fuera de 5%-80%, publicación en un DEAL activo, etc.) --
    por eso el resultado trae `modo` (`con_tachado`/`sin_tachado_ml`/
    `sin_tachado_bids`), no asumir que "ok":true significa que el
    tachado quedó puesto, mostrarle a Maxx el `aviso` si vino."""
    ml = ml_ofertas.MLOfertasEscritura()
    if precio_tachado is not None:
        return ml.activar_oferta_propia(item_id, cuenta, precio, precio_tachado)
    return ml.fijar_precio_base(item_id, cuenta, precio)

@app.post("/ayala-core/item/{item_id}/aplicar-precio")
async def ayala_core_aplicar_precio(item_id: str, request: Request, background_tasks: BackgroundTasks):
    body = await request.json()
    cuenta = body["cuenta"]
    precio = Decimal(str(body["precio"]))
    precio_tachado_raw = body.get("precio_tachado")
    precio_tachado = Decimal(str(precio_tachado_raw)) if precio_tachado_raw not in (None, "") else None
    # «Poner precio» de Precios y ofertas ML: el operador elige el precio (nada se multiplica), operador OBLIGATORIO también acá (no solo en la pantalla), solo precio de lista
    # y se registra solo si ML lo aceptó y el GET de verificación lo confirmó.
    es_poner_precio = body.get("origen") == _ORIGEN_PONER_PRECIO
    if es_poner_precio:
        if not str(body.get("operador", "")).strip():
            raise HTTPException(status_code=422, detail="Falta el operador: sin operador no se cambia ningún precio.")
        if precio <= 0 or precio_tachado is not None:
            raise HTTPException(status_code=422, detail="«Poner precio» fija solo el precio de lista, mayor a 0 y sin tachado.")
    r = await run_in_threadpool(_ayala_core_aplicar_precio_sync, item_id, cuenta, precio, precio_tachado)
    if es_poner_precio and not r.get("ok"):
        return r
    background_tasks.add_task(_registrar_historial_oferta, {
        "Fecha": date.today().isoformat(), "Cuenta": cuenta, "Item ID": item_id, "SKU": body.get("sku", ""),
        "Accion": "Poner precio" if es_poner_precio else "Ayala Core -- aplicar precio",
        "Tipo/Promocion": "Precio de lista" if es_poner_precio else "Ayala Core",
        "Precio Anterior": body.get("precio_anterior", ""),
        "Precio Nuevo": f"{precio}" + (f" (tachado {precio_tachado})" if precio_tachado is not None else ""),
        "Margen % Resultante": body.get("margen_pct", "") if es_poner_precio else "",
        "Bajo Umbral": ("Sí" if body.get("bajo_umbral") else "No"),
        "Operador": body.get("operador", ""), "Origen": body.get("origen") or "Ayala Core",
    })
    return r


# ── Insumo del Cyber 2026 (`cyber_2026_input.csv`): solo lectura. Ver `cyber_input.py`. ──
import cyber_input
_CYBER_JOBS: dict[str, dict] = {}


def _cyber_job(job_id: str, excels: list[bytes] | None = None, cuenta: str | None = None) -> None:
    from ml_full import EcomFullAdapter, MLFullClient
    from rentabilidad.db import sesion
    from rentabilidad.ingesta_ecom_api import EcomApiClient
    import proyeccion_snapshot
    j = _CYBER_JOBS[job_id]

    def prog(a, t, label):
        j["progress"] = {"current": a, "total": t, "label": label}
    try:
        motor_precios, datos_sku_fn, resolver_tc, fecha = _campanas_contexto(None)
        avisos0: list = []
        datos = _campanas_datos(datos_sku_fn, avisos0)
        gs = get_gs()
        try:
            refs = gs.open_by_key(SPREADSHEET_ID).worksheet("Referencias_Mercado").get_all_values()
        except Exception as e:  # noqa: BLE001
            refs = []
            avisos0.append(f"No se pudieron leer los links de competidores (Referencias_Mercado: {type(e).__name__}): salen vacíos.")
        ids_por_cuenta = None
        if excels:
            ids_por_cuenta, info_x = cyber_input.ids_desde_excels(excels, cuenta=cuenta)
            j["log"].append(f"Excel de la campaña: {info_x['publicaciones_en_excel']} publicaciones ({len(ids_por_cuenta['IT'])} GROUP, {len(ids_por_cuenta['MT'])} ARG).")
            avisos0 += info_x["avisos"]
            if info_x["sin_cuenta"]:
                avisos0.append(f"{info_x['sin_cuenta']} publicaciones del Excel no se encontraron en ML (ni GROUP ni ARG): quedan afuera.")
        with sesion() as db:
            alertas, _info = proyeccion_snapshot.datos_por_sku(db)
            par = motor_precios.cargar_parametros(db, fecha)
            r = cyber_input.generar(MLFullClient(), EcomFullAdapter(EcomApiClient()), db, datos, resolver_tc(None), par, date.today(), alertas,
                                    cyber_input.links_de_competidores(refs), progreso=prog, ids_por_cuenta=ids_por_cuenta)
        r["avisos"] = avisos0 + r["avisos"]
        j.update(status="done", progress=None, result=r)
        j["log"].append(f"Listo: {len(r['filas'])} SKU con stock disponible.")
    except Exception as e:  # noqa: BLE001
        j.update(status="error", progress=None)
        j["log"].append(f"Error: {type(e).__name__}: {e}")


@app.post("/cyber/input/run")
async def cyber_input_run(background_tasks: BackgroundTasks, archivos: list[UploadFile] = File(default=[]), cuenta: str | None = Form(default=None)):
    """Arma el insumo del Cyber en segundo plano (tarda varios minutos: publicaciones de ML, stock de Ecom y ventas del año). Solo lectura. Con el/los Excel de la
    campaña (`archivos`, uno por cuenta o uno solo) mira solo las publicaciones que pueden participar; sin Excel, todas las activas de GROUP y ARG."""
    if any(j["status"] == "running" for j in _CYBER_JOBS.values()):
        raise HTTPException(status_code=409, detail="Ya hay un insumo del Cyber armándose: esperá a que termine.")
    job_id = f"cyber_{int(time.time())}"
    _CYBER_JOBS[job_id] = {"status": "running", "log": ["Armando el insumo del Cyber (ML, Ecom, ventas)..."], "progress": None, "result": None}
    if cuenta and cuenta not in ml_ofertas.SELLERS:
        raise HTTPException(status_code=422, detail=f"Cuenta inválida: {cuenta!r} (IT = GROUP o MT = ARG).")
    excels = [await a.read() for a in archivos if a.filename]
    background_tasks.add_task(_cyber_job, job_id, excels or None, cuenta or None)
    return {"job_id": job_id, "status": "started"}


@app.get("/cyber/input/status/{job_id}")
async def cyber_input_status(job_id: str):
    j = _CYBER_JOBS.get(job_id)
    if not j:
        return {"status": "not_found"}
    r = j.get("result")
    return {"status": j["status"], "log": j["log"], "progress": j["progress"], "cuentas": (r["conteos"].get("cuentas") if r else None),
            "resumen": r["resumen"] if r else None, "avisos": r["avisos"] if r else None}


@app.get("/cyber/input/csv")
async def cyber_input_csv(job_id: str):
    r = (_CYBER_JOBS.get(job_id) or {}).get("result")
    if not r:
        raise HTTPException(status_code=404, detail="Ese insumo no existe o todavía no terminó.")
    return Response(cyber_input.a_csv(r["filas"]), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="cyber_2026_input.csv"'})


@app.get("/cyber/input/descartadas")
async def cyber_input_descartadas(job_id: str):
    """Qué publicaciones quedaron afuera del insumo (o sin costo) y por qué: sin SKU, SKU no encontrado en Ecom, sin stock."""
    r = (_CYBER_JOBS.get(job_id) or {}).get("result")
    if not r:
        raise HTTPException(status_code=404, detail="Ese insumo no existe o todavía no terminó.")
    return Response(cyber_input.descartadas_a_csv(r["descartadas"]), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="cyber_2026_descartadas.csv"'})


@app.get("/cyber/input/reglas")
async def cyber_input_reglas(job_id: str | None = None):
    """Reglas de precio del Cyber como parámetros (`cyber_2026_reglas.json`) y, si se pasa el insumo, su resumen por grupo."""
    r = (_CYBER_JOBS.get(job_id or "") or {}).get("result")
    return {"reglas": cyber_input.REGLAS, "resumen": r["resumen"] if r else None, "columnas": cyber_input.COLUMNAS}
