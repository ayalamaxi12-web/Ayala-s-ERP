"""Frávega: comisión estimada hasta la liquidación quincenal, real después
(decisión de Maxx, 2026-09-27). Fixtures con la forma real de la liquidación
`Liq-al-15062026.xlsx` (01/06→15/06/2026) y órdenes reales del 01/06/2026."""
from datetime import date
from decimal import Decimal

import pytest

from rentabilidad.adapters import (
    ClasificacionProvider,
    IvaProvider,
    MargenObjetivoProvider,
    StockProvider,
    VinculacionProvider,
)
from rentabilidad.ingesta_ecom import FilaEcom, ResultadoIngestaEcom
from rentabilidad.liquidacion_fravega import (
    LiquidacionFravegaAdapter,
    LiquidacionFravegaInvalida,
    procesar_liquidacion,
)
from rentabilidad.models import LiquidacionFravega, VentaEcom
from rentabilidad.persistencia import (
    OBSERVACION_CANCELADA_EN_FRAVEGA,
    aplicar_liquidacion_fravega,
    guardar_cierre_ecom,
    ventas_fravega_estimadas,
)

TC = Decimal("1540")


def _cerca(a, b, tol=Decimal("0.01")):
    return abs(Decimal(a) - Decimal(b)) <= tol


def _totales(desde="1/6/2026", hasta="15/6/2026", facturado=0, comisiones=0, fee=0):
    """Pestaña `Totales` real: los descuentos al vendedor vienen en negativo
    y las etiquetas traen espacios de más (se normalizan al leer)."""
    return {
        "Liquidación desde:": desde, "Liquidación hasta:": hasta,
        "Total Facturado c/ IVA neto de cancelaciones": facturado,
        "Total Comisiones (1)": -comisiones,
        "Total Servicios logísticos - Fee (2)": -fee,
    }


def _op(orden, tipo, valor, comision, fee):
    return {"Orden": orden, "Tipo de operacion": tipo, "Valor del sku": valor,
            "Valor total Comisiones": comision, "Fee logistico": fee}


# Detalle real (recortado) — 1387346 = v90781066frvg-01 (comisión base 15%
# + financiera 16%), 1387291 = v90777766frvg-01 (facturada el 02/06 y
# devuelta el 05/06 dentro de la misma liquidación).
_DETALLE = [
    _op("v90781066frvg-01", "Facturación", 760537.19, 235766.5289, 14639),
    _op("v90777766frvg-01", "Facturación", 28899, 4334.85, 1016),
    _op("v90777766frvg-01", "Devolución", 28899, 4334.85, 1016),
    # dos unidades de la misma orden: la segunda fila viene sin "Orden"
    _op("v90711591frvg-01", "Facturación", 8479, 1271.85, 2755),
    _op(None, "Facturación", 8479, 1271.85, None),
    {"Orden": None, "Tipo de operacion": None},  # relleno al final de la hoja
]


def _liquidacion():
    return procesar_liquidacion(
        _totales(facturado=760537.19 + 2 * 8479, comisiones=235766.5289 + 2 * 1271.85, fee=14639 + 2755),
        _DETALLE,
    )


# ── Lector de la liquidación ──

def test_liquidacion_agrupa_por_orden_arrastrando_la_orden_en_filas_sin_numero():
    liq = _liquidacion()
    assert liq.desde == date(2026, 6, 1) and liq.hasta == date(2026, 6, 15)
    orden = liq.ordenes["v90711591frvg-01"]
    assert orden.valor_sku == Decimal("16958")
    assert orden.comision == Decimal("2543.70")
    assert orden.fee_logistico == Decimal("2755")  # el fee va una sola vez por orden


def test_liquidacion_la_devolucion_revierte_valor_comision_y_fee():
    orden = _liquidacion().ordenes["v90777766frvg-01"]
    assert orden.valor_sku == 0 and orden.comision == 0 and orden.fee_logistico == 0
    assert orden.cancelada


