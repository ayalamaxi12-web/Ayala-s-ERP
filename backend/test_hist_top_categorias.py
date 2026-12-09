"""«Top Categorías» del histórico: ticket promedio, unidades, stock actual y diagnóstico. Las funciones salen de docs/index.html y corren con node (sin DOM)."""
import json
import os
import re
import subprocess

from scripts.paridad_margenes import INDEX, extraer_funcion

SRC = open(INDEX, encoding="utf-8").read()
FUNS = ("histDiagCfg", "histVarPct", "histTicket", "histDiasPeriodo", "histAcumular", "histStockDe", "histStockFlag", "histDiagnostico", "histExtra", "_histCols", "_histN",
        "_histVarHTML", "_histTds", "fmtN", "fmt$")
def _consts():
    return "\n".join(m.group(0) for m in re.finditer(r"^const (?:HIST_DIAG_DEF|_HIST_TIT_[A-Z]+)=.*;[^\n]*$", SRC, re.M))


def _js(cuerpo):
    prelude = "const localStorage={getItem:()=>null};" + _consts() + "\n" + "\n".join(extraer_funcion(SRC, f) for f in FUNS)
    r = subprocess.run(["node", "-e", prelude + "\n" + cuerpo], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:600]
    return json.loads(r.stdout.strip().splitlines()[-1])


def _fila(sku, fact, unid, cat="C", fecha="2026-11-10", sistema="Ecom", skus=None):
    return {"skus": skus or [sku], "categoria": cat, "precioFinal": fact, "unidades": unid, "fechaStr": fecha, "sistema": sistema}


def _extra(p1, p2, stock=None, cfg=None):
    return _js(f"""const ctx={json.dumps(stock or {})};const fn=s=>ctx[s]||null;
const e=histExtra({json.dumps(p1)},{json.dumps(p2)},true,fn,{json.dumps(cfg) if cfg else 'undefined'});console.log(JSON.stringify(e));""")


def st(t, e, g=None, d30=None):
    return {"stock": {"tactica": t, "ecom": e, "total": t + e if g is None else g}, "ventas": {"d30": d30}}


def test_ticket_promedio_es_facturacion_sobre_unidades_de_la_linea_y_su_variacion():
    e = _extra([_fila("A", 1000, 2), _fila("A", 500, 1)], [_fila("A", 900, 3)])
    a = e["skus"]["A"]
    assert a["p1"]["unid"] == 3 and abs(a["p1"]["ticket"] - 1500 / 3) < 1e-9
    assert a["p2"]["unid"] == 3 and abs(a["p2"]["ticket"] - 300) < 1e-9
    assert abs(a["tVar"] - (500 - 300) / 300 * 100) < 1e-9


def test_periodo_sin_ventas_o_sin_unidades_da_null_no_cero():
    e = _extra([_fila("A", 1000, 2)], [])                                  # P2 sin ventas del SKU
    assert e["skus"]["A"]["p2"]["ticket"] is None and e["skus"]["A"]["p2"]["unid"] is None and e["skus"]["A"]["tVar"] is None
    e = _extra([_fila("A", 1000, None)], [_fila("A", 500, 0)])             # Ecom anterior al 03/10 (sin unidades) / unidades 0
    a = e["skus"]["A"]
    assert a["p1"]["ticket"] is None and a["p1"]["unid"] is None and a["p1"]["nSinU"] == 1
    assert a["p2"]["ticket"] is None                                        # 0 unidades: no se divide
    assert _js("console.log(JSON.stringify([histTicket(100,0),histTicket(100,-2),histTicket(100,4)]))") == [None, None, 25]


def test_el_html_muestra_guion_donde_no_hay_dato_y_no_cero():
    x = _extra([_fila("A", 1000, None)], [])["skus"]["A"]
    html = _js(f"console.log(JSON.stringify(_histTds({json.dumps(x)},true,true,'')))")
    assert "$0" not in html and ">0 /" not in html and ">-</td>" in html and "- / -" in html


def test_packs_las_unidades_son_las_de_la_linea_sin_multiplicar_ni_agrupar():
    e = _extra([_fila("X2 FOO", 600, 3), _fila("FOO", 150, 1)], [_fila("X2 FOO", 400, 2)])
    assert e["skus"]["X2 FOO"]["p1"]["unid"] == 3 and abs(e["skus"]["X2 FOO"]["p1"]["ticket"] - 200) < 1e-9   # 600/3, sin ×2
    assert e["skus"]["FOO"]["p1"]["unid"] == 1 and "FOO" in e["skus"] and len(e["skus"]) == 2               # el pack no se suma al SKU base
    tit = _js("console.log(JSON.stringify(_HIST_TIT_TICKET))")
    assert "sin ajustar por pack" in tit and "unidades de la línea de venta" in tit


def test_orden_con_varios_sku_no_reparte_unidades_pero_cuenta_en_la_categoria():
    multi = _fila(None, 1000, 4, skus=["A", "B"])
    e = _extra([multi, _fila("A", 300, 1)], [])
    assert e["skus"]["A"]["p1"]["unid"] == 1 and e["skus"]["A"]["p1"]["nSinU"] == 1 and e["skus"]["B"]["p1"]["unid"] is None
    assert e["cats"]["C"]["p1"]["unid"] == 5                                # categoría: unidades de la orden completa


