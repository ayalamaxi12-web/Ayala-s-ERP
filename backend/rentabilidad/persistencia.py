"""Orquestación de un período: fuente ya traducida por su adaptador
(`FilaTactica`/`FilaEcom`) -> motor ya probado -> lookups de clasificación ->
`VentaTactica`/`VentaEcom` en memoria.

Ni `calculators.py` ni `adapters.py` se tocan, esto solo los orquesta.

**Dos modos, deliberadamente separados** (ajuste de arquitectura pedido por
Maxx, 2026-08-10 — "no quiero que cada consulta quede guardada"):

- `construir_filas_*()` — el motor corre, devuelve objetos `VentaTactica`/
  `VentaEcom` en memoria, **nunca se agregan a la sesión ni se comitean**.
  Es lo que usa la consulta en vivo: se muestra y se descarta.
- `guardar_cierre_*()` — llama a `construir_filas_*()` y además reemplaza
  el período en la base (`db.add` de cada fila + borrado de las anteriores
  de ese período). Es lo único que persiste, y solo corre cuando el
  usuario hace clic en "Guardar cierre" — nunca como efecto secundario de
  una consulta.

**"Guardar cierre" recarga el período entero, no hace upsert.** Los modelos
no tienen UniqueConstraint por comprobante/orden a propósito (duplicados son
INFORMATIVO — control V-16, no un error de esquema). Sin clave natural para
upsert, volver a guardar el mismo cierre borra sus filas anteriores y
vuelve a insertar — decisión técnica: no cambia ningún número, solo qué pasa
si guardás el mismo cierre dos veces.

Clasificación resuelta para TODAS las filas, incluidas las de régimen sin
cálculo (`LINEAS_SIN_CALCULO`) — PM/subcategoría/responsable son lookups por
SKU/empresa independientes del régimen, y el control V-13 ("línea sin PM")
necesita que se hayan intentado igual.

La exclusión por estado de pago (Reembolsado/Sin cobro/Mediación) usa el motivo dedicado
`ESTADO_PAGO` (antes se usaba `MANUAL` como placeholder; la migración `w7l8m9n0o1p2` reclasificó las
filas viejas). El canal `mp_external_reference` se guarda excluido con `CANAL_EXTERNO` (no cuenta nunca)."""
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from .adapters import (
    ClasificacionProvider,
    CostoVigenteProvider,
    IvaProvider,
    MargenObjetivoProvider,
    ResponsableProvider,
    StockProvider,
    VinculacionProvider,
)
from .calculators import (
    LineaEcomInput,
    LineaTacticaInput,
    RentabilidadEcomCalculator,
    RentabilidadTacticaCalculator,
    ResultadoEcom,
    ResultadoTactica,
    calcular_facturacion_iva,
    resolver_ao_orden,
)
from .config import ConfiguracionFaltante
from .ingesta_ecom import (
    ORIGEN_COMISION_ESTIMADO_FRAVEGA,
    ORIGEN_COMISION_ESTIMADO_ONCITY,
    ORIGEN_COMISION_LIQUIDACION_FRAVEGA,
    FilaEcom,
    ResultadoIngestaEcom,
)
from .ingesta_tactica import FilaTactica
from .liquidacion_fravega import LiquidacionFravega as ArchivoLiquidacionFravega
from .liquidacion_fravega import OrdenLiquidada
from .models import (
    CierreRentabilidad,
    LiquidacionFravega,
    MotivoExclusion,
    ParametroTasa,
    PricingParametro,
    SkuExcluido,
    VentaEcom,
    VentaTactica,
)


def _primer_sku(skus_vendidos: str) -> str:
    """Mismo criterio que `resolver_ao_orden`/§8.1 paso 3: una orden ECOM
    puede traer varios SKU separados por coma, se usa el primero."""
    return skus_vendidos.split(",")[0].strip()


def _opcional(fn, default):
    """Corre un lookup de clasificación (informativo — PM, subcategoría,
    responsable, márgenes objetivo, stock, vinculación...) y si falla,
    degrada a `default` en vez de abortar la fila entera. Solo el cálculo
    del motor (costo/IVA, mandatorio) debe poder frenar una fila — el resto
    es INFORMATIVO/CALCULADO-clasificación, no el resultado.

    Atrapa `Exception` a propósito, no solo `ConfiguracionFaltante`:
    encontrado en vivo (2026-08-11, corriendo `/ecom/periodo` contra la API
    real) que con `RENT_SHEET_GLOBAL_ID` configurado pero sin
    `credentials.json`/`GOOGLE_CREDENTIALS_JSON` en el entorno, Google
    Sheets no levanta `ConfiguracionFaltante` (la fuente SÍ está
    configurada) sino `FileNotFoundError` — y sin este catch más amplio,
    un solo error de credenciales/red en un lookup opcional tumbaba la
    consulta completa. Es intencional y no tapa bugs de este módulo: lo
    que corre adentro de `fn()` es siempre una llamada a un proveedor
    externo (Sheets), nunca lógica propia."""
    try:
        return fn()
    except Exception:
        return default


def _exclusion_por_sku(db: Session, sku: str) -> tuple[bool, MotivoExclusion | None]:
    """`sku_excluido` (§1.3 RENTABILIDAD_IMPLEMENTACION.md) está vacía por
    defecto (P-05 pendiente del funcional) — esta consulta no tiene ningún
    efecto hasta que Maxx la complete; no es una regla nueva, es el
    mecanismo ya previsto para esa tabla."""
    fila = db.get(SkuExcluido, sku)
    if fila is not None and fila.activo:
        return True, fila.motivo
    return False, None


# ── TACTICA ──

