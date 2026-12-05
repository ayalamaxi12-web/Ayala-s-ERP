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


# ── tokens persistidos y mapeo de cuentas ───────────────────────────────────────────────────────────────────────────────────────
from ml_auth import SELLERS  # noqa: E402
from reestructura_ml.tokens import GestorTokens, TokenError  # noqa: E402


class MLTokensFalso:
    """Servidor de ML mínimo: cada renovación INVALIDA el refresh token usado y emite uno nuevo (como ML)."""

    def __init__(self, validos: dict):
        self.validos, self.accesos, self.n, self.refrescos_usados = dict(validos), {}, 0, []

    class _R:
        def __init__(self, code, data):
            self.status_code, self._d = code, data

        def json(self):
            return self._d

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    def post(self, url, data=None, timeout=None):
        rt = data["refresh_token"]
        self.refrescos_usados.append(rt)
        if rt not in self.validos:
            return self._R(400, {"error": "invalid_grant", "message": "token invalido " + rt})
        self.n += 1
        uid = self.validos.pop(rt)
        nuevo, acc = f"rtCANARY-nuevo-{self.n:04d}", f"atCANARY-acceso-{self.n:04d}"
        self.validos[nuevo], self.accesos[acc] = uid, uid
        return self._R(200, {"access_token": acc, "refresh_token": nuevo, "expires_in": 21600})

    def get(self, url, headers=None, params=None, timeout=None):
        uid = self.accesos.get(headers["Authorization"].split()[-1])
        if not uid:
            return self._R(401, {})
        if url.endswith("/users/me"):
            return self._R(200, {"id": int(uid), "nickname": f"NICK{uid}"})
        return self._R(200, {"seller_reputation": {"level_id": "5_green"}})


def _env(a, b):
    return {"ML_REFRESH_TOKEN": a, "ML_REFRESH_TOKEN_2": b, "ML_APP_ID": "app-123456", "ML_CLIENT_SECRET": "secretCANARY-xyz-789"}


def _gestor(ruta, srv, env, ahora=None):
    return GestorTokens(str(ruta), post_fn=srv.post, get_fn=srv.get, env=env, **({"ahora": ahora} if ahora else {}))


def test_mapeo_no_asume_cual_token_es_cual(tmp_path):
    srv = MLTokensFalso({"rtCANARY-A": SELLERS["MT"], "rtCANARY-B": SELLERS["IT"]})   # el 1.º token es de MT, el 2.º de IT (al revés de lo "esperable")
    g = _gestor(tmp_path / "t.json", srv, _env("rtCANARY-A", "rtCANARY-B"))
    assert g.resolver_cuentas() == {"MT": "ML_REFRESH_TOKEN", "IT": "ML_REFRESH_TOKEN_2"}
    assert srv.accesos[g.token_de("IT")] == SELLERS["IT"] and srv.accesos[g.token_de("MT")] == SELLERS["MT"]
    txt = "\n".join(g.reporte_cuentas())
    assert f"user_id {SELLERS['MT']}, nickname NICK{SELLERS['MT']}  ->  es MT (ARG)" in txt and "es IT (GROUP)" in txt


def test_token_rotado_se_guarda_y_la_corrida_siguiente_lo_lee_del_archivo(tmp_path):
    ruta = tmp_path / "t.json"
    srv = MLTokensFalso({"rtCANARY-A": SELLERS["IT"], "rtCANARY-B": SELLERS["MT"]})
    env = _env("rtCANARY-A", "rtCANARY-B")
    g1 = _gestor(ruta, srv, env)
    g1.resolver_cuentas()
    guardado = __import__("json").loads(ruta.read_text())
    assert guardado["ML_REFRESH_TOKEN"]["refresh_token"].startswith("rtCANARY-nuevo") and oct(os.stat(ruta).st_mode & 0o777) == "0o600"
    assert "rtCANARY-A" not in srv.validos                                  # ML invalidó el viejo: el de la variable de entorno ya no sirve
    # proceso NUEVO, access token vencido: tiene que renovar con el refresh del ARCHIVO (el de la variable está muerto)
    g2 = _gestor(ruta, srv, env, ahora=lambda: 10 ** 11)
    assert g2.token_de("IT").startswith("atCANARY") and "rtCANARY-A" not in srv.refrescos_usados[2:]
    assert any("token vigente en " + str(ruta) in x for x in g2.informe())


