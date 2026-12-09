"""Tests de `reestructura_ml` (fase 1, solo lectura) contra la API de ML simulada. No tocan la red."""
import glob
import os
from datetime import datetime
import re
import shutil
import subprocess

import pytest

from ml_full import MLCuotaAgotada
from reestructura_ml import extraer as ex
from reestructura_ml.analizar import analizar, clasificar, percentrank, resolver_sku
from reestructura_ml.demo import HOY, MLSimulado
from reestructura_ml.ecom import cargar_inventario, cargar_vinculos, parsear_atributos
from reestructura_ml.extraer import Almacen, Extractor
from reestructura_ml.params import cargar_params
from reestructura_ml.salida import COL, escribir


TC_FN = lambda: {"tc": 1500, "source": "simulado", "fecha": datetime(2026, 12, 1, 9, 0)}  # noqa: E731  (nunca se consulta el BNA real en los tests)


@pytest.fixture(scope="module")
def sim():
    return MLSimulado(n_por_cuenta=70, semilla=3)


@pytest.fixture(scope="module")
def corrida(sim, tmp_path_factory):
    base = tmp_path_factory.mktemp("rml")
    alm = Almacen(str(base / "crudo"))
    Extractor(alm, get_fn=sim, token_fn=lambda c: "x", hoy=HOY, log=lambda *_: None, tc_fn=TC_FN).todo()
    import csv
    for nombre, filas in (("inv.csv", sim.ecom_inventario), ("vinc.csv", sim.ecom_vinculos)):
        with open(base / nombre, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(filas[0]))
            w.writeheader()
            w.writerows(filas)
    res = analizar(alm, cargar_inventario(str(base / "inv.csv")), cargar_vinculos(str(base / "vinc.csv")))
    return {"res": res, "base": base, "alm": alm}


# ── extracción ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_extrae_todo_y_ventas_cuadran(sim, corrida):
    ds = corrida["res"]["ds"]
    assert sum(len(v) for v in ds["items"].values()) == len(sim.items)
    for iid, x in list(sim.items.items())[:40]:
        esperado = sum(q for _d, q in sim.ventas[iid])
        got = sum(q for q, _m in ds["ventas"][x["cuenta"]].get(iid, {}).values())
        assert got == esperado, iid


def test_visitas_por_tramos_suman_lo_simulado(sim, corrida):
    ds = corrida["res"]["ds"]
    iid = next(iter(sim.items))
    c = sim.items[iid]["cuenta"]
    assert sum(ds["visitas"][c][iid][t] for t in range(4)) == sum(n for d, n in sim.visitas[iid].items() if d < 365)


def test_ventana_grande_se_parte_y_no_pierde_ordenes(sim, tmp_path, monkeypatch):
    monkeypatch.setattr(ex, "LIMITE_ORDENES_VENTANA", 15)
    e = Extractor(Almacen(str(tmp_path)), get_fn=sim, token_fn=lambda c: "x", hoy=HOY, log=lambda *_: None)
    d = e._ventana_ordenes("IT", HOY - ex.timedelta(days=60), HOY)
    got = sum(q for dias in d.values() for q, _m in dias.values())
    esperado = sum(q for iid, x in sim.items.items() if x["cuenta"] == "IT" for dd, q in sim.ventas[iid] if dd >= HOY - ex.timedelta(days=60))
    assert got == esperado


def test_reanuda_tras_corte_y_registra_fallos(sim, tmp_path):
    n = {"c": 0}

    def inestable(url, params, headers):
        n["c"] += 1
        if 5 <= n["c"] <= 8:
            raise MLCuotaAgotada(429)
        if url.endswith("/items") and "MLA1000010" in params.get("ids", ""):
            raise MLCuotaAgotada(503)
        return sim(url, params, headers)

    alm = Almacen(str(tmp_path))
    e1 = Extractor(alm, get_fn=inestable, token_fn=lambda c: "x", hoy=HOY, log=lambda *_: None)
    assert e1.todo(["IT"], ["items"]) > 0                       # hubo fallos y quedaron anotados
    assert alm.leer_jsonl("fallos.jsonl")
    e2 = Extractor(alm, get_fn=sim, token_fn=lambda c: "x", hoy=HOY, log=lambda *_: None)
    e2.todo(["IT"], ["items"])                                    # reintenta solo lo pendiente
    ids_it = {i for i, x in sim.items.items() if x["cuenta"] == "IT"}
    assert {r["id"] for r in alm.leer_jsonl("items_IT.jsonl")} == ids_it