def construir_venta_tactica(
    fila: FilaTactica,
    resultado: ResultadoTactica,
    periodo: str,
    pm: str | None,
    subcategoria: str | None,
    responsable: str | None,
    margen_l3: Decimal | None,
    margen_l4: Decimal | None,
    margen_l5: Decimal | None,
    excluido: bool = False,
    motivo_exclusion: MotivoExclusion | None = None,
) -> VentaTactica:
    """Une lo que trae el adaptador SQL (`fila`, columnas DATO) con lo que
    resuelve el motor (`resultado`, columnas CALCULADO) y la clasificación
    (columnas F). Las columnas INFORMATIVO/ROTO que ningún adaptador
    relevado resuelve (K, M, R, X, Familia, SKU Margen Negativo) quedan en
    `None` — no se inventan (mismo criterio que el resto de `rentabilidad/`)."""
    return VentaTactica(
        periodo=periodo,
        excluido=excluido,
        motivo_exclusion=motivo_exclusion,
        regimen=resultado.regimen,
        fecha=fila.fecha,
        empresa=fila.empresa or "",
        codigo=fila.codigo,
        descripcion=fila.descripcion,
        fabricante=fila.fabricante,
        tipo_producto=fila.tipo_producto,
        familia=None,
        vendedor=fila.vendedor,
        tipo_factura=fila.tipo_factura,
        nro_factura=fila.nro_factura,
        precio_compra_lista=None,
        costo_lista=resultado.costo_lista,
        precio_venta_lista=None,
        cantidad=fila.cantidad,
        costo_total_dolares=resultado.costo_total_dolares,
        precio_venta=fila.precio_venta,
        iva_producto=resultado.iva_producto,
        margen_informado=None,
        iva=resultado.iva,
        imp_cheque=resultado.imp_cheque,
        iibb=resultado.iibb,
        tc=fila.tc,
        costo_total_pesos=resultado.costo_total_pesos,
        margen_x=None,
        costo_financiero_1=resultado.costo_financiero_1,
        costo_financiero_2=resultado.costo_financiero_2,
        margen_real=resultado.margen_real,
        margen_pct=resultado.margen_pct,
        sku_margen_negativo=None,
        pm=pm,
        canal_tactica="Canal Tactica",
        subcategoria=subcategoria,
        precio_venta_iva=resultado.precio_venta_iva,
        responsable=responsable,
        margen_l3=margen_l3,
        margen_l4=margen_l4,
        margen_l5=margen_l5,
    )


@dataclass
class ResultadoPersistenciaTactica:
    filas: list[VentaTactica] = field(default_factory=list)
    config_faltante: list[str] = field(default_factory=list)  # nro_factura de líneas que no se pudieron clasificar/calcular por config


def construir_filas_tactica(
    db: Session,
    filas: list[FilaTactica],
    costo_provider: CostoVigenteProvider,
    iva_provider: IvaProvider,
    clasificacion_provider: ClasificacionProvider,
    responsable_provider: ResponsableProvider,
    margen_provider: MargenObjetivoProvider,
) -> ResultadoPersistenciaTactica:
    """Corre el motor + clasificación sobre cada `FilaTactica` y devuelve
    objetos `VentaTactica` **en memoria** — no los agrega a la sesión ni
    escribe nada (`db` solo se usa para leer `parametro_tasa` y
    `sku_excluido`). Es la función que usa tanto la consulta en vivo
    (se descartan) como `guardar_cierre_tactica` (se persisten, abajo)."""
    calculador = RentabilidadTacticaCalculator(db, costo_provider, iva_provider)
    resultado = ResultadoPersistenciaTactica()

    for fila in filas:
        try:
            r = calculador.calcular(fila.a_linea_input())
        except ConfiguracionFaltante:
            resultado.config_faltante.append(fila.nro_factura)
            continue

        pm, subcategoria = _opcional(lambda: clasificacion_provider.pm_y_subcategoria(fila.codigo), (None, None))
        responsable = _opcional(lambda: responsable_provider.obtener(fila.empresa), None) if fila.empresa else None
        l3, l4, l5 = _opcional(lambda: margen_provider.l3_l4_l5(fila.codigo), (None, None, None))
        excluido, motivo = _exclusion_por_sku(db, fila.codigo)

        venta = construir_venta_tactica(
            fila, r, "", pm, subcategoria, responsable, l3, l4, l5,
            excluido=excluido, motivo_exclusion=motivo,
        )
        resultado.filas.append(venta)

    return resultado


def guardar_cierre_tactica(
    db: Session,
    periodo: str,
    filas: list[FilaTactica],
    costo_provider: CostoVigenteProvider,
    iva_provider: IvaProvider,
    clasificacion_provider: ClasificacionProvider,
    responsable_provider: ResponsableProvider,
    margen_provider: MargenObjetivoProvider,
) -> ResultadoPersistenciaTactica:
    """**Única función que escribe `venta_tactica`.** Construye igual que
    `construir_filas_tactica` y reemplaza el período completo (ver docstring
    del módulo). No hace commit — eso lo decide quien tiene la sesión."""
    resultado = construir_filas_tactica(
        db, filas, costo_provider, iva_provider,
        clasificacion_provider, responsable_provider, margen_provider,
    )
    db.query(VentaTactica).filter(VentaTactica.periodo == periodo).delete(synchronize_session=False)
    for venta in resultado.filas:
        venta.periodo = periodo
        db.add(venta)
    return resultado


# ── ECOM ──