def test_stock_cero_o_negativo_es_rojo_bajo_es_amarillo_y_sin_dato_no_marca():
    f = lambda s, u=None, d=0, cfg="{stockBajoDias:15}": _js(f"console.log(JSON.stringify(histStockFlag({json.dumps(s)},{json.dumps(u)},{d},{cfg})))")  # noqa: E731
    assert f({"t": 0, "e": 0, "g": 0, "d30": None}) == "rojo" and f({"t": -2, "e": 0, "g": -2, "d30": None}) == "rojo"
    assert f({"t": 5, "e": 0, "g": 5, "d30": None}, 30, 30) == "amarillo"        # 30 u en 30 días = 1/día; 5 u alcanzan 5 días < 15
    assert f({"t": 100, "e": 0, "g": 100, "d30": None}, 30, 30) is None
    assert f({"t": 5, "e": 0, "g": 5, "d30": 60}, None, 30) == "amarillo"        # sin unidades, usa las ventas de 30 d del Sheet (2/día → 2,5 d)
    assert f(None, 30, 30) is None


def test_stock_de_ambos_sistemas_aparece_aunque_se_filtre_uno_y_la_categoria_suma():
    ctx = {"A": st(3, 4, d30=0), "B": st(0, 0)}
    solo_ecom = [_fila("A", 100, 1, sistema="Ecom"), _fila("B", 100, 1, sistema="Ecom")]
    e = _extra(solo_ecom, [], ctx)
    assert (e["skus"]["A"]["stock"]["t"], e["skus"]["A"]["stock"]["e"], e["skus"]["A"]["stock"]["g"]) == (3, 4, 7)     # el stock Táctica se ve aunque solo haya ventas Ecom
    assert e["skus"]["B"]["flag"] == "rojo"
    c = e["cats"]["C"]["stock"]
    assert (c["t"], c["e"], c["g"], c["con"], c["total"], c["sin"]) == (3, 4, 7, 2, 2, 1)
    assert _extra([_fila("Z", 10, 1)], [], ctx)["skus"]["Z"]["stock"] is None and _extra([_fila("Z", 10, 1)], [], ctx)["cats"]["C"]["stock"] is None   # sin dato = sin dato


CFG = {"bajaMinPct": 5, "precioPct": 10, "unidadesPct": 10, "stockBajoDias": 15}


def _diag(f1, f2, u1, u2, stock, cfg=CFG):
    t = lambda f, u: None if not u else f / u  # noqa: E731
    m = {"f1": f1, "f2": f2, "u1": u1, "u2": u2, "t1": t(f1, u1), "t2": t(f2, u2), "stock": stock}
    return _js(f"console.log(JSON.stringify(histDiagnostico({json.dumps(m)},{json.dumps(cfg)})))")


def test_diagnostico_rapido():
    assert _diag(1000, 1000, 10, 10, 5) is None and _diag(1100, 1000, 10, 10, 5) is None          # no bajó
    assert _diag(980, 1000, 10, 10, 5) is None                                                    # bajó 2 % < baja mínima 5 %
    assert _diag(500, 1000, 5, 10, 0) == "Sin stock hoy" and _diag(500, 1000, 5, 10, -3) == "Sin stock hoy"
    assert _diag(500, 1000, 10, 10, 50) == "Precio"                                               # ticket -50 %, unidades iguales
    assert _diag(500, 1000, 5, 10, 50) == "Demanda"                                               # ticket igual (100 vs 100), hay stock, unidades -50 %
    assert _diag(500, 1000, 6, 10, 50) == "Revisar"                                               # ticket 83 vs 100 (-17 %) y unidades -40 %: cambian las dos cosas
    assert _diag(500, 1000, None, 10, 50) == "Revisar"                                            # sin unidades de un período: sin certeza
    assert _diag(500, 1000, 5, 10, None) == "Revisar"                                             # sin dato de stock no se afirma «Demanda»
    assert _diag(500, 1000, 5, 10, 50, {**CFG, "bajaMinPct": 60}) is None                         # umbral editable: -50 % no alcanza para 60 %
    assert _diag(500, 1000, 10, 10, 50, {**CFG, "precioPct": 60}) == "Revisar"                    # umbral de ticket 60 %: -50 % ya no es «Precio»
    assert _diag(500, 0, 5, 0, 50) is None                                                        # P2 sin facturación: no hay caída que explicar


def test_umbrales_por_defecto_y_editables_desde_localstorage():
    assert _js("console.log(JSON.stringify(histDiagCfg()))") == CFG
    guardado = json.dumps({"precioPct": 25, "x": 1, "unidadesPct": "abc"})
    js = f"const localStorage={{getItem:()=>{json.dumps(guardado)}}};" + _consts() + extraer_funcion(SRC, "histDiagCfg") + ";console.log(JSON.stringify(histDiagCfg()))"
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:300]
    assert json.loads(r.stdout) == {**CFG, "precioPct": 25}                                       # lo válido se toma, lo inválido o desconocido se ignora