def test_liquidacion_que_no_reconstruye_sus_totales_no_se_usa():
    with pytest.raises(LiquidacionFravegaInvalida, match="Total Comisiones"):
        procesar_liquidacion(_totales(facturado=760537.19, comisiones=1, fee=14639), _DETALLE[:1])


def test_liquidacion_con_tipo_de_operacion_desconocido_no_se_usa():
    with pytest.raises(LiquidacionFravegaInvalida, match="no relevado"):
        procesar_liquidacion(_totales(), [_op("v1frvg-01", "Ajuste raro", 1, 0, 0)])


def test_adapter_lee_con_la_funcion_inyectada():
    liq = LiquidacionFravegaAdapter(leer_hojas=lambda path: (
        _totales(facturado=760537.19, comisiones=235766.5289, fee=14639), _DETALLE[:1],
    )).procesar("x.xlsx")
    assert list(liq.ordenes) == ["v90781066frvg-01"]


# ── Persistencia: estimado → real ──

def _sin_clasificar():
    return dict(
        clasificacion_provider=ClasificacionProvider(sheet_id=None),
        vinculacion_provider=VinculacionProvider(sheet_id=None),
        stock_provider=StockProvider(sheet_id=None),
        margen_provider=MargenObjetivoProvider(sheet_ids={}, sheet_master_id=None),
    )


def _fila_fravega(numero_orden="1387346", orden_externa="v90781066frvg-01", **overrides):
    base = dict(
        numero_orden=numero_orden, skus_vendidos="PLANCHA-SUB-30X38-5EN1", canal_de_venta="Fravega",
        estado_pago="Cobrado", costo_sin_iva=Decimal("96.34"), comision_venta=Decimal(0),
        costo_envio=Decimal(0), precio_sin_iva=Decimal("688268.95"), precio_final=Decimal("760537.19"),
        tc=TC, orden_externa=orden_externa, origen_comision="ESTIMADO_FRAVEGA",
    )
    base.update(overrides)
    return FilaEcom(**base)


def _guardar(db, *filas, periodo="2026-06-01_2026-06-01"):
    ingesta = ResultadoIngestaEcom(lineas=list(filas), excluidas_por_estado_pago=[], incidencias_costo=[])
    guardar_cierre_ecom(db, periodo, ingesta, IvaProvider(), **_sin_clasificar())
    db.flush()


def _venta(db, numero_orden):
    return db.query(VentaEcom).filter_by(numero_orden=numero_orden).one()


# IVA que Frávega factura aparte sobre comisión y fee: se suma al costo
# (Maxx, 2026-09-29 — comisión completa, mismo criterio que ML/MP).
IVA_CARGOS = Decimal("1")  # fravega_iva_cargos = 0 desde el 2026-10-27: la comisión y el fee del Seller Center ya incluyen IVA


def _rentabilidad(precio_sin_iva, precio_final, comision, envio, costo_usd):
    q, v = Decimal(precio_sin_iva), Decimal(precio_final)
    return q - comision - envio - v * Decimal("0.012") - q * Decimal("0.05") - Decimal("149.12") - Decimal(costo_usd) * TC


def test_sin_liquidacion_ni_historia_se_estima_con_el_promedio_ponderado_28_7_y_el_fee_por_defecto(db_session):
    """Sin historial de órdenes liquidadas: promedio ponderado real de la quincena 1-15/12 (28,7 %, no 25,6 % fijo) y el fee logístico por defecto del motor (8.500)."""
    _guardar(db_session, _fila_fravega())
    venta = _venta(db_session, "1387346")
    assert venta.origen_comision == "ESTIMADO_FRAVEGA"
    assert venta.comision_venta == Decimal("760537.19") * Decimal("0.287") * IVA_CARGOS
    assert venta.costo_envio == Decimal("8500") * IVA_CARGOS
    assert venta.orden_externa == "v90781066frvg-01"
    assert _cerca(venta.rentabilidad, _rentabilidad("688268.95", "760537.19", Decimal("760537.19") * Decimal("0.287") * IVA_CARGOS, Decimal("8500") * IVA_CARGOS, "96.34"))
    assert [v.numero_orden for v in ventas_fravega_estimadas(db_session)] == ["1387346"]


