"""Modelo de datos del motor de Rentabilidad.

Fuente normativa: RENTABILIDAD_FUNCIONAL.md §6.4 (TACTICA), §7.7 (ECOM), §5 (reglas
transversales). Diseño técnico: RENTABILIDAD_IMPLEMENTACION.md §1.

No unificar `VentaTactica` y `VentaEcom`: son dos motores estructuralmente
distintos que solo se concilian por agregación (funcional §2). Cada campo lleva
en su comentario la columna de origen (letra del libro) y su clasificación:
DATO · CALCULADO · INFORMATIVO · ROTO (§1.1 del diseño técnico) — es metadata
de esquema, no un valor que se persista por fila.

Todo importe es `Numeric`, nunca `Float` (prohibición técnica #2).
"""
import enum
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, Enum, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base

MONEY = Numeric(18, 6)
FACTOR = Numeric(10, 6)


def _uuid() -> str:
    return str(uuid.uuid4())


# ── Enums de control transversal (§1.2 RENTABILIDAD_IMPLEMENTACION.md) ──

class Regimen(str, enum.Enum):
    CUENTA_1 = "CUENTA_1"
    CUENTA_2 = "CUENTA_2"
    PERDIDA_DEFINITIVA = "PERDIDA_DEFINITIVA"
    EXCLUIDO = "EXCLUIDO"
    NO_DETERMINADO = "NO_DETERMINADO"  # MLA, pendiente P-01
    NO_RECONOCIDO = "NO_RECONOCIDO"


class MotivoExclusion(str, enum.Enum):
    NOTA_DEBITO = "NOTA_DEBITO"
    FIXTURE = "FIXTURE"
    ENVIO = "ENVIO"
    SKU_AUXILIAR = "SKU_AUXILIAR"
    MANUAL = "MANUAL"                # exclusión puesta a mano (ya no se usa para el estado de pago)
    ESTADO_PAGO = "ESTADO_PAGO"      # el estado de pago no es Cobrado / Cobro Parcial (Reembolsado, En Mediación, Sin Cobro…): el motivo real está en `estado_pago`
    CANCELADA_FRAVEGA = "CANCELADA_FRAVEGA"      # orden de Frávega que la liquidación no trae ni como Facturación ni como Devolución y que se canceló antes de facturar
    DEVOLUCION_FRAVEGA = "DEVOLUCION_FRAVEGA"  # orden de Frávega devuelta (cargada en `devolucion_fravega`): no cuenta en facturación ni rentabilidad
    CANAL_EXTERNO = "CANAL_EXTERNO"  # canal mp_external_reference: no es una venta del ERP, no cuenta nunca (`canal_externo_facturacion` = 0 por defecto)
    ELIMINADA_ECOM = "ELIMINADA_ECOM"            # la orden figura en «Eliminadas» (papelera) de Ecom: no es una venta, no cuenta en facturación ni rentabilidad (`eliminadas_ecom.py`)


# ── Tablas de hechos ──

class VentaTactica(Base):
    """Una fila = comprobante + SKU (funcional §3). Fuente: hoja Facturación
    (`Borrador Diario Tactica` / `<periodo> TACTICA`).
    """

    __tablename__ = "venta_tactica"
    # Sin UniqueConstraint(nro_factura, codigo) a propósito: el control V-16
    # (§12) trata los duplicados como INFORMATIVO — se detectan y reportan
    # (Etapa 8, validador), no se bloquean a nivel de esquema.

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)

    # Campos de control transversal (§1.2)
    periodo: Mapped[str] = mapped_column(String(64), index=True)
    excluido: Mapped[bool] = mapped_column(Boolean, default=False)
    motivo_exclusion: Mapped[MotivoExclusion | None] = mapped_column(Enum(MotivoExclusion), nullable=True)
    regimen: Mapped[Regimen | None] = mapped_column(Enum(Regimen), nullable=True)
    # "motor" (SQL/API en vivo) vs "importado_sheet" (migración histórica de
    # las pestañas viejas del Sheet, sin recorrer el motor) -- pedido de Maxx
    # 2026-08-18, para saber de entrada de dónde salió cada fila sin tener
    # que adivinar por fecha.
    origen: Mapped[str] = mapped_column(String(32), default="motor")

    # A · Fecha · DATO
    fecha: Mapped[date] = mapped_column(Date)
    # B · Empresa · DATO
    empresa: Mapped[str] = mapped_column(String(255))
    # C · Codigo (SKU) · DATO — clave de todos los lookups
    codigo: Mapped[str] = mapped_column(String(64), index=True)
    # D · Descripción · DATO
    descripcion: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # E · Fabricante · DATO
    fabricante: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # F · Tipo de Producto · DATO
    tipo_producto: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # G · Familia · DATO
    familia: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # H · Vendedor · DATO
    vendedor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # I · Tipo de Factura · DATO — determina el régimen (§6.1)
    # Ancho real confirmado contra las 4 pestañas históricas TACTICA del
    # Sheet (2026-08-19): el texto completo del comprobante llega acá (ej.
    # "MLA - Multipropósito (Factura-Nota de Crédito-Nota de Débito) - Nota
    # de Crédito", 79 caracteres), no el código corto de 3 letras -- 10 era
    # insuficiente y sólo pasaba inadvertido en SQLite (no valida longitud).
    tipo_factura: Mapped[str] = mapped_column(String(120))
    # J · Nº Factura · DATO — PREFIJO-NUMERO, el prefijo determina pérdida definitiva
    nro_factura: Mapped[str] = mapped_column(String(32))
    # K · Precio de Compra de Lista · INFORMATIVO
    precio_compra_lista: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # L · Costo de Lista · CALCULADO — costo vigente USD, cascada §5.6
    costo_lista: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # M · Precio de Venta de Lista · INFORMATIVO
    precio_venta_lista: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # N · Cantidad · DATO — negativa en notas de crédito
    cantidad: Mapped[Decimal] = mapped_column(MONEY)
    # O · Costo Total En Dolares · CALCULADO = L * N
    costo_total_dolares: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # P · Precio de Venta · DATO — neto sin IVA, base de todo el cálculo
    precio_venta: Mapped[Decimal] = mapped_column(MONEY)
    # Q · IVA PRODUCTO · CALCULADO — factor 1,21 / 1,105 / null (§5.4)
    iva_producto: Mapped[Decimal | None] = mapped_column(FACTOR, nullable=True)
    # R · Margen · INFORMATIVO — no se usa (observación O-01)
    margen_informado: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # S · IVA · CALCULADO = (P * Q) - P
    iva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # T · imp ch · CALCULADO = ((P + S) * 1,2%) * -1
    imp_cheque: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # U · IIBB · CALCULADO = (P * 5%) * -1
    iibb: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # V · TC · DATO — obligatorio e inmutable a nivel de línea (§5.5)
    tc: Mapped[Decimal] = mapped_column(MONEY)
    # W · Costo Total Pesos · CALCULADO = ((L * V) * N) * -1
    costo_total_pesos: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # X · Margen · INFORMATIVO — incoherente, = P - W (observación O-02)
    margen_x: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # Y · COSTO FINANCIERO 1 · CALCULADO = ((P + S) * 3%) * -1
    costo_financiero_1: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # Z · COSTO FINANCIERO 2 · CALCULADO
    costo_financiero_2: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AA · Margen real · CALCULADO — resultado del motor
    margen_real: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AB · Margen % · CALCULADO = AA / P
    margen_pct: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AC · SKU MARGEN NEGATIVO · CALCULADO — bandera de gestión (§8.3)
    sku_margen_negativo: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # AD · PM · CALCULADO — lookup (§8.1)
    pm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # AE · Canal Tactica · DATO — constante "Canal Tactica"
    canal_tactica: Mapped[str] = mapped_column(String(32), default="Canal Tactica")
    # AF · Subcategoria · CALCULADO — lookup (§8.1)
    subcategoria: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # AG · Precio de Venta IVA · CALCULADO = P + S
    precio_venta_iva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AH · Responsable · CALCULADO — lookup por empresa (§8.2)
    responsable: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # AI/AJ/AK · Margen L3/L4/L5 · INFORMATIVO — objetivo por SKU (§9)
    margen_l3: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    margen_l4: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    margen_l5: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)


