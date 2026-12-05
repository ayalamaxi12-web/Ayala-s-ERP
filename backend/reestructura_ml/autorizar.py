"""`python -m reestructura_ml autorizar --cuenta IT|MT` — flujo OAuth de Mercado Libre con la app PROPIA de este proceso (no la del ERP).

Variables (solo estas; `ML_APP_ID` / `ML_CLIENT_SECRET` del ERP no se leen acá):
- `REESTRUCTURA_ML_APP_ID`, `REESTRUCTURA_ML_CLIENT_SECRET`: credenciales de la app nueva de ML.
- `REESTRUCTURA_ML_REDIRECT_URI` (opcional): la redirect_uri registrada en esa app; por defecto `https://localhost/`. Tiene que ser IDÉNTICA a la registrada (ML la compara
  carácter por carácter) y se usa igual al pedir el code y al canjearlo.

Pasos: imprime la URL de autorización (lleva el App ID, que no es secreto) -> se abre iniciando sesión con la cuenta pedida -> ML redirige a la redirect_uri con `?code=TG-...`
(aunque la página no cargue, el code está en la barra de direcciones) -> se pega el code (o la URL completa) -> se canjea por access y refresh token -> `GET /users/me`
confirma que la sesión fue la cuenta pedida (IT 115764017 / MT 34801784; si fue la otra, lo avisa y NO guarda nada) -> se guarda en `tokens_ml.json` (permisos 600, en .gitignore).
El code vale pocos minutos y se usa una sola vez. Nunca se imprimen tokens ni secrets. Para que ML entregue refresh token, la app debe tener el permiso «offline access».
"""
from __future__ import annotations

import os
import secrets
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from ml_auth import SELLERS

from .tokens import API, ENV_APP_ID, ENV_SECRETO, GestorTokens, NOMBRE_CUENTA, TokenError

ENV_REDIRECT = "REESTRUCTURA_ML_REDIRECT_URI"
REDIRECT_DEFECTO = "https://localhost/"
URL_AUTH = "https://auth.mercadolibre.com.ar/authorization"


def url_autorizacion(app_id: str, redirect_uri: str, state: str) -> str:
    return f"{URL_AUTH}?{urlencode({'response_type': 'code', 'client_id': app_id, 'redirect_uri': redirect_uri, 'state': state})}"


def extraer_code(texto: str, state: str | None = None) -> str:
    """Acepta el code suelto o la URL completa a la que redirigió ML (`...?code=TG-...&state=...`). Si trae `state` y no coincide, se rechaza."""
    t = (texto or "").strip().strip("'\"")
    if "code=" in t:
        q = parse_qs(urlparse(t).query or t.split("?", 1)[-1])
        if state and q.get("state") and q["state"][0] != state:
            raise TokenError("El `state` de la URL pegada no coincide con el de esta autorización (¿es de otra corrida?). Volvé a empezar.")
        t = (q.get("code") or [""])[0]
    if not t or " " in t:
        raise TokenError("No encontré el code. Pegá el valor de `code=` (empieza con TG-) o la URL completa a la que te redirigió Mercado Libre.")
    return t


def autorizar(cuenta: str, gestor: GestorTokens, env: dict | None = None, leer: Callable[[str], str] | None = None, decir: Callable[[str], None] = print,
              post_fn: Callable | None = None, get_fn: Callable | None = None, state: str | None = None) -> int:
    """0 = autorizada y guardada; 1 = no se guardó nada (con el motivo dicho, sin secretos)."""
    env = os.environ if env is None else env
    post_fn, get_fn, leer = post_fn or requests.post, get_fn or requests.get, leer or input
    app_id, secreto, redirect = env.get(ENV_APP_ID), env.get(ENV_SECRETO), env.get(ENV_REDIRECT) or REDIRECT_DEFECTO
    if not app_id or not secreto:
        decir(f"Faltan las variables {ENV_APP_ID} y/o {ENV_SECRETO} (las de la app NUEVA de ML, no las del ERP).")
        return 1
    state = state or secrets.token_urlsafe(12)
    nombre = NOMBRE_CUENTA[cuenta]
    decir(f"Autorizando {nombre} (user_id {SELLERS[cuenta]}).\n"
          f"1) Cerrá sesión en Mercado Libre o abrí una ventana privada, e iniciá sesión con la cuenta {nombre}.\n"
          f"2) Abrí esta URL y aceptá los permisos:\n\n   {url_autorizacion(app_id, redirect, state)}\n\n"
          f"3) ML te redirige a {redirect}?code=TG-... (aunque la página no cargue). Copiá el code o la URL completa.\n"
          f"   La redirect_uri tiene que estar registrada EXACTAMENTE así en la app de ML ({redirect}).")
    try:
        code = extraer_code(leer("Pegá el code (o la URL de retorno): "), state)
        r = post_fn(f"{API}/oauth/token", data={"grant_type": "authorization_code", "client_id": app_id, "client_secret": secreto, "code": code, "redirect_uri": redirect}, timeout=20)
        if r.status_code != 200:
            try:
                motivo = str((r.json() or {}).get("error") or "")[:60]
            except ValueError:
                motivo = ""
            raise TokenError(f"ML rechazó el canje (HTTP {r.status_code}{' ' + motivo if motivo else ''}). Causas típicas: code vencido o ya usado, redirect_uri distinta de la registrada, "
                             f"o App ID / secret incorrectos. Volvé a generar el code.")
        d = r.json()
        access, refresh = d.get("access_token"), d.get("refresh_token")
        if not access:
            raise TokenError("ML no devolvió access token.")
        if not refresh:
            raise TokenError("ML no devolvió refresh token: activá el permiso «offline access» en la app de ML y volvé a autorizar.")
        me = get_fn(f"{API}/users/me", headers={"Authorization": f"Bearer {access}"}, timeout=20)
        if me.status_code != 200:
            raise TokenError(f"No pude verificar la cuenta: GET /users/me respondió HTTP {me.status_code}. No se guardó nada.")
        m = me.json()
        uid, nick = str(m.get("id")), m.get("nickname")
    except (TokenError, requests.RequestException) as e:
        decir(f"ERROR: {gestor.sin_secretos(str(e))}")
        return 1
    if uid != SELLERS[cuenta]:
        otra = next((c for c, sid in SELLERS.items() if sid == uid), None)
        decir(f"ATENCIÓN: iniciaste sesión con " + (f"la OTRA cuenta ({NOMBRE_CUENTA[otra]}, user_id {uid}, {nick})" if otra else f"una cuenta que no es IT ni MT (user_id {uid}, {nick})")
              + f", no con {nombre}. NO se guardó nada. Cerrá sesión en Mercado Libre (o usá una ventana privada), iniciá con {nombre} y volvé a correr "
              f"`autorizar --cuenta {cuenta}` (el code de recién ya se usó).")
        return 1
    gestor.guardar_autorizado(cuenta, refresh, access, d.get("expires_in", 21600), uid, nick)
    decir(f"Listo: {nombre} verificada (user_id {uid}, {nick}). Tokens guardados en {gestor.ruta} (permisos 600). No se imprimen.")
    return 0