def construir_venta_ecom(
    fila: FilaEcom,
    resultado: ResultadoEcom | None,
    periodo: str,
    pm: str | None,
    subcategoria: str | None,
    vinculacion: str,
    ao: Decimal | None,
    facturacion_iva: Decimal | None,
    stock: Decimal | None,
    ventas_30d: Decimal | None,
    dias_de_stock: str | None,
    rentabilidad_real,
    excluido: bool,
    motivo_exclusion: MotivoExclusion | None,
    categoria: str | None = None,
    subcategoria2: str | None = None,
) -> VentaEcom:
    """`resultado` es `None` para las líneas que el adaptador ya separó como
    `incidencias_costo` (costo no resuelto) — el motor nunca corrió sobre
    ellas (mismo criterio que `EcomExcelAdapter`, no se inventa un cálculo).
    Columnas INFORMATIVO pendientes P-02 (`iva_a_favor`, `cash`,
    `utilidad_venta`, `utilidad_costo`), `responsable_de_ventas` (vacío en
    el período vigente, según el propio modelo) y `precio_de_venta_roto`
    (ROTO, O-04) quedan en `None` — no hay adaptador que las resuelva."""
    rentabilidad_real_num = rentabilidad_real if isinstance(rentabilidad_real, Decimal) else None
    return VentaEcom(
        periodo=periodo,
        excluido=excluido,
        motivo_exclusion=motivo_exclusion,
        numero_orden=fila.numero_orden,
        skus_vendidos=fila.skus_vendidos,
        fecha_creacion_venta=fila.fecha_creacion,
        estado_venta=fila.estado_venta,
        fecha_pago=fila.fecha_pago,
        estado_pago=fila.estado_pago,
        costo_sin_iva=fila.costo_sin_iva,
        iva_a_favor=None,
        canal_de_venta=fila.canal_de_venta,
        usuario_integracion=fila.usuario_integracion,
        medio_de_cobro=fila.medio_de_cobro,
        entrega_envio=fila.entrega_envio,
        comision_venta=fila.comision_venta,
        comision_cobro=Decimal(0),
        costo_envio=fila.costo_envio,
        impuestos_informados=fila.retenciones,
        precio_sin_iva=fila.precio_sin_iva,
        total_impuestos=None,
        imp_cheque=resultado.imp_cheque if resultado else None,
        iibb=resultado.iibb if resultado else None,
        precio_final=fila.precio_final,
        dif_iva=None,
        cash=None,
        utilidad_venta=None,
        utilidad_costo=None,
        neto=resultado.neto if resultado else None,
        costo_total=resultado.costo_total if resultado else None,
        rentabilidad=resultado.rentabilidad if resultado else None,
        pm=pm,
        subcategoria=subcategoria,
        rentabilidad_usd=resultado.rentabilidad_usd if resultado else None,
        facturacion_usd=resultado.facturacion_usd if resultado else None,
        responsable_de_ventas=None,
        categoria=categoria,
        subcategoria2=subcategoria2,
        periodo_excel=None,
        semana=None,
        sku_negativo=None,
        tc=fila.tc,
        vinculacion=vinculacion,
        iva=ao,
        facturacion_iva=facturacion_iva,
        stock=stock,
        ventas_30_dias=ventas_30d,
        dias_de_stock=dias_de_stock,
        precio_de_venta_roto=None,
        rentabilidad_real=rentabilidad_real_num,
        pct_rentabilidad=resultado.pct_rentabilidad if resultado else None,
        orden_externa=fila.orden_externa,
        origen_comision=fila.origen_comision,
        fuente_cargos=fila.fuente_cargos,
        observacion=fila.observacion,
        es_full=fila.es_full,
        unidades=fila.unidades,
        cuotas=fila.cuotas,
        cargo_cuotas=fila.cargo_cuotas,
        item_ml=fila.item_ml,
        permalink_ml=fila.permalink_ml,
    )


# ── Frávega: estimado hasta la liquidación, real después (Maxx, 2026-09-27) ──

OBSERVACION_CANCELADA_EN_FRAVEGA = (
    "Cancelada en Frávega según la liquidación pero cobrada en Ecom — posible desync Ecom↔Frávega, revisar a mano"
)
OBSERVACION_FRAVEGA_SIN_ORDEN = "Frávega sin número de orden del canal — no se puede cruzar con la liquidación"


def liquidacion_neta_fravega(db: Session, orden: str) -> OrdenLiquidada | None:
    """Suma de todas las liquidaciones cargadas para una orden de Frávega
    (una venta y su devolución pueden caer en quincenas distintas). `None`
    si ninguna liquidación la trae todavía."""
    filas = db.query(LiquidacionFravega).filter(LiquidacionFravega.orden == orden).all()
    if not filas:
        return None
    neta = OrdenLiquidada(orden=orden)
    for f in filas:
        neta.valor_sku += f.valor_sku
        neta.comision += f.comision
        neta.fee_logistico += f.fee_logistico
    return neta


@dataclass
class ComisionFravega:
    comision: Decimal
    costo_envio: Decimal
    origen: str
    observacion: str | None
    fuente: str | None = None


