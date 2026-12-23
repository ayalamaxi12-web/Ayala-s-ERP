"""Clave compartida (`X-ERP-Key`) para los endpoints del backend que escriben
o exponen credenciales.

Qué protege (ver `requiere_clave`):
  - todo POST / PUT / PATCH / DELETE (escrituras a ML, Ecom, Sheets, la base y
    los jobs que gastan recursos);
  - `GET /ml/token` (devuelve el token OAuth vivo de ML) y `GET /ml/auth/estado` (estado de las credenciales de ML);
  - `GET /ml-proxy` y toda ruta bajo `/ml-proxy/` (`all-ids`, `visits`: lecturas con el token del servidor);
  - `GET /competencia/analisis` (datos de competencia: precios de rivales, no son públicos);
  - `GET /competencia/publicaciones-propias` (usa el token de nuestras cuentas de ML);
  - `GET /fravega/catalogo` (costos y márgenes por SKU de Frávega);
  - `GET /proyeccion-2027/dashboard` y `/versiones` (márgenes y costos por SKU: datos sensibles) y `/transito` (pedidos a proveedores).

Modo aviso (`_avisar`): los GET que siguen abiertos (menos los exentos a propósito, `_GET_SIN_AVISO`) dejan una línea
`[auth] AVISO GET sin X-ERP-Key válida` en el log cuando llegan sin clave válida y `ERP_API_KEY` está activa. No bloquea nada:
es para revisar una semana de log antes de cerrar más prefijos (ver `docs/operations/GET_SIN_CLAVE.md`).

Qué NO protege (sigue abierto):
  - `/`, `/health`, `/tc/bna` y el resto de los GET de solo lectura;
  - `GET /rentabilidad/reporte/*`: tiene su propio `X-Reporte-Token`
    (`RENT_REPORTE_TOKEN`) y lo consume n8n -- no se toca;
  - OPTIONS (preflight de CORS).

Modo permisivo: si `ERP_API_KEY` NO está definida en el entorno, no se bloquea
nada y solo se loguea qué requests protegidos llegaron sin clave válida. Así se
puede desplegar el código antes de activar la clave. Definir `ERP_API_KEY`
(Railway → Variables) es lo que activa el bloqueo; borrarla lo desactiva.

Es middleware ASGI (no decoradores por endpoint) para que un endpoint nuevo
quede protegido por defecto.
"""
import hmac
import json
import os

HEADER_CLAVE = "x-erp-key"

_RUTAS_GET_PROTEGIDAS = ("/ml/token", "/ml/auth/estado", "/ml-proxy", "/competencia/analisis", "/competencia/publicaciones-propias", "/competencia/precio-ml", "/campanas/calendario", "/proyeccion-2027/dashboard", "/proyeccion-2027/versiones", "/proyeccion-2027/transito", "/fravega/catalogo", "/cyber/input/csv", "/cyber/input/reglas", "/cyber/input/descartadas", "/cyber/precios/otra-cuenta", "/cyber/monitoreo/dia", "/tactica/pedidos/explorar", "/tactica/pedidos/valores", "/tactica/pendientes/mail", "/tactica/pendientes/historial")
# Prefijos de GET que SIEMPRE exigen clave (con o sin sub-rutas): `/ml-proxy/all-ids/{seller}` y `/ml-proxy/visits` usan el token ML del servidor y el frontend/scraper no las llaman.
_PREFIJOS_GET_PROTEGIDOS = ("/ml-proxy",)
# GET que quedan abiertos A PROPÓSITO (no entran al modo aviso): salud, tipo de cambio, redirección de reautorización de ML (el navegador no manda cabeceras),
# `/auth/*` (sesión propia), los reportes de n8n (su propio token) y la documentación de FastAPI.
_GET_SIN_AVISO = ("/", "/health", "/tc/bna", "/ml/auth/login", "/auth", "/rentabilidad/reporte", "/docs", "/openapi.json", "/redoc")
RUTA_PICKING = "/picking/"
RUTAS_SESION = ("/auth/login", "/auth/cambiar-clave", "/auth/usuarios")      # usuarios y accesos: se autentican con su propia sesión (Authorization: Bearer), no con X-ERP-Key. `/auth/check` (verifica la clave compartida) NO está acá
_METODOS_ESCRITURA = ("POST", "PUT", "PATCH", "DELETE")

_MAX_AVISADOS = 500
_avisados: set = set()
_MAX_AVISADOS_GET = 2000
_avisados_get: set = set()


