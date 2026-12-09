"""Rutas de «Limpieza ML» (`/limpieza-ml/*`), fase 1: SOLO guardan decisiones en el ERP; no hay ningún camino hacia Mercado Libre.

Permisos (misma identidad que el resto del ERP, ver `reestructura_ml/api.py`): leer y decidir = usuario con el módulo `limpieza-ml` (o cualquiera mientras el ERP no tiene usuarios);
sincronizar = admin; deshacer = quien decidió, o el admin. En ERP abierto «quién soy» es el selector de la pantalla (`usuario`, uno de los responsables); con login manda la sesión.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import excel, servicio

MODULO = "limpieza-ml"
router = APIRouter(prefix="/limpieza-ml", tags=["limpieza-ml"])


def _identidad(request: Request, usuario_cuerpo: str = "", solo_admin: bool = False) -> dict:
    """-> {nombre, es_admin, abierto}. Lanza 401/403/400 como las demás pantallas."""
    import usuarios_erp as UE
    from rentabilidad import db as _db
    h = request.headers.get("authorization") or ""
    token = h[7:].strip() if h.lower().startswith("bearer ") else ""
    try:
        if not token:
            if UE.estado(_db.sesion)["login_requerido"]:
                raise HTTPException(status_code=401, detail="Falta la sesión: la solicitud no trajo el encabezado «Authorization: Bearer …».")
            if solo_admin and usuario_cuerpo not in servicio.ADMINS_MODO_ABIERTO:
                raise HTTPException(status_code=403, detail="Esto lo hace el administrador.")
            return {"nombre": usuario_cuerpo or "", "es_admin": usuario_cuerpo in servicio.ADMINS_MODO_ABIERTO, "abierto": True}
        u = UE.exigir_admin(_db.sesion, token) if solo_admin else UE.usuario_de_token(_db.sesion, token)
    except UE.CredencialesInvalidas as ex:
        raise HTTPException(status_code=401, detail=str(ex))
    except UE.NoAutorizado as ex:
        raise HTTPException(status_code=403, detail=str(ex))
    except UE.SesionNoConfigurada as ex:
        raise HTTPException(status_code=503, detail=str(ex))
    if MODULO not in u["modulos"]:
        raise HTTPException(status_code=403, detail="Tu usuario no tiene el módulo «Limpieza ML».")
    return {"nombre": u.get("nombre") or u.get("usuario") or "", "es_admin": u.get("rol") == "admin", "abierto": False}


def _quien(request: Request, usuario: str, necesaria: bool = True, solo_admin: bool = False) -> dict:
    ident = _identidad(request, usuario, solo_admin)
    if ident["abierto"]:
        if usuario and usuario not in servicio.RESPONSABLES:
            raise HTTPException(status_code=400, detail="«Quién soy» no es uno de los responsables.")
        if necesaria and not usuario:
            raise HTTPException(status_code=400, detail="Elegí arriba quién sos (Natalia, Maca, Maxi Inglese o Maxx) antes de decidir: queda registrado.")
    return ident


def _err(ex: servicio.ErrorLimpieza):
    return HTTPException(status_code=ex.status, detail={"mensaje": str(ex), "codigo": ex.codigo, "detalle": ex.detalle})


class Filtros(BaseModel):
    estado: str = "pendientes"          # pendientes | decididas | todas
    cuenta: str = ""
    categoria_id: str = ""
    estado_ml: str = ""
    pausadas_sin_stock: bool = False
    visitas_min: int | None = None
    visitas_max: int | None = None
    edad_min: int | None = None
    responsable: str = ""               # '' | 'sin' | nombre
    mis: bool = False
    q: str = ""
    orden: str = "edad"


class Seleccion(BaseModel):
    usuario: str = ""
    ids: list[str] = Field(default_factory=list)
    filtros: Filtros | None = None      # con ids vacío = «todo lo filtrado»
    accion: str = "eliminar"
    confirmo_ventas_90: bool = False
    confirmo_unica_activa: bool = False
    nota: str = ""
    esperado: int | None = None
    responsable: str = ""


def _f(sel: Seleccion) -> dict | None:
    return sel.filtros.model_dump(exclude_defaults=False) if sel.filtros is not None else None


@router.get("/resumen")
async def resumen(request: Request, usuario: str = ""):
    ident = _quien(request, usuario, necesaria=False)
    from rentabilidad import db as _db
    return await run_in_threadpool(lambda: servicio.resumen(_db.sesion, usuario if ident["abierto"] else ident["nombre"]))


@router.post("/sincronizar")
async def sincronizar(request: Request, sel: Seleccion):
    """Copia el último análisis a la base de «Limpieza ML» (admin). No pide nada a ML ni a Ecom; conserva las decisiones tomadas."""
    ident = _quien(request, sel.usuario, solo_admin=True)
    from rentabilidad import db as _db
    try:
        return await run_in_threadpool(lambda: servicio.sincronizar(_db.sesion, ident["nombre"]))
    except servicio.ErrorLimpieza as ex:
        raise _err(ex)


@router.post("/colas/eliminar")
async def cola_eliminar(request: Request, filtros: Filtros, usuario: str = "", pagina: int = 1, por_pagina: int = 50):
    ident = _quien(request, usuario, necesaria=False)
    from rentabilidad import db as _db
    quien = usuario if ident["abierto"] else ident["nombre"]
    return await run_in_threadpool(lambda: servicio.cola_eliminar(_db.sesion, filtros.model_dump(), quien, pagina, por_pagina))


@router.get("/colas/eliminar/categorias")
async def categorias(request: Request, usuario: str = ""):
    _quien(request, usuario, necesaria=False)
    from rentabilidad import db as _db
    return {"categorias": await run_in_threadpool(lambda: servicio.categorias_eliminar(_db.sesion))}


@router.post("/colas/eliminar/previsualizar")
async def previsualizar(request: Request, sel: Seleccion):
    ident = _quien(request, sel.usuario, necesaria=False)
    from rentabilidad import db as _db
    quien = sel.usuario if ident["abierto"] else ident["nombre"]
    try:
        return await run_in_threadpool(lambda: servicio.previsualizar(_db.sesion, sel.ids, _f(sel), quien, sel.accion))
    except servicio.ErrorLimpieza as ex:
        raise _err(ex)


@router.post("/colas/eliminar/decidir")
async def decidir(request: Request, sel: Seleccion):
    ident = _quien(request, sel.usuario)
    from rentabilidad import db as _db
    try:
        return await run_in_threadpool(lambda: servicio.decidir(_db.sesion, sel.ids, _f(sel), ident["nombre"], sel.accion, sel.confirmo_ventas_90, sel.confirmo_unica_activa, sel.nota, sel.esperado))
    except servicio.ErrorLimpieza as ex:
        raise _err(ex)


@router.post("/colas/eliminar/deshacer")
async def deshacer(request: Request, sel: Seleccion):
    ident = _quien(request, sel.usuario)
    from rentabilidad import db as _db
    return await run_in_threadpool(lambda: servicio.deshacer(_db.sesion, sel.ids, _f(sel), ident["nombre"], ident["es_admin"]))


@router.post("/colas/eliminar/responsable")
async def responsable(request: Request, sel: Seleccion):
    ident = _quien(request, sel.usuario)
    from rentabilidad import db as _db
    try:
        return await run_in_threadpool(lambda: servicio.asignar(_db.sesion, sel.ids, _f(sel), ident["nombre"], sel.responsable))
    except servicio.ErrorLimpieza as ex:
        raise _err(ex)


@router.get("/historial/{item_id}")
async def historial(request: Request, item_id: str, usuario: str = ""):
    _quien(request, usuario, necesaria=False)
    from rentabilidad import db as _db
    return {"historial": await run_in_threadpool(lambda: servicio.historial(_db.sesion, item_id))}


@router.get("/exportar.xlsx")
async def exportar(request: Request, usuario: str = ""):
    _quien(request, usuario, necesaria=False)
    from rentabilidad import db as _db

    def armar():
        return excel.generar(servicio.filas_exportar(_db.sesion))
    ruta = await run_in_threadpool(armar)
    return FileResponse(ruta, filename="limpieza_ml_decisiones.xlsx", media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