def test_la_estimacion_usa_la_tasa_y_el_envio_del_sku_y_si_no_la_mediana_de_las_liquidadas(db_session):
    """Dos órdenes del mismo SKU ya liquidadas (comisión 28,4 % y fee 6.159): la próxima orden de ese SKU se estima igual; otro SKU sin historia usa la mediana."""
    from rentabilidad.persistencia import estimar_fravega
    _guardar(db_session, _fila_fravega(numero_orden="1", orden_externa="v1frvg-01", skus_vendidos="SKU-A", precio_final=Decimal("100000"), precio_sin_iva=Decimal("82644.63")))
    _guardar(db_session, _fila_fravega(numero_orden="2", orden_externa="v2frvg-01", skus_vendidos="SKU-A", precio_final=Decimal("50000"), precio_sin_iva=Decimal("41322.31")),
             periodo="2026-06-02_2026-06-02")
    for orden, comision in (("v1frvg-01", Decimal("28400")), ("v2frvg-01", Decimal("14200"))):
        db_session.add(LiquidacionFravega(orden=orden, valor_sku=Decimal("1"), comision=comision, fee_logistico=Decimal("6159"),
                                          liquidacion_desde=date(2026, 6, 1), liquidacion_hasta=date(2026, 6, 15), archivo="x"))
    db_session.flush()
    db_session.info.pop("_historico_fravega", None)
    c, fee, origen = estimar_fravega(db_session, "sku-a", Decimal("80000"))
    assert (c, fee, origen) == (Decimal("80000") * Decimal("0.284"), Decimal("6159"), "última orden liquidada del SKU")
    c2, fee2, origen2 = estimar_fravega(db_session, "SKU-NUEVO", Decimal("80000"))
    assert origen2 == "promedio ponderado de las órdenes liquidadas" and c2 == Decimal("80000") * Decimal("0.284") and fee2 == Decimal("6159")


def test_al_cargar_la_liquidacion_se_reemplaza_por_el_real_y_se_recalcula(db_session):
    _guardar(db_session, _fila_fravega())
    resultado = aplicar_liquidacion_fravega(db_session, _liquidacion(), archivo="Liq-al-15062026.xlsx")

    venta = _venta(db_session, "1387346")
    assert venta.origen_comision == "LIQUIDACION_FRAVEGA"
    assert venta.comision_venta == Decimal("235766.5289") * IVA_CARGOS
    assert venta.costo_envio == Decimal("14639") * IVA_CARGOS
    # 245.810,81 — el número del 01/06/2026 validado con Maxx: comisión y fee tal cual los trae la liquidación (sin sumarles IVA)
    assert _cerca(venta.rentabilidad, Decimal("245810.81"), tol=Decimal("0.5"))
    assert _cerca(venta.rentabilidad_usd, venta.rentabilidad / TC)
    assert resultado.ventas_actualizadas == ["1387346"]
    assert ventas_fravega_estimadas(db_session) == []


def test_recargar_la_misma_liquidacion_no_duplica_ni_cambia_el_numero(db_session):
    _guardar(db_session, _fila_fravega())
    aplicar_liquidacion_fravega(db_session, _liquidacion())
    antes = _venta(db_session, "1387346").rentabilidad
    aplicar_liquidacion_fravega(db_session, _liquidacion())
    assert _venta(db_session, "1387346").rentabilidad == antes
    assert db_session.query(LiquidacionFravega).filter_by(orden="v90781066frvg-01").count() == 1