def test_no_escribe_en_ml_ni_en_ecom():
    base = os.path.dirname(__file__) + "/reestructura_ml/"
    for archivo in ("extraer.py", "analizar.py", "salida.py"):
        src = open(base + archivo, encoding="utf-8").read()
        assert not re.search(r"requests\.(post|put|patch|delete)|\.(post|put|patch|delete)\(", src), archivo
    assert re.findall(r"s\.post\(|requests\.post\(", open(base + "ecom.py", encoding="utf-8").read()) == ["s.post("]  # único POST: login de Ecom


# ── cruce de SKU ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _inv():
    return {"por_sku": {"p-neg": {"sku": "P-NEG", "atributos": parsear_atributos("Color: Negro"), "costo": 1, "precio": 2, "stock": 1},
                        "p-bla": {"sku": "P-BLA", "atributos": parsear_atributos("Color: Blanco"), "costo": 1, "precio": 2, "stock": 1}},
            "variantes_de": {"p": ["p-neg", "p-bla"]}}


def test_sku_por_seller_custom_field():
    r = resolver_sku({"id": "MLA1", "seller_custom_field": " ABC ", "variations": [], "attributes": {}}, _inv(), {})
    assert r["skus"] == ["ABC"] and r["estado_match"] == "ok" and r["fuente_sku"] == "seller_custom_field"


def test_sku_por_ecom_y_variantes_por_atributos():
    it = {"id": "MLA2", "seller_custom_field": None, "attributes": {}, "variations": [
        {"id": 1, "combinaciones": [{"name": "Color", "value_name": "Negro"}], "attributes": {}},
        {"id": 2, "combinaciones": [{"name": "Color", "value_name": "Blanco"}], "attributes": {}}]}
    r = resolver_sku(it, _inv(), {"MLA2": "P"})
    assert sorted(r["skus"]) == ["P-BLA", "P-NEG"] and r["estado_match"] == "ok"


def test_variante_sin_resolver_usa_madre_y_no_inventa():
    it = {"id": "MLA3", "seller_custom_field": "P", "attributes": {}, "variations": [
        {"id": 1, "combinaciones": [{"name": "Color", "value_name": "Negro"}], "attributes": {}},
        {"id": 2, "combinaciones": [{"name": "Color", "value_name": "Violeta"}], "attributes": {}}]}
    r = resolver_sku(it, _inv(), {})
    assert r["estado_match"] == "variante sin resolver" and r["variantes_sin_resolver"] == 1 and "P" in r["skus"] and "P-NEG" in r["skus"]


def test_sin_match():
    r = resolver_sku({"id": "MLA4", "seller_custom_field": None, "attributes": {}, "variations": []}, _inv(), {})
    assert r["estado_match"] == "sin match" and r["skus"] == []


def test_nunca_se_propone_eliminar_sin_match_ni_variante_sin_resolver(corrida):
    malas = [f for f in corrida["res"]["filas"] if f["estado_match"] != "ok"]
    assert malas and all(f["decision"] == "revisar" for f in malas)


# ── clasificación ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _row(**k):
    base = dict(edad_dias=800, ventas_365=100, ventas_90=30, visitas_365=3000, dias_activos_365=365, ref90_max=25.0, tendencia=1.0, percentil=60.0)
    return base | k


def test_clases_basicas():
    P = cargar_params()
    assert clasificar(_row(edad_dias=60), P) == "Sin clasificar"
    assert clasificar(_row(ventas_365=0, ventas_90=0, visitas_365=5, tendencia=None, ref90_max=0, percentil=0.0), P) == "Muerta"
    assert clasificar(_row(ventas_365=0, visitas_365=None), P) != "Muerta"              # sin dato de visitas no se declara muerta
    assert clasificar(_row(tendencia=0.3), P) == "Cayó"
    assert clasificar(_row(tendencia=0.3, ref90_max=2), P) != "Cayó"                     # sin buen historial no es «Cayó»
    assert clasificar(_row(percentil=90, tendencia=1.1), P) == "Estrella"
    assert clasificar(_row(percentil=90, tendencia=None), P) == "Estrella"
    assert clasificar(_row(percentil=90, tendencia=0.7), P) == "Estable"
    assert clasificar(_row(percentil=10, tendencia=0.9), P) == "Débil"
    assert clasificar(_row(percentil=10, tendencia=1.5, ventas_90=30), P) == "Estable"   # bajo pero en alza
    assert clasificar(_row(percentil=10, tendencia=1.5, ventas_90=3), P) == "Débil"      # alza con 3 unidades = ruido