def test_si_cambia_la_variable_de_entorno_gana_sobre_el_archivo(tmp_path):
    ruta = tmp_path / "t.json"
    srv = MLTokensFalso({"rtCANARY-A": SELLERS["IT"], "rtCANARY-B": SELLERS["MT"]})
    _gestor(ruta, srv, _env("rtCANARY-A", "rtCANARY-B")).resolver_cuentas()
    srv.validos["rtCANARY-GENERADO-A-MANO"] = SELLERS["IT"]
    g = _gestor(ruta, srv, _env("rtCANARY-GENERADO-A-MANO", "rtCANARY-B"), ahora=lambda: 10 ** 11)
    g.token_de("IT")
    assert "rtCANARY-GENERADO-A-MANO" in srv.refrescos_usados


def test_ningun_token_coincide_se_dice_y_no_se_asume(tmp_path):
    srv = MLTokensFalso({"rtCANARY-A": "999", "rtCANARY-B": "888"})
    g = _gestor(tmp_path / "t.json", srv, _env("rtCANARY-A", "rtCANARY-B"))
    txt = "\n".join(g.reporte_cuentas())
    assert txt.count("NO coincide con IT") == 2 and "ningún token corresponde a IT (GROUP)" in txt and "MT (ARG)" in txt
    with pytest.raises(TokenError, match="Ningún token corresponde a IT"):
        g.token_de("IT")


def test_renovacion_rechazada_da_mensaje_util_sin_token(tmp_path):
    srv = MLTokensFalso({})
    g = _gestor(tmp_path / "t.json", srv, _env("rtCANARY-MUERTO", "rtCANARY-B"))
    with pytest.raises(TokenError) as e:
        g.access("ML_REFRESH_TOKEN")
    assert "HTTP 400 invalid_grant" in str(e.value) and "CANARY" not in str(e.value)


def test_extractor_usa_el_token_de_cada_cuenta_segun_el_mapeo(tmp_path, sim):
    srv = MLTokensFalso({"rtCANARY-A": SELLERS["MT"], "rtCANARY-B": SELLERS["IT"]})
    g = _gestor(tmp_path / "t.json", srv, _env("rtCANARY-A", "rtCANARY-B"))
    vistos = []

    def get(url, params, headers):
        uid = srv.accesos[headers["Authorization"].split()[-1]]
        if "/items/search" in url:
            vistos.append((url.split("/users/")[1].split("/")[0], uid))
        return sim(url, params, headers)
    e = Extractor(Almacen(str(tmp_path / "crudo")), get_fn=get, token_fn=g.token_de, hoy=HOY, log=lambda *_: None)
    e.ids_publicaciones("IT")
    e.ids_publicaciones("MT")
    assert vistos and all(sid == uid for sid, uid in vistos) and {s for s, _ in vistos} == set(SELLERS.values())


def test_cli_cuentas_y_extraer_no_imprimen_tokens_ni_secrets(tmp_path, monkeypatch, capsys):
    from reestructura_ml.__main__ import main
    srv = MLTokensFalso({"rtCANARY-A": SELLERS["IT"], "rtCANARY-B": SELLERS["MT"]})
    for k, v in _env("rtCANARY-A", "rtCANARY-B").items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("reestructura_ml.tokens.requests.post", srv.post)
    monkeypatch.setattr("reestructura_ml.tokens.requests.get", srv.get)
    ruta = tmp_path / "tokens_ml.json"
    assert main(["cuentas", "--tokens", str(ruta), "--dir", str(tmp_path / "d")]) == 0
    assert main(["extraer", "--tokens", str(ruta), "--dir", str(tmp_path / "d"), "--cuentas", "IT", "--pasos", "reputacion"]) == 0
    salida = capsys.readouterr()
    todo = salida.out + salida.err
    assert "CANARY" not in todo and "app-123456" not in todo and "secretCANARY" not in todo
    assert "es IT (GROUP)" in todo and f"token vigente en {ruta}" in todo
    assert "CANARY" in ruta.read_text()                                  # el archivo sí los guarda (es local, 600 y está en .gitignore)


