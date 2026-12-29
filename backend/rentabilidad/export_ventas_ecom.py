"""Exportación de las ventas Ecom guardadas, orden por orden, con las
columnas del reporte de facturación (planilla ECOM, A → AV) — para volcarlas
a un Google Sheet de historial vía n8n (pedido de Maxx, 2026-10-03).

**Solo lectura**: lee lo que la corrida diaria ya guardó en `venta_ecom`; no
recalcula ni consulta nada externo. Cada fila es un objeto cuyas claves son
EXACTAMENTE los títulos de columna del reporte, en el mismo orden, para que
n8n los mapee directo a las columnas del Sheet.

Columnas que la corrida no guarda (la API de Ecom no las trae o son
etiquetas manuales de la planilla) salen vacías — ver `COLUMNAS_SIN_DATO`.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from .calculators import IVA_CARGOS, cargos_sin_iva_desde, criterio_sin_iva
from .models import ParametroTasa, VentaEcom

# (título de la columna en el reporte, campo de venta_ecom | función)
_TOTAL_IMPUESTOS = "__total_impuestos"
_COSTO_OPERACION = "__costo_operacion"
_COMISION_NETA = "__comision_neta"
_ENVIO_NETO = "__envio_neto"
_IVA_CARGOS = "__iva_cargos"
_CRITERIO = "__criterio_cargos"
COLUMNAS: list[tuple[str, str]] = [
    ("Numero Orden", "numero_orden"),
    ("Sku's Vendidos", "skus_vendidos"),
    ("FechaCreacionVenta", "fecha_creacion_venta"),
    ("EstadoVenta", "estado_venta"),
    ("FechaPago", "fecha_pago"),
    ("EstadoPago", "estado_pago"),
    ("Costo Sin Iva", "costo_sin_iva"),
    ("IVA A Favor", "iva_a_favor"),
    ("Canal De Venta", "canal_de_venta"),
    ("Usuario Integracion", "usuario_integracion"),
    ("Medio De Cobro", "medio_de_cobro"),
    ("Entrega/Envio", "entrega_envio"),
    ("Comision Venta", "comision_venta"),
    ("Comision Cobro", "comision_cobro"),
    ("Costo Envio", "costo_envio"),
    ("Impuestos (retenciones)", "impuestos_informados"),
    ("Precio SIN IVA", "precio_sin_iva"),
    ("Total Impuestos", _TOTAL_IMPUESTOS),
    ("Costo por Operacion Ecom", _COSTO_OPERACION),
    ("imp ch", "imp_cheque"),
    ("IIBB", "iibb"),
    ("Precio Final", "precio_final"),
    ("Dif IVA", "dif_iva"),
    ("Cash", "cash"),
    ("Utilidad Venta", "utilidad_venta"),
    ("Utilidad Costo", "utilidad_costo"),
    ("Neto", "neto"),
    ("Costo Total", "costo_total"),
    ("Rentabilidad", "rentabilidad"),
    ("PM", "pm"),
    ("Subcategoria", "subcategoria"),
    ("Rentabilidad USD", "rentabilidad_usd"),
    ("Facturacion USD", "facturacion_usd"),
    ("Responsable De Ventas", "responsable_de_ventas"),
    ("Categoria", "categoria"),
    ("Subcategoria2", "subcategoria2"),
    ("Periodo", "periodo_excel"),
    ("Semana", "semana"),
    ("Sku Negativo", "sku_negativo"),
    ("TC", "tc"),
    ("Vinculacion", "vinculacion"),
    ("IVA", "iva"),
    ("Facturacion +IVA", "facturacion_iva"),
    ("Stock", "stock"),
    ("Ventas 30 Dias", "ventas_30_dias"),
    ("Dias de Stock", "dias_de_stock"),
    ("Precio De Venta", "precio_de_venta_roto"),
    ("Rentabilidad Real", "rentabilidad_real"),
    ("% Rentabilidad", "pct_rentabilidad"),
    # Cuenta desglosada (18/11/2026, Maxx): al FINAL para no mover las columnas de siempre. Cada cargo de la plataforma con IVA (tal como lo informa ML / MP / Frávega) y lo que
    # realmente entra en la cuenta. Rentabilidad = Precio SIN IVA − Costo Total − Comision SIN IVA − Costo Envio SIN IVA − imp ch − IIBB − Costo por Operacion Ecom.
    ("Comision Venta SIN IVA", _COMISION_NETA),
    ("Costo Envio SIN IVA", _ENVIO_NETO),
    ("IVA de cargos recuperable", _IVA_CARGOS),
    ("Criterio de cargos", _CRITERIO),
]

# Columnas que la corrida no completa (salen vacías) y por qué.
COLUMNAS_SIN_DATO = {
    "IVA A Favor": "informativo, pendiente de definición (P-02)",
    "Dif IVA": "depende de IVA A Favor (P-02)",
    "Cash": "informativo, pendiente de definición (P-02)",
    "Utilidad Venta": "informativo, pendiente de definición (P-02)",
    "Utilidad Costo": "informativo, pendiente de definición (P-02)",
    "Responsable De Ventas": "vacío también en la planilla",
    "Periodo": "etiqueta manual de la planilla",
    "Semana": "etiqueta manual de la planilla",
    "Sku Negativo": "lista curada a mano en la planilla (hoja SKU Margen Negativo)",
    "Precio De Venta": "columna rota en la planilla (siempre 0, O-04)",
}


def _valor(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def _cargos(v: VentaEcom, campo: str):
    """Comisión y envío tal como entran en la cuenta: sin IVA (÷ 1,21) en las ventas desde el 18/11/2026; antes, como se calculaban (con el monto que trae Ecom)."""
    if v.neto is None:
        return None
    sin_iva = criterio_sin_iva(v.fecha_creacion_venta, v.cargos_sin_iva, v.canal_de_venta, v.usuario_integracion)
    com, env = v.comision_venta or Decimal(0), v.costo_envio or Decimal(0)
    if campo == _CRITERIO and v.fuente_cargos and "fravega" in (v.canal_de_venta or "").lower().replace("á", "a"):
        return v.fuente_cargos + (" · ÷ 1,21" if sin_iva else "")                # Frávega: la fuente de la comisión y el fee (liquidación real / estimado por …)
    if campo == _CRITERIO:
        return ("sin IVA (÷ 1,21), reexpresada" if v.cargos_sin_iva and not cargos_sin_iva_desde(v.fecha_creacion_venta) else "sin IVA (÷ 1,21)") if sin_iva else ("como trae Ecom (anterior al 18/11/2026)" if not cargos_sin_iva_desde(v.fecha_creacion_venta) else "como trae Ecom (sin dividir: ÷ 1,21 en Mercado Libre IT y MT, Web y MERCADOECOMSA)")
    if campo == _COMISION_NETA:
        return (com / IVA_CARGOS if sin_iva else com).quantize(Decimal("0.01"))
    if campo == _ENVIO_NETO:
        return (env / IVA_CARGOS if sin_iva else env).quantize(Decimal("0.01"))
    return ((com + env) - (com + env) / IVA_CARGOS).quantize(Decimal("0.01")) if sin_iva else Decimal("0.00")


def _fila(v: VentaEcom, costo_operacion: Decimal | None) -> dict:
    fila = {}
    for titulo, campo in COLUMNAS:
        if campo == _TOTAL_IMPUESTOS:
            # R = U − Q en el origen (IVA contenido en el precio)
            valor = (v.precio_final - v.precio_sin_iva) if v.total_impuestos is None and v.precio_final is not None \
                and v.precio_sin_iva is not None else v.total_impuestos
        elif campo in (_COMISION_NETA, _ENVIO_NETO, _IVA_CARGOS, _CRITERIO):
            valor = _cargos(v, campo)
        elif campo == _COSTO_OPERACION:
            # Monto fijo por orden (`costo_operacion_ecom`) que ya está
            # descontado en el Neto (Z); vacío si la orden no se calculó.
            valor = costo_operacion if v.neto is not None else None
        else:
            valor = getattr(v, campo)
        fila[titulo] = _valor(valor)
    return fila


def exportar_ventas(
    db: Session, periodo: str, dia: date | None = None, incluir_excluidas: bool = False,
) -> dict:
    """Órdenes del período (o solo las CREADAS el `dia`), en el orden en que
    se crearon. Por defecto solo las que participan de la rentabilidad
    (Cobrado / Cobro Parcial), como el reporte de facturación."""
    q = db.query(VentaEcom).filter(VentaEcom.periodo == periodo)
    if dia is not None:
        q = q.filter(VentaEcom.fecha_creacion_venta == dia)
    if not incluir_excluidas:
        q = q.filter(VentaEcom.excluido.is_(False))
    ventas = sorted(q.all(), key=lambda v: (v.fecha_creacion_venta or date.min, v.numero_orden))
    tasa = db.get(ParametroTasa, "costo_operacion_ecom")
    costo_operacion = tasa.valor if tasa else None
    return {
        "periodo": periodo,
        "dia": dia.isoformat() if dia else None,
        "alcance": f"órdenes creadas el {dia.isoformat()}" if dia else "todo el período",
        "total": len(ventas),
        "columnas": [t for t, _ in COLUMNAS],
        "columnas_sin_dato": COLUMNAS_SIN_DATO,
        "filas": [_fila(v, costo_operacion) for v in ventas],
    }