def test_estacionalidad_no_marca_caida(corrida, sim):
    filas = corrida["res"]["filas"]
    est = [f for f in filas if sim.items[f["id"]]["arq"] in ("estacional_hoy", "estacional_baja")]
    assert est and sum(f["clase"] == "Cayó" for f in est) <= 1
    cayo = [f for f in filas if sim.items[f["id"]]["arq"] == "cayo"]
    assert sum(f["clase"] == "Cayó" for f in cayo) >= 0.9 * len(cayo)


def test_muertas_y_nuevas_detectadas(corrida, sim):
    filas = corrida["res"]["filas"]
    assert all(f["clase"] == "Muerta" for f in filas if sim.items[f["id"]]["arq"] == "muerta" and f["estado_ml"] == "active" and f["stock"] > 0)
    assert all(f["clase"] == "Sin clasificar" for f in filas if sim.items[f["id"]]["arq"] == "nueva")


def test_percentrank():
    assert percentrank(5, [1, 5, 9]) == 50.0 and percentrank(1, [1, 5, 9]) == 0.0 and percentrank(9, [1, 5, 9]) == 100.0
    assert percentrank(0, [0, 0, 0, 0]) == 50.0 and percentrank(3, [3]) == 50.0


# ── catálogo ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_catalogo_un_producto_por_sku_y_reporte_solo_lo_pedido(corrida):
    res = corrida["res"]
    tipos = {x["tipo"] for x in res["catalogo"]}
    assert tipos <= {"SKU sin producto de catálogo disponible", "Publicación no vinculada a catálogo", "Vinculada a un catálogo distinto al del resto del SKU"}
    por_sku: dict = {}
    for f in res["filas"]:
        for k in f["skus_norm"]:
            if f["catalogo_destino"]:
                por_sku.setdefault(k, set()).add(f["catalogo_destino"])
    assert all(len(v) == 1 for v in por_sku.values())            # destino único por SKU


# ── sectorización / estructura ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_cada_sku_un_destino_y_ambas_cuentas_marcadas(corrida):
    est = corrida["res"]["estructura"]
    assert len({e["sku"].lower() for e in est}) == len(est)
    assert all(e["cuenta_destino"] in ("GROUP", "ARG") for e in est)
    en_ambas = {e["sku"] for e in est if e["movimiento"].startswith("unificar")}
    marcadas = {f["sku"] for f in corrida["res"]["filas"] if f["sku_en_ambas"]}
    assert en_ambas and en_ambas <= {s for f in corrida["res"]["filas"] if f["sku_en_ambas"] for s in f["skus"]}
    assert marcadas


# ── planilla ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_planilla_estructura(corrida):
    from openpyxl import load_workbook
    out = escribir(corrida["res"], str(corrida["base"] / "salida"))
    wb = load_workbook(out["xlsx"])
    assert wb.sheetnames[:6] == ["Parámetros", "Resumen por categoría", "Sectorización", "Limpieza", "Estructura final", "Reparto de trabajo"]
    ws = wb["Limpieza"]
    assert not ws.merged_cells.ranges and ws.max_row == len(corrida["res"]["filas"]) + 1
    ids = [ws[f"{COL['id']}{r}"].value for r in range(2, ws.max_row + 1)]
    assert len(set(ids)) == len(ids)                                        # clave única
    assert ws[f"{COL['precio']}2"].number_format == '"$"#,##0.00'
    assert {dv.formula1 for dv in ws.data_validations.dataValidation} >= {'"Natalia,Maxx"', '"pendiente,en curso,hecha"'}
    assert os.path.exists(out["limpieza.csv"])