class VentaEcom(Base):
    """Una fila = una orden (funcional §7). `Sku's Vendidos` puede traer varios
    SKU separados por coma en un mismo registro — no se normaliza/divide acá,
    se persiste tal cual llega del origen.
    """

    __tablename__ = "venta_ecom"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)

    # Campos de control transversal (§1.2). ECOM no tiene régimen de cuentas
    # (funcional §7.3: "no hay régimen de cuentas ni notas de crédito").
    periodo: Mapped[str] = mapped_column(String(64), index=True)
    excluido: Mapped[bool] = mapped_column(Boolean, default=False)
    motivo_exclusion: Mapped[MotivoExclusion | None] = mapped_column(Enum(MotivoExclusion), nullable=True)
    # "motor" (API en vivo) vs "importado_sheet" (migración histórica) -- ver
    # docstring del mismo campo en VentaTactica.
    origen: Mapped[str] = mapped_column(String(32), default="motor")

    # A · Número Orden · DATO — sin `unique`: V-16 (§12) es informativo, no
    # se bloquea a nivel de esquema (mismo criterio que venta_tactica).
    numero_orden: Mapped[str] = mapped_column(String(64), index=True)
    # B · Sku's Vendidos · DATO — SKU o lista separada por coma, sin normalizar
    # Text, sin tope: un carrito grande (o la cadena de SKUs de un kit) pasó
    # los 1000 caracteres y la corrida diaria del 02/10/2026 se cayó entera
    # al guardar (migración f1a2b3c4d5e6).
    skus_vendidos: Mapped[str] = mapped_column(Text)
    # C · FechaCreaciónVenta · DATO
    fecha_creacion_venta: Mapped[date | None] = mapped_column(Date, nullable=True)
    # D · EstadoVenta · DATO — Abierta/Cerrada, no se filtra (§10)
    estado_venta: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # E · FechaPago · DATO
    fecha_pago: Mapped[date | None] = mapped_column(Date, nullable=True)
    # F · EstadoPago · DATO — Cobrado/Cobro Parcial, no se filtra (§10)
    estado_pago: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # G · Costo Sin Iva · DATO — costo vigente TOTAL de la orden, en USD
    costo_sin_iva: Mapped[Decimal] = mapped_column(MONEY)
    # H · IVA A Favor · INFORMATIVO — pendiente P-02
    iva_a_favor: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # I · Canal De Venta · DATO
    canal_de_venta: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # J · Usuario Integración · DATO
    usuario_integracion: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # K · Medio De Cobro · DATO
    medio_de_cobro: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # L · Entrega-Envío · DATO
    entrega_envio: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # M · Comisión Venta · DATO — se deduce íntegra en Z, no se recalcula
    comision_venta: Mapped[Decimal] = mapped_column(MONEY)
    # N · Comisión Cobro · DATO — siempre 0, NO participa del cálculo (§7.5)
    comision_cobro: Mapped[Decimal] = mapped_column(MONEY, default=0)
    # O · Costo Envío · DATO — se deduce íntegro en Z
    costo_envio: Mapped[Decimal] = mapped_column(MONEY, default=0)
    # P · Impuestos (retenciones) · DATO — informado, NO deducido (observación O-03)
    impuestos_informados: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # Q · Precio SIN IVA · DATO — neto de la orden, base del cálculo. No se recalcula (§7.2)
    precio_sin_iva: Mapped[Decimal] = mapped_column(MONEY)
    # R · Total Impuestos · DATO — IVA contenido, = U - Q en el origen
    total_impuestos: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # S · imp ch · CALCULADO = U * 1,2% (base bruta)
    imp_cheque: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # T · IIBB · CALCULADO = Q * 5% (base neta)
    iibb: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # U · Precio Final · DATO — bruto cobrado
    precio_final: Mapped[Decimal] = mapped_column(MONEY)
    # V · Dif IVA · INFORMATIVO = R - H
    dif_iva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # W · Cash · INFORMATIVO — pendiente P-02
    cash: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # X · Utilidad Venta · INFORMATIVO — pendiente P-02
    utilidad_venta: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # Y · Utilidad Costo · INFORMATIVO — pendiente P-02
    utilidad_costo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # Z · Neto · CALCULADO = Q - M - O - S - T - OP (OP = Costo por Operación Ecom, §7.7)
    neto: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AA · Costo Total · CALCULADO = G * AM
    costo_total: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AB · Rentabilidad · CALCULADO — resultado del motor = Z - AA
    rentabilidad: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AC · PM · CALCULADO — lookup (§8.1)
    pm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # AD · Subcategoria · CALCULADO
    subcategoria: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # AE · Rentabilidad USD · CALCULADO = AB / AM
    rentabilidad_usd: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AF · Facturacion USD · CALCULADO = U / AM
    facturacion_usd: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AG · Responsable De Ventas · DATO — vacío en el período vigente
    responsable_de_ventas: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # AH · Categoria · CALCULADO
    categoria: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # AI · Subcategoria2 · CALCULADO
    subcategoria2: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # AJ · Periodo (columna propia del libro, distinta del campo de control
    # transversal `periodo` de arriba) · DATO — etiqueta manual
    periodo_excel: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # AK · Semana · DATO — etiqueta manual
    semana: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # AL · Sku Negativo · CALCULADO — bandera de gestión (§8.3)
    sku_negativo: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # AM · TC · DATO — obligatorio e inmutable a nivel de línea (§5.5)
    tc: Mapped[Decimal] = mapped_column(MONEY)
    # AN · Vinculacion · CALCULADO — lookup por Nº de orden, default "OK" (§8.4)
    vinculacion: Mapped[str] = mapped_column(String(32), default="OK")
    # AO · IVA · CALCULADO — factor 1,21/1,105/null, solo se usa en AP
    iva: Mapped[Decimal | None] = mapped_column(FACTOR, nullable=True)
    # AP · Facturacion +IVA · CALCULADO = U * AO (informativo)
    facturacion_iva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AQ · Stock · CALCULADO — lookup en Global
    stock: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AR · Ventas 30 Dias · CALCULADO — lookup en Global
    ventas_30_dias: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AS · Dias de Stock · CALCULADO — número O el texto "Sin ventas" en la misma
    # columna (§8.5); se persiste como texto para no perder ese estado dual.
    dias_de_stock: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # AT · Precio De Venta · ROTO — la hoja `Worksheet` no existe, siempre 0 (O-04)
    precio_de_venta_roto: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AU · Rentabilidad Real · INFORMATIVO — esperada por el PM, no interviene (§9)
    rentabilidad_real: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # AV · % Rentabilidad · CALCULADO = AB/Q (rentabilidad / precio SIN IVA) desde 2026-10;
    # las filas guardadas ANTES de esa fecha tienen AB/Z (sobre neto de cargos)
    pct_rentabilidad: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)

    # Sin columna en la planilla — solo los completa el adaptador de la API
    # (2026-09-27). `orden_externa`: número de orden del canal (Frávega:
    # `v90781066frvg-01`, clave de cruce con su liquidación).
    # `origen_comision`: API | ESTIMADO_FRAVEGA | LIQUIDACION_FRAVEGA
    # (ver `ingesta_ecom.ORIGEN_COMISION_*`). `observacion`: algo a revisar
    # a mano que no frena el cálculo (ej. cancelada en Frávega pero cobrada
    # en Ecom — posible desync, no se fuerza).
    orden_externa: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    origen_comision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fuente_cargos: Mapped[str | None] = mapped_column(String(90), nullable=True)      # Frávega: fuente de la comisión y el fee (columna «Criterio de cargos» del Sheet)
    # Criterio de comisión y envío de ESTA venta: True = sin IVA (÷ 1,21) aunque sea anterior al 18/11/2026 (histórico reexpresado, ver `correccion_iva_cargos`); None = decide la fecha.
    cargos_sin_iva: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    observacion: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Orden despachada por ML Full — para el reporte diario (2026-09-29).
    # None en filas importadas de la planilla o del Excel (no traen el dato).
    es_full: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Reporte de desvío de precios (2026-10-03) — ver `FilaEcom`. None en
    # filas del Excel o guardadas antes de esta versión.
    unidades: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cuotas: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cargo_cuotas: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # Publicación de ML exacta de la venta (de `OrderList.listing`).
    item_ml: Mapped[str | None] = mapped_column(String(32), nullable=True)
    permalink_ml: Mapped[str | None] = mapped_column(Text, nullable=True)


