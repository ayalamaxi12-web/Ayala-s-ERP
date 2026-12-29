"""Cierre ERP vs Sheet: motivos de exclusión dedicados, canal externo (no es una venta), simulación (no escribe), aplicación con auditoría y exclusión mutua."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest

from rentabilidad import cierre_erp_sheet as C
from rentabilidad import correccion_costo_cero as CC
from rentabilidad.export_ventas_ecom import COLUMNAS
from rentabilidad.models import CierreErpSheet, MotivoExclusion, VentaEcom
from rentabilidad.rechequeo_ecom import HojaSheet

D = Decimal


class WS:
    def __init__(self, cab, filas):
        self.title, self.cab, self.filas, self.escrituras, self.col_count = "Rentabilidad", list(cab), filas, [], len(cab)

    def row_values(self, n):
        return list(self.cab)

    def col_values(self, i, value_render_option=None):
        return [self.cab[i - 1]] + [f[i - 1] if i - 1 < len(f) else "" for f in self.filas]

    def batch_get(self, rangos, value_render_option=None):
        from gspread.utils import a1_to_rowcol
        return [[list(self.filas[a1_to_rowcol(r.split(":")[0])[0] - 2])] for r in rangos]

    def batch_update(self, datos, value_input_option=None):
        from gspread.utils import a1_to_rowcol
        for d in datos:
            r, c1 = a1_to_rowcol(d["range"].split(":")[0])
            for k, v in enumerate(d["values"][0]):
                while len(self.filas[r - 2]) <= c1 - 1 + k:
                    self.filas[r - 2].append("")
                self.filas[r - 2][c1 - 1 + k] = v
            self.escrituras.append(d["range"])

    def add_cols(self, n):
        self.col_count += n

    def update(self, values, range_name):
        self.cab.append(values[0][0])
        for f in self.filas:
            f.append("")
        self.escrituras.append("ENCABEZADO " + values[0][0])


def _hoja(filas_def, con_columna=False):
    cab = [t for t, _ in COLUMNAS] + ["Acreditacion MP"] + (["Excluida en ERP"] if con_columna else [])
    i = {t: n for n, t in enumerate(cab)}
    filas = []
    for (o, canal, pago, venta, precio, rent) in filas_def:
        f = [""] * len(cab)
        f[i["Numero Orden"]], f[i["FechaCreacionVenta"]], f[i["Canal De Venta"]], f[i["EstadoPago"]], f[i["EstadoVenta"]] = o, "2026-12-10", canal, pago, venta
        f[i["Precio Final"]], f[i["Rentabilidad"]], f[i["Usuario Integracion"]], f[i["Acreditacion MP"]], f[i["imp ch"]] = precio, rent, "GLOBALELECTRONICSGROUP", "NO TOCAR", 777
        filas.append(f)
    return HojaSheet(WS(cab, filas)), i


def _v(o, pago="Cobrado", excluido=False, motivo=None, canal="Mercadolibre", rent=100, venta="Entregada"):
    return VentaEcom(periodo="2026-12", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=date(2026, 12, 10), costo_sin_iva=D(10), comision_venta=D(1), costo_envio=D(0), precio_final=D(1000),
                     precio_sin_iva=D(826), tc=D(1500), unidades=1, usuario_integracion="GLOBALELECTRONICSGROUP", canal_de_venta=canal, origen_comision="API", neto=D(80), rentabilidad=D(rent),
                     estado_pago=pago, estado_venta=venta, excluido=excluido, motivo_exclusion=motivo)


def _factory(db):
    @contextmanager
    def f():
        yield db
    return f


@pytest.fixture()
def datos(db_session):
    db_session.add_all([_v("1", "Reembolsado", True, MotivoExclusion.ESTADO_PAGO, venta="Cancelada"), _v("2", "En Mediación", True, MotivoExclusion.ESTADO_PAGO), _v("3"),
                        _v("4", "Cobrado", False), _v("5", "Cobrado", False, canal="mp_external_reference", rent=999), _v("6", "Cobrado", True, MotivoExclusion.NOTA_DEBITO)])
    db_session.commit()
    return db_session


SHEET = [("1", "Mercadolibre", "Cobrado", "Entregada", 1000, 100), ("2", "Mercadolibre", "Cobrado", "Entregada", 1000, 100), ("3", "Mercadolibre", "Cobrado", "Entregada", 1000, 100),
         ("4", "Mercadolibre", "Cobrado", "Entregada", 1000, 100), ("5", "mp_external_reference", "Cobrado", "Entregada", 1000, 999), ("6", "Mercadolibre", "Cobrado", "Entregada", 1000, 100),
         ("77", "Mercadolibre", "Cobrado", "Entregada", 500, 10)]


def test_motivo_real_no_es_manual(datos):
    hoja, _ = _hoja(SHEET)
    r = C.simular(datos, C.leer_sheet(hoja))
    p = {x["numero_orden"]: x for x in r["plan"]}
    assert p["1"]["motivo"] == "Reembolsado" and p["1"]["valores"] == {"Excluida en ERP": "Reembolsado", "EstadoPago": "Reembolsado", "EstadoVenta": "Cancelada"}
    assert p["2"]["motivo"] == "En Mediación" and p["6"]["motivo"] == "Nota de débito" and "EstadoPago" not in p["6"]["valores"]
    assert "3" not in p and "4" not in p and "MANUAL" not in r["informe"]
    assert [x["numero_orden"] for x in r["no_esta_en_erp"]] == ["77"]


def test_canal_externo_no_cuenta_nunca_y_no_se_borra_nada(datos):
    hoja, i = _hoja(SHEET)
    r = C.simular(datos, C.leer_sheet(hoja))
    p = next(x for x in r["plan"] if x["numero_orden"] == "5")
    assert p["accion"] == "excluir" and p["motivo"] == C.MOTIVO_EXTERNO and p["valores"] == {"Excluida en ERP": C.MOTIVO_EXTERNO}
    assert r["resumen"]["por_motivo"][C.MOTIVO_EXTERNO]["facturacion"] == -1000                   # sale de la facturación (no cuenta nunca)
    C.aplicar_tanda(_factory(datos), hoja, C.preparar_lote(datos, r["plan"]), 100)
    assert hoja.ws.filas[4][i["Precio Final"]] == 1000 and hoja.ws.filas[4][i["Rentabilidad"]] == 999        # la fila no se borra ni se toca: la borra Maxx a mano


def test_simular_no_escribe_y_resume(datos):
    hoja, _ = _hoja(SHEET)
    n = datos.query(CierreErpSheet).count()
    r = C.simular(datos, C.leer_sheet(hoja))
    assert hoja.ws.escrituras == [] and datos.query(CierreErpSheet).count() == n
    assert r["resumen"]["filas_que_cambian"] == 4 and r["resumen"]["por_cuenta"]["IT"]["filas"] == 4 and "2026-12" in r["resumen"]["por_mes"]
    assert r["resumen"]["por_motivo"]["Reembolsado"]["facturacion"] == -1000 and "SIMULACIÓN" in r["informe"]


def test_aplicar_toca_solo_lo_planeado_con_auditoria_y_sin_repetir(datos):
    hoja, i = _hoja(SHEET)
    plan = C.simular(datos, C.leer_sheet(hoja))["plan"]
    lote = C.preparar_lote(datos, plan)
    datos.commit()
    r = C.aplicar_tanda(_factory(datos), hoja, lote, 100)
    assert r["procesadas"] == 4
    ws = hoja.ws
    assert ws.cab[-1] == "Excluida en ERP" and ws.cab[:-1] == [t for t, _ in COLUMNAS] + ["Acreditacion MP"]        # solo se agregó la columna al final
    k = ws.cab.index("Excluida en ERP")
    f1 = ws.filas[0]
    assert f1[k] == "Reembolsado" and f1[i["EstadoPago"]] == "Reembolsado" and f1[i["EstadoVenta"]] == "Cancelada"
    assert f1[i["Acreditacion MP"]] == "NO TOCAR" and f1[i["imp ch"]] == 777 and f1[i["Precio Final"]] == 1000 and f1[i["Rentabilidad"]] == 100
    assert ws.filas[4][i["Rentabilidad"]] == 999 and ws.filas[4][i["Precio Final"]] == 1000 and ws.filas[4][k] == C.MOTIVO_EXTERNO   # canal externo: solo se marca, no se borra ni se toca nada más
    assert ws.filas[2][k] == "" and ws.filas[3][k] == ""                                                       # las que cuentan, intactas
    a = {x.numero_orden: x for x in datos.query(CierreErpSheet).all()}
    assert a["1"].estado == "completa" and a["1"].valores_sheet_viejos["EstadoPago"] == "Cobrado" and a["5"].valores_sheet_viejos["Excluida en ERP"] == ""
    n = len(ws.escrituras)
    assert C.aplicar_tanda(_factory(datos), hoja, lote, 100)["procesadas"] == 0 and len(ws.escrituras) == n
    assert C.simular(datos, C.leer_sheet(hoja))["plan"] == []                                                  # ya al día


def test_vuelve_a_contar_si_el_estado_se_vuelve_valido(datos):
    hoja, i = _hoja(SHEET)
    C.aplicar_tanda(_factory(datos), hoja, C.preparar_lote(datos, C.simular(datos, C.leer_sheet(hoja))["plan"]), 100)
    datos.commit()
    v = datos.query(VentaEcom).filter_by(numero_orden="2").one()
    v.estado_pago, v.excluido, v.motivo_exclusion = "Cobrado", False, None
    datos.commit()
    r = C.simular(datos, C.leer_sheet(hoja))
    p = r["plan"][0]
    assert len(r["plan"]) == 1 and p["accion"] == "volver_a_contar" and p["valores"] == {"Excluida en ERP": "", "EstadoPago": "Cobrado"} and r["resumen"]["facturacion_neta_que_sale_del_conteo"] == 1000
    C.aplicar_tanda(_factory(datos), hoja, C.preparar_lote(datos, r["plan"]), 100)
    assert hoja.ws.filas[1][hoja.ws.cab.index("Excluida en ERP")] == "" and hoja.ws.filas[1][i["EstadoPago"]] == "Cobrado"


def test_fila_corrida_no_se_pisa(datos):
    hoja, i = _hoja(SHEET[:1])
    lote = C.preparar_lote(datos, C.simular(datos, C.leer_sheet(hoja))["plan"])
    datos.commit()
    hoja.ws.filas[0][i["Numero Orden"]] = "999"
    hoja.filas_por_numero = {"999": [2]}
    C.aplicar_tanda(_factory(datos), hoja, lote, 10)
    assert datos.query(CierreErpSheet).one().estado == "omitida" and not any(e for e in hoja.ws.escrituras if not e.startswith("ENCABEZADO"))


def test_simular_con_periodo_lista_solo_erp_e_importe_distinto_con_motivo(datos):
    datos.add(_v("8")); datos.add(_v("9"))
    v9 = datos.query(VentaEcom).filter_by(numero_orden="9").one(); v9.precio_final = D(1210)
    datos.commit()
    hoja, _ = _hoja(SHEET + [("9", "Mercadolibre", "Cobrado", "Entregada", 1000, 1)])
    r = C.simular(datos, C.leer_sheet(hoja), date(2026, 12, 1), date(2026, 12, 31))
    ls = r["listas"]
    assert [d["orden"] for d in ls["solo_en_erp"]] == ["8"] and ls["solo_en_erp"][0]["motivo"] == "no_esta_en_el_sheet"
    assert ls["importes_distintos"][0]["orden"] == "9" and "1,21" in ls["importes_distintos"][0]["motivo"]


def test_exclusion_mutua_y_auto_apagado(monkeypatch, datos):
    monkeypatch.setitem(C._estado, "corriendo", True)
    assert CC.corriendo() and any("cierre ERP vs Sheet" in b for b in CC.bloqueos())
    assert not any("cierre ERP vs Sheet" in b for b in C.bloqueos())
    monkeypatch.setitem(C._estado, "corriendo", False)
    monkeypatch.delenv("CIERRE_ERP_SHEET_AUTO", raising=False)
    assert C.mantener_al_dia()["status"] == "apagada"
    monkeypatch.setenv("CIERRE_ERP_SHEET_AUTO", "1")
    monkeypatch.setattr(C, "_ecom_seguro", lambda: None)             # sin red en los tests
    hoja, _ = _hoja(SHEET)
    r = C.mantener_al_dia(lambda: hoja, _factory(datos), sincrono=True, agregar_corriendo=lambda: False)
    assert r["status"] == "started" and hoja.ws.filas[0][hoja.ws.cab.index("Excluida en ERP")] == "Reembolsado"
    assert C.mantener_al_dia(lambda: hoja, _factory(datos), sincrono=True, agregar_corriendo=lambda: False)["status"] == "al_dia"


def test_canal_externo_en_la_ingesta_no_cuenta_por_defecto(db_session):
    from rentabilidad.persistencia import es_canal_externo, facturacion_canal_externo_cuenta
    assert es_canal_externo(" MP_External_Reference ") and not es_canal_externo("Mercadolibre")
    assert facturacion_canal_externo_cuenta(db_session) is False                                 # por defecto NO cuenta (decisión final de Maxx)


def test_orden_que_no_existe_en_ecom_ni_en_el_erp_se_excluye_como_probable_cancelada(datos):
    hoja, i = _hoja(SHEET + [("78", "Mercadolibre", "Cobrado", "Entregada", 700, 50)])
    consultas = []

    def ecom(orden, dia):
        consultas.append(orden)
        return {"77": False, "78": True}[orden]
    r = C.simular(datos, C.leer_sheet(hoja), ecom_existe=ecom, hoy=date(2026, 12, 29))
    p = next(x for x in r["plan"] if x["numero_orden"] == "77")
    assert p["accion"] == "excluir" and p["motivo"] == "No existe en Ecom, probable cancelada" and p["valores"] == {"Excluida en ERP": "No existe en Ecom, probable cancelada"}
    assert r["resumen"]["por_motivo"]["No existe en Ecom, probable cancelada"]["facturacion"] == -500          # deja de contar igual que una reembolsada
    assert [x["numero_orden"] for x in r["no_esta_en_erp"]] == ["78"] and r["no_esta_en_erp"][0]["en_ecom"] is True        # está en Ecom: falta cargarla, no se excluye
    assert sorted(consultas) == ["77", "78"] and "SIMULACIÓN" in r["informe"]
    lote = C.preparar_lote(datos, r["plan"])
    datos.commit()
    C.aplicar_tanda(_factory(datos), hoja, lote, 100)
    k = hoja.ws.cab.index("Excluida en ERP")
    assert hoja.ws.filas[6][k] == "No existe en Ecom, probable cancelada" and hoja.ws.filas[6][i["Precio Final"]] == 500 and hoja.ws.filas[7][k] == ""
    n = len(consultas)
    r2 = C.simular(datos, C.leer_sheet(hoja), ecom_existe=ecom, hoy=date(2026, 12, 29))
    assert [x for x in r2["plan"] if x["numero_orden"] == "77"] == [] and consultas.count("77") == 1 and len(consultas) == n + 1      # ya marcada: no se vuelve a consultar


def test_sin_verificacion_de_ecom_o_muy_reciente_no_se_excluye(datos):
    hoja, _ = _hoja(SHEET)
    assert "77" not in {x["numero_orden"] for x in C.simular(datos, C.leer_sheet(hoja))["plan"]}                       # sin Ecom: queda en «no están en el ERP»
    assert "77" not in {x["numero_orden"] for x in C.simular(datos, C.leer_sheet(hoja), ecom_existe=lambda o, d: None, hoy=date(2026, 12, 29))["plan"]}   # Ecom no respondió
    r = C.simular(datos, C.leer_sheet(hoja), ecom_existe=lambda o, d: False, hoy=date(2026, 12, 11))                      # la fecha es de hace 1 día: dentro de la gracia
    assert "77" not in {x["numero_orden"] for x in r["plan"]} and [x["numero_orden"] for x in r["no_esta_en_erp"]] == ["77"]


def test_posventa_no_se_excluye_nunca_y_si_estaba_marcada_vuelve_a_contar(datos):
    datos.add(_v("90", pago="Sin Cobro", excluido=True, motivo=MotivoExclusion.ESTADO_PAGO, canal="Posventa", rent=-30))
    datos.commit()
    hoja, i = _hoja([("90", "Posventa", "Sin Cobro", "Cerrada", 0, -30), ("91", "Posventa", "Sin Cobro", "Cerrada", 0, -20)], con_columna=True)
    hoja.ws.filas[0][hoja.ws.cab.index("Excluida en ERP")] = "Sin Cobro"
    r = C.simular(datos, C.leer_sheet(hoja), ecom_existe=lambda o, d: False, hoy=date(2026, 12, 29))
    assert not [p for p in r["plan"] if p["accion"] == "excluir"]                       # ni la que el ERP excluye ni la que no está en el ERP (91)
    assert r["resumen"]["posventa_no_se_excluye"] + sum(1 for p in r["plan"] if p["accion"] == "volver_a_contar") == 2 and not r["no_esta_en_erp"]


def test_no_existe_en_ecom_solo_en_ml_it_mt_y_el_resto_se_lista_aparte(datos):
    hoja, i = _hoja([("101", "Mercadolibre", "Cobrado", "Entregada", 500, 50), ("102", "Woocommerce", "Cobrado", "Entregada", 400, 40), ("103", "Mercadolibre Carrito", "Cobrado", "Entregada", 300, 30)])
    hoja.ws.filas[2][i["Usuario Integracion"]] = "MERCADOECOMSA"
    consultas = []
    r = C.simular(datos, C.leer_sheet(hoja), ecom_existe=lambda o, d: consultas.append(o) or False, hoy=date(2026, 12, 29))
    assert [p["numero_orden"] for p in r["plan"] if p["motivo"] == C.MOTIVO_NO_EXISTE] == ["101"] and consultas == ["101"]            # no se consulta lo que no está validado
    assert sorted(d["numero_orden"] for d in r["no_esta_en_erp"] if d.get("revisar_canal")) == ["102", "103"] and r["resumen"]["a_revisar_canal_sin_verificacion"] == 2


def test_fechas_de_texto_a_fecha_real_simula_sin_escribir_aplica_con_auditoria_y_formato(datos):
    from rentabilidad import fechas_sheet as FS
    from sheet_seguro import a_serial_fecha
    hoja, i = _hoja([("1", "Mercadolibre", "Cobrado", "Entregada", 1000, 100), ("2", "Mercadolibre", "Cobrado", "Entregada", 1000, 100), ("3", "Mercadolibre", "Cobrado", "Entregada", 1000, 100)])
    ws = hoja.ws
    ws.formatos = []
    ws.batch_format = lambda lista: ws.formatos.extend(x["range"] for x in lista)
    ws.filas[0][i["FechaCreacionVenta"]], ws.filas[0][i["FechaPago"]] = "2026-12-28", "2026-12-28"          # texto ISO
    ws.filas[1][i["FechaCreacionVenta"]], ws.filas[1][i["FechaPago"]] = 46380, 46380                         # ya es fecha real
    ws.filas[2][i["FechaCreacionVenta"]], ws.filas[2][i["FechaPago"]] = "29/12/2026", "hoy"                  # d/m/aaaa en texto y un texto que no se entiende
    antes = [list(f) for f in ws.filas]
    r = FS.simular(hoja)
    assert [p["numero_orden"] for p in r["plan"]] == ["1", "3"] and ws.filas == antes
    assert r["plan"][0]["valores"] == {"FechaCreacionVenta": "2026-12-28", "FechaPago": "2026-12-28"} and r["plan"][1]["valores"] == {"FechaCreacionVenta": "2026-12-29"}
    assert r["resumen"]["por_columna"]["FechaCreacionVenta"] == {"texto_iso": 1, "fecha_real": 1, "texto_dmy": 1} and r["otro_texto"][0]["valor"] == "hoy"
    lote = C.preparar_lote(datos, r["plan"])
    C.aplicar_tanda(_factory(datos), hoja, lote, 100)
    assert ws.filas[0][i["FechaCreacionVenta"]] == a_serial_fecha("2026-12-28") and ws.filas[0][i["FechaPago"]] == 46384 and ws.filas[2][i["FechaPago"]] == "hoy" and ws.filas[1][i["FechaPago"]] == 46380
    c = datos.query(CierreErpSheet).filter_by(lote=lote, numero_orden="1").one()
    assert c.estado == "completa" and c.valores_sheet_viejos == {"FechaCreacionVenta": "2026-12-28", "FechaPago": "2026-12-28"} and c.accion == C.ACCION_FECHA
    assert ws.formatos and FS.simular(hoja)["plan"] == []


def test_el_erp_escribe_las_fechas_como_fecha_real_al_agregar():
    from rentabilidad.rechequeo_ecom import HojaSheet
    cab = ["Numero Orden", "FechaCreacionVenta", "FechaPago", "Canal De Venta"]

    class W:
        title, row_count, col_count = "R", 10, 4

        def __init__(self):
            self.escrito, self.formatos = [], []

        def row_values(self, n):
            return cab

        def col_values(self, i):
            return ["Numero Orden", "1"]

        def get(self, r):
            return []

        def update(self, rango, valores, value_input_option=None):
            self.escrito.append((rango, valores, value_input_option))

        def format(self, rango, fmt):
            self.formatos.append((rango, fmt["numberFormat"]["pattern"]))
    ws = W()
    HojaSheet(ws).agregar([{"Numero Orden": "2", "FechaCreacionVenta": "2026-12-28", "FechaPago": "2026-12-28", "Canal De Venta": "Web"}])
    assert ws.escrito[0][1] == [["2", 46384, 46384, "Web"]] and ("B3:B3", "d/m/yyyy") in ws.formatos and ("C3:C3", "d/m/yyyy") in ws.formatos


def test_canceladas_del_cierre_paso_aparte_simula_sin_escribir_y_aplica_con_auditoria(datos):
    """Las filas marcadas «No existe en Ecom, probable cancelada» que siguen con EstadoPago «Cobrado» pasan a «Cancelada (cierre)» (columna F); la orden que ya está en el ERP no se toca."""
    hoja, i = _hoja(SHEET + [("78", "Mercadolibre", "Cobrado", "Entregada", 700, 10)], con_columna=True)
    ws = hoja.ws
    for fila in ws.filas:
        if fila[i["Numero Orden"]] in ("77", "78", "3"):
            fila[i["Excluida en ERP"]] = C.MOTIVO_NO_EXISTE                 # la «3» sí está en el ERP; la «77» y la «78» no
    ws.filas[-1][i["EstadoPago"]] = C.ESTADO_CANCELADA_CIERRE                # la «78» ya tiene el estado
    antes = [list(f) for f in ws.filas]
    r = C.simular_canceladas(datos, C.leer_sheet(hoja))
    assert [p["numero_orden"] for p in r["plan"]] == ["77"] and r["plan"][0]["valores"] == {"EstadoPago": "Cancelada (cierre)"}
    assert r["resumen"]["ya_con_el_estado"] == 1 and [x["numero_orden"] for x in r["ahora_en_erp"]] == ["3"] and ws.filas == antes
    lote = C.preparar_lote(datos, r["plan"])
    C.aplicar_tanda(_factory(datos), hoja, lote, 100)
    fila77 = next(f for f in ws.filas if f[i["Numero Orden"]] == "77")
    assert fila77[i["EstadoPago"]] == "Cancelada (cierre)" and fila77[i["Excluida en ERP"]] == C.MOTIVO_NO_EXISTE
    c = datos.query(CierreErpSheet).filter_by(lote=lote).one()
    assert c.estado == "completa" and c.valores_sheet_viejos == {"EstadoPago": "Cobrado"}
    assert C.simular_canceladas(datos, C.leer_sheet(hoja))["plan"] == []
