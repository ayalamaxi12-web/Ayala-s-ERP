"""`AlmacenDB`: la misma interfaz que `extraer.Almacen` (carpeta de archivos) pero guardando en la base del ERP, que sobrevive a los deploys de Railway.

- `items_<cuenta>.jsonl`  → tabla `rml_publicacion` (upsert por id de ML: la misma publicación nunca se duplica; `corrida_id` = última corrida que la bajó).
- `fallos.jsonl`          → tabla `rml_fallo`.
- cualquier otro nombre   → tabla `rml_checkpoint` (un registro por línea en los .jsonl, una sola fila en los .json).
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime

from sqlalchemy import delete, func, select

from rentabilidad.models import RmlCheckpoint, RmlFallo, RmlPublicacion

_ITEMS = re.compile(r"^items_([A-Z]+)\.jsonl$")


def _ahora() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class AlmacenDB:
    def __init__(self, sesion_fn, corrida_id: str):
        self.sesion, self.corrida = sesion_fn, corrida_id

    def existe(self, nombre: str) -> bool:
        with self.sesion() as db:
            m = _ITEMS.match(nombre)
            if m:
                q = select(func.count()).select_from(RmlPublicacion).where(RmlPublicacion.corrida_id == self.corrida, RmlPublicacion.cuenta == m.group(1))
            elif nombre == "fallos.jsonl":
                q = select(func.count()).select_from(RmlFallo).where(RmlFallo.corrida_id == self.corrida)
            else:
                q = select(func.count()).select_from(RmlCheckpoint).where(RmlCheckpoint.corrida_id == self.corrida, RmlCheckpoint.nombre == nombre)
            return bool(db.execute(q).scalar())

    def ids_items(self, cuenta: str) -> set[str]:
        """Solo los ids de las publicaciones bajadas (sin traer el JSON de cada una): para contar pendientes sin cargar todo en cada consulta del panel."""
        with self.sesion() as db:
            return set(db.execute(select(RmlPublicacion.item_id).where(RmlPublicacion.corrida_id == self.corrida, RmlPublicacion.cuenta == cuenta)).scalars())

    def leer_json(self, nombre: str, defecto=None):
        with self.sesion() as db:
            f = db.execute(select(RmlCheckpoint.datos).where(RmlCheckpoint.corrida_id == self.corrida, RmlCheckpoint.nombre == nombre)
                           .order_by(RmlCheckpoint.id.desc()).limit(1)).scalar()
        return defecto if f is None else json.loads(f)

    def escribir_json(self, nombre: str, obj) -> None:
        """Reemplaza el contenido en una sola transacción (o queda el anterior entero, o el nuevo entero)."""
        with self.sesion() as db:
            db.execute(delete(RmlCheckpoint).where(RmlCheckpoint.corrida_id == self.corrida, RmlCheckpoint.nombre == nombre))
            db.add(RmlCheckpoint(corrida_id=self.corrida, nombre=nombre, datos=json.dumps(obj, ensure_ascii=False)))

    def leer_jsonl(self, nombre: str) -> list[dict]:
        with self.sesion() as db:
            m = _ITEMS.match(nombre)
            if m:
                filas = db.execute(select(RmlPublicacion.datos).where(RmlPublicacion.corrida_id == self.corrida, RmlPublicacion.cuenta == m.group(1))
                                   .order_by(RmlPublicacion.item_id)).scalars().all()
                return [json.loads(x) for x in filas]
            if nombre == "fallos.jsonl":
                return [{"etapa": r.etapa, "cuenta": r.cuenta, "detalle": r.detalle, "error": r.error, "http_status": r.http_status, "cuerpo": r.cuerpo or "", "parametros": r.parametros or ""}
                        for r in db.execute(select(RmlFallo).where(RmlFallo.corrida_id == self.corrida).order_by(RmlFallo.id)).scalars()]
            filas = db.execute(select(RmlCheckpoint.datos).where(RmlCheckpoint.corrida_id == self.corrida, RmlCheckpoint.nombre == nombre)
                               .order_by(RmlCheckpoint.id)).scalars().all()
        return [json.loads(x) for x in filas]

    def anexar(self, nombre: str, obj: dict) -> None:
        with self.sesion() as db:
            m = _ITEMS.match(nombre)
            if m:
                fila = db.get(RmlPublicacion, obj["id"])
                if fila is None:
                    db.add(RmlPublicacion(item_id=obj["id"], corrida_id=self.corrida, cuenta=m.group(1), datos=json.dumps(obj, ensure_ascii=False), actualizado=_ahora()))
                else:
                    fila.corrida_id, fila.cuenta, fila.datos, fila.actualizado = self.corrida, m.group(1), json.dumps(obj, ensure_ascii=False), _ahora()
            elif nombre == "fallos.jsonl":
                db.add(RmlFallo(corrida_id=self.corrida, etapa=str(obj.get("etapa", ""))[:24], cuenta=str(obj.get("cuenta", ""))[:8],
                                detalle=str(obj.get("detalle", ""))[:300], error=str(obj.get("error", ""))[:120], creado=_ahora(),
                                http_status=obj.get("http_status") if isinstance(obj.get("http_status"), int) else None,
                                cuerpo=str(obj.get("cuerpo", ""))[:600], parametros=str(obj.get("parametros", ""))[:200]))
            else:
                db.add(RmlCheckpoint(corrida_id=self.corrida, nombre=nombre, datos=json.dumps(obj, ensure_ascii=False)))

    def ruta(self, nombre: str) -> str:
        raise NotImplementedError("AlmacenDB no tiene archivos: usá leer_json/leer_jsonl")