def _historico_fravega(db: Session) -> dict:
    """Lo que Frávega realmente cobró en las órdenes ya liquidadas: por SKU la tasa efectiva de comisión (comisión ÷ Precio Final, que incluye el plan de
    cuotas del SKU: 15 % de base + 6,8 / 10,6 / 13,7 / 16,6 %) y el fee logístico; más el promedio ponderado de la comisión (Σ comisión ÷ Σ Precio Final) y la mediana del fee para los SKU sin historia. Se calcula una vez
    por sesión (`db.info`)."""
    cache = db.info.get("_historico_fravega")
    if cache is not None:
        return cache
    from statistics import median
    from .pricing_pm import norm_sku

    de_orden = {v.orden_externa: (norm_sku(v.skus_vendidos), v.precio_final, v.fecha_creacion_venta or date.min, v.numero_orden)
                for v in db.query(VentaEcom).filter(VentaEcom.orden_externa.isnot(None)).all() if v.skus_vendidos and "," not in v.skus_vendidos}
    por_orden: dict[str, list[Decimal]] = {}
    for f in db.query(LiquidacionFravega).all():
        acum = por_orden.setdefault(f.orden, [Decimal(0), Decimal(0)])
        acum[0] += f.comision
        acum[1] += f.fee_logistico
    tasas: dict[str, list[Decimal]] = {}
    fees: dict[str, list[Decimal]] = {}
    suma_comision, suma_precio = Decimal(0), Decimal(0)           # promedio PONDERADO por Precio Final (cada orden pesa lo que vendió): mezcla real de planes de cuotas
    ultima_tasa: dict[str, tuple] = {}          # sku → ((fecha de compra, n.º de orden), tasa, orden): la ÚLTIMA orden liquidada por fecha de compra (Maxx, 29/12/2026: acierta 99 % con 979 operaciones)
    ultimo_fee: dict[str, tuple] = {}
    for orden, (comision, fee) in por_orden.items():
        if orden not in de_orden:
            continue
        sku, pf, fecha, numero = de_orden[orden]
        clave = (fecha, numero)
        if comision > 0 and pf and pf > 0:
            tasas.setdefault(sku, []).append(comision / pf)
            suma_comision += comision
            suma_precio += pf
            if sku not in ultima_tasa or clave > ultima_tasa[sku][0]:
                ultima_tasa[sku] = (clave, comision / pf, orden)
        if fee > 0:
            fees.setdefault(sku, []).append(fee)
            if sku not in ultimo_fee or clave > ultimo_fee[sku][0]:
                ultimo_fee[sku] = (clave, fee, orden)
    todas_tasas, todos_fees = [t for xs in tasas.values() for t in xs], [x for xs in fees.values() for x in xs]
    cache = {"tasa_sku": {k: v[1] for k, v in ultima_tasa.items()}, "fee_sku": {k: v[1] for k, v in ultimo_fee.items()},
             "ultima_orden_sku": {k: {"orden": v[2], "fecha": v[0][0].isoformat() if v[0][0] != date.min else None} for k, v in ultima_tasa.items()},
             "tasa_general": (suma_comision / suma_precio) if suma_precio > 0 else None, "fee_general": Decimal(str(median(todos_fees))) if todos_fees else None}
    db.info["_historico_fravega"] = cache
    return cache


def estimar_fravega(db: Session, sku: str | None, precio_final: Decimal, fecha: date | None = None) -> tuple[Decimal, Decimal, str]:
    """Comisión y fee logístico ESTIMADOS (sin IVA extra) de una orden de Frávega que todavía no tiene la liquidación real, con el plan y el envío de ese SKU
    (aprobado por Maxx, 2026-10-30). Orden de preferencia: tabla de planes del SKU (`fravega_plan_sku`, editable) → ÚLTIMA orden liquidada del SKU por fecha de compra → promedio PONDERADO de todas las órdenes liquidadas →
    `fravega_comision_promedio` (28,7 %, quincena 1-15/12: 122 ventas al 25,6 %, 30 al 31,6 % y 30 al 15 %; Maxx, 29/12/2026) y el fee logístico por defecto del motor. Devuelve (comisión, fee, de dónde salió)."""
    from .pricing_pm import norm_sku

    h = _historico_fravega(db)
    clave = norm_sku(sku) if sku else ""
    plan = None
    if clave:
        from .fravega_planes import plan_vigente
        plan = plan_vigente(db, clave, fecha)
    if plan is not None:
        base = plan.comision_base if plan.comision_base is not None else _tasa(db, "fravega_comision_base")
        tasa, origen = base + plan.financiera, f"tabla de planes del SKU (desde {plan.vigente_desde:%d/%m/%Y})"
    elif clave in h["tasa_sku"]:
        tasa, origen = h["tasa_sku"][clave], "última orden liquidada del SKU"
    elif h["tasa_general"] is not None:
        tasa, origen = h["tasa_general"], "promedio ponderado de las órdenes liquidadas"
    else:
        tasa, origen = (db.get(ParametroTasa, "fravega_comision_promedio").valor if db.get(ParametroTasa, "fravega_comision_promedio") else Decimal("0.287")), "promedio ponderado de la quincena 1-15/12 (28,7 %)"
    if plan is not None and plan.fee_logistico is not None:
        fee = plan.fee_logistico
    elif clave in h["fee_sku"]:
        fee = h["fee_sku"][clave]
    elif h["fee_general"] is not None:
        fee = h["fee_general"]
    else:
        par = db.query(PricingParametro).filter_by(canal="FRAVEGA", clave="fee_logistico_default").order_by(PricingParametro.vigente_desde.desc()).first()
        fee = par.valor if par else Decimal(0)
    return precio_final * tasa, fee, origen


def fuente_estimacion(origen: str) -> str:
    """Texto de «Criterio de cargos» de una comisión ESTIMADA de Frávega (el `origen` lo devuelve `estimar_fravega`)."""
    o = (origen or "").lower()
    if o.startswith("tabla"):
        return "tabla de planes del SKU" + origen[len("tabla de planes del SKU"):]
    if o.startswith("última") or o.startswith("ultima") or o.startswith("historial"):
        return "última liquidada del SKU"
    if "base + plan" in o:
        return "25,6% por defecto (estimado)"
    if "28,7" in o:
        return "estimado por promedio (28,7 % por defecto)"
    return "estimado por promedio"


def fuente_liquidacion(db: Session, orden_externa: str) -> str:
    """«liquidación real (quincena 01/12–15/12/2026)» con el rango de la liquidación más reciente que trae la orden; la API de Seller Center («próxima liquidación») se rotula aparte."""
    filas = db.query(LiquidacionFravega).filter(LiquidacionFravega.orden == orden_externa).all()
    if not filas:
        return "liquidación real"
    f = max(filas, key=lambda x: (x.liquidacion_hasta, x.liquidacion_desde))
    if (f.archivo or "") == ARCHIVO_PROXIMA_LIQUIDACION:
        return "liquidación real (próxima liquidación, Seller Center)"
    return f"liquidación real (quincena {f.liquidacion_desde:%d/%m}–{f.liquidacion_hasta:%d/%m/%Y})"