# ── Tablas paramétricas (§1.3) — ninguna tasa/prefijo/régimen vive en código ──

class ParametroTasa(Base):
    """Tasas de §5.3. `motor` acota a qué motor aplica cada tasa."""

    __tablename__ = "parametro_tasa"

    nombre: Mapped[str] = mapped_column(String(64), primary_key=True)
    valor: Mapped[Decimal] = mapped_column(FACTOR)
    motor: Mapped[str] = mapped_column(String(16))  # TACTICA | ECOM | AMBOS
    descripcion: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PrefijoPerdidaDefinitiva(Base):
    """Prefijos de Nº de comprobante que fuerzan PÉRDIDA DEFINITIVA (§6.1),
    con prioridad absoluta sobre el tipo de comprobante.
    """

    __tablename__ = "prefijo_perdida_definitiva"

    prefijo: Mapped[str] = mapped_column(String(16), primary_key=True)


class RegimenComprobante(Base):
    """Mapeo comprobante → régimen (§6.1). Fuente única de verdad — el
    calculador NUNCA hardcodea esta tabla (prohibición técnica #1).
    """

    __tablename__ = "regimen_comprobante"

    comprobante: Mapped[str] = mapped_column(String(10), primary_key=True)
    regimen: Mapped[Regimen] = mapped_column(Enum(Regimen))
    descripcion: Mapped[str | None] = mapped_column(String(255), nullable=True)


class SkuExcluido(Base):
    """Fixture, envíos y SKU auxiliares a excluir. Vacía por defecto —
    pendiente P-05 del funcional, se completa por el operador.
    """

    __tablename__ = "sku_excluido"

    sku: Mapped[str] = mapped_column(String(64), primary_key=True)
    motivo: Mapped[MotivoExclusion] = mapped_column(Enum(MotivoExclusion))
    activo: Mapped[bool] = mapped_column(Boolean, default=True)


class SkuAuxiliar(Base):
    """Patrones de SKU promocional (ej. `PROMOS-*`) para trazabilidad — no
    altera el cálculo (funcional §7.6).
    """

    __tablename__ = "sku_auxiliar"

    patron: Mapped[str] = mapped_column(String(64), primary_key=True)
    descripcion: Mapped[str | None] = mapped_column(String(255), nullable=True)


