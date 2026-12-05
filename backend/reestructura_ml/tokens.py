"""Tokens de Mercado Libre para `reestructura_ml` — con persistencia del refresh token rotado y mapeo de cuentas por `GET /users/me`.

`ml_auth.py` guarda el refresh token nuevo solo en `os.environ` y ML invalida el anterior al renovar: un proceso nuevo vuelve a arrancar con uno muerto. Este gestor
es propio de `reestructura_ml` (NO modifica `ml_auth.py` ni `os.environ`, así que el resto del ERP no cambia):

- Lee el refresh token de `tokens_ml.json` PRIMERO y, si no está, de la variable de entorno (`ML_REFRESH_TOKEN` / `ML_REFRESH_TOKEN_2`).
  Si la variable de entorno cambió desde que se guardó el archivo (token nuevo generado a mano), gana la variable.
- Al renovar, guarda el refresh token nuevo (y el access token con su vencimiento) en el archivo ANTES de usarlo, con escritura atómica y permisos 600.
- No asume cuál token es cuál cuenta: `resolver_cuentas()` hace `GET /users/me` con cada uno y lo cruza con `ml_auth.SELLERS`.
- NUNCA imprime ni registra tokens ni secrets: los mensajes de error llevan solo códigos HTTP/de ML, y `sin_secretos()` borra cualquier valor conocido de un texto.

Aviso operativo: si el backend del ERP (Railway) usa los MISMOS refresh tokens, renovarlos desde acá invalida los que tiene el backend (ML rota el token). Conviene usar tokens propios.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Callable

import requests

from ml_auth import SELLERS

API = "https://api.mercadolibre.com"
SLOTS = ("ML_REFRESH_TOKEN", "ML_REFRESH_TOKEN_2")
# Tokens de la app PROPIA de este proceso (`autorizar`): una entrada por cuenta en el archivo, renovados con REESTRUCTURA_ML_APP_ID / REESTRUCTURA_ML_CLIENT_SECRET (nunca con las del ERP).
SLOTS_PROPIOS = {"IT": "REESTRUCTURA_IT", "MT": "REESTRUCTURA_MT"}
ENV_APP_ID, ENV_SECRETO = "REESTRUCTURA_ML_APP_ID", "REESTRUCTURA_ML_CLIENT_SECRET"
ACCESS_ENV = {"ML_REFRESH_TOKEN": "ML_TOKEN", "ML_REFRESH_TOKEN_2": "ML_TOKEN_2"}
ARCHIVO_DEFECTO = "tokens_ml.json"
NOMBRE_CUENTA = {"IT": "IT (GROUP)", "MT": "MT (ARG)"}
MARGEN_VENCIMIENTO = 300  # segundos: se renueva un poco antes de que venza el access token


class TokenError(RuntimeError):
    """Problema con un token. El mensaje nunca contiene el token."""


def _sha(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()[:16]


class GestorTokens:
    def __init__(self, ruta: str | None = None, post_fn: Callable | None = None, get_fn: Callable | None = None,
                 ahora: Callable[[], float] = time.time, env: dict | None = None):
        self.ruta = os.path.abspath(ruta or os.getenv("REESTRUCTURA_TOKENS_ML") or ARCHIVO_DEFECTO)
        self._post = post_fn or requests.post
        self._get = get_fn or requests.get
        self._ahora = ahora
        self._env = env if env is not None else os.environ
        self.estado: dict = self._leer()
        self.mapa: dict[str, str] | None = None          # {"IT": slot, "MT": slot}
        self.detalle: dict[str, dict] = {}                # slot -> {user_id, nickname, cuenta, error}
        self.duplicados: list[str] = []

    # ── archivo ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def _leer(self) -> dict:
        try:
            with open(self.ruta, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _guardar(self) -> None:
        tmp = self.ruta + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.estado, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.ruta)
        os.chmod(self.ruta, 0o600)

    # ── tokens ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def _entrada(self, slot: str) -> dict | None:
        """Entrada del archivo para el slot, salvo que la variable de entorno haya cambiado desde que se guardó (token nuevo generado a mano: gana la variable)."""
        ent = self.estado.get(slot)
        env_rt = self._env.get(slot)
        if not ent or not ent.get("refresh_token"):
            return None
        if env_rt and ent.get("env_sha") != _sha(env_rt):
            return None
        return ent

    def access(self, slot: str) -> str:
        """Access token vigente del slot; si venció, renueva y guarda el refresh token rotado en el archivo antes de devolver nada."""
        ent = self._entrada(slot)
        if ent and ent.get("access_token") and ent.get("expiry", 0) - MARGEN_VENCIMIENTO > self._ahora():
            return ent["access_token"]
        rt = ent["refresh_token"] if ent else self._env.get(slot)
        if not rt:
            fallback = self._env.get(ACCESS_ENV.get(slot, ""))
            if fallback:
                return fallback   # sin refresh token: único recurso, el access token de la variable (puede estar vencido)
            raise TokenError(f"{slot}: no hay refresh token ni en {self.ruta} ni en la variable de entorno {slot}.")
        propio = slot in SLOTS_PROPIOS.values()
        app_id, secreto = (self._env.get(ENV_APP_ID), self._env.get(ENV_SECRETO)) if propio else (self._env.get("ML_APP_ID"), self._env.get("ML_CLIENT_SECRET"))
        if not app_id or not secreto:
            raise TokenError(f"Faltan {ENV_APP_ID} / {ENV_SECRETO} para renovar el token." if propio else "Faltan ML_APP_ID / ML_CLIENT_SECRET para renovar el token.")
        r = self._post(f"{API}/oauth/token", data={"grant_type": "refresh_token", "client_id": app_id, "client_secret": secreto, "refresh_token": rt}, timeout=20)
        if r.status_code != 200:
            try:
                motivo = str((r.json() or {}).get("error") or "")[:60]
            except ValueError:
                motivo = ""
            raise TokenError(f"{slot}: ML rechazó la renovación (HTTP {r.status_code}{' ' + motivo if motivo else ''}). Si el backend u otro proceso ya renovó este token, el que hay acá quedó "
                             f"invalidado: " + (f"volver a correr `autorizar --cuenta {slot[-2:]}`." if propio else f"generar uno nuevo y cargarlo en la variable {slot} (o borrar {os.path.basename(self.ruta)})."))
        d = r.json()
        env_rt = self._env.get(slot)
        self.estado[slot] = {"refresh_token": d.get("refresh_token") or rt, "access_token": d["access_token"], "expiry": self._ahora() + int(d.get("expires_in", 21600)),
                             "actualizado": datetime.now(timezone.utc).isoformat(timespec="seconds"), "env_sha": _sha(env_rt) if env_rt else None}
        self._guardar()
        return d["access_token"]

    def guardar_autorizado(self, cuenta: str, refresh_token: str, access_token: str, expires_in: int, user_id: str, nickname: str | None) -> None:
        """Guarda los tokens que dejó `autorizar` para la cuenta (ya verificada), en el archivo con permisos 600. Nunca los imprime."""
        slot = SLOTS_PROPIOS[cuenta]
        self.estado[slot] = {"refresh_token": refresh_token, "access_token": access_token, "expiry": self._ahora() + int(expires_in or 21600),
                             "actualizado": datetime.now(timezone.utc).isoformat(timespec="seconds"), "env_sha": None, "app": "reestructura", "user_id": str(user_id), "nickname": nickname}
        self.mapa = None   # el mapeo se vuelve a resolver con el token nuevo
        self._guardar()

    # ── cuentas ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def resolver_cuentas(self) -> dict[str, str]:
        """`GET /users/me` con el token de cada slot -> {"IT": slot, "MT": slot} según el user_id (no se asume cuál es cuál). `self.detalle` guarda user_id/nickname/errores."""
        self.mapa, self.detalle, self.duplicados = {}, {}, []
        propios = [s for s in SLOTS_PROPIOS.values() if (self.estado.get(s) or {}).get("refresh_token")]
        # Si las dos cuentas ya tienen token propio no se tocan las variables del ERP (renovarlas invalidaría las del backend).
        for slot in propios + list(SLOTS):
            if slot in SLOTS and all(c in self.mapa for c in ("IT", "MT")):
                break
            try:
                tok = self.access(slot)
                r = self._get(f"{API}/users/me", headers={"Authorization": f"Bearer {tok}"}, timeout=20)
                if r.status_code != 200:
                    raise TokenError(f"{slot}: GET /users/me respondió HTTP {r.status_code}.")
                d = r.json()
                uid = str(d.get("id"))
                cuenta = next((c for c, sid in SELLERS.items() if sid == uid), None)
                self.detalle[slot] = {"user_id": uid, "nickname": d.get("nickname"), "cuenta": cuenta, "error": None}
                if cuenta:
                    if cuenta in self.mapa and self.mapa[cuenta] in SLOTS_PROPIOS.values():
                        pass   # la del ERP y la propia de la misma cuenta: es lo esperado, gana la propia
                    elif cuenta in self.mapa:
                        self.duplicados.append(f"{slot} y {self.mapa[cuenta]} son de la misma cuenta ({cuenta})")
                    else:
                        self.mapa[cuenta] = slot
            except (TokenError, requests.RequestException) as e:
                self.detalle[slot] = {"user_id": None, "nickname": None, "cuenta": None, "error": self.sin_secretos(str(e))}
        self.estado["_cuentas"] = {s: {k: v for k, v in d.items() if k != "error"} for s, d in self.detalle.items() if not d["error"]}
        if self.estado.get("_cuentas") or self.estado.get(SLOTS[0]) or self.estado.get(SLOTS[1]):
            self._guardar()
        return self.mapa

    def token_de(self, cuenta: str) -> str:
        """Access token de la cuenta ("IT" / "MT") según el mapeo real; si ningún token le corresponde, falla (no hay fallback a una suposición)."""
        if self.mapa is None:
            self.resolver_cuentas()
        slot = self.mapa.get(cuenta)
        if slot is None:
            raise TokenError(f"Ningún token corresponde a {NOMBRE_CUENTA[cuenta]} (user_id {SELLERS[cuenta]}). Correr `cuentas` para ver a qué cuenta pertenece cada uno.")
        return self.access(slot)

    # ── informes ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def reporte_cuentas(self) -> list[str]:
        if self.mapa is None:
            self.resolver_cuentas()
        out = []
        for slot in self.detalle:
            d = self.detalle[slot]
            if d["error"]:
                out.append(f"{slot}: NO se pudo leer la cuenta — {d['error']}")
            elif d["cuenta"]:
                out.append(f"{slot}: user_id {d['user_id']}, nickname {d['nickname']}  ->  es {NOMBRE_CUENTA[d['cuenta']]}")
            else:
                out.append(f"{slot}: user_id {d['user_id']}, nickname {d['nickname']}  ->  NO coincide con IT ({SELLERS['IT']}) ni con MT ({SELLERS['MT']})")
        out += [f"AVISO: {x}" for x in self.duplicados]
        for c in ("IT", "MT"):
            if c not in self.mapa:
                out.append(f"AVISO: ningún token corresponde a {NOMBRE_CUENTA[c]} (user_id {SELLERS[c]}).")
        return out

    def informe(self) -> list[str]:
        """Dónde quedó el token vigente de cada cuenta (nunca el valor)."""
        cuenta_de = {slot: c for c, slot in (self.mapa or {}).items()}
        out = []
        for slot in [*SLOTS_PROPIOS.values(), *SLOTS]:
            if slot in SLOTS_PROPIOS.values() and not self.estado.get(slot):
                continue
            quien = f" [{NOMBRE_CUENTA[cuenta_de[slot]]}]" if slot in cuenta_de else ""
            if self._entrada(slot):
                out.append(f"{slot}{quien}: token vigente en {self.ruta} (renovado {self.estado[slot].get('actualizado', '?')})")
            elif self._env.get(slot):
                out.append(f"{slot}{quien}: token vigente en la variable de entorno {slot} (todavía no se renovó desde acá; el archivo no tiene uno propio)")
            else:
                out.append(f"{slot}{quien}: sin token (ni en {self.ruta} ni en la variable de entorno)")
        out.append("Nota: los tokens renovados quedan solo en ese archivo; ml_auth.py / os.environ no se tocaron, el backend del ERP no los ve.")
        return out

    def secretos(self) -> list[str]:
        vals = [self._env.get(k) for k in (*SLOTS, *ACCESS_ENV.values(), "ML_CLIENT_SECRET", ENV_SECRETO)]
        for slot in (*SLOTS, *SLOTS_PROPIOS.values()):
            ent = self.estado.get(slot) or {}
            vals += [ent.get("refresh_token"), ent.get("access_token")]
        return [v for v in vals if v and len(v) >= 8]

    def sin_secretos(self, texto: str) -> str:
        for v in self.secretos():
            texto = texto.replace(v, "***")
        return texto