def requiere_clave(metodo: str, path: str) -> bool:
    """True si ese método + ruta es de los que exigen `X-ERP-Key`."""
    metodo = metodo.upper()
    if (path.rstrip("/") or "/").startswith(RUTA_PICKING):
        return False        # el picking del depósito tiene su propia clave (PICKING_KEY), que solo sirve para registrar pickeos
    p0 = path.rstrip("/") or "/"
    if any(p0 == r or p0.startswith(r + "/") for r in RUTAS_SESION):
        return False        # login y administración de usuarios: se autentican con la sesión (ver usuarios_erp.py)
    if metodo in _METODOS_ESCRITURA:
        return True
    if metodo in ("GET", "HEAD"):
        p = path.rstrip("/") or "/"
        return p in _RUTAS_GET_PROTEGIDAS or any(p == r or p.startswith(r + "/") for r in _PREFIJOS_GET_PROTEGIDOS)
    return False


def es_get_de_aviso(metodo: str, path: str) -> bool:
    """True si es un GET que hoy responde sin clave y NO está exento a propósito: son los que el modo aviso deja registrados."""
    if metodo.upper() not in ("GET", "HEAD") or requiere_clave(metodo, path):
        return False
    p = path.rstrip("/") or "/"
    if (p + "/").startswith(RUTA_PICKING):
        return False
    return not any(p == r or (r != "/" and p.startswith(r + "/")) for r in _GET_SIN_AVISO)


def _normalizar(path: str) -> str:
    """Agrupa los ids (segmentos con dígitos o muy largos) para que el log no se llene de rutas casi iguales."""
    return "/".join("{id}" if (any(c.isdigit() for c in seg) or len(seg) > 24) else seg for seg in path.split("/"))


def _agente(ua: str) -> str:
    """Solo la familia del cliente (n8n, python, navegador…), sin la versión completa: sirve para saber QUIÉN llama, no para identificar personas."""
    u = (ua or "").lower()
    for k in ("n8n", "python-requests", "python-httpx", "httpx", "curl", "node", "axios", "postman", "mozilla"):
        if k in u:
            return k
    return "otro" if u else "-"


def clave_valida(esperada: str, recibida: str | None) -> bool:
    if not recibida:
        return False
    return hmac.compare_digest(recibida.encode("utf-8"), esperada.encode("utf-8"))


class ClaveERPMiddleware:
    """Middleware ASGI. Leer `ERP_API_KEY` en cada request (no al importar)
    para que tests y cambios de entorno no dependan del orden de import."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _avisar(scope) -> None:
        """MODO AVISO (no bloquea nada): con `ERP_API_KEY` activa, deja en el log una línea por (ruta, origin, cliente) cuando un GET abierto llega SIN clave válida.
        Sirve para saber, antes de cerrar un prefijo, quién lo llama sin clave (n8n, scripts). No registra query, cabeceras ni claves."""
        esperada = os.environ.get("ERP_API_KEY", "").strip()
        if not esperada:
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if clave_valida(esperada, headers.get(HEADER_CLAVE)):
            return
        ruta = _normalizar(scope["path"])
        origin = headers.get("origin", "-")
        agente = _agente(headers.get("user-agent", ""))
        k = ("GET", ruta, origin, agente)
        if k in _avisados_get or len(_avisados_get) >= _MAX_AVISADOS_GET:
            return
        _avisados_get.add(k)
        print(f"[auth] AVISO GET sin X-ERP-Key válida (hoy responde igual): {ruta} origin={origin} cliente={agente} "
              f"clave={'invalida' if headers.get(HEADER_CLAVE) else 'ausente'}")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not requiere_clave(scope["method"], scope["path"]):
            if scope["type"] == "http" and es_get_de_aviso(scope["method"], scope["path"]):
                self._avisar(scope)
            await self.app(scope, receive, send)
            return

        esperada = os.environ.get("ERP_API_KEY", "").strip()
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        ok = bool(esperada) and clave_valida(esperada, headers.get(HEADER_CLAVE))

        if ok:
            await self.app(scope, receive, send)
            return

        if not esperada:
            # Modo permisivo: pasa, pero deja rastro de quién todavía llama sin clave.
            clave_log = (scope["method"], scope["path"])
            if clave_log not in _avisados and len(_avisados) < _MAX_AVISADOS:
                _avisados.add(clave_log)
                print(f"[auth] PERMISIVO (ERP_API_KEY sin definir): {scope['method']} {scope['path']} "
                      f"sin clave verificada, origin={headers.get('origin', '-')}")
            await self.app(scope, receive, send)
            return

        detalle = "Clave del backend faltante o inválida (header X-ERP-Key)."
        cuerpo = json.dumps({"detail": detalle}).encode()
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(cuerpo)).encode())]})
        await send({"type": "http.response.body", "body": cuerpo})