@pytest.mark.skipif(not shutil.which("soffice"), reason="sin LibreOffice")
def test_formula_de_clase_coincide_con_python_y_responde_a_parametros(corrida, tmp_path):
    from openpyxl import load_workbook
    out = escribir(corrida["res"], str(tmp_path / "s"))
    conv = tmp_path / "conv"
    subprocess.run(["soffice", "--headless", "--convert-to", "xlsx", "--outdir", str(conv), out["xlsx"]], check=True, capture_output=True, timeout=240)
    wb = load_workbook(glob.glob(str(conv / "*.xlsx"))[0], data_only=True)
    ws = wb["Limpieza"]
    filas = {f["id"]: f for f in corrida["res"]["filas"]}
    malas = [(ws[f"{COL['id']}{r}"].value, ws[f"{COL['clase']}{r}"].value) for r in range(2, ws.max_row + 1)
             if ws[f"{COL['clase']}{r}"].value != filas[ws[f"{COL['id']}{r}"].value]["clase"]]
    assert not malas, malas[:5]
    # los resúmenes con fórmulas calculan sin errores
    for nombre in ("Resumen por categoría", "Sectorización", "Reparto de trabajo", "Reportes"):
        for fila in wb[nombre].iter_rows(values_only=True):
            assert not any(isinstance(v, str) and v.startswith("#") for v in fila), (nombre, fila)
    rep = wb["Reportes"]
    textos = {rep.cell(r, 1).value: rep.cell(r, 2).value for r in range(1, rep.max_row + 1)}
    assert textos["Publicaciones analizadas"] == len(filas)
    assert textos["Publicaciones SIN match de SKU"] == sum(f["estado_match"] == "sin match" for f in filas.values())


@pytest.mark.skipif(not shutil.which("soffice"), reason="sin LibreOffice")
def test_cambiar_un_corte_en_la_planilla_reclasifica(corrida, tmp_path):
    from openpyxl import load_workbook
    out = escribir(corrida["res"], str(tmp_path / "s"))
    wb = load_workbook(out["xlsx"])
    ws = wb["Parámetros"]
    fila = next(r for r in range(2, 30) if ws.cell(r, 1).value == "gracia_dias")
    ws.cell(fila, 2).value = 100000                      # nadie cumple tantos días: todo debe quedar «Sin clasificar»
    editado = tmp_path / "editado.xlsx"
    wb.save(editado)
    subprocess.run(["soffice", "--headless", "--convert-to", "xlsx", "--outdir", str(tmp_path / "c"), str(editado)], check=True, capture_output=True, timeout=240)
    w2 = load_workbook(tmp_path / "c" / "editado.xlsx", data_only=True)["Limpieza"]
    assert {w2[f"{COL['clase']}{r}"].value for r in range(2, w2.max_row + 1)} == {"Sin clasificar"}


# ── margen neto (cuenta del motor de rentabilidad) ──────────────────────────────────────────────────────────────────────────────
def _recalcular(xlsx, destino):
    subprocess.run(["soffice", "--headless", "--convert-to", "xlsx", "--outdir", str(destino), str(xlsx)], check=True, capture_output=True, timeout=240)
    from openpyxl import load_workbook
    return load_workbook(glob.glob(str(destino / "*.xlsx"))[0], data_only=True)


def test_margen_coincide_con_cuenta_hecha_a_mano():
    """Cálculo independiente (no usa el motor): $100.000 con IVA 21 %, costo USD 20 a TC 1500, sin cuotas. Reglas de CRITERIOS_MARGEN §1/§8 y motor_precios."""
    from reestructura_ml.margen import calcular, parametros_motor
    P = cargar_params() | {"tc": 1500.0}
    r = calcular(100000, 20, 1.21, None, 1500.0, P, parametros_motor(P))
    n = 100000 / 1.21
    esperado = n - 20 * 1500 - 100000 * 0.155 / 1.21 - 0 - 8500 / 1.21 - 100000 * 0.012 - n * 0.05 - 149.12
    assert r["margen_monto"] == pytest.approx(esperado, abs=0.05)
    assert r["margen_pct"] == pytest.approx(esperado / n, abs=1e-4)
    assert r["c_costo_fijo"] == 0 and r["c_cuotas"] == 0                      # desde $33.000 ML no cobra costo fijo; sin plan no hay costo de cuotas
    assert r["c_cheque"] == pytest.approx(1200) and r["c_iibb"] == pytest.approx(n * 0.05, abs=0.01)   # cheque sobre precio con IVA; IIBB sobre el neto


