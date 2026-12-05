"""
Autenticación OAuth de Mercado Libre — dos cuentas vendedoras (IT/MT).

Extraído de `main.py` (2026-08-20) para que módulos nuevos que necesiten
tokens de ML (ej. `ml_full.py`) puedan importarlo sin depender de `main.py`
y sin duplicar la lógica de refresh.

Refresh token compartido (2026-12-04). ML ROTA el refresh token en cada renovación
(el anterior queda inválido). Antes el nuevo se guardaba solo en `os.environ` del
proceso: el backend y el Cron (que comparten variables en Railway) se pisaban, y
tras cualquier reinicio se volvía al token de la variable, ya muerto → `invalid_grant`
y 401 en las dos cuentas. Ahora:

- El par vigente de cada cuenta vive en Postgres, tabla `ml_token_cuenta` (UNA fila
  por cuenta), compartida por todos los procesos.
- `ML_REFRESH_TOKEN` / `ML_REFRESH_TOKEN_2` son solo el valor INICIAL: siembran la
  fila si todavía no existe. Después se ignoran.
- Renovar es una sección crítica: se bloquea la fila (`SELECT … FOR UPDATE`) y, ya
  con el bloqueo, se mira de nuevo si otro proceso renovó mientras se esperaba; si
  el access token guardado sigue vigente se usa ese y NO se llama a ML. Así dos
  procesos nunca gastan el mismo refresh token a la vez.
- Modo en memoria (el de antes) SOLO si la tabla todavía no existe (desarrollo local,
  arranque previo a la migración). Con la base caída o la fila bloqueada de más NO
  se renueva por afuera: rotar el token sin guardarlo dejaría la fila con uno inválido.
- Reautorizar una cuenta: `guardar_autorizacion` (lo usa `POST /ml/exchange`).

Nunca se imprimen tokens: los logs llevan solo cuenta, estado HTTP y el código de error de ML.
"""
import os
import time
from datetime import datetime, timezone

import requests

SELLERS = {"IT": "115764017", "MT": "34801784"}

ML_TOKEN = os.getenv('ML_TOKEN', '')
REFRESH_TOKEN = os.getenv('ML_REFRESH_TOKEN', '')
APP_ID = os.getenv('ML_APP_ID', '')
CLIENT_SECRET = os.getenv('ML_CLIENT_SECRET', '')
ML_TOKEN_2 = os.getenv('ML_TOKEN_2', '')
REFRESH_TOKEN_2 = os.getenv('ML_REFRESH_TOKEN_2', '')

_token_cache = {'token': ML_TOKEN, 'expiry': 0}
_token_cache_2 = {'token': ML_TOKEN_2, 'expiry': 0}
_CACHES = {'IT': _token_cache, 'MT': _token_cache_2}
_ENV_REFRESH = {'IT': ('ML_REFRESH_TOKEN', REFRESH_TOKEN), 'MT': ('ML_REFRESH_TOKEN_2', REFRESH_TOKEN_2)}

MARGEN_SEG = 300            # un access token se considera vencido 5 min antes de tiempo
ESPERA_BLOQUEO_SEG = 20     # cuánto espera un proceso a que otro termine de renovar (> el timeout del pedido a ML)
REINTENTO_ERROR_SEG = 60    # tras un rechazo de ML no se vuelve a preguntar antes de esto (evita golpearlo en cada request)
_URL_TOKEN = 'https://api.mercadolibre.com/oauth/token'


class _SinBase(Exception):
    """La base compartida no está disponible: se usa el modo en memoria."""


def _ahora_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _pedir_token(datos: dict):
    """POST a ML. Devuelve (status, json|{}). Sin secretos en el log."""
    res = requests.post(_URL_TOKEN, data={'client_id': APP_ID, 'client_secret': CLIENT_SECRET, **datos}, timeout=10)
    try:
        cuerpo = res.json()
    except ValueError:
        cuerpo = {}
    return res.status_code, cuerpo


def _par_nuevo(cuerpo: dict):
    return cuerpo['access_token'], cuerpo.get('refresh_token') or '', time.time() + cuerpo.get('expires_in', 21600) - MARGEN_SEG


def _db():
    """Módulo de base, resuelto en cada llamada (los tests lo reemplazan)."""
    from rentabilidad import db
    return db


def _tabla_ausente(e) -> bool:
    """La tabla todavía no está migrada (arranque previo a la migración, desarrollo local): único caso en que se usa el modo en memoria."""
    msg = str(getattr(e, 'orig', e)).lower()
    return 'no such table' in msg or ('ml_token_cuenta' in msg and 'does not exist' in msg)