def comision_fravega(db: Session, orden_externa: str | None, precio_final: Decimal, sku: str | None = None, fecha: date | None = None) -> ComisionFravega:
    """Única regla de comisión/fee de Frávega — la usan tanto el armado de
    filas (`resolver_comision_fravega`) como la carga de una liquidación
    sobre ventas ya guardadas (`aplicar_liquidacion_fravega`), para que
    ambos caminos den siempre el mismo número:

    - Liquidada (suma de todas las liquidaciones cargadas deja venta neta):
      comisión y fee logístico reales → `LIQUIDACION_FRAVEGA`.
    - Comisión y fee: se suma `fravega_iva_cargos`, hoy **0** (Maxx,
      2026-10-27: los montos del Seller Center ya incluyen el IVA y se toman
      tal cual los muestra la plataforma, igual que ML; antes 21 %, decisión
      del 2026-09-29). Si algún día vuelve a hacer falta, es solo ese parámetro.
    - Sin liquidación todavía: comisión base estimada
      (`fravega_comision_base` × Precio Final), fee 0 → `ESTIMADO_FRAVEGA`,
      hasta que llegue la liquidación de la quincena.
    - Cancelada en Frávega (la liquidación la revierte entera) pero cobrada
      en Ecom: no se fuerza nada — sigue estimada y lleva una observación
      para revisarla a mano (caso real: 1387291 del 01/06/2026)."""
    mas_iva = 1 + _tasa(db, "fravega_iva_cargos")
    liquidada = liquidacion_neta_fravega(db, orden_externa) if orden_externa else None
    if liquidada is not None and not liquidada.cancelada:
        return ComisionFravega(
            liquidada.comision * mas_iva, liquidada.fee_logistico * mas_iva, ORIGEN_COMISION_LIQUIDACION_FRAVEGA, None, fuente_liquidacion(db, orden_externa),
        )
    if liquidada is not None:
        observacion = OBSERVACION_CANCELADA_EN_FRAVEGA
    elif not orden_externa:
        observacion = OBSERVACION_FRAVEGA_SIN_ORDEN
    else:
        observacion = None
    comision_est, fee_est, _origen = estimar_fravega(db, sku, precio_final, fecha)
    return ComisionFravega(comision_est * mas_iva, fee_est * mas_iva, ORIGEN_COMISION_ESTIMADO_FRAVEGA, observacion, fuente_estimacion(_origen))


def _tasa(db: Session, nombre: str) -> Decimal:
    tasa = db.get(ParametroTasa, nombre)
    if tasa is None:
        raise ValueError(f"Falta sembrar el parámetro de tasa '{nombre}' (ver seed.py).")
    return tasa.valor


def resolver_comision_fravega(db: Session, fila: FilaEcom) -> FilaEcom:
    """La API de Ecom no trae comisión ni fee logístico de Frávega (llega
    `origen_comision=ESTIMADO_FRAVEGA` con ambos en 0): se resuelven con
    `comision_fravega`. OnCity (canal manual, sin comisión en Ecom) toma la
    comisión estimada `oncity_comision_estimada` × Precio Final, + IVA de
    cargos (`oncity_iva_cargos`). Cualquier
    otra fila pasa sin cambios."""
    if fila.origen_comision == ORIGEN_COMISION_ESTIMADO_ONCITY:
        # + IVA de los cargos, igual que Frávega y que el motor de precios
        # (Maxx, 2026-09-29: si no, los desvíos de OnCity salen falsos).
        mas_iva = 1 + _tasa(db, "oncity_iva_cargos")
        return replace(fila, comision_venta=fila.precio_final * _tasa(db, "oncity_comision_estimada") * mas_iva)
    if fila.origen_comision not in (ORIGEN_COMISION_ESTIMADO_FRAVEGA, ORIGEN_COMISION_LIQUIDACION_FRAVEGA):
        return fila
    c = comision_fravega(db, fila.orden_externa, fila.precio_final, _primer_sku(fila.skus_vendidos) if "," not in fila.skus_vendidos else None, fila.fecha_creacion)
    return replace(
        fila, comision_venta=c.comision, costo_envio=c.costo_envio,
        origen_comision=c.origen, observacion=c.observacion or fila.observacion, fuente_cargos=c.fuente,
    )


@dataclass
class ResultadoPersistenciaEcom:
    filas: list[VentaEcom] = field(default_factory=list)
    config_faltante: list[str] = field(default_factory=list)
    # Órdenes que no se pudieron calcular por un dato inesperado: se saltean
    # y se listan, en vez de tirar abajo la corrida entera (bug del
    # 02/10/2026: una sola orden rompía todo el ciclo).
    con_error: list[tuple[str, str]] = field(default_factory=list)  # (orden, error)
    # Textos que no entraban en su columna y se recortaron (orden, campo).
    recortadas: list[tuple[str, str]] = field(default_factory=list)


def _recortar_largos(venta: VentaEcom) -> list[str]:
    """Recorta cualquier texto más largo que su columna `String(n)`, para
    que un dato raro de la API no haga fallar el INSERT de todo el período.
    Devuelve los campos recortados."""
    recortados = []
    for col in VentaEcom.__table__.columns:
        largo = getattr(col.type, "length", None)
        valor = getattr(venta, col.key, None)
        if largo and isinstance(valor, str) and len(valor) > largo:
            setattr(venta, col.key, valor[: largo - 1] + "…")
            recortados.append(col.key)
    return recortados


CANAL_EXTERNO = "mp_external_reference"
OBSERVACION_SIN_COSTO_EXTERNO = "Canal mp_external_reference: no es una venta del ERP (pago para que Future Graphics facture en blanco); no cuenta"


def es_canal_externo(canal: str | None) -> bool:
    return (canal or "").strip().lower() == CANAL_EXTERNO


def facturacion_canal_externo_cuenta(db: Session) -> bool:
    """`parametro_tasa.canal_externo_facturacion`: 0 (por defecto, decisión final de Maxx 29/12/2026) = el canal mp_external_reference NO cuenta en facturación ni rentabilidad, nunca; 1 solo si algún día se revierte."""
    t = db.get(ParametroTasa, "canal_externo_facturacion")
    return False if t is None else t.valor != 0