def test_margen_publicacion_barata_con_cuotas_y_costo_fijo():
    from reestructura_ml.margen import calcular, parametros_motor
    P = cargar_params() | {"tc": 1500.0}
    r = calcular(20000, 5, 1.21, 6, 1500.0, P, parametros_motor(P))
    n = 20000 / 1.21
    esperado = n - 5 * 1500 - 20000 * 0.155 / 1.21 - 20000 * 0.129 / 1.21 - 2740 / 1.21 - 0 - 20000 * 0.012 - n * 0.05 - 149.12
    assert r["margen_monto"] == pytest.approx(esperado, abs=0.05)             # tramo 15k-24k = $2.740, 6 cuotas = 12,9 %, bajo $33.000 no hay envío


def test_sin_costo_o_sin_iva_no_se_inventa(corrida):
    from reestructura_ml.margen import costo_de_publicacion
    assert costo_de_publicacion([], {}, None)[2] == "sin SKU"
    assert "no figura" in costo_de_publicacion(["X"], {}, None)[2]
    assert "sin IVA" in costo_de_publicacion(["X"], {"x": {"estado": "ok", "costo_usd": 5.0, "iva_factor": None}}, None)[2]
    assert "ambiguo" in costo_de_publicacion(["X", "Y"], {"x": {"estado": "ok", "costo_usd": 5.0, "iva_factor": 1.21}, "y": {"estado": "ok", "costo_usd": 6.0, "iva_factor": 1.21}}, None)[2]
    assert costo_de_publicacion(["X"], {"x": {"estado": "ok", "costo_usd": 5.0, "iva_factor": 1.21}}, 3)[0] == 15.0   # pack: costo × cantidad vinculada
    for f in corrida["res"]["filas"]:
        assert (f["margen_monto"] is None) == bool(f["margen_motivo"])      # o hay margen, o hay un motivo escrito


def test_margen_negativo_va_a_corregir_nunca_a_eliminar(corrida):
    neg = [f for f in corrida["res"]["filas"] if f["margen_monto"] is not None and f["margen_monto"] < 0]
    assert neg and all(f["decision"] == "corregir" and "margen neto negativo" in f["motivo"] for f in neg)
    assert all(f["decision"] != "eliminar" for f in neg)


def test_sectorizacion_usa_margen_neto_no_ventas(corrida):
    res = corrida["res"]
    por = {}
    for f in res["filas"]:
        x = por.setdefault(f["categoria_id"], {"IT": 0.0, "MT": 0.0, "vn": 0.0})
        x[f["cuenta_codigo"]] += f["margen_total_365"] or 0.0
        x["vn"] += f["venta_neta_365"] or 0.0
    for c in res["sectorizacion"]:
        x = por[c["categoria_id"]]
        if x["vn"] == 0:
            assert "sin margen calculable" in c["motivo"]
            continue
        esperado = "GROUP" if x["IT"] > x["MT"] else "ARG"
        assert c["cuenta_propuesta"] == esperado, c["categoria"]


def test_faltantes_del_modulo_listados(corrida):
    nombres = [n for n, _t in corrida["res"]["reportes"]["faltantes_modulo"]]
    assert any("tipo de publicación y categoría" in n for n in nombres) and any("Envío real" in n for n in nombres) and any("Aporte de ML" in n for n in nombres)