def test_tokens_en_gitignore_y_ml_auth_intacto():
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert "tokens_ml.json" in open(raiz + "/.gitignore", encoding="utf-8").read().split()
    assert subprocess.run(["git", "diff", "--quiet", "HEAD", "--", "backend/ml_auth.py"], cwd=raiz).returncode == 0


# ── autorizar (OAuth con la app propia) ─────────────────────────────────────────────────────
from reestructura_ml.autorizar import REDIRECT_DEFECTO, autorizar, extraer_code, url_autorizacion  # noqa: E402

ENV_PROPIO = {"REESTRUCTURA_ML_APP_ID": "app-PROPIA-777", "REESTRUCTURA_ML_CLIENT_SECRET": "secretCANARY-PROPIO-555",
              "ML_APP_ID": "app-ERP-123", "ML_CLIENT_SECRET": "secretCANARY-ERP-999"}


class MLOAuthFalso(MLTokensFalso):
    """Además del refresh, canjea `code` -> tokens de la cuenta con la que se inició sesión. Solo acepta las credenciales de la app propia."""

    def __init__(self, codes: dict, validos=None):
        super().__init__(validos or {})
        self.codes, self.canjes = dict(codes), []

    def post(self, url, data=None, timeout=None):
        self.canjes.append(dict(data))
        if data["client_id"] != ENV_PROPIO["REESTRUCTURA_ML_APP_ID"] or data["client_secret"] != ENV_PROPIO["REESTRUCTURA_ML_CLIENT_SECRET"]:
            return self._R(401, {"error": "invalid_client"})
        if data["grant_type"] == "authorization_code":
            uid = self.codes.pop(data["code"], None)
            if uid is None:
                return self._R(400, {"error": "invalid_grant"})
            self.n += 1
            rt, acc = f"rtCANARY-oauth-{self.n:04d}", f"atCANARY-oauth-{self.n:04d}"
            self.validos[rt], self.accesos[acc] = uid, uid
            return self._R(200, {"access_token": acc, "refresh_token": rt, "expires_in": 21600, "user_id": int(uid)})
        return super().post(url, data=data, timeout=timeout)


def _correr_autorizar(tmp_path, srv, cuenta, pegado, env=None):
    ruta, salida = tmp_path / "t.json", []
    g = GestorTokens(str(ruta), post_fn=srv.post, get_fn=srv.get, env=dict(env or ENV_PROPIO))
    rc = autorizar(cuenta, g, env=dict(env or ENV_PROPIO), leer=lambda _p: pegado, decir=salida.append, post_fn=srv.post, get_fn=srv.get, state="ST123")
    return rc, "\n".join(salida), ruta, g


def test_autorizar_guarda_la_cuenta_pedida_con_permisos_600_y_sin_imprimir_secretos(tmp_path):
    srv = MLOAuthFalso({"TG-ok": SELLERS["IT"]})
    rc, out, ruta, _g = _correr_autorizar(tmp_path, srv, "IT", f"{REDIRECT_DEFECTO}?code=TG-ok&state=ST123")
    assert rc == 0 and "IT (GROUP) verificada" in out
    guardado = __import__("json").loads(ruta.read_text())["REESTRUCTURA_IT"]
    assert guardado["refresh_token"].startswith("rtCANARY-oauth") and guardado["app"] == "reestructura" and oct(os.stat(ruta).st_mode & 0o777) == "0o600"
    assert "CANARY" not in out and "secretCANARY" not in out and "app-PROPIA-777" in out          # el App ID va en la URL (no es secreto); tokens y secret nunca
    assert srv.canjes[0]["redirect_uri"] == REDIRECT_DEFECTO and "app-ERP-123" not in str(srv.canjes)   # usa SOLO las variables propias


def test_autorizar_avisa_si_se_inicio_sesion_con_la_otra_cuenta_y_no_guarda(tmp_path):
    srv = MLOAuthFalso({"TG-otra": SELLERS["MT"]})
    rc, out, ruta, _g = _correr_autorizar(tmp_path, srv, "IT", "TG-otra")
    assert rc == 1 and "OTRA cuenta (MT (ARG)" in out and "NO se guardó nada" in out and not ruta.exists()


