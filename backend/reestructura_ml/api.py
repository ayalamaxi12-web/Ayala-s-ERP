"""Rutas de «Reestructura ML» (`/reestructura-ml/*`). Se autentican con la SESIÓN del usuario (Authorization: Bearer, ver `usuarios_erp.py`):

- ver el estado y editar lo editable: cualquier usuario con el módulo `reestructura-ml` tildado (el admin los tiene todos);
- iniciar / reanudar / cancelar la extracción (y, en etapas siguientes, cambiar parámetros o aprobar ejecución): SOLO el administrador.

Todo lo de esta etapa es SOLO LECTURA sobre Mercado Libre. Los POST además exigen `X-ERP-Key` como el resto de las escrituras del ERP.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from . import servicio

MODULO = "reestructura-ml"
router = APIRouter(prefix="/reestructura-ml", tags=["reestructura-ml"])


def _usuario(request: Request, solo_admin: bool = False) -> dict:
    import usuarios_erp as UE
    from rentabilidad import db as _db
    h = request.headers.get("authorization") or ""
    token = h[7:].strip() if h.lower().startswith("bearer ") else ""
    if not token:   # distinto de «sesión vencida»: acá el navegador no mandó (o mandó mal) el Authorization, y la pantalla lo dice
        raise HTTPException(status_code=401, detail="Falta la sesión: la solicitud no trajo el encabezado «Authorization: Bearer …».")
    try:
        u = UE.exigir_admin(_db.sesion, token) if solo_admin else UE.usuario_de_token(_db.sesion, token)
    except UE.CredencialesInvalidas as ex:
        raise HTTPException(status_code=401, detail=str(ex))
    except UE.NoAutorizado as ex:
        raise HTTPException(status_code=403, detail=str(ex))
    except UE.SesionNoConfigurada as ex:
        raise HTTPException(status_code=503, detail=str(ex))
    if MODULO not in u["modulos"]:
        raise HTTPException(status_code=403, detail="Tu usuario no tiene el módulo «Reestructura ML».")
    return u


@router.get("/estado")
async def estado(request: Request, corrida: str | None = None):
    """La corrida en curso (o la última): etapa, cuenta, avance, publicaciones bajadas por cuenta y fallos. Para consultar el progreso."""
    _usuario(request)
    return await run_in_threadpool(lambda: servicio.estado(corrida_id=corrida))


@router.post("/extraccion/iniciar")
async def iniciar(request: Request):
    u = _usuario(request, solo_admin=True)
    try:
        b = await request.json()
    except ValueError:
        b = {}
    b = b if isinstance(b, dict) else {}
    cuentas = [c for c in (b.get("cuentas") or servicio.CUENTAS_DEFECTO) if c in servicio.CUENTAS_DEFECTO]
    pasos = [p for p in (b.get("pasos") or servicio.PASOS_DEFECTO) if p in servicio.PASOS_DEFECTO]
    if not cuentas or not pasos:
        raise HTTPException(status_code=422, detail="Cuentas o pasos inválidos.")
    from rentabilidad import db as _db
    try:
        cid = await run_in_threadpool(lambda: servicio.iniciar(_db.sesion, u["usuario"], cuentas=cuentas, pasos=pasos))
    except servicio.Ocupado as ex:
        raise HTTPException(status_code=409, detail=str(ex))
    return {"ok": True, "corrida": cid}


@router.post("/extraccion/reanudar")
async def reanudar(request: Request):
    _usuario(request, solo_admin=True)
    from rentabilidad import db as _db
    try:
        cid = await run_in_threadpool(lambda: servicio.reanudar(_db.sesion))
    except servicio.NoEncontrada as ex:
        raise HTTPException(status_code=404, detail=str(ex))
    except servicio.Ocupado as ex:
        raise HTTPException(status_code=409, detail=str(ex))
    return {"ok": True, "corrida": cid}


@router.post("/extraccion/cancelar")
async def cancelar(request: Request):
    _usuario(request, solo_admin=True)
    from rentabilidad import db as _db
    return {"ok": await run_in_threadpool(lambda: servicio.cancelar(_db.sesion))}