def test_un_cierre_guardado_despues_de_la_liquidacion_ya_toma_el_real(db_session):
    aplicar_liquidacion_fravega(db_session, _liquidacion())
    _guardar(db_session, _fila_fravega())  # ej. se re-guarda el día ya liquidado
    venta = _venta(db_session, "1387346")
    assert venta.origen_comision == "LIQUIDACION_FRAVEGA"
    assert venta.comision_venta == Decimal("235766.5289") * IVA_CARGOS


def test_cancelada_en_fravega_pero_cobrada_en_ecom_no_se_fuerza_se_observa(db_session):
    # 1387291 real: la liquidación la revierte entera; Ecom la tiene cobrada.
    fila = _fila_fravega(
        numero_orden="1387291", orden_externa="v90777766frvg-01", skus_vendidos="TVS-ARM-14-55I-400X400",
        costo_sin_iva=Decimal("5.2"), precio_sin_iva=Decimal("23883.47"), precio_final=Decimal("28899"),
    )
    _guardar(db_session, fila)
    estimada = _venta(db_session, "1387291").rentabilidad

    resultado = aplicar_liquidacion_fravega(db_session, _liquidacion())

    venta = _venta(db_session, "1387291")
    assert resultado.canceladas_observadas == ["1387291"]
    assert venta.observacion == OBSERVACION_CANCELADA_EN_FRAVEGA
    assert venta.excluido is False  # no se fuerza la exclusión
    assert venta.origen_comision == "ESTIMADO_FRAVEGA"
    assert venta.rentabilidad == estimada


def test_devolucion_en_una_quincena_posterior_suma_contra_la_venta(db_session):
    _guardar(db_session, _fila_fravega())
    aplicar_liquidacion_fravega(db_session, _liquidacion())
    segunda = procesar_liquidacion(
        _totales(desde="16/6/2026", hasta="30/6/2026", facturado=-760537.19, comisiones=-235766.5289, fee=-14639),
        [_op("v90781066frvg-01", "Devolución", 760537.19, 235766.5289, 14639)],
    )
    resultado = aplicar_liquidacion_fravega(db_session, segunda)
    venta = _venta(db_session, "1387346")
    assert resultado.canceladas_observadas == ["1387346"]
    assert venta.observacion == OBSERVACION_CANCELADA_EN_FRAVEGA
    assert db_session.query(LiquidacionFravega).filter_by(orden="v90781066frvg-01").count() == 2


def test_ordenes_de_la_liquidacion_sin_venta_guardada_se_cuentan_aparte(db_session):
    _guardar(db_session, _fila_fravega())
    resultado = aplicar_liquidacion_fravega(db_session, _liquidacion())
    assert resultado.ordenes_en_liquidacion == 3
    assert resultado.sin_venta_en_ecom == 2


def test_las_ventas_que_no_son_fravega_no_se_tocan(db_session):
    ml = _fila_fravega(numero_orden="1", orden_externa=None, origen_comision="API", canal_de_venta="Mercadolibre",
                       comision_venta=Decimal("100"), costo_envio=Decimal("50"))
    _guardar(db_session, ml)
    venta = _venta(db_session, "1")
    assert venta.comision_venta == Decimal("100") and venta.costo_envio == Decimal("50")
    assert venta.origen_comision == "API"


# ── Endpoint: subir el .xlsx tal cual sale de Seller Center ──