def _clasificar_fila_ecom(
    db: Session,
    fila: FilaEcom,
    iva_provider: IvaProvider,
    clasificacion_provider: ClasificacionProvider,
    vinculacion_provider: VinculacionProvider,
    stock_provider: StockProvider,
    margen_provider: MargenObjetivoProvider,
    excluido_por_estado: bool,
) -> VentaEcom:
    fila = resolver_comision_fravega(db, fila)
    primer_sku = _primer_sku(fila.skus_vendidos)

    # Costo/IVA del motor son mandatorios (§7): si no resuelven, se propaga
    # ConfiguracionFaltante y `persistir_ecom` salta la fila entera. Todo lo
    # demás de acá abajo es clasificación/informativo — degrada a `None`.
    # Canal mp_external_reference: pagos de la cuenta nueva de globalelectronicsargentina para que Future Graphics (mayorista) facture en blanco. NO son ventas del ERP (decisión final de Maxx, 29/12/2026):
    # no cuentan en facturación ni en rentabilidad, nunca. Se guardan EXCLUIDAS (motivo CANAL_EXTERNO, sin Neto: nada de 100 % falso) y no se borran; el export a n8n y «Agregar» solo toman las no excluidas.
    externo = es_canal_externo(fila.canal_de_venta)
    if externo:
        fila = replace(fila, observacion=(((fila.observacion or "") + " | ") if fila.observacion else "") + OBSERVACION_SIN_COSTO_EXTERNO)
    resultado = None if (fila.incidencia or externo) else RentabilidadEcomCalculator(db).calcular(LineaEcomInput(
        numero_orden=fila.numero_orden, costo_sin_iva=fila.costo_sin_iva,
        comision_venta=fila.comision_venta, costo_envio=fila.costo_envio,
        precio_sin_iva=fila.precio_sin_iva, precio_final=fila.precio_final, tc=fila.tc, fecha=fila.fecha_creacion,
        canal=fila.canal_de_venta, usuario=fila.usuario_integracion,
    ))

    # §8.1 paso 2: la cascada arranca por la lista COMPLETA de SKUs (la
    # fórmula real de la planilla es BUSCARV(B2; A:D; 4)); el provider ya
    # cae solo al primer SKU (paso 3) y al rango U (paso 4).
    # Mismas 4 columnas que la planilla (PM, Subcategoria, Categoria,
    # Subcategoria2) — la pantalla desglosa por `categoria`, que antes quedaba
    # vacía en los períodos cargados por el motor (2026-09-28).
    clasificacion = _opcional(
        lambda: clasificacion_provider.clasificacion_ecom(fila.skus_vendidos),
        {"pm": None, "subcategoria": None, "categoria": None, "subcategoria2": None},
    )
    pm, subcategoria = clasificacion["pm"], clasificacion["subcategoria"]
    vinculacion = _opcional(lambda: vinculacion_provider.estado(fila.numero_orden), "OK")
    # Factor de IVA: el que trae la API de Ecom; si no vino (Excel), Táctica.
    ao = fila.factor_iva if fila.factor_iva is not None else _opcional(
        lambda: resolver_ao_orden(iva_provider, fila.skus_vendidos), None,
    )
    facturacion_iva = calcular_facturacion_iva(fila.precio_final, ao)
    stock = _opcional(lambda: stock_provider.stock(primer_sku), None)
    ventas_30d = _opcional(lambda: stock_provider.ventas_30d(primer_sku), None)
    dias_de_stock = _opcional(lambda: stock_provider.dias_de_stock(primer_sku), "Sin ventas")
    rentabilidad_real = _opcional(lambda: margen_provider.rentabilidad_real(primer_sku), None)
    excluido_sku, motivo_sku = _exclusion_por_sku(db, primer_sku)

    excluido_canal = externo and not facturacion_canal_externo_cuenta(db)
    devuelta = None
    if fila.orden_externa:
        from .devolucion_fravega import motivo_de
        devuelta = _opcional(lambda: motivo_de(db, fila.orden_externa), None)       # devolución / cancelada de Frávega cargada por Maxx: no se reincorpora al volver a guardar el cierre
    excluido = excluido_por_estado or excluido_sku or excluido_canal or devuelta is not None
    motivo = MotivoExclusion.ESTADO_PAGO if excluido_por_estado else (motivo_sku if excluido_sku else (MotivoExclusion.CANAL_EXTERNO if excluido_canal else (devuelta if devuelta is not None else None)))

    return construir_venta_ecom(
        fila, resultado, "", pm, subcategoria, vinculacion, ao, facturacion_iva,
        stock, ventas_30d, dias_de_stock, rentabilidad_real, excluido, motivo,
        categoria=clasificacion["categoria"], subcategoria2=clasificacion["subcategoria2"],
    )


def construir_filas_ecom(
    db: Session,
    resultado_ingesta: ResultadoIngestaEcom,
    iva_provider: IvaProvider,
    clasificacion_provider: ClasificacionProvider,
    vinculacion_provider: VinculacionProvider,
    stock_provider: StockProvider,
    margen_provider: MargenObjetivoProvider,
    log=None,
) -> ResultadoPersistenciaEcom:
    """Igual que `construir_filas_tactica`: devuelve `VentaEcom` en memoria,
    sin agregarlas a la sesión. Cubre las tres listas que ya separa el
    adaptador (`lineas`, `excluidas_por_estado_pago`, `incidencias_costo`) —
    ninguna se descarta, todas se construyen con su `excluido` correspondiente."""
    resultado = ResultadoPersistenciaEcom()
    todas = (
        [(f, False) for f in resultado_ingesta.lineas]
        + [(f, True) for f in resultado_ingesta.excluidas_por_estado_pago]
        + [(f, False) for f in resultado_ingesta.incidencias_costo]
    )

    for n, (fila, excluido_por_estado) in enumerate(todas, start=1):
        if log and n % 250 == 0:
            log(f"Calculando: {n} de {len(todas)} órdenes")
        try:
            venta = _clasificar_fila_ecom(
                db, fila, iva_provider, clasificacion_provider,
                vinculacion_provider, stock_provider, margen_provider, excluido_por_estado,
            )
        except ConfiguracionFaltante:
            resultado.config_faltante.append(fila.numero_orden)
            continue
        except Exception as e:  # una orden rara no tira abajo el ciclo entero
            resultado.con_error.append((fila.numero_orden, f"{type(e).__name__}: {e}"))
            if log:
                log(f"AVISO: orden {fila.numero_orden} sin calcular ({type(e).__name__}: {e})")
            continue
        for campo in _recortar_largos(venta):
            resultado.recortadas.append((fila.numero_orden, campo))
        resultado.filas.append(venta)

    return resultado