def _renovar_compartido(cuenta: str, extra_seg: float = 0):
    """Renueva (o reutiliza) el access token de la cuenta con la fila bloqueada. Devuelve (token, vence) o None si ML rechazó.
    `extra_seg`: el access token guardado se reutiliza solo si le queda más de eso (además del margen habitual); 0 = el comportamiento de siempre.
    Levanta `_SinBase` si no hay base utilizable."""
    from sqlalchemy import select, text
    from sqlalchemy.exc import IntegrityError, SQLAlchemyError
    from rentabilidad.models import MlTokenCuenta

    semilla = os.getenv(*_ENV_REFRESH[cuenta])
    try:
        with _db().sesion() as db:
            if db.bind.dialect.name == 'postgresql':
                db.execute(text(f"SET LOCAL lock_timeout = '{int(ESPERA_BLOQUEO_SEG)}s'"))
            consulta = select(MlTokenCuenta).where(MlTokenCuenta.cuenta == cuenta).with_for_update()
            fila = db.execute(consulta).scalar_one_or_none()
            if fila is None:
                if not semilla:
                    raise _SinBase(f'{cuenta}: sin fila ni variable de entorno para sembrarla')
                try:
                    with db.begin_nested():
                        db.add(MlTokenCuenta(cuenta=cuenta, refresh_token=semilla, origen='semilla', actualizado=_ahora_utc()))
                        db.flush()
                except IntegrityError:
                    pass  # otro proceso la sembró en este instante
                fila = db.execute(consulta).scalar_one()
            ahora = time.time()
            if fila.access_token and fila.expira_en > ahora + extra_seg:
                return fila.access_token, float(fila.expira_en)  # otro proceso ya renovó (o reautorizaron): no se gasta el refresh token
            if fila.ultimo_error and ahora - fila.error_en < REINTENTO_ERROR_SEG:
                return None
            if not fila.refresh_token:
                fila.ultimo_error, fila.error_en = 'sin refresh token: hay que reautorizar la cuenta', int(ahora)
                return None
            status, cuerpo = _pedir_token({'grant_type': 'refresh_token', 'refresh_token': fila.refresh_token})
            if status == 200 and cuerpo.get('access_token'):
                acceso, refresh, vence = _par_nuevo(cuerpo)
                fila.access_token, fila.expira_en = acceso, int(vence)
                if refresh:
                    fila.refresh_token = refresh
                fila.actualizado, fila.origen, fila.ultimo_error, fila.error_en = _ahora_utc(), 'renovacion', '', 0
                return acceso, vence
            fila.ultimo_error = f"{status} {cuerpo.get('error') or ''} {cuerpo.get('message') or ''}".strip()
            fila.error_en = int(ahora)
            print(f"[ml_auth] {cuenta}: ML rechazó la renovación ({fila.ultimo_error})")
            return None
    except _SinBase:
        raise
    except SQLAlchemyError as e:
        if _tabla_ausente(e):
            raise _SinBase(f'tabla ml_token_cuenta inexistente ({type(e).__name__})') from e
        # Base caída o bloqueo que no se liberó a tiempo: NO se renueva en memoria. Si se rotara el refresh token por afuera de la base, la fila quedaría
        # con uno ya inválido y habría que reautorizar. Se sigue con el access token que haya (o 401) y se reintenta en el próximo pedido.
        print(f"[ml_auth] {cuenta}: no se pudo usar la base compartida ({type(e).__name__}); sin renovar")
        return None


def _renovar_en_memoria(cuenta: str):
    """Comportamiento anterior (sin base): el refresh token rotado vive en `os.environ` de este proceso."""
    nombre, inicial = _ENV_REFRESH[cuenta]
    status, cuerpo = _pedir_token({'grant_type': 'refresh_token', 'refresh_token': os.getenv(nombre, inicial)})
    if status == 200 and cuerpo.get('access_token'):
        acceso, refresh, vence = _par_nuevo(cuerpo)
        if refresh:
            os.environ[nombre] = refresh
        return acceso, vence
    print(f"[ml_auth] {cuenta}: ML rechazó la renovación ({status} {cuerpo.get('error') or ''})")
    return None


def _token(cuenta: str) -> str:
    cache = _CACHES[cuenta]
    if time.time() < cache['expiry']:
        return cache['token']
    try:
        try:
            r = _renovar_compartido(cuenta)
        except _SinBase as e:
            print(f"[ml_auth] {cuenta}: base compartida no disponible, uso memoria ({e})")
            r = _renovar_en_memoria(cuenta)
        if r:
            cache['token'], cache['expiry'] = r
    except Exception as e:
        print(f"[ml_auth] {cuenta}: error al renovar ({type(e).__name__})")
    return cache['token']


MINIMO_LECTURA_SEG = 600    # `token_lectura`: si al access token le quedan menos de 10 min se renueva antes de devolverlo