class AuditoriaCosto(Base):
    """§4 RENTABILIDAD_IMPLEMENTACION.md — adicional, no interviene en el
    resultado. El costo vigente NO se persiste como snapshot en la línea de
    venta a los fines del cálculo (se resuelve en el momento, §5.6): esta
    tabla es la única forma de responder "por qué cambió la rentabilidad de
    un período si no se tocó nada" cuando el costo del SKU cambió.
    """

    __tablename__ = "auditoria_costo"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    linea_id: Mapped[str] = mapped_column(String(36), index=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    costo_usd_usado: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    columna_origen: Mapped[str | None] = mapped_column(String(4), nullable=True)  # "S" o "R" (§5.6)
    leido_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    calculo_id: Mapped[str] = mapped_column(String(64), index=True)


class CierreRentabilidad(Base):
    """Metadata de un cierre guardado — no interviene en el cálculo ni en
    ningún total. Existe para que "Históricos de Rentabilidad" pueda listar
    qué períodos están guardados sin adivinarlo a partir de `periodo` en
    `venta_tactica`/`venta_ecom`, y para registrar cuándo se generó cada uno
    (pedido explícito de Maxx, 2026-08-10: separar consulta en vivo —nunca
    persiste— de cierre —acción explícita, queda como snapshot histórico).

    Táctica y Ecom pueden guardarse en pasos separados (Ecom hoy depende
    del Excel mientras la API no esté lista) — por eso dos flags en vez de
    una sola fecha de "cierre completo".
    """

    __tablename__ = "cierre_rentabilidad"

    periodo: Mapped[str] = mapped_column(String(64), primary_key=True)
    desde: Mapped[date] = mapped_column(Date)
    hasta: Mapped[date] = mapped_column(Date)
    generado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    tactica_guardado: Mapped[bool] = mapped_column(Boolean, default=False)
    ecom_guardado: Mapped[bool] = mapped_column(Boolean, default=False)
    ecom_origen: Mapped[str | None] = mapped_column(String(16), nullable=True)  # "excel" | "api"
    # TC con que se calculó el último guardado de Ecom y de dónde salió
    # ("BNA dólar billete venta, consultado 2026-09-28 06:00 ART" / "manual")
    # — pedido de Maxx (2026-09-28): que el informe muestre qué TC se usó
    # para poder verificar que fue el correcto.
    tc_ecom: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    tc_ecom_origen: Mapped[str | None] = mapped_column(String(64), nullable=True)


class LiquidacionFravega(Base):
    """Una fila = una orden de Frávega en UNA liquidación quincenal (Seller
    Center → "Detalle de Operaciones"), neta de las devoluciones de esa
    misma liquidación.

    Es la fuente real de comisión y fee logístico de Frávega — la API de
    Ecom no los trae. Mientras la liquidación de la quincena no se cargó, las
    órdenes de Frávega de `venta_ecom` quedan con la comisión base estimada
    (`origen_comision=ESTIMADO_FRAVEGA`); al cargarla se reemplazan por estos
    valores y se recalcula la rentabilidad (decisión de Maxx, 2026-09-27).
    Se guarda aparte (no solo se aplica) para que volver a guardar el cierre
    de un día ya liquidado siga usando el real y no vuelva al estimado.

    Una orden puede aparecer en más de una liquidación (vendida en una
    quincena, devuelta en la siguiente): el valor de la orden es la SUMA de
    todas sus filas (`persistencia.liquidacion_neta_fravega`). Si esa suma
    no deja venta neta, está cancelada en Frávega — no se fuerza nada sobre
    la venta de Ecom, se marca como observación (posible desync).
    """

    __tablename__ = "liquidacion_fravega"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # "Orden" de la liquidación, ej. `v90781066frvg-01`
    orden: Mapped[str] = mapped_column(String(64), index=True)
    # Σ "Valor del sku" de esta liquidación, neto de sus devoluciones
    valor_sku: Mapped[Decimal] = mapped_column(MONEY)
    # Σ "Valor total Comisiones" (base + comercial + financiera), sin IVA
    comision: Mapped[Decimal] = mapped_column(MONEY)
    # Σ "Fee logistico", sin IVA
    fee_logistico: Mapped[Decimal] = mapped_column(MONEY)
    # Período de la liquidación — junto con `orden`, la clave de reemplazo
    # al volver a cargar el mismo archivo.
    liquidacion_desde: Mapped[date] = mapped_column(Date)
    liquidacion_hasta: Mapped[date] = mapped_column(Date)
    archivo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cargado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


# ── Motor de precios (diseño: doc "Motor de Pricing Ayala — Diseño detallado",
# 2026-09-29). Nada se pisa: cada cambio es una fila nueva con
# `vigente_desde` y quién lo cargó; lo vigente a una fecha es la última fila
# con `vigente_desde` <= esa fecha (`motor_precios.cargar_parametros`). ML y
# Mercado Pago web NUNCA comparten fila: los separa `canal`. Porcentajes como
# fracción (0.155 = 15,5%), igual que `parametro_tasa`. ──

class PricingParametro(Base):
    """Valores sueltos del motor por canal (`*` = todos): iibb, imp_cheque,
    iva_cargos, comisión general / base, comisión MP por medio, umbrales,
    fee logístico por defecto."""

    __tablename__ = "pricing_parametro"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    canal: Mapped[str] = mapped_column(String(16), index=True)  # ML | WEB | FRAVEGA | MEGATONE | ONCITY | *
    clave: Mapped[str] = mapped_column(String(64), index=True)
    valor: Mapped[Decimal] = mapped_column(MONEY)
    vigente_desde: Mapped[date] = mapped_column(Date)
    cargado_por: Mapped[str] = mapped_column(String(128))
    descripcion: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cargado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class PricingComisionCategoria(Base):
    """Comisión por canal y categoría de GRAL CATEGORIAS. La categoría sin
    fila usa `comision_general` del canal (15,5% en ML)."""

    __tablename__ = "pricing_comision_categoria"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    canal: Mapped[str] = mapped_column(String(16), index=True)
    categoria: Mapped[str] = mapped_column(String(128))
    pct: Mapped[Decimal] = mapped_column(FACTOR)
    origen: Mapped[str | None] = mapped_column(String(128), nullable=True)  # "cargos reales ciclo 23/08→22/09" / manual
    vigente_desde: Mapped[date] = mapped_column(Date)
    cargado_por: Mapped[str] = mapped_column(String(128))
    cargado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class PricingCuotas(Base):
    """Costo de financiación por canal y plan ("reducida", "3", "6"...).
    Contado / 1 cuota no lleva fila: cuesta 0."""

    __tablename__ = "pricing_cuotas"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    canal: Mapped[str] = mapped_column(String(16), index=True)
    plan: Mapped[str] = mapped_column(String(16))
    pct: Mapped[Decimal] = mapped_column(FACTOR)
    vigente_desde: Mapped[date] = mapped_column(Date)
    cargado_por: Mapped[str] = mapped_column(String(128))
    cargado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class PricingTramo(Base):
    """Montos por escala. `unidad` = "precio" → rige en [desde, hasta);
    "kg" (kilo aforado) → rige en (desde, hasta]. `hasta` vacío = sin tope.
    Una tabla (ej. `ml_costo_fijo`) se reemplaza entera: vale el conjunto de
    filas con la `vigente_desde` más reciente <= la fecha."""

    __tablename__ = "pricing_tramo"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tabla: Mapped[str] = mapped_column(String(64), index=True)
    unidad: Mapped[str] = mapped_column(String(8))  # precio | kg
    desde: Mapped[Decimal] = mapped_column(MONEY)
    hasta: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    valor: Mapped[Decimal] = mapped_column(MONEY)
    vigente_desde: Mapped[date] = mapped_column(Date)
    cargado_por: Mapped[str] = mapped_column(String(128))
    cargado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class PricingSku(Base):
    """Lo que carga el PM, una fila por cambio (nunca se pisa). Vacío =
    no se vende en ese canal."""

    __tablename__ = "pricing_sku"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    precio_web: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)  # con IVA
    forma_pago_web: Mapped[str | None] = mapped_column(String(16), nullable=True)  # "1", "3", "6"... cuotas sin interés
    pct_ml: Mapped[Decimal | None] = mapped_column(FACTOR, nullable=True)  # factor sobre precio web
    condicion_ml: Mapped[str | None] = mapped_column(String(16), nullable=True)  # contado | reducida | 3 | 6 | 9 | 12
    precio_fravega: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    precio_megatone: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    precio_oncity: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    vigente_desde: Mapped[date] = mapped_column(Date)
    cargado_por: Mapped[str] = mapped_column(String(128))
    motivo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cargado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class PricingSkuLogistica(Base):
    """Peso real (con packaging) y medidas por SKU, para el kilo aforado
    del fee logístico. Se piden a depósito (2026-09-29): hasta tenerlos el
    motor usa el fee histórico del SKU y, si no hay, el promedio general."""

    __tablename__ = "pricing_sku_logistica"

    sku: Mapped[str] = mapped_column(String(64), primary_key=True)
    peso_kg: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    alto_cm: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    ancho_cm: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    largo_cm: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    origen: Mapped[str | None] = mapped_column(String(64), nullable=True)  # depósito | planilla
    actualizado_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class TcBnaGuardado(Base):
    """Último TC del BNA (dólar billete, venta) que respondió bien. Una sola
    fila (`id` = "ultimo"), se pisa cada vez que el BNA contesta: es el
    respaldo cuando el BNA no responde (criterio de margen §7: nunca 1, nunca
    un valor fijo que quede viejo)."""

    __tablename__ = "tc_bna_guardado"

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default="ultimo")
    valor: Mapped[Decimal] = mapped_column(MONEY)
    obtenido_en: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class CostoEcomSnapshot(Base):
    """Foto del catálogo de costos de Ecom (costos USD, IVA, ambiguos y sin costo por SKU), una por refresco. El backend LEE la más reciente
    (milisegundos) y nunca baja el catálogo de Ecom dentro de un request: lo baja el cron diario, el arranque (si no hay foto reciente) o el
    botón de refresco manual. Se conservan las últimas ~7 para ver qué cambió y poder volver atrás."""

    __tablename__ = "costo_ecom_snapshot"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    obtenido_en: Mapped[datetime] = mapped_column(DateTime, index=True)
    origen: Mapped[str] = mapped_column(String(16))  # cron | manual | arranque | primer-uso | auto
    duracion_seg: Mapped[Decimal] = mapped_column(MONEY)
    cantidad: Mapped[int] = mapped_column(Integer)  # SKU con costo
    payload: Mapped[str] = mapped_column(Text)  # JSON