@pytest.mark.skipif(not shutil.which("soffice"), reason="sin LibreOffice")
def test_planilla_margen_igual_al_motor_y_ponderado(corrida, tmp_path):
    out = escribir(corrida["res"], str(tmp_path / "s"))
    wb = _recalcular(out["xlsx"], tmp_path / "c")
    ws = wb["Limpieza"]
    filas = {f["id"]: f for f in corrida["res"]["filas"]}
    n_ok = 0
    for r in range(2, ws.max_row + 1):
        f = filas[ws[f"{COL['id']}{r}"].value]
        m, p = ws[f"{COL['margen_monto']}{r}"].value, ws[f"{COL['margen_pct']}{r}"].value
        if f["margen_monto"] is None:
            assert m in (None, "")
            continue
        n_ok += 1
        assert m == pytest.approx(f["margen_monto"], abs=0.1), f["id"]
        assert p == pytest.approx(f["margen_pct"], abs=2e-4), f["id"]
        for k in ("c_comision", "c_cuotas", "c_costo_fijo", "c_envio", "c_cheque", "c_iibb", "c_orden", "costo_producto"):
            assert ws[f"{COL[k]}{r}"].value == pytest.approx(f[k], abs=0.1), (f["id"], k)
    assert n_ok > 50
    # resumen ponderado por ventas (NO promedio simple de márgenes)
    res = wb["Resumen por categoría"]
    enc = [c.value for c in res[1]]
    for fila in list(res.iter_rows(min_row=2, values_only=True))[:6]:
        cat, cid = fila[0], fila[1]
        for j, cta in ((10, "IT"), (11, "MT")):
            rows = [f for f in filas.values() if f["categoria_id"] == cid and f["cuenta_codigo"] == cta and f["margen_monto"] is not None]
            den = sum(f["venta_neta_365"] for f in rows)
            if den:
                assert fila[j] == pytest.approx(sum(f["margen_total_365"] for f in rows) / den, abs=2e-4), (cat, enc[j])
            else:
                assert fila[j] in (None, "")


@pytest.mark.skipif(not shutil.which("soffice"), reason="sin LibreOffice")
def test_cambiar_tc_en_parametros_recalcula_el_margen(corrida, tmp_path):
    from openpyxl import load_workbook
    out = escribir(corrida["res"], str(tmp_path / "s"))
    wb = load_workbook(out["xlsx"])
    ws = wb["Parámetros"]
    fila = next(r for r in range(2, 60) if ws.cell(r, 1).value == "tc")
    assert ws.cell(fila, 2).value == 1500.0 and ws.cell(fila + 1, 1).value == "tc_fecha_referencia" and "2026-12-01" in ws.cell(fila + 1, 2).value
    ws.cell(fila, 2).value = 3000                           # TC al doble: todo costo sube, todo margen baja
    ed = tmp_path / "ed.xlsx"
    wb.save(ed)
    w2 = _recalcular(ed, tmp_path / "c")["Limpieza"]
    filas = {f["id"]: f for f in corrida["res"]["filas"]}
    for r in range(2, 40):
        f = filas[w2[f"{COL['id']}{r}"].value]
        if f["margen_monto"] is not None:
            assert w2[f"{COL['costo_producto']}{r}"].value == pytest.approx(f["costo_usd"] * 3000, abs=0.1)
            assert w2[f"{COL['margen_monto']}{r}"].value < f["margen_monto"]


# ── vinculación Ecom (la del módulo Full): SKU cuando seller_custom_field no alcanza, variantes y cantidad real del pack ──
def _vinc(item_sku=None, variantes=None, vinculada=True, id="MLA9"):
    return {"id": id, "vinculada": vinculada, "item_sku": item_sku or {}, "variantes": variantes or []}


def _it(**k):
    return {"id": "MLA9", "seller_custom_field": None, "attributes": {}, "variations": [], "title": "t", **k}


def test_ecom_resuelve_el_sku_cuando_el_seller_custom_field_falta_y_trae_la_cantidad_del_pack():
    r = resolver_sku(_it(), _inv(), {}, _vinc({"CB435A": 2}), "MT")
    assert r["skus"] == ["CB435A"] and r["estado_match"] == "ok" and r["fuente_sku"] == "ecom" and r["ecom_pares"] == {"cb435a": 2} and r["vinculo_ecom"] == "coincide"


def test_seller_custom_field_manda_y_ecom_solo_aporta_la_cantidad_si_coincide_el_sku():
    r = resolver_sku(_it(seller_custom_field="CB435A"), _inv(), {}, _vinc({"cb435a": 3}), "MT")
    assert r["skus"] == ["CB435A"] and r["fuente_sku"] == "seller_custom_field" and r["vinculo_ecom"] == "coincide"
    r = resolver_sku(_it(seller_custom_field="OTRO"), _inv(), {}, _vinc({"CB435A": 3}), "MT")
    assert r["skus"] == ["OTRO"] and r["vinculo_ecom"] == "distinto del SKU de ML"                  # no se mezcla la cantidad de otro SKU
    assert resolver_sku(_it(), _inv(), {}, _vinc(vinculada=False), "MT")["estado_match"] == "sin match"
    assert resolver_sku(_it(), _inv(), {}, None, "MT")["vinculo_ecom"] == "sin consulta a Ecom"