def token_lectura(cuenta: str, minimo_seg: float = MINIMO_LECTURA_SEG):
    """Access token vigente de la cuenta y cuántos segundos le quedan, para quien necesita leer con él un rato largo (`GET /ml/auth/token-lectura`).
    Si le quedan menos de `minimo_seg` lo renueva con la misma lógica de siempre (fila compartida bloqueada, sin gastar el refresh token si otro proceso ya renovó).
    NUNCA devuelve ni imprime el refresh token. Devuelve (access_token, segundos_restantes) o None si no hay un access token vigente."""
    cache = _CACHES[cuenta]
    ahora = time.time()
    if cache['token'] and cache['expiry'] + MARGEN_SEG - ahora >= minimo_seg:
        return cache['token'], int(cache['expiry'] + MARGEN_SEG - ahora)
    try:
        try:
            r = _renovar_compartido(cuenta, extra_seg=minimo_seg - MARGEN_SEG)
        except _SinBase as e:
            print(f"[ml_auth] {cuenta}: base compartida no disponible, uso memoria ({e})")
            r = _renovar_en_memoria(cuenta)
        if r:
            cache['token'], cache['expiry'] = r
    except Exception as e:
        print(f"[ml_auth] {cuenta}: error al renovar ({type(e).__name__})")
    restante = int(cache['expiry'] + MARGEN_SEG - time.time()) if cache['token'] else 0
    return (cache['token'], restante) if restante > 0 else None


def get_ml_token():
    return _token('IT')


def get_ml_token_2():
    return _token('MT')


def ml_headers(account: str = "IT"):
    token = get_ml_token_2() if account == "MT" else get_ml_token()
    return {'Authorization': f'Bearer {token}', 'User-Agent': 'Mozilla/5.0'}


def token_de(account: str) -> str:
    return get_ml_token_2() if account == "MT" else get_ml_token()


# ── Reautorización y estado ──

def guardar_autorizacion(respuesta: dict) -> str:
    """Guarda el par que ML devolvió al canjear un `code` (grant `authorization_code`) en la fila de la cuenta dueña del token.
    La cuenta sale del `user_id` que devuelve ML, no de lo que pida el llamador: si no es IT ni MT se rechaza (ValueError) y no se toca nada.
    Devuelve 'IT' o 'MT'. Si la base falla, levanta: el llamador debe avisar que hay que repetir el proceso (el `code` ya se gastó)."""
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from rentabilidad.models import MlTokenCuenta

    cuenta = next((c for c, sid in SELLERS.items() if sid == str(respuesta.get('user_id'))), None)
    if not cuenta:
        raise ValueError('La cuenta de Mercado Libre que autorizó no es ninguna de las dos del ERP (IT / MT).')
    if not respuesta.get('access_token') or not respuesta.get('refresh_token'):
        raise ValueError('ML no devolvió un par de tokens completo.')
    acceso, refresh, vence = _par_nuevo(respuesta)
    with _db().sesion() as db:
        consulta = select(MlTokenCuenta).where(MlTokenCuenta.cuenta == cuenta).with_for_update()
        fila = db.execute(consulta).scalar_one_or_none()
        if fila is None:
            try:
                with db.begin_nested():
                    db.add(MlTokenCuenta(cuenta=cuenta))
                    db.flush()
            except IntegrityError:
                pass
            fila = db.execute(consulta).scalar_one()
        fila.access_token, fila.refresh_token, fila.expira_en = acceso, refresh, int(vence)
        fila.actualizado, fila.origen, fila.ultimo_error, fila.error_en = _ahora_utc(), 'reautorizacion', '', 0
    _CACHES[cuenta]['token'], _CACHES[cuenta]['expiry'] = acceso, vence
    return cuenta


def estado() -> list[dict]:
    """Estado por cuenta, SIN tokens: si hay fila, cuándo vence el access token, cuándo se renovó por última vez y el último rechazo de ML."""
    from sqlalchemy import select
    from rentabilidad.models import MlTokenCuenta

    out = []
    try:
        with _db().sesion() as db:
            filas = {f.cuenta: f for f in db.execute(select(MlTokenCuenta)).scalars()}
    except Exception as e:
        return [{'cuenta': c, 'seller_id': s, 'en_base': None, 'error_base': type(e).__name__} for c, s in SELLERS.items()]
    ahora = time.time()
    for c, s in SELLERS.items():
        f = filas.get(c)
        out.append({
            'cuenta': c, 'seller_id': s, 'en_base': f is not None,
            'access_vence_en_seg': (int(f.expira_en - ahora) if f and f.expira_en else None),
            'actualizado': (f.actualizado.isoformat() + 'Z' if f and f.actualizado else None),
            'origen': (f.origen or None) if f else None,
            'ultimo_error': (f.ultimo_error or None) if f else None,
            'requiere_reautorizar': bool(f and f.ultimo_error and ('invalid_grant' in f.ultimo_error or 'sin refresh' in f.ultimo_error)),
        })
    return out