class ProyeccionSnapshot(Base):
    """Versión del tablero "Proyección de compras e inversión 2027" (contrato de datos v1.0). Solo lectura para el ERP: lo escribe quien sube el
    JSON de `export_dashboard_data.py` (más adelante, un cron). `id` es el número de versión. Son datos sensibles (márgenes, costos, capital):
    solo se sirven con X-ERP-Key. Se conservan las últimas `proyeccion_snapshot.CONSERVAR` para poder volver atrás."""

    __tablename__ = "proyeccion_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subido_en: Mapped[datetime] = mapped_column(DateTime, index=True)
    generado: Mapped[str] = mapped_column(String(32))  # meta.generado del JSON
    schema_version: Mapped[str] = mapped_column(String(16))
    tamano_bytes: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class MlFoto(Base):
    """Última lectura EXITOSA de un módulo de Mercado Libre (Full ML, y después Ofertas ML, Campañas...), una por (módulo, cuenta, parámetros). Al abrir
    el módulo se muestra esta foto sin leer ML. Una lectura nueva la reemplaza en una sola transacción, después de guardar las alertas: si algo falla
    queda la anterior intacta. Un intento fallido solo anota `error_msg`/`error_en`; no toca `payload` ni `obtenido_en`. Ver `ml_foto.py`."""

    __tablename__ = "ml_foto"
    __table_args__ = (UniqueConstraint("modulo", "cuenta", "params", name="uq_ml_foto_clave"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    modulo: Mapped[str] = mapped_column(String(32))
    cuenta: Mapped[str] = mapped_column(String(16))  # IT | MT | todas
    params: Mapped[str] = mapped_column(String(64))  # parámetros que cambian la lectura, normalizados ("" si no hay)
    obtenido_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # de la última foto exitosa
    estado: Mapped[str | None] = mapped_column(String(16), nullable=True)  # completa | parcial
    incompletos: Mapped[int] = mapped_column(Integer, default=0)  # cuántos SKU/publicaciones quedaron sin leer (foto parcial)
    duracion_seg: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)  # del último intento fallido, sin URLs
    error_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MlAlerta(Base):
    """Alerta de un módulo de ML, guardada aparte de la foto. Clave (módulo, tipo, clave). Con cada foto nueva: las que siguen se actualizan
    (`ultima_vez`), las nuevas se crean y las que dejaron de aparecer pasan a `ya_no_aparece` SIN borrarse. Solo las marca `vista` la persona; las
    vistas se borran a los 90 días."""

    __tablename__ = "ml_alerta"
    __table_args__ = (UniqueConstraint("modulo", "tipo", "clave", name="uq_ml_alerta_clave"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    modulo: Mapped[str] = mapped_column(String(32), index=True)
    tipo: Mapped[str] = mapped_column(String(48))
    clave: Mapped[str] = mapped_column(String(128))  # SKU o publicación
    primera_vez: Mapped[datetime] = mapped_column(DateTime)
    ultima_vez: Mapped[datetime] = mapped_column(DateTime)
    estado: Mapped[str] = mapped_column(String(16))  # activa | ya_no_aparece | vista
    vista_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    detalle: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)


class MlLoteCache(Base):
    """Lotes de lectura de ML ya leídos (p. ej. un lote de 20 `inventory_id` de `operations/search`), para no repetir consultas dentro de una misma
    actualización ni al reintentar tras un corte. Vencen solos (`ml_foto.VIDA_LOTE_MIN`)."""

    __tablename__ = "ml_lote_cache"

    clave: Mapped[str] = mapped_column(String(40), primary_key=True)  # sha1 de la clave de lectura
    obtenido_en: Mapped[datetime] = mapped_column(DateTime, index=True)
    payload: Mapped[list] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class TacticaPendienteCorrida(Base):
    """Una corrida diaria de la alerta de pedidos pendientes de Táctica (una por fecha). `estado` ok | error. Ver `tactica_pendientes.py`."""

    __tablename__ = "tactica_pendiente_corrida"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    fecha: Mapped[date] = mapped_column(Date, unique=True, index=True)
    ejecutada_en: Mapped[datetime] = mapped_column(DateTime)
    estado: Mapped[str] = mapped_column(String(8))
    total_pendientes: Mapped[int] = mapped_column(Integer, default=0)  # todos los pedidos en estado Pendiente ese día
    parados: Mapped[int] = mapped_column(Integer, default=0)  # los que llevan 3 días o más sin movimiento (los de la alerta)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)


class TacticaPendiente(Base):
    """Un pedido pendiente parado, en una corrida. El historial de un pedido es el conjunto de sus filas por fecha."""

    __tablename__ = "tactica_pendiente"
    __table_args__ = (UniqueConstraint("fecha", "nro_pedido", name="uq_tactica_pendiente_dia_pedido"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    fecha: Mapped[date] = mapped_column(Date, index=True)
    nro_pedido: Mapped[int] = mapped_column(Integer, index=True)
    cliente: Mapped[str] = mapped_column(String(255), default="")
    vendedor: Mapped[str] = mapped_column(String(120), default="")
    monto: Mapped[Decimal] = mapped_column(MONEY, default=0)
    moneda: Mapped[str] = mapped_column(String(8), default="")
    skus: Mapped[str] = mapped_column(Text, default="")
    dias_parado: Mapped[int] = mapped_column(Integer)
    ultimo_movimiento: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    nivel: Mapped[str] = mapped_column(String(16))  # activar | cerrar_o_anular
    escenario: Mapped[str] = mapped_column(String(120), default="", server_default="")  # pedidos.Escenario de Táctica: etapa del circuito (VENTAS / COBRA / DEPO…)


class UsuarioErp(Base):
    """Usuario del ERP con login propio y accesos por módulo (ver `usuarios_erp.py`). La clave se guarda hasheada (scrypt), nunca en claro."""

    __tablename__ = "usuario_erp"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    usuario: Mapped[str] = mapped_column(String(40), unique=True, index=True)       # en minúsculas
    nombre: Mapped[str] = mapped_column(String(80), default="")
    rol: Mapped[str] = mapped_column(String(16), default="usuario")                  # admin | usuario
    modulos: Mapped[str] = mapped_column(Text, default="[]")                          # lista JSON de ids de módulo (el admin ve todos, esta lista no cuenta)
    pass_hash: Mapped[str] = mapped_column(String(200))
    activo: Mapped[bool] = mapped_column(Boolean, default=True)
    version_sesion: Mapped[int] = mapped_column(Integer, default=1)                  # se sube al cambiar la clave o desactivar: invalida las sesiones abiertas
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ultimo_ingreso: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MlTokenCuenta(Base):
    """Credenciales OAuth vivas de una cuenta vendedora de Mercado Libre (IT / MT), UNA fila por cuenta.

    ML rota el refresh token en cada renovación (el anterior queda inválido), así que el último tiene que vivir en un lugar compartido por el backend y el Cron
    (ver `ml_auth.py`). Las variables de entorno `ML_REFRESH_TOKEN[_2]` solo siembran la fila la primera vez. La fila se bloquea (`SELECT … FOR UPDATE`) mientras se renueva."""

    __tablename__ = "ml_token_cuenta"

    cuenta: Mapped[str] = mapped_column(String(8), primary_key=True)                  # IT | MT
    refresh_token: Mapped[str] = mapped_column(Text, default="")
    access_token: Mapped[str] = mapped_column(Text, default="")
    expira_en: Mapped[int] = mapped_column(BigInteger, default=0)                     # epoch (s) en que vence el access token
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)     # última vez que ML entregó un par nuevo (UTC)
    origen: Mapped[str] = mapped_column(String(16), default="")                       # semilla | renovacion | reautorizacion
    ultimo_error: Mapped[str] = mapped_column(Text, default="")                       # último rechazo de ML (ej. invalid_grant); se limpia al renovar
    error_en: Mapped[int] = mapped_column(BigInteger, default=0)                      # epoch (s) de ese rechazo: evita golpear a ML en cada request


# ── Reestructura ML (ver `reestructura_ml/`): extracción SOLO LECTURA de las publicaciones de ML, guardada en la base (el disco de Railway es efímero) ──
class RmlCorrida(Base):
    """Una corrida de extracción. Mientras está `en_curso` un hilo del servicio la avanza; `heartbeat`/`dueno` permiten que otra instancia la retome si la que la corría murió (deploy)."""

    __tablename__ = "rml_corrida"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    estado: Mapped[str] = mapped_column(String(16), default="en_curso", index=True)   # en_curso | completa | parcial | error | cancelada
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    terminado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    heartbeat: Mapped[int] = mapped_column(BigInteger, default=0)                      # epoch (s) del último latido del hilo que la corre
    dueno: Mapped[str] = mapped_column(String(64), default="")                         # instancia/hilo que la corre ahora
    iniciado_por: Mapped[str] = mapped_column(String(40), default="")                  # usuario de la sesión
    hoy: Mapped[str] = mapped_column(String(10), default="")                           # fecha de corte AAAA-MM-DD (fija para toda la corrida)
    cuentas: Mapped[str] = mapped_column(Text, default="[]")                           # JSON: ["IT","MT"]
    pasos: Mapped[str] = mapped_column(Text, default="[]")                             # JSON: etapas pedidas
    estados: Mapped[str] = mapped_column(Text, default="[]")                           # JSON: estados de publicación a bajar
    hechos: Mapped[str] = mapped_column(Text, default="[]")                            # JSON: "paso:cuenta" ya terminados (al reanudar no se repiten)
    etapa: Mapped[str] = mapped_column(String(24), default="")
    cuenta_actual: Mapped[str] = mapped_column(String(8), default="")
    hecho: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    detalle: Mapped[str] = mapped_column(String(200), default="")
    fallos: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class RmlPublicacion(Base):
    """Una publicación de ML ya reducida a lo que usa el análisis. Clave única = id de ML (se actualiza, no se duplica); `corrida_id` = la última corrida que la bajó."""

    __tablename__ = "rml_publicacion"

    item_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    corrida_id: Mapped[str] = mapped_column(String(36), index=True)
    cuenta: Mapped[str] = mapped_column(String(8), index=True)
    datos: Mapped[str] = mapped_column(Text)                                           # JSON de la publicación reducida
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RmlCheckpoint(Base):
    """Avance de las demás etapas (ids, ventanas de ventas, tramos de visitas, categorías, catálogo por GTIN, reputación, TC, costos de Ecom). Una fila por registro."""

    __tablename__ = "rml_checkpoint"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    corrida_id: Mapped[str] = mapped_column(String(36), index=True)
    nombre: Mapped[str] = mapped_column(String(80), index=True)                        # ej. ventas_IT.jsonl, categorias.json
    datos: Mapped[str] = mapped_column(Text)


class RmlFallo(Base):
    """Lote que ML rechazó o no respondió tras los reintentos: nunca se descarta en silencio, la pantalla lo muestra."""

    __tablename__ = "rml_fallo"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    corrida_id: Mapped[str] = mapped_column(String(36), index=True)
    etapa: Mapped[str] = mapped_column(String(24), default="")
    cuenta: Mapped[str] = mapped_column(String(8), default="")
    detalle: Mapped[str] = mapped_column(String(300), default="")
    error: Mapped[str] = mapped_column(String(120), default="")
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)       # código HTTP que devolvió ML (None si no hubo respuesta: timeout, corte de red)
    cuerpo: Mapped[str] = mapped_column(String(600), default="")                   # cuerpo de la respuesta de ML, sin tokens (`ml_http.limpiar`)
    parametros: Mapped[str] = mapped_column(String(200), default="")               # qué se pidió (p. ej. «con attributes», «un solo ítem»): para saber qué dispara el rechazo
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LmPublicacion(Base):
    """«Limpieza ML», fase 1: copia consultable del último análisis de Reestructura ML (una fila por publicación) para filtrar y paginar en SQL. Se reemplaza entera al sincronizar;
    las decisiones viven aparte (`LmDecision`) y no se pierden. Margen y visitas en NULL = «sin dato» (nunca 0)."""

    __tablename__ = "lm_publicacion"

    item_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    corrida_id: Mapped[str] = mapped_column(String(36), index=True)
    cuenta: Mapped[str] = mapped_column(String(8), index=True)                        # IT (GROUP) | MT (ARG)
    sku_key: Mapped[str] = mapped_column(String(80), default="", index=True)          # primer SKU normalizado ('' = sin SKU)
    sku: Mapped[str] = mapped_column(String(200), default="")
    titulo: Mapped[str] = mapped_column(String(300), default="")
    categoria_id: Mapped[str] = mapped_column(String(24), default="", index=True)
    categoria: Mapped[str] = mapped_column(String(200), default="")
    estado_ml: Mapped[str] = mapped_column(String(16), default="", index=True)
    precio: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    stock: Mapped[int] = mapped_column(Integer, default=0)
    forma_venta: Mapped[str] = mapped_column(String(80), default="")
    es_full: Mapped[bool] = mapped_column(Boolean, default=False)
    clase: Mapped[str] = mapped_column(String(20), default="")
    decision: Mapped[str] = mapped_column(String(24), default="", index=True)         # decisión PROPUESTA por la herramienta
    motivo: Mapped[str] = mapped_column(Text, default="")
    ventas_90: Mapped[int] = mapped_column(Integer, default=0)
    ventas_365: Mapped[int] = mapped_column(Integer, default=0)
    ventas_monto_365: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    visitas_365: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edad_dias: Mapped[int | None] = mapped_column(Integer, nullable=True)
    margen_pct: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    margen_monto: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    estado_match: Mapped[str] = mapped_column(String(24), default="")
    catalogo_estado: Mapped[str] = mapped_column(String(32), default="")
    catalogo_actual: Mapped[str] = mapped_column(String(32), default="")
    catalogo_destino: Mapped[str] = mapped_column(String(32), default="")
    catalogo_motivo: Mapped[str] = mapped_column(Text, default="")
    gtin: Mapped[str] = mapped_column(String(32), default="")
    pack_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    permalink: Mapped[str] = mapped_column(String(300), default="")
    datos_incompletos: Mapped[str] = mapped_column(Text, default="")
    extra: Mapped[str] = mapped_column(Text, default="{}")                            # JSON: skus_norm, fuente_sku, variantes_sin_resolver, sku_en_ambas, kit (colas 3 a 5)


class LmDecision(Base):
    """Una decisión por (cola, clave): clave = MLA (eliminar), categoría (sectorización) o SKU (duplicados/catálogo/manual). propuesta → decidida → (fase 2) ejecutada.
    Fase 1 NO escribe nada en Mercado Libre: `ejecutado_*` queda reservado para la fase 2 (solo admin)."""

    __tablename__ = "lm_decision"
    __table_args__ = (UniqueConstraint("cola", "clave", name="uq_lm_decision_cola_clave"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cola: Mapped[str] = mapped_column(String(16), index=True)                         # eliminar | sectorizacion | duplicado | catalogo | manual
    clave: Mapped[str] = mapped_column(String(120))
    sku_key: Mapped[str] = mapped_column(String(80), default="", index=True)
    propuesta: Mapped[str] = mapped_column(Text, default="{}")                        # JSON: lo que sugirió la herramienta
    decision: Mapped[str] = mapped_column(String(24), default="")                     # eliminar | mantener | fusionar | ARG | GROUP | ambas | …
    destino: Mapped[str] = mapped_column(String(60), default="")                      # fusionar → MLA destino; catálogo → producto; manual → SKU asignado
    estado: Mapped[str] = mapped_column(String(12), default="propuesta", index=True)  # propuesta | decidida | ejecutada
    responsable: Mapped[str] = mapped_column(String(40), default="", index=True)
    decidido_por: Mapped[str] = mapped_column(String(40), default="")
    decidido_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confirmo_ventas_90: Mapped[bool] = mapped_column(Boolean, default=False)
    confirmo_unica_activa: Mapped[bool] = mapped_column(Boolean, default=False)
    nota: Mapped[str] = mapped_column(String(300), default="")
    ejecutado_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)    # fase 2
    ejecutado_por: Mapped[str] = mapped_column(String(40), default="")                # fase 2
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LmDecisionHist(Base):
    """Auditoría de «Limpieza ML»: quién propuso, decidió, deshizo o reasignó, y cuándo (con el estado anterior)."""

    __tablename__ = "lm_decision_hist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[int] = mapped_column(Integer, index=True)
    cola: Mapped[str] = mapped_column(String(16), default="")
    clave: Mapped[str] = mapped_column(String(120), default="")
    accion: Mapped[str] = mapped_column(String(16), default="")                       # propone | decide | deshace | asigna
    usuario: Mapped[str] = mapped_column(String(40), default="")
    en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    antes: Mapped[str] = mapped_column(Text, default="")
    despues: Mapped[str] = mapped_column(Text, default="")
    nota: Mapped[str] = mapped_column(String(300), default="")


class MlEnvioItem(Base):
    """Envío real de la ÚLTIMA venta pagada (ventana móvil de 60 días) de cada publicación, guardado en la base: sobrevive a deploys y reinicios. Lo llena la tarea diaria
    `ml_envios` (solo lectura sobre ML). `estado`: `pendiente` (hay shipping_id, falta pedir el envío) · `ok` (costo guardado) · `sin_shipping` (la orden no trae shipping_id: carrito o pack)
    · `falla` (la consulta a ML falló: `error_codigo` guarda el código; se reintenta en la corrida siguiente). Las publicaciones SIN venta pagada en la ventana no tienen fila."""

    __tablename__ = "ml_envio_item"

    item_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    cuenta: Mapped[str] = mapped_column(String(8), index=True)
    shipping_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    orden_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pack_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fecha_venta: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)   # UTC naive
    estado: Mapped[str] = mapped_column(String(16), default="pendiente", index=True)
    cost_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    costo_envio: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    error_codigo: Mapped[str] = mapped_column(String(16), default="")                           # 403 · 429 · 503 · timeout…
    error_detalle: Mapped[str] = mapped_column(String(200), default="")
    intentos: Mapped[int] = mapped_column(Integer, default=0)
    consultado_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MlEnvioCuenta(Base):
    """Hasta dónde se barrieron las órdenes de cada cuenta (`desde_ok`: fin del último tramo de 7 días completo). La corrida siguiente sigue de ahí (con 2 días de solape)."""

    __tablename__ = "ml_envio_cuenta"

    cuenta: Mapped[str] = mapped_column(String(8), primary_key=True)
    desde_ok: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ultimo_error: Mapped[str] = mapped_column(String(200), default="")
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MlEnvioCorrida(Base):
    """Una corrida de la tarea de envíos reales (automática o manual). `dueno`/`heartbeat`: igual que Reestructura ML, una sola a la vez y retomable si el servicio se reinicia."""

    __tablename__ = "ml_envio_corrida"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    estado: Mapped[str] = mapped_column(String(16), default="en_curso", index=True)   # en_curso | completa | parcial | error | interrumpida
    origen: Mapped[str] = mapped_column(String(16), default="automatica")             # automatica | manual
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    terminado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    heartbeat: Mapped[int] = mapped_column(BigInteger, default=0)
    dueno: Mapped[str] = mapped_column(String(64), default="")
    etapa: Mapped[str] = mapped_column(String(24), default="")
    detalle: Mapped[str] = mapped_column(String(200), default="")
    paginas_ordenes: Mapped[int] = mapped_column(Integer, default=0)
    envios_consultados: Mapped[int] = mapped_column(Integer, default=0)
    publicaciones_nuevas: Mapped[int] = mapped_column(Integer, default=0)
    descartadas: Mapped[int] = mapped_column(Integer, default=0)
    fallos: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class CorreccionCostoCero(Base):
    """Una corrección de costo 0 (probable SKU madre) de una orden de `venta_ecom`: sirve a la vez de AUDITORÍA (valores anteriores, para poder revertir) y de ESTADO de la corrida
    (sobrevive a reinicios; `estado`: pendiente → erp_ok → completa · omitida · error). Ver `correccion_costo_cero.py`. Una orden `completa` no se vuelve a tocar."""

    __tablename__ = "correccion_costo_cero"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    lote: Mapped[str] = mapped_column(String(32), index=True)
    numero_orden: Mapped[str] = mapped_column(String(64), index=True)
    estado: Mapped[str] = mapped_column(String(16), default="pendiente", index=True)
    regla: Mapped[str] = mapped_column(String(48), default="")
    costo_viejo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    costo_nuevo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    neto_viejo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    neto_nuevo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad_vieja: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad_nueva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    valores_erp_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)   # todas las columnas del ERP que cambia el recálculo
    sheet_estado: Mapped[str | None] = mapped_column(String(24), nullable=True)      # escrita · no_esta_en_el_sheet · fila_corrida · sin_columnas · error
    valores_sheet_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)   # {fila: {columna: valor anterior}}
    detalle: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)                 # SKU, variantes y costos de donde salió el costo nuevo
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PublicacionSku(Base):
    """Mapeo MANUAL «publicación de ML (+ variante) → SKU» (lo carga Maxx en la tarjeta «Corregir órdenes con costo 0»). Sirve para decidir el SKU de una publicación cuyas órdenes llegan con SKU vacío:
    la corrección del costo 0 lo usa con prioridad sobre las demás reglas y la ingesta lo usa como respaldo del costo (así las órdenes nuevas no entran con costo 0).
    `variacion_id` vacío = toda la publicación."""

    __tablename__ = "publicacion_sku"
    __table_args__ = (UniqueConstraint("item_ml", "variacion_id", name="uq_publicacion_sku_item_variacion"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    item_ml: Mapped[str] = mapped_column(String(32), index=True)
    variacion_id: Mapped[str] = mapped_column(String(32), default="")
    sku: Mapped[str] = mapped_column(String(100))
    nota: Mapped[str | None] = mapped_column(String(300), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CorreccionCostoEnvio(Base):
    """Corrección de «Costo Envio» de una venta Flex (`logistic_type = self_service`) en `venta_ecom`: AUDITORÍA (valores anteriores, para revertir) y ESTADO de la corrida (reanudable).
    `estado`: pendiente → erp_ok → completa · omitida · error. Ver `correccion_costo_envio_flex.py`. Una orden `completa` no se vuelve a tocar."""

    __tablename__ = "correccion_costo_envio"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    lote: Mapped[str] = mapped_column(String(32), index=True)
    numero_orden: Mapped[str] = mapped_column(String(64), index=True)
    venta_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    cuenta: Mapped[str | None] = mapped_column(String(8), nullable=True)
    estado: Mapped[str] = mapped_column(String(16), default="pendiente", index=True)
    costo_envio_viejo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    costo_envio_nuevo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    neto_viejo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    neto_nuevo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad_vieja: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad_nueva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    valores_erp_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    sheet_estado: Mapped[str | None] = mapped_column(String(24), nullable=True)
    valores_sheet_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    detalle: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class FravegaPlanSku(Base):
    """Plan de cuotas de una publicación de Frávega con vigencia desde una fecha (`fravega_plan_sku`), editable por Maxx desde el ERP (o leído del Seller Center). Tiene prioridad sobre la última orden
    liquidada del SKU al estimar la comisión y el fee de una orden SIN liquidación. Comisión = `comision_base` (si es None, el parámetro `fravega_comision_base`) + `financiera`; `fee_logistico` None = el del SKU / general.
    Valores como fracción (0,15 = 15 %). `origen`: manual | seller_center."""

    __tablename__ = "fravega_plan_sku"
    __table_args__ = (UniqueConstraint("sku", "vigente_desde", name="uq_fravega_plan_sku"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    vigente_desde: Mapped[date] = mapped_column(Date)
    comision_base: Mapped[Decimal | None] = mapped_column(Numeric(8, 5), nullable=True)
    financiera: Mapped[Decimal] = mapped_column(Numeric(8, 5), default=Decimal(0))
    fee_logistico: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    origen: Mapped[str] = mapped_column(String(16), default="manual")
    plan_nombre: Mapped[str | None] = mapped_column(String(120), nullable=True)
    nota: Mapped[str | None] = mapped_column(String(200), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CorreccionIvaCargos(Base):
    """Reexpresión de una venta con el criterio «comisión y envío SIN IVA (÷ 1,21)» (`correccion_iva_cargos`). `categoria`: anterior_al_corte | desde_el_corte_no_coincide.
    `estado`: pendiente → erp_ok → completa · omitida · error. Guarda el valor anterior de cada campo del ERP y de cada celda del Sheet."""

    __tablename__ = "correccion_iva_cargos"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    lote: Mapped[str] = mapped_column(String(32), index=True)
    numero_orden: Mapped[str] = mapped_column(String(64), index=True)
    venta_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    cuenta: Mapped[str | None] = mapped_column(String(8), nullable=True)
    categoria: Mapped[str | None] = mapped_column(String(32), nullable=True)
    estado: Mapped[str] = mapped_column(String(16), default="pendiente", index=True)
    neto_viejo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    neto_nuevo: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad_vieja: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad_nueva: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    valores_erp_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    sheet_estado: Mapped[str | None] = mapped_column(String(24), nullable=True)
    valores_sheet_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    detalle: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CierreErpSheet(Base):
    """Auditoría de «Excluida en ERP» (`cierre_erp_sheet`): una fila por fila del Sheet que se actualiza (columna nueva, EstadoPago, EstadoVenta y, en «sin costo», la rentabilidad).
    `accion`: excluir | volver_a_contar. `estado`: pendiente → completa · omitida · error. Guarda el valor anterior de cada celda."""

    __tablename__ = "cierre_erp_sheet"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    lote: Mapped[str] = mapped_column(String(32), index=True)
    numero_orden: Mapped[str] = mapped_column(String(64), index=True)
    fila_sheet: Mapped[int | None] = mapped_column(Integer, nullable=True)
    venta_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    accion: Mapped[str] = mapped_column(String(20))
    motivo: Mapped[str | None] = mapped_column(String(120), nullable=True)
    estado: Mapped[str] = mapped_column(String(16), default="pendiente", index=True)
    valores_nuevos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    valores_sheet_viejos: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    sheet_estado: Mapped[str | None] = mapped_column(String(24), nullable=True)
    facturacion: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    rentabilidad: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    actualizado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DevolucionFravega(Base):
    """Orden de Frávega devuelta (`devolucion_fravega`), cargada por Maxx (liquidación de noviembre + Seller Central). Una fila por id base de Frávega (`v94192919`, sin prefijo FVG- ni sufijo frvg-0N).
    Se guarda aparte para que volver a guardar el cierre de un día no la reincorpore: la ingesta excluye con motivo DEVOLUCION_FRAVEGA toda orden cuyo `orden_externa` cruce. `estado`: pendiente (aún sin
    venta en el ERP) · aplicada · ya_excluida. Guarda el valor anterior de la venta para poder deshacer."""

    __tablename__ = "devolucion_fravega"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    orden_base: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    id_original: Mapped[str | None] = mapped_column(String(64), nullable=True)
    origen: Mapped[str | None] = mapped_column(String(40), nullable=True)
    lote: Mapped[str | None] = mapped_column(String(32), nullable=True)
    motivo: Mapped[str] = mapped_column(String(24), default="DEVOLUCION_FRAVEGA")      # DEVOLUCION_FRAVEGA | CANCELADA_FRAVEGA
    estado: Mapped[str] = mapped_column(String(16), default="pendiente", index=True)
    ventas_afectadas: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OrdenEliminadaEcom(Base):
    """Orden que Ecom tiene en «Eliminadas» (tab `trash`) y que el ERP excluyó con motivo ELIMINADA_ECOM (`eliminadas_ecom.py`). Sirve de auditoría: guarda el estado anterior de cada
    venta afectada para poder deshacer, y de qué lote salió."""

    __tablename__ = "orden_eliminada_ecom"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    numero_orden: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    lote: Mapped[str | None] = mapped_column(String(32), nullable=True)
    estado: Mapped[str] = mapped_column(String(16), default="aplicada", index=True)      # aplicada | revertida
    estado_ecom: Mapped[str | None] = mapped_column(String(60), nullable=True)         # tab y estado de pago que Ecom devolvió al detectarla
    ventas_afectadas: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OrdenEstadoPagoEcom(Base):
    """Orden que el ERP tenía cobrada y que Ecom pasó después a Reembolsado / Cancelado / otro estado de pago (`estado_pago_ecom.py`). Guarda el estado de pago anterior y el estado de cada venta
    afectada (excluido, motivo) para poder revertir."""

    __tablename__ = "orden_estado_pago_ecom"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    numero_orden: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    lote: Mapped[str | None] = mapped_column(String(32), nullable=True)
    estado: Mapped[str] = mapped_column(String(16), default="aplicada", index=True)      # aplicada | revertida
    estado_pago_anterior: Mapped[str | None] = mapped_column(String(60), nullable=True)
    estado_pago_nuevo: Mapped[str | None] = mapped_column(String(60), nullable=True)
    ventas_afectadas: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CostoManualOrden(Base):
    """Costo del producto cargado A MANO para UNA orden (total en USD, p. ej. un combo que Ecom no resuelve). Lo usa la corrección de costo 0 con prioridad sobre toda otra regla
    (`correccion_costo_cero.planear_orden`); no cambia nada hasta que se hace Simular y Aplicar."""

    __tablename__ = "costo_manual_orden"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    numero_orden: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    costo_usd: Mapped[Decimal] = mapped_column(MONEY)
    nota: Mapped[str | None] = mapped_column(String(300), nullable=True)
    creado: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
