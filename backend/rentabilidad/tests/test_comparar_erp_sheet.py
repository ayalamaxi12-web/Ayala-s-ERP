"""Comparar ERP vs Sheet por período: motivos por orden, cierre de la cuenta y solo lectura."""
import re
from datetime import date
from decimal import Decimal

from rentabilidad import comparar_erp_sheet as CE
from rentabilidad.models import MotivoExclusion, VentaEcom

D = Decimal
DESDE, HASTA = date(2026, 11, 23), date(2026, 12, 22)


def _v(o, pf, dia=date(2026, 12, 1), **kw):
    base = dict(periodo="2026-12", numero_orden=o, skus_vendidos="A", fecha_creacion_venta=dia, costo_sin_iva=D(5), comision_venta=D(0), precio_final=D(pf), precio_sin_iva=D(pf) / D("1.21"), tc=D(1500),
                canal_de_venta="Mercadolibre Carrito", estado_pago="Pagado")
    base.update(kw)
    return VentaEcom(**base)


def _s(o, pf, dia=date(2026, 12, 1), **kw):
    base = {"fila": 2, "orden": o, "fecha": dia, "precio": float(pf), "canal": "Mercadolibre Carrito", "estado_venta": "Entregado", "estado_pago": "Pagado", "costo": 5.0, "sku": "A", "usuario": "U"}
    base.update(kw)
    return base


def test_motivos_resumen_y_cierre_de_la_cuenta(db_session):
    ventas = [_v("1", 1000), _v("2", 500, dia=date(2026, 12, 25)), _v("3", 300, excluido=True, motivo_exclusion=MotivoExclusion.ENVIO), _v("4", 200, excluido=True, estado_pago="Sin cobro"),
              _v("6", 700, costo_sin_iva=D(0)), _v("7", 400), _v("9", 900), _v("9", 900), _v("SOLO", 111), _v("8", 1000, dia=date(2026, 11, 1))]
    sheet = [_s("1", 1000), _s("2", 500), _s("3", 300), _s("4", 200), _s("5", 800, canal="Fravega"), _s("6", 700), _s("7", 450), _s("9", 900), _s("1", 1000, fila=9), _s("10", 50, dia=date(2026, 10, 1))]
    r = CE.comparar(sheet, ventas, DESDE, HASTA)
    m = {d["orden"]: d for d in r["detalle"]}
    assert set(m) == {"2", "3", "4", "5"}
    assert m["2"]["motivo"] == "fecha_distinta" and m["2"]["fecha_erp"] == "2026-12-25" and m["2"]["fecha_sheet"] == "2026-12-01"
    assert m["3"]["motivo"] == "excluida_regla" and m["3"]["detalle"] == "ENVIO"
    assert m["4"]["motivo"] == "excluida_estado_pago" and m["4"]["detalle"] == "Sin cobro"
    assert m["5"]["motivo"] == "no_esta_en_erp" and m["5"]["canal"] == "Fravega"
    assert r["totales"]["sheet_ordenes"] == 8 and r["totales"]["sheet_filas_repetidas_ignoradas"] == 1      # 1 repetida; la «10» es de octubre
    assert r["no_contadas"]["ordenes"] == 4 and r["no_contadas"]["importe"] == 1800.0
    assert r["solo_en_erp"]["ordenes"] == 1 and r["repetidas_en_erp"]["ordenes"] == 1 and r["importes_distintos"]["ordenes"] == 1 and r["importes_distintos"]["diferencia"] == -50.0
    assert r["cierre"]["resta_sin_explicar"] == 0                      # la cuenta cierra al peso
    assert {x["motivo"] for x in r["resumen_por_motivo"]} == {"fecha_distinta", "excluida_regla", "excluida_estado_pago", "no_esta_en_erp"}
    assert sum(x["ordenes"] for x in r["resumen_por_motivo"]) == 4


def test_costo_cero_se_etiqueta_y_orden_con_cero_en_sheet_sin_erp():
    r = CE.comparar([_s("1", 10, costo=0.0)], [], DESDE, HASTA)
    assert r["detalle"][0]["costo_cero"] is True and r["detalle"][0]["etiquetas"][0] == "costo 0"


def test_es_solo_lectura():
    src = open(CE.__file__, encoding="utf-8").read()
    assert not re.search(r"\.(add|delete|commit|flush|batch_update|update_cell|append_rows|append_row|insert_rows)\(", src)
    assert "requests" not in src and "httpx" not in src


def test_muestra_el_monto_sin_iva_junto_al_con_iva():
    ventas = [_v("1", 1210), _v("2", 605, excluido=True, estado_pago="Reembolsado"), _v("SOLO", 121)]
    sheet = [_s("1", 1210, precio_sin_iva=1000.0), _s("2", 605, precio_sin_iva=500.0), _s("3", 242)]       # «3»: el Sheet no trae «Precio SIN IVA»: cuenta 0, no se inventa
    r = CE.comparar(sheet, ventas, DESDE, HASTA)
    t = r["totales"]
    assert t["sheet_importe"] == 2057.0 and t["sheet_importe_sin_iva"] == 1500.0 and t["sheet_filas_sin_precio_sin_iva"] == 1
    assert t["erp_importe"] == 1331.0 and abs(t["erp_importe_sin_iva"] - 1100.0) < 0.01 and abs(t["diferencia_importe_sin_iva"] - 400.0) < 0.01
    assert r["no_contadas"]["importe_sin_iva"] == 500.0 and r["solo_en_erp"]["importe_sin_iva"] == 100.0
    d = {x["orden"]: x for x in r["detalle"]}
    assert d["2"]["precio_final"] == 605.0 and d["2"]["precio_sin_iva"] == 500.0
    c = {x["canal"]: x for x in r["canales"]}["Mercadolibre Carrito"]
    assert c["sheet_importe_sin_iva"] == 1500.0 and "diferencia_importe_sin_iva" in c