def _xlsx_liquidacion(path):
    import openpyxl

    wb = openpyxl.Workbook()
    tot = wb.active
    tot.title = "Totales"
    for fila in [
        ("Seller:", "Global"), ("Liquidación desde:", "1/6/2026"), ("Liquidación hasta:", "15/6/2026"),
        ("Totales", "Valores $"), ("Total Facturado c/ IVA neto de cancelaciones", 760537.19),
        ("Total Comisiones  (1)", -235766.5289), ("Total Servicios logísticos - Fee (2)", -14639),
    ]:
        tot.append(fila)
    det = wb.create_sheet("Detalle de Operaciones")
    det.append(["Orden", "Id seq", "Tipo de operacion", "Fecha de operacion", "Fecha de compra", "Fee logistico",
                "Envío", "Sku", "Nombre del Sku", "Valor del sku", "Comisión Base", "Valor Comisión Base",
                "Comisión Comercial", "Valor Comisión Comercial", "Comisión Financiera", "Valor Comisión Financiera",
                "Total Comisiones", "Valor total Comisiones", "Valor total Descuento Comercial", "Nro de recibo"])
    det.append(["v90781066frvg-01", "1", "Facturación", "2/6/2026", "1/6/2026", 14639, 0, "1", "Plancha", 760537.19,
                0.15, 114080.5785, 0, 0, 0.16, 121685.9504, 0.31, 235766.5289, 0, None])
    wb.save(path)