def test_autorizar_errores_claros_sin_secretos(tmp_path):
    srv = MLOAuthFalso({})
    rc, out, ruta, _g = _correr_autorizar(tmp_path, srv, "MT", "TG-vencido")
    assert rc == 1 and "HTTP 400 invalid_grant" in out and not ruta.exists()
    rc, out, _r, _g = _correr_autorizar(tmp_path, srv, "MT", "TG-x", env={"ML_APP_ID": "a", "ML_CLIENT_SECRET": "b"})
    assert rc == 1 and "REESTRUCTURA_ML_APP_ID" in out and "ML_APP_ID" in out and not srv.canjes[1:]      # sin variables propias no se usan las del ERP
    rc, out, _r, _g = _correr_autorizar(tmp_path, srv, "MT", "https://x/?code=TG-y&state=OTRO")
    assert rc == 1 and "state" in out


def test_extraer_code_acepta_code_suelto_o_url_y_la_url_lleva_los_datos_de_la_app():
    assert extraer_code("TG-abc") == "TG-abc" and extraer_code(" 'https://localhost/?code=TG-abc&state=s' ", "s") == "TG-abc"
    with pytest.raises(TokenError):
        extraer_code("")
    u = url_autorizacion("app-1", "https://localhost/", "s")
    assert u.startswith("https://auth.mercadolibre.com.ar/authorization?") and "client_id=app-1" in u and "redirect_uri=https%3A%2F%2Flocalhost%2F" in u and "secret" not in u


def test_token_propio_se_renueva_con_la_app_propia_y_las_variables_del_erp_no_se_tocan(tmp_path):
    srv = MLOAuthFalso({"TG-it": SELLERS["IT"], "TG-mt": SELLERS["MT"]}, validos={"rtCANARY-ERP-1": SELLERS["IT"]})
    for cta, code in (("IT", "TG-it"), ("MT", "TG-mt")):
        assert _correr_autorizar(tmp_path, srv, cta, code)[0] == 0
    env = dict(ENV_PROPIO, ML_REFRESH_TOKEN="rtCANARY-ERP-1", ML_REFRESH_TOKEN_2="rtCANARY-ERP-2")
    g = GestorTokens(str(tmp_path / "t.json"), post_fn=srv.post, get_fn=srv.get, env=env, ahora=lambda: 10 ** 11)     # access vencido: renueva
    assert g.resolver_cuentas() == {"IT": "REESTRUCTURA_IT", "MT": "REESTRUCTURA_MT"}
    assert "rtCANARY-ERP-1" not in srv.refrescos_usados and "rtCANARY-ERP-1" in srv.validos               # el token del ERP quedó intacto (no se rotó)
    assert all(c["client_id"] == "app-PROPIA-777" for c in srv.canjes)
    assert any("REESTRUCTURA_IT" in x and "token vigente en" in x for x in g.informe())
    otro = GestorTokens(str(tmp_path / "t.json"), post_fn=srv.post, get_fn=srv.get, env=env, ahora=lambda: 10 ** 11)
    otro.estado["REESTRUCTURA_IT"].update(refresh_token="rtCANARY-muerto", expiry=0)
    with pytest.raises(TokenError, match="autorizar --cuenta IT"):
        otro.access("REESTRUCTURA_IT")


def test_cli_autorizar_no_toca_ml_auth(tmp_path, monkeypatch, capsys):
    from reestructura_ml.__main__ import main
    srv = MLOAuthFalso({"TG-it": SELLERS["IT"]})
    for k, v in ENV_PROPIO.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("reestructura_ml.autorizar.requests.post", srv.post)
    monkeypatch.setattr("reestructura_ml.autorizar.requests.get", srv.get)
    monkeypatch.setattr("builtins.input", lambda _p="": "TG-it")
    ruta = tmp_path / "tokens_ml.json"
    assert main(["autorizar", "--cuenta", "IT", "--tokens", str(ruta)]) == 0
    todo = capsys.readouterr().out
    assert "CANARY" not in todo and ruta.exists()
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert subprocess.run(["git", "diff", "--quiet", "HEAD", "--", "backend/ml_auth.py"], cwd=raiz).returncode == 0