def test_variantes_se_resuelven_con_las_de_ecom_por_atributos_como_en_full():
    it = _it(variations=[{"id": 1, "combinaciones": [{"name": "Color", "value_name": "Negro"}], "attributes": {}},
                         {"id": 2, "combinaciones": [{"name": "Color", "value_name": "Blanco"}], "attributes": {}}])
    ecom = _vinc({"P": 1}, [{"atributos": {"Color": "Negro"}, "sku": "P-NEG", "qty": 1, "parent_sku": "P"}, {"atributos": {"Color": "Blanco"}, "sku": "P-BLA", "qty": 1, "parent_sku": "P"}])
    r = resolver_sku(it, {"por_sku": {}, "variantes_de": {}}, {}, ecom, "IT")
    assert sorted(r["skus"]) == ["P-BLA", "P-NEG"] and r["estado_match"] == "ok" and "ecom (variante)" in r["fuente_sku"]
    ecom2 = _vinc({"P": 1}, [{"atributos": {"Color": "Negro"}, "sku": "P-NEG", "qty": 1, "parent_sku": "P"}])    # Ecom no trae la Blanca: no se inventa
    r = resolver_sku(it, {"por_sku": {}, "variantes_de": {}}, {}, ecom2, "IT")
    assert r["estado_match"] == "variante sin resolver" and r["variantes_sin_resolver"] == 1 and "P-NEG" in r["skus"]


def _fila_margen(ecom_row, sku_ml=None, costos=None):
    from reestructura_ml.margen import margen_de_fila, parametros_motor
    P = cargar_params() | {"tc": 1500.0}
    sku = resolver_sku(_it(seller_custom_field=sku_ml), _inv(), {}, ecom_row, "MT")
    f = {"id": "MLA9", "tags": [], "estado_match": sku["estado_match"], "precio": 100000, "skus": sku["skus"], "skus_norm": [k.lower() for k in sku["skus"]], "fuente_sku": sku["fuente_sku"],
         "ecom_pares": sku["ecom_pares"], "kit": sku["kit"], "vinculo_ecom": sku["vinculo_ecom"], "ventas_365": 0}
    margen_de_fila(f, costos, {}, P, parametros_motor(P))
    return f


COSTOS = {"cb435a": {"sku": "CB435A", "costo_usd": 10.0, "iva_factor": 1.21, "estado": "ok"}, "otro": {"sku": "OTRO", "costo_usd": 4.0, "iva_factor": 1.21, "estado": "ok"}}


def test_el_margen_usa_la_cantidad_real_del_pack_de_ecom():
    uno = _fila_margen(_vinc({"CB435A": 1}), costos=COSTOS)
    dos = _fila_margen(_vinc({"CB435A": 2}), costos=COSTOS)
    assert uno["pack_qty"] == 1 and dos["pack_qty"] == 2 and dos["costo_usd"] == 2 * uno["costo_usd"] == 20.0
    assert dos["margen_monto"] < uno["margen_monto"]                                              # el pack cuesta el doble: menos margen al mismo precio
    sin = _fila_margen(None, sku_ml="CB435A", costos=COSTOS)                                       # sin vinculación: 1 unidad, nada inventado
    assert sin["costo_usd"] == 10.0 and sin["pack_qty"] is None
    otro = _fila_margen(_vinc({"CB435A": 5}), sku_ml="OTRO", costos=COSTOS)                        # la cantidad es de otro SKU: no se aplica
    assert otro["costo_usd"] == 4.0 and otro["vinculo_ecom"] == "distinto del SKU de ML"


def test_kit_de_productos_distintos_suma_cantidad_por_costo():
    f = _fila_margen(_vinc({"CB435A": 2, "OTRO": 3}), costos=COSTOS)
    assert f["kit"] == {"cb435a": 2, "otro": 3} and f["costo_usd"] == 2 * 10 + 3 * 4 and f["margen_motivo"] is None


def test_la_vinculacion_no_toca_la_clasificacion(corrida):
    from reestructura_ml.analizar import clasificar
    P = cargar_params()
    for f in corrida["res"]["filas"][:40]:
        assert clasificar(f, P) == f["clase"]                                                     # la clase sigue saliendo solo de ventas/visitas/edad