def guardar_cierre_ecom(
    db: Session,
    periodo: str,
    resultado_ingesta: ResultadoIngestaEcom,
    iva_provider: IvaProvider,
    clasificacion_provider: ClasificacionProvider,
    vinculacion_provider: VinculacionProvider,
    stock_provider: StockProvider,
    margen_provider: MargenObjetivoProvider,
    log=None,
) -> ResultadoPersistenciaEcom:
    """**Única función que escribe `venta_ecom`.** Construye igual que
    `construir_filas_ecom` y reemplaza el período completo, para que la
    conciliación con el Excel siga siendo demostrable."""
    resultado = construir_filas_ecom(
        db, resultado_ingesta, iva_provider, clasificacion_provider,
        vinculacion_provider, stock_provider, margen_provider, log,
    )
    if log:
        log(f"Guardando {len(resultado.filas)} filas del período {periodo}")
    db.query(VentaEcom).filter(VentaEcom.periodo == periodo).delete(synchronize_session=False)
    for venta in resultado.filas:
        venta.periodo = periodo
        db.add(venta)
    return resultado


# ── Metadata del cierre (§3 del ajuste de arquitectura, 2026-08-10) ──

def registrar_cierre(
    db: Session,
    periodo: str,
    desde: date,
    hasta: date,
    tactica_guardado: bool | None = None,
    ecom_guardado: bool | None = None,
    ecom_origen: str | None = None,
    tc_ecom: Decimal | None = None,
    tc_ecom_origen: str | None = None,
) -> CierreRentabilidad:
    """Upsert por `periodo`: Táctica y Ecom pueden guardarse en llamadas
    separadas (Ecom hoy vía Excel, API pendiente) sin perder lo ya
    registrado — por eso los flags son `None` = "no tocar" en vez de
    sobrescribir siempre a `False`. `generado_en` se actualiza en cada
    llamada: es "cuándo se guardó por última vez algo de este cierre", no
    la fecha del primer guardado."""
    cierre = db.get(CierreRentabilidad, periodo)
    if cierre is None:
        cierre = CierreRentabilidad(periodo=periodo, desde=desde, hasta=hasta)
        db.add(cierre)
    cierre.desde = desde
    cierre.hasta = hasta
    cierre.generado_en = datetime.now(UTC)
    if tactica_guardado is not None:
        cierre.tactica_guardado = tactica_guardado
    if ecom_guardado is not None:
        cierre.ecom_guardado = ecom_guardado
    if ecom_origen is not None:
        cierre.ecom_origen = ecom_origen
    if tc_ecom is not None:
        cierre.tc_ecom = tc_ecom
        cierre.tc_ecom_origen = tc_ecom_origen
    return cierre


@dataclass
class ResultadoLiquidacionFravega:
    ordenes_en_liquidacion: int = 0
    ventas_actualizadas: list[str] = field(default_factory=list)  # numero_orden Ecom → real
    canceladas_observadas: list[str] = field(default_factory=list)  # numero_orden Ecom
    sin_venta_en_ecom: int = 0  # órdenes de la liquidación sin venta_ecom guardada (otros días / aún no cerradas)


def recalcular_venta_ecom(db: Session, venta: VentaEcom) -> None:
    """Vuelve a correr el motor sobre una venta ya guardada con sus propios
    datos (precio, costo, TC) y la comisión/envío que tenga ahora — mismo
    `RentabilidadEcomCalculator`, sin fórmula paralela."""
    r = RentabilidadEcomCalculator(db).calcular(LineaEcomInput(
        numero_orden=venta.numero_orden, costo_sin_iva=venta.costo_sin_iva,
        comision_venta=venta.comision_venta, costo_envio=venta.costo_envio,
        precio_sin_iva=venta.precio_sin_iva, precio_final=venta.precio_final, tc=venta.tc, fecha=venta.fecha_creacion_venta,
        cargos_sin_iva=venta.cargos_sin_iva, canal=venta.canal_de_venta, usuario=venta.usuario_integracion,
    ))
    venta.imp_cheque, venta.iibb, venta.neto = r.imp_cheque, r.iibb, r.neto
    venta.costo_total, venta.rentabilidad = r.costo_total, r.rentabilidad
    venta.rentabilidad_usd, venta.facturacion_usd = r.rentabilidad_usd, r.facturacion_usd
    venta.pct_rentabilidad = r.pct_rentabilidad


