"""Rutas de «Reestructura ML» (`/reestructura-ml/*`). Se autentican con la SESIÓN del usuario (Authorization: Bearer, ver `usuarios_erp.py`):

- ver el estado y editar lo editable: cualquier usuario con el módulo `reestructura-ml` tildado (el admin los tiene todos) — o cualquiera mientras el ERP siga abierto, como las demás pantallas;
- iniciar / reanudar / cancelar la extracción (y, en etapas siguientes, cambiar parámetros o aprobar ejecución): SOLO el administrador.

Todo lo de esta etapa es SOLO LECTURA sobre Mercado Libre. Los POST además exigen `X-ERP-Key` como el resto de las escrituras del ERP.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.concurrency import run_in_threadpool

from . import servicio

MODULO = "reestructura-ml"
USUARIO_SIN_LOGIN = "sin login"
router = APIRouter(prefix="/reestructura-ml", tags=["reestructura-ml"])


def _usuario(request: Request, solo_admin: bool = False) -> dict:
    """Identidad igual que el resto del ERP (`/auth/yo`, `_auth` de main.py): el front agrega `Authorization: Bearer <token de sesión>` SOLO si hay una sesión abierta.

    - ERP con usuarios (`login_requerido` True): hace falta sesión; ver estado = módulo tildado (o admin); acciones = solo admin.
    - ERP abierto (todavía no hay usuarios, `login_requerido` False — es como están las demás pantallas): el front no manda token; leer y las acciones (iniciar, reanudar,
      cancelar, editar decisiones) alcanzan con lo mismo que las otras pantallas (los POST exigen X-ERP-Key) y el usuario del historial es «sin login».
      En cuanto el ERP tiene usuarios (`login_requerido` True) las acciones vuelven a requerir admin con sesión. Parámetros y aprobar ejecución (etapas siguientes) seguirán siendo solo admin con sesión."""
    import usuarios_erp as UE
    from rentabilidad import db as _db
    h = request.headers.get("authorization") or ""
    token = h[7:].strip() if h.lower().startswith("bearer ") else ""
    try:
        if not token:
            if UE.estado(_db.sesion)["login_requerido"]:
                raise HTTPException(status_code=401, detail="Falta la sesión: la solicitud no trajo el encabezado «Authorization: Bearer …».")
            return {"usuario": USUARIO_SIN_LOGIN, "rol": "abierto", "modulos": [MODULO]}   # ERP abierto: manda X-ERP-Key (los POST la exigen); el historial queda como «sin login»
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


@router.post("/extraccion/reintentar-fallos")
async def reintentar_fallos(request: Request):
    """Vuelve a pedir solo lo pendiente (sin repetir lo bajado). Solo admin; funciona aunque la corrida figure «Completa». Solo lectura sobre ML."""
    _usuario(request, solo_admin=True)
    from rentabilidad import db as _db
    try:
        r = await run_in_threadpool(lambda: servicio.reintentar_fallos(_db.sesion))
    except servicio.NoEncontrada as ex:
        raise HTTPException(status_code=404, detail=str(ex))
    except servicio.Ocupado as ex:
        raise HTTPException(status_code=409, detail=str(ex))
    return {"ok": True, **r}


@router.post("/extraccion/cancelar")
async def cancelar(request: Request):
    _usuario(request, solo_admin=True)
    from rentabilidad import db as _db
    return {"ok": await run_in_threadpool(lambda: servicio.cancelar(_db.sesion))}


@router.post("/probar-conexion")
async def probar_conexion(request: Request):
    """Muestra chica (5 publicaciones por cuenta) contra la API real de ML, etapa por etapa: qué responde cada pedido, con código HTTP y cuerpo (sin tokens). Solo lectura. Solo admin."""
    _usuario(request, solo_admin=True)
    try:
        b = await request.json()
    except ValueError:
        b = {}
    cuentas = [c for c in ((b or {}).get("cuentas") or servicio.CUENTAS_DEFECTO) if c in servicio.CUENTAS_DEFECTO] if isinstance(b, dict) else list(servicio.CUENTAS_DEFECTO)
    from .prueba import probar
    return await run_in_threadpool(lambda: probar(cuentas or servicio.CUENTAS_DEFECTO))


# ── etapa 2: análisis sobre la corrida guardada (solo lectura sobre ML y Ecom) ───────────────────────────────
def _corrida_ultima(sesion_fn) -> tuple[str, str]:
    from sqlalchemy import select
    from rentabilidad.models import RmlCorrida
    with sesion_fn() as db:
        c = db.execute(select(RmlCorrida).order_by(RmlCorrida.creado.desc()).limit(1)).scalar()
        if c is None:
            raise HTTPException(status_code=404, detail="Todavía no hay una extracción para analizar.")
        return c.id, c.estado


@router.post("/analisis/ejecutar")
async def analisis_ejecutar(request: Request):
    """Corre el análisis sobre la última corrida y guarda el resultado. Solo admin. No pide nada a ML ni a Ecom."""
    _usuario(request, solo_admin=True)
    from rentabilidad import db as _db
    from . import analisis_db
    cid, estado = _corrida_ultima(_db.sesion)
    if estado == "en_curso":
        raise HTTPException(status_code=409, detail="La extracción sigue en curso: esperá a que termine para analizar.")
    try:
        r = await run_in_threadpool(lambda: analisis_db.ejecutar_analisis(_db.sesion, cid))
    except ValueError as ex:
        raise HTTPException(status_code=409, detail=str(ex))
    return {"ok": True, "resumen": {**r, "estado_corrida": estado}}


@router.get("/analisis")
async def analisis_resumen(request: Request):
    _usuario(request)
    from rentabilidad import db as _db
    from . import analisis_db
    cid, estado = _corrida_ultima(_db.sesion)
    r = await run_in_threadpool(lambda: analisis_db.leer_resumen(_db.sesion, cid))
    return {"resumen": r and {**r, "estado_corrida": estado}}


@router.get("/analisis/filas")
async def analisis_filas(request: Request, cuenta: str = "", decision: str = "", clase: str = "", q: str = "", pagina: int = 1, por_pagina: int = 50):
    _usuario(request)
    from rentabilidad import db as _db
    from . import analisis_db
    cid, _e = _corrida_ultima(_db.sesion)
    return await run_in_threadpool(lambda: analisis_db.leer_filas(_db.sesion, cid, cuenta or None, decision or None, clase or None, q, pagina, por_pagina))


@router.get("/analisis/excel")
async def analisis_excel(request: Request):
    """Planilla con fórmulas vivas (parámetros editables), armada desde lo guardado."""
    _usuario(request)
    from rentabilidad import db as _db
    from . import analisis_db
    cid, _e = _corrida_ultima(_db.sesion)
    try:
        ruta = await run_in_threadpool(lambda: analisis_db.excel(_db.sesion, cid))
    except Exception as ex:
        raise HTTPException(status_code=409, detail=f"No se pudo armar la planilla: {type(ex).__name__}")
    return FileResponse(ruta, filename="reestructura_ml.xlsx", media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
