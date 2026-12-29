"""Rechequeo de ventas Ecom contra el ERP y el Sheet «Historial Automatizaciones» (pedido de Maxx, 2026-11-24).

La corrida diaria solo agrega al Sheet las órdenes CREADAS AYER y solo las ya cobradas: una orden que se cobra después, o que quedó afuera ese día, nunca llega. Por eso el ERP
muestra menos que la plataforma de Mercado Libre. Este módulo vuelve a pedirle a Ecom TODAS las órdenes de un rango y agrega **solo las que faltan**:

- **ERP (`venta_ecom`)**: las órdenes que no están. Además, una orden que estaba guardada como EXCLUIDA (no cobrada en ese momento) y ahora figura cobrada se reemplaza por la versión
  actual. Nada más se toca: las órdenes que ya están no se recalculan.
- **Sheet**: las órdenes cobradas (las que exporta `/reporte/ecom/ventas`) cuyo «Numero Orden» no está en la hoja, con las MISMAS columnas, ubicadas por el título del encabezado.

Frávega (2026-11-24): con las cookies del Seller Center al día, al confirmar también se «cierra» Frávega: se trae la comisión y el fee logístico REALES de «Próxima liquidación»
(`persistencia.sincronizar_proxima_liquidacion`) y las filas de Frávega que ya estaban en el Sheet se **PISAN** con la versión que trae la comisión real (no se duplican).

Dos pasos: primero se revisa (no escribe nada) y la persona confirma; recién ahí se agrega.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from .cierre_ecom_diario import ayer_en_argentina, ciclo_de
from .export_ventas_ecom import COLUMNAS, _fila
from .ingesta_ecom import ORIGEN_COMISION_ESTIMADO_FRAVEGA
from .models import ParametroTasa, VentaEcom
from .regimen import periodo_de_rango

HISTORIAL_AUTOMATIZACIONES_ID = os.getenv("RENT_HISTORIAL_SHEET_ID", "1Ps4vx3dhsNZTMYCYXxXnTyLo0XOw65SpAn7QerCltx4")      # «Historial Automatizaciones»
COL_CLAVE = "Numero Orden"
COLUMNAS_FECHA = ("FechaCreacionVenta", "FechaPago")      # se escriben como fecha real (número de serie + formato de fecha), no como texto ISO
COLUMNAS_MP = ("Id Pago MP", "Estado de acreditacion", "Fecha de acreditacion", "Neto liberado", "Neto pendiente", "Monto devuelto", "Ultima verificacion", "Fila duplicada de")      # las escribe `mp_acreditacion`; el rechequeo no las toca
MUESTRA = 60          # órdenes que se listan en pantalla (el resto solo se cuenta)


def ultimo_ciclo_cerrado(hoy: date | None = None) -> tuple[date, date]:
    """El ciclo 23 → 22 más reciente que ya terminó."""
    ayer = ayer_en_argentina() if hoy is None else hoy - timedelta(days=1)
    inicio_actual, _ = ciclo_de(ayer + timedelta(days=1)) if ayer.day == 22 else ciclo_de(ayer)
    return ciclo_de(inicio_actual - timedelta(days=1))


def norm_orden(v) -> str:
    t = str(v if v is not None else "").strip()
    return re.sub(r"\.0+$", "", t)


class HojaSheet:
    """La pestaña de ventas del Historial: se detecta por sus encabezados («Numero Orden» y «Comision Venta»), así no hay que saber cómo se llama."""

    def __init__(self, ws):
        self.ws = ws
        self.encabezados = [str(c).strip() for c in (ws.row_values(1) or [])]
        idx = self.encabezados.index(COL_CLAVE)
        self.filas_por_numero: dict[str, list[int]] = {}
        for n, x in enumerate(ws.col_values(idx + 1)[1:], start=2):
            if str(x).strip():
                self.filas_por_numero.setdefault(norm_orden(x), []).append(n)
        self.numeros = set(self.filas_por_numero)

    @property
    def titulo(self) -> str:
        return self.ws.title

    def _fechas(self, valores: list[list]) -> list[list]:
        """Las columnas de fecha (`COLUMNAS_FECHA`) se escriben como número de serie (fecha real), no como texto ISO."""
        from sheet_seguro import a_serial_fecha
        idx = [i for i, t in enumerate(self.encabezados) if t in COLUMNAS_FECHA]
        return [[a_serial_fecha(x) if i in idx else x for i, x in enumerate(fila)] for fila in valores]

    def _formato_fecha(self, filas: list[tuple[int, int]]) -> None:
        """Da formato de fecha a las columnas de fecha de los tramos de filas (primera, última)."""
        from gspread.utils import rowcol_to_a1
        from sheet_seguro import dar_formato_fecha
        rangos = [f"{rowcol_to_a1(a, i + 1)}:{rowcol_to_a1(b, i + 1)}" for a, b in filas for i, t in enumerate(self.encabezados) if t in COLUMNAS_FECHA]
        dar_formato_fecha(self.ws, rangos)

    def agregar(self, filas: list[dict]) -> int:
        valores = self._fechas([[f.get(t, "") if f.get(t) is not None else "" for t in self.encabezados] for f in filas])
        from sheet_seguro import agregar_desde_a_fila
        n, k = agregar_desde_a_fila(self.ws, valores)          # rango calculado, SIEMPRE desde la columna A (nunca `append_rows` con detección de tabla)
        if k:
            self._formato_fecha([(n, n + k - 1)])
        return k

    def actualizar(self, items: list[tuple[int, dict]]) -> int:
        """PISA las filas indicadas (n.º de fila en el Sheet, valores por título de columna). Por lotes; no agrega ni borra filas."""
        from gspread.utils import rowcol_to_a1
        if not items:
            return 0
        # Las columnas de acreditación de Mercado Pago (las escribe `mp_acreditacion`) NO se pisan: el rango llega hasta la última columna que no es de ellas.
        ultima = max((i + 1 for i, t in enumerate(self.encabezados) if t not in COLUMNAS_MP), default=len(self.encabezados))
        datos = [{"range": f"{rowcol_to_a1(r, 1)}:{rowcol_to_a1(r, ultima)}", "values": self._fechas([[f.get(t, "") if f.get(t) is not None else "" for t in self.encabezados]])} for r, f in items]
        from sheet_seguro import exigir_desde_columna_a
        for d in datos:
            exigir_desde_columna_a(d["range"])
        for i in range(0, len(datos), 200):
            self.ws.batch_update(datos[i:i + 200], value_input_option="USER_ENTERED")
        filas = sorted(r for r, _ in items)
        tramos, ini = [], None
        for a, b in zip(filas, filas[1:] + [None]):
            ini = a if ini is None else ini
            if b != a + 1:
                tramos.append((ini, a))
                ini = None
        self._formato_fecha(tramos)
        return len(items)

    @classmethod
    def detectar(cls, gc, sheet_id: str = HISTORIAL_AUTOMATIZACIONES_ID, pestana: str | None = None) -> "HojaSheet":
        ss = gc.open_by_key(sheet_id)
        if pestana:
            return cls(ss.worksheet(pestana))
        candidatas = []
        for ws in ss.worksheets():
            cab = [str(c).strip() for c in (ws.row_values(1) or [])]
            if COL_CLAVE in cab and "Comision Venta" in cab:
                candidatas.append(ws)
        if len(candidatas) == 1:
            return cls(candidatas[0])
        con_ecom = [w for w in candidatas if "ecom" in w.title.lower()]
        if len(con_ecom) == 1:
            return cls(con_ecom[0])
        if not candidatas:
            raise ValueError("No encontré en el Historial Automatizaciones una pestaña de ventas (con las columnas «Numero Orden» y «Comision Venta»).")
        raise ValueError("Hay más de una pestaña de ventas en el Historial: " + ", ".join(w.title for w in candidatas) + ". Indicá cuál usar.")


def _etiqueta_periodo(fecha: date | None) -> str | None:
    return periodo_de_rango(*ciclo_de(fecha)) if fecha else None


def columnas_faltantes(hoja) -> list[str]:
    """Títulos del reporte que la pestaña NO tiene. `HojaSheet.agregar` escribe solo las columnas que existen en la hoja: si falta alguna (p. ej. «Comision Venta SIN IVA»), esa
    información se pierde sin avisar. Se informa en la revisión para que se agregue el encabezado antes de confirmar."""
    presentes = {str(t).strip() for t in (getattr(hoja, "encabezados", None) or [])}
    return [t for t, _ in COLUMNAS if t not in presentes] if presentes else []


def es_fravega(v: VentaEcom) -> bool:
    return bool(v.origen_comision) and "FRAVEGA" in str(v.origen_comision).upper()


def comparar_y_aplicar(db: Session, frescas: list[VentaEcom], hoja, desde: date, hasta: date, ejecutar: bool, costo_operacion: Decimal | None = None, pisar_fravega: bool = True) -> dict:
    """`frescas`: las ventas que devolvió Ecom para el rango, ya calculadas (en memoria). Con `ejecutar=False` solo cuenta; con `ejecutar=True` agrega a `venta_ecom` y a la hoja."""
    en_db = {norm_orden(v.numero_orden): v for v in db.query(VentaEcom).filter(VentaEcom.fecha_creacion_venta >= desde, VentaEcom.fecha_creacion_venta <= hasta).all()}
    nuevas_db, reactivadas = [], []
    for f in frescas:
        k = norm_orden(f.numero_orden)
        viejo = en_db.get(k)
        if viejo is None:
            nuevas_db.append(f)
        elif viejo.excluido and not f.excluido:
            reactivadas.append((viejo, f))
    cobradas = [f for f in frescas if not f.excluido and f.neto is not None]
    faltan_sheet = [f for f in cobradas if norm_orden(f.numero_orden) not in hoja.numeros]
    # Frávega con comisión REAL que ya está en el Sheet: se PISA (la fila vieja pudo haberse escrito con la comisión estimada).
    filas_sheet = getattr(hoja, "filas_por_numero", {})
    fravega_real = [f for f in cobradas if es_fravega(f) and f.origen_comision != ORIGEN_COMISION_ESTIMADO_FRAVEGA]
    fravega_a_pisar = [f for f in fravega_real if norm_orden(f.numero_orden) in filas_sheet] if pisar_fravega else []

    def _item(f: VentaEcom, motivo: str) -> dict:
        return {"orden": f.numero_orden, "fecha": f.fecha_creacion_venta.isoformat() if f.fecha_creacion_venta else None, "canal": f.canal_de_venta, "estado_pago": f.estado_pago,
                "facturacion": float(f.precio_final or 0), "rentabilidad": float(f.rentabilidad) if f.rentabilidad is not None else None, "motivo": motivo}
    detalle = ([_item(f, "falta en el ERP") for f in nuevas_db] + [_item(n, "estaba sin cobrar y ahora está cobrada") for _, n in reactivadas]
               + [_item(f, "falta en el Sheet") for f in faltan_sheet if norm_orden(f.numero_orden) not in {norm_orden(x.numero_orden) for x in nuevas_db}])
    excluidas = [f for f in frescas if f.excluido]
    res = {
        "desde": desde.isoformat(), "hasta": hasta.isoformat(), "pestana": hoja.titulo, "ejecutado": bool(ejecutar),
        "en_ecom": len(frescas), "cobradas": len(cobradas), "sin_cobrar_excluidas": len(excluidas),
        "facturacion_sin_cobrar": float(sum((f.precio_final or 0) for f in excluidas)),
        "ya_en_erp": len(frescas) - len(nuevas_db), "faltan_en_erp": len(nuevas_db), "reactivadas_en_erp": len(reactivadas),
        "ya_en_sheet": len(cobradas) - len(faltan_sheet), "faltan_en_sheet": len(faltan_sheet),
        "fravega_cobradas": sum(1 for f in cobradas if es_fravega(f)), "fravega_con_comision_real": len(fravega_real),
        "fravega_con_comision_estimada": sum(1 for f in cobradas if es_fravega(f) and f.origen_comision == ORIGEN_COMISION_ESTIMADO_FRAVEGA),
        "fravega_a_pisar_en_sheet": len(fravega_a_pisar),
        "facturacion_faltante_sheet": float(sum((f.precio_final or 0) for f in faltan_sheet)),
        "rentabilidad_faltante_sheet": float(sum((f.rentabilidad or 0) for f in faltan_sheet)),
        "detalle": detalle[:MUESTRA], "detalle_total": len(detalle),
        "columnas_faltantes_en_sheet": columnas_faltantes(hoja),
    }
    if ejecutar:
        for f in nuevas_db:
            f.periodo = _etiqueta_periodo(f.fecha_creacion_venta) or f.periodo
            db.add(f)
        for viejo, nuevo in reactivadas:
            nuevo.periodo = viejo.periodo
            db.delete(viejo)
            db.add(nuevo)
        db.flush()
        res["agregadas_a_erp"] = len(nuevas_db) + len(reactivadas)
        res["agregadas_al_sheet"] = hoja.agregar([_fila(f, costo_operacion) for f in faltan_sheet])
        pisadas = [(n, _fila(f, costo_operacion)) for f in fravega_a_pisar for n in filas_sheet[norm_orden(f.numero_orden)]]
        res["fravega_pisadas_en_sheet"] = hoja.actualizar(pisadas) if pisadas else 0
    return res


def costo_operacion_vigente(db: Session) -> Decimal | None:
    t = db.get(ParametroTasa, "costo_operacion_ecom")
    return t.valor if t else None