def aplicar_liquidacion_fravega(
    db: Session, liquidacion: ArchivoLiquidacionFravega, archivo: str | None = None,
) -> ResultadoLiquidacionFravega:
    """Guarda la liquidación (reemplaza las filas de ese mismo período de
    liquidación, así cargar el mismo archivo dos veces no duplica) y
    reemplaza el estimado por el real en las ventas de Frávega ya guardadas
    en `venta_ecom`, recalculando su rentabilidad. Idempotente.

    Misma regla que el armado de filas (`comision_fravega`): las canceladas
    en Frávega quedan con el estimado y una observación (posible desync
    Ecom↔Frávega), no se fuerzan. Las ventas que se guarden después (el cierre de un día
    ya liquidado) toman el real solas vía `resolver_comision_fravega`,
    porque la liquidación queda en la base."""
    if liquidacion.desde is None or liquidacion.hasta is None:
        raise ValueError("La liquidación no trae su período (Liquidación desde/hasta).")
    resultado = ResultadoLiquidacionFravega(ordenes_en_liquidacion=len(liquidacion.ordenes))
    db.query(LiquidacionFravega).filter(
        LiquidacionFravega.liquidacion_desde == liquidacion.desde,
        LiquidacionFravega.liquidacion_hasta == liquidacion.hasta,
    ).delete(synchronize_session=False)
    db.query(LiquidacionFravega).filter(
        LiquidacionFravega.archivo == ARCHIVO_PROXIMA_LIQUIDACION, LiquidacionFravega.orden.in_(list(liquidacion.ordenes)),
    ).delete(synchronize_session=False)
    for orden in liquidacion.ordenes.values():
        db.add(LiquidacionFravega(
            orden=orden.orden, valor_sku=orden.valor_sku, comision=orden.comision,
            fee_logistico=orden.fee_logistico, liquidacion_desde=liquidacion.desde,
            liquidacion_hasta=liquidacion.hasta, archivo=archivo,
        ))
    db.flush()

    con_venta = _reaplicar_ventas(db, list(liquidacion.ordenes), resultado)
    resultado.sin_venta_en_ecom = len(set(liquidacion.ordenes) - con_venta)
    return resultado


def _reaplicar_ventas(db: Session, ordenes: list[str], resultado: "ResultadoLiquidacionFravega") -> set[str]:
    """Vuelve a resolver comisión/envío (`comision_fravega`) de las ventas de Frávega guardadas con esas órdenes y recalcula su rentabilidad."""
    ventas = db.query(VentaEcom).filter(VentaEcom.orden_externa.in_(ordenes)).all()
    con_venta = set()
    for venta in ventas:
        con_venta.add(venta.orden_externa)
        c = comision_fravega(db, venta.orden_externa, venta.precio_final, venta.skus_vendidos if venta.skus_vendidos and "," not in venta.skus_vendidos else None, venta.fecha_creacion_venta)
        venta.comision_venta, venta.costo_envio = c.comision, c.costo_envio
        venta.origen_comision, venta.observacion, venta.fuente_cargos = c.origen, c.observacion, c.fuente
        if venta.rentabilidad is not None:  # las incidencias de costo no se calculan
            recalcular_venta_ecom(db, venta)
        if c.observacion == OBSERVACION_CANCELADA_EN_FRAVEGA:
            resultado.canceladas_observadas.append(venta.numero_orden)
        else:
            resultado.ventas_actualizadas.append(venta.numero_orden)
    return con_venta


# Marca de las filas de `liquidacion_fravega` que vienen del Seller Center («Próxima liquidación», antes del cierre de la quincena). La liquidación
# quincenal (Excel) manda siempre: las pisa orden por orden y nunca se suman a ella.
ARCHIVO_PROXIMA_LIQUIDACION = "API Seller Center · próxima liquidación"


def sincronizar_proxima_liquidacion(db: Session, ordenes: list) -> ResultadoLiquidacionFravega:
    """Reemplaza la comisión y el fee logístico ESTIMADOS por los reales de «Próxima liquidación» (ver `fravega_seller`).

    - Snapshot completo: se borran las filas anteriores de esta fuente y se vuelven a cargar (idempotente).
    - Las órdenes que ya están en una liquidación quincenal cargada se saltean (la quincenal es la final).
    - Las `Devuelta` y las sin comisión no se cargan: quedan estimadas hasta la liquidación (que trae las cancelaciones).
    - Las órdenes que estaban cargadas por esta fuente y ya no aparecen vuelven al estimado."""
    from .fravega_seller import ESTADO_DEVUELTA

    previas = {f.orden for f in db.query(LiquidacionFravega).filter(LiquidacionFravega.archivo == ARCHIVO_PROXIMA_LIQUIDACION).all()}
    con_quincenal = {f.orden for f in db.query(LiquidacionFravega).filter(LiquidacionFravega.archivo != ARCHIVO_PROXIMA_LIQUIDACION).all()
                     } | {f.orden for f in db.query(LiquidacionFravega).filter(LiquidacionFravega.archivo.is_(None)).all()}
    db.query(LiquidacionFravega).filter(LiquidacionFravega.archivo == ARCHIVO_PROXIMA_LIQUIDACION).delete(synchronize_session=False)
    vigentes = [o for o in ordenes if o.estado != ESTADO_DEVUELTA and o.comision > 0 and o.orden not in con_quincenal]
    for o in vigentes:
        db.add(LiquidacionFravega(orden=o.orden, valor_sku=o.valor_sku, comision=o.comision, fee_logistico=o.fee_logistico,
                                  liquidacion_desde=o.fecha, liquidacion_hasta=o.fecha, archivo=ARCHIVO_PROXIMA_LIQUIDACION))
    db.flush()
    resultado = ResultadoLiquidacionFravega(ordenes_en_liquidacion=len(vigentes))
    con_venta = _reaplicar_ventas(db, sorted(previas | {o.orden for o in vigentes}), resultado)
    resultado.sin_venta_en_ecom = len({o.orden for o in vigentes} - con_venta)
    return resultado


def ventas_fravega_estimadas(db: Session) -> list[VentaEcom]:
    """Ventas de Frávega guardadas que siguen con comisión estimada — las
    que todavía esperan su liquidación (o están observadas)."""
    return (
        db.query(VentaEcom)
        .filter(VentaEcom.origen_comision == ORIGEN_COMISION_ESTIMADO_FRAVEGA)
        .order_by(VentaEcom.periodo, VentaEcom.numero_orden)
        .all()
    )