@pytest.fixture()
def db_multihilo():
    """Como `db_session`, pero usable desde el hilo del TestClient (SQLite en
    memoria compartido entre hilos)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from rentabilidad import seed
    from rentabilidad.db import Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True, expire_on_commit=False)()
    seed.seed(session)
    session.commit()
    try:
        yield session
    finally:
        session.close()


def test_endpoint_carga_la_liquidacion_y_actualiza_las_ventas(db_multihilo, monkeypatch, tmp_path):
    db_session = db_multihilo
    from contextlib import contextmanager

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from rentabilidad import api

    @contextmanager
    def _sesion():
        yield db_session
        db_session.flush()

    monkeypatch.setattr(api, "sesion", _sesion)
    _guardar(db_session, _fila_fravega())
    path = tmp_path / "Liq-al-15062026.xlsx"
    _xlsx_liquidacion(path)

    app = FastAPI()
    app.include_router(api.router)
    with open(path, "rb") as f:
        r = TestClient(app).post("/rentabilidad/fravega/liquidacion", files={"archivo": (path.name, f)})

    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["desde"] == "2026-06-01" and cuerpo["ventas_actualizadas"] == 1
    assert cuerpo["fravega_pendientes"] == 0
    assert _venta(db_session, "1387346").origen_comision == "LIQUIDACION_FRAVEGA"
    assert TestClient(app).get("/rentabilidad/fravega/pendientes").json() == []


def test_endpoint_rechaza_una_liquidacion_que_no_cuadra(db_session, monkeypatch, tmp_path):
    import openpyxl
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from rentabilidad import api

    path = tmp_path / "liq.xlsx"
    _xlsx_liquidacion(path)
    wb = openpyxl.load_workbook(path)
    wb["Totales"]["B6"] = -1  # Total Comisiones que no coincide con el detalle
    wb.save(path)

    app = FastAPI()
    app.include_router(api.router)
    with open(path, "rb") as f:
        r = TestClient(app).post("/rentabilidad/fravega/liquidacion", files={"archivo": (path.name, f)})
    assert r.status_code == 422
    assert "Total Comisiones" in r.json()["detail"]


# ── OnCity: comisión estimada (canal manual en Ecom, Maxx 2026-09-29) ──

def test_oncity_se_guarda_con_la_comision_estimada(db_session):
    fila = _fila_fravega(numero_orden="1424588", orden_externa=None, canal_de_venta="OnCity",
                         origen_comision="ESTIMADO_ONCITY", precio_final=Decimal("17481"),
                         precio_sin_iva=Decimal("14447.11"), costo_sin_iva=Decimal("2.1"))
    _guardar(db_session, fila)
    venta = _venta(db_session, "1424588")
    assert venta.comision_venta == Decimal("17481") * Decimal("0.15") * Decimal("1.21")   # OnCity sigue sumando su IVA (oncity_iva_cargos = 21 %)
    assert venta.origen_comision == "ESTIMADO_ONCITY"
    assert _cerca(venta.rentabilidad, _rentabilidad("14447.11", "17481", Decimal("2622.15") * Decimal("1.21"), 0, "2.1"))


# ── «Próxima liquidación» del Seller Center (comisión y envío reales antes de la quincena) ──

from datetime import date as _date

from rentabilidad import fravega_seller as fs
from rentabilidad.persistencia import ARCHIVO_PROXIMA_LIQUIDACION, sincronizar_proxima_liquidacion


def _prox(orden="v90781066frvg-01", estado="Facturada", comision="235766.5289", fee="14639", valor="760537.19"):
    return fs.OrdenProximaLiquidacion(orden=orden, estado=estado, fecha=_date(2026, 6, 2), valor_sku=Decimal(valor), comision=Decimal(comision),
                                      fee_logistico=Decimal(fee), descuentos=Decimal(0), neto=Decimal(0))


def test_la_proxima_liquidacion_reemplaza_el_estimado_por_el_real_igual_que_la_quincenal(db_session):
    _guardar(db_session, _fila_fravega())
    r = sincronizar_proxima_liquidacion(db_session, [_prox()])
    venta = _venta(db_session, "1387346")
    assert venta.origen_comision == "LIQUIDACION_FRAVEGA"
    assert venta.comision_venta == Decimal("235766.5289") * IVA_CARGOS and venta.costo_envio == Decimal("14639") * IVA_CARGOS
    assert _cerca(venta.rentabilidad, Decimal("245810.81"), tol=Decimal("0.5"))     # mismo número que con la liquidación quincenal
    assert r.ventas_actualizadas == ["1387346"] and ventas_fravega_estimadas(db_session) == []


def test_sincronizar_dos_veces_no_duplica_y_si_la_orden_deja_de_aparecer_vuelve_al_estimado(db_session):
    _guardar(db_session, _fila_fravega())
    sincronizar_proxima_liquidacion(db_session, [_prox()])
    sincronizar_proxima_liquidacion(db_session, [_prox()])
    assert db_session.query(LiquidacionFravega).filter_by(orden="v90781066frvg-01").count() == 1
    sincronizar_proxima_liquidacion(db_session, [])
    assert _venta(db_session, "1387346").origen_comision == "ESTIMADO_FRAVEGA"
    assert db_session.query(LiquidacionFravega).count() == 0


def test_las_devueltas_y_las_sin_comision_no_se_cargan(db_session):
    _guardar(db_session, _fila_fravega())
    r = sincronizar_proxima_liquidacion(db_session, [_prox(estado="Devuelta"), _prox(orden="v1frvg-01", comision="0")])
    assert r.ordenes_en_liquidacion == 0 and _venta(db_session, "1387346").origen_comision == "ESTIMADO_FRAVEGA"


def test_la_liquidacion_quincenal_manda_y_nunca_se_suma_a_la_provisoria(db_session):
    _guardar(db_session, _fila_fravega())
    sincronizar_proxima_liquidacion(db_session, [_prox(comision="1")])                  # valor provisorio distinto del real
    aplicar_liquidacion_fravega(db_session, _liquidacion(), archivo="Liq.xlsx")
    filas = db_session.query(LiquidacionFravega).filter_by(orden="v90781066frvg-01").all()
    assert [f.archivo for f in filas] == ["Liq.xlsx"]                                   # la provisoria se fue
    assert _venta(db_session, "1387346").comision_venta == Decimal("235766.5289") * IVA_CARGOS
    sincronizar_proxima_liquidacion(db_session, [_prox(comision="1")])                  # y una sincronización posterior no la vuelve a meter
    assert [f.archivo for f in db_session.query(LiquidacionFravega).filter_by(orden="v90781066frvg-01").all()] == ["Liq.xlsx"]
    assert ARCHIVO_PROXIMA_LIQUIDACION not in {f.archivo for f in db_session.query(LiquidacionFravega).all()}


class _Resp:
    def __init__(self, status=200, cuerpo=None, texto_no_json=False):
        self.status_code, self._c, self._nj = status, cuerpo, texto_no_json

    def json(self):
        if self._nj:
            raise ValueError("html")
        return self._c


def test_traer_proxima_liquidacion_lee_montos_en_negativo_junta_envio_y_fee_y_pagina():
    item = lambda n, **k: {"fechaVenta": "2026-10-27T11:32:49.829Z", "nroOrden": n, "estado": "Facturada", "totalProductos": 72440, "totalComision": -18544.64,
                           "totalEnvio": 0, "totalFeeLogistico": -6159, "totalDescuentos": 0, "totalLiquidacion": 47736.36, **k}
    paginas = {1: {"items": [item("v1frvg-01")], "totalCount": 2}, 2: {"items": [item("v2frvg-01", totalEnvio=-100)], "totalCount": 2}}
    pedidas = []

    def get(url, params, cookies):
        import json
        f = json.loads(params["filter"])
        pedidas.append(f)
        return _Resp(200, paginas[f["page"]])
    r = fs.traer_proxima_liquidacion({"X-SELLER-AUTH": "a"}, get_fn=get)
    assert [o.orden for o in r] == ["v1frvg-01", "v2frvg-01"] and [p["page"] for p in pedidas] == [1, 2] and pedidas[0]["perPage"] == 200
    assert r[0].comision == Decimal("18544.64") and r[0].fee_logistico == Decimal("6159") and r[1].fee_logistico == Decimal("6259")
    assert r[0].fecha == _date(2026, 10, 27)


def test_sesion_vencida_o_sin_configurar_se_avisa_y_no_se_toca_nada():
    import pytest
    for resp in (_Resp(401), _Resp(302), _Resp(200, texto_no_json=True)):
        with pytest.raises(fs.SesionFravegaVencida):
            fs.traer_proxima_liquidacion({"X-SELLER-AUTH": "a"}, get_fn=lambda *a, r=resp: r)
    with pytest.raises(fs.FravegaNoConfigurado):
        fs.cookies_desde_env({})
    assert fs.cookies_desde_env({"FRAVEGA_SELLER_AUTH": "a", "FRAVEGA_SELLER_ID": "b", "FRAVEGA_SELLER_APP": "c"}) == {"X-SELLER-AUTH": "a", "X-FVG-SELLER-ID": "b", "X-SELLER-APP": "c"}


def test_el_cierre_diario_corre_la_sincronizacion_de_fravega_antes_de_armar_el_ciclo():
    """La corrida diaria (scripts/ecom_diario.py) sincroniza Frávega antes de construir y guardar las ventas, y un fallo no la frena."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "scripts" / "ecom_diario.py").read_text(encoding="utf-8")
    assert 0 < src.index("sincronizar_proxima_liquidacion") < src.index("fetch = api._fetch_fn_con_cache")
    assert "no se pudo sincronizar Frávega" in src


def test_el_iva_extra_de_fravega_es_cero_y_un_valor_viejo_de_la_base_se_corrige_una_sola_vez(db_session):
    from rentabilidad import seed
    from rentabilidad.models import ParametroTasa

    assert db_session.get(ParametroTasa, "fravega_iva_cargos").valor == 0           # base nueva
    db_session.get(ParametroTasa, "fravega_iva_cargos").valor = Decimal("0.21")      # base de producción: todavía tiene el 21 %
    seed.seed(db_session)
    assert db_session.get(ParametroTasa, "fravega_iva_cargos").valor == 0
    db_session.get(ParametroTasa, "fravega_iva_cargos").valor = Decimal("0.105")     # un valor cambiado a mano después no se pisa
    seed.seed(db_session)
    assert db_session.get(ParametroTasa, "fravega_iva_cargos").valor == Decimal("0.105")
