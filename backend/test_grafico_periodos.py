"""«Facturación por Día» clickeable (docs/index.html): lógica de selección de Período 1 / Período 2. Se extraen las funciones puras del front y se corren con node,
también con TZ de Buenos Aires, UTC y una zona muy adelantada, para probar que ningún click se corre un día por la zona horaria."""
import json
import os
import subprocess

import pytest

from scripts.paridad_margenes import extraer_funcion

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "index.html")
FUNCS = ("selPerNuevo", "selPerClick", "selPerEsc", "selPerActivar", "selPerCampos", "selPerDeCampos", "selPerLimpiar", "selPerBanda")
DIAS = ["2026-10-31", "2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"]


def _js(cuerpo: str, tz: str = "America/Argentina/Buenos_Aires"):
    src = open(INDEX, encoding="utf-8").read()
    codigo = "\n".join(extraer_funcion(src, n) for n in FUNCS) + f"\nconst DIAS={json.dumps(DIAS)};\nlet s=selPerNuevo();\nconst C=()=>selPerCampos(s);\n{cuerpo}"
    r = subprocess.run(["node", "-e", codigo], capture_output=True, text=True, check=True, env={**os.environ, "TZ": tz})
    return json.loads(r.stdout)


def test_un_click_es_un_dia_y_queda_esperando_la_fecha_final():
    r = _js("s=selPerClick(s,'2026-11-02');console.log(JSON.stringify({c:C(),pend:s.pend,act:s.act}))")
    assert r == {"c": {"desde": "2026-11-02", "hasta": "2026-11-02", "desde2": "", "hasta2": ""}, "pend": "2026-11-02", "act": 1}


def test_dos_clicks_son_un_rango_y_el_periodo_1_pasa_solo_al_2():
    r = _js("s=selPerClick(s,'2026-11-01');s=selPerClick(s,'2026-11-04');console.log(JSON.stringify({c:C(),pend:s.pend,act:s.act}))")
    assert r == {"c": {"desde": "2026-11-01", "hasta": "2026-11-04", "desde2": "", "hasta2": ""}, "pend": None, "act": 2}


def test_orden_invertido_se_ordena_de_menor_a_mayor():
    r = _js("s=selPerClick(s,'2026-11-05');s=selPerClick(s,'2026-11-02');console.log(JSON.stringify(C()))")
    assert (r["desde"], r["hasta"]) == ("2026-11-02", "2026-11-05")


def test_mismo_dia_queda_ese_dia_solo():
    r = _js("s=selPerClick(s,'2026-11-03');s=selPerClick(s,'2026-11-03');console.log(JSON.stringify({c:C(),pend:s.pend,act:s.act}))")
    assert (r["c"]["desde"], r["c"]["hasta"], r["pend"], r["act"]) == ("2026-11-03", "2026-11-03", None, 2)


def test_periodo_2_completo_carga_desde2_hasta2_y_no_cambia_el_chip():
    r = _js("""s=selPerClick(s,'2026-10-31');s=selPerClick(s,'2026-11-01');   // período 1
s=selPerClick(s,'2026-11-05');s=selPerClick(s,'2026-11-03');                  // período 2, al revés
console.log(JSON.stringify({c:C(),act:s.act,pend:s.pend}))""")
    assert r == {"c": {"desde": "2026-10-31", "hasta": "2026-11-01", "desde2": "2026-11-03", "hasta2": "2026-11-05"}, "act": 2, "pend": None}


def test_tercer_click_empieza_una_seleccion_nueva_del_periodo_activo():
    r = _js("""s=selPerClick(s,'2026-10-31');s=selPerClick(s,'2026-11-01');s=selPerClick(s,'2026-11-02');
console.log(JSON.stringify({c:C(),pend:s.pend,act:s.act}))""")
    assert r["c"] == {"desde": "2026-10-31", "hasta": "2026-11-01", "desde2": "2026-11-02", "hasta2": "2026-11-02"} and r["pend"] == "2026-11-02" and r["act"] == 2


def test_esc_cancela_el_primer_click_pendiente_y_restaura_lo_anterior():
    r = _js("""s=selPerClick(s,'2026-10-31');s=selPerClick(s,'2026-11-01');    // P1 completo
s=selPerClick(s,'2026-11-04');const medio=C();s=selPerEsc(s);                  // 1.er click del P2 y Esc
console.log(JSON.stringify({medio,c:C(),pend:s.pend,act:s.act}))""")
    assert r["medio"]["desde2"] == "2026-11-04"
    assert r["c"] == {"desde": "2026-10-31", "hasta": "2026-11-01", "desde2": "", "hasta2": ""} and r["pend"] is None and r["act"] == 2


def test_limpiar_borra_ambos_periodos_y_vuelve_al_1():
    r = _js("""s=selPerClick(s,'2026-10-31');s=selPerClick(s,'2026-11-01');s=selPerClick(s,'2026-11-03');s=selPerClick(s,'2026-11-04');
s=selPerLimpiar();console.log(JSON.stringify({c:C(),act:s.act,pend:s.pend,b:selPerBanda(s.p1,DIAS)}))""")
    assert r == {"c": {"desde": "", "hasta": "", "desde2": "", "hasta2": ""}, "act": 1, "pend": None, "b": None}


def test_chip_manual_cambia_el_periodo_activo_y_cancela_un_click_pendiente():
    r = _js("""s=selPerClick(s,'2026-11-02');s=selPerActivar(s,2);
console.log(JSON.stringify({c:C(),act:s.act,pend:s.pend}))""")
    assert r["act"] == 2 and r["pend"] is None and r["c"]["desde"] == ""        # el día suelto del P1 no completado se descarta como un Esc


def test_campos_a_mano_se_reflejan_y_no_pisan_una_seleccion_igual():
    r = _js("""s=selPerDeCampos(s,{desde:'2026-11-01',hasta:'2026-11-03',desde2:'',hasta2:''});
const b=selPerBanda(s.p1,DIAS);
s=selPerClick(s,'2026-11-05');const pend=s.pend;
s=selPerDeCampos(s,C());                 // applyFilters con los mismos campos: el click pendiente sigue
const pend2=s.pend;
s=selPerDeCampos(s,{desde:'2026-11-02',hasta:'',desde2:'',hasta2:''});   // el usuario escribe a mano: manda lo escrito
console.log(JSON.stringify({b,pend,pend2,pendFinal:s.pend,c:C(),banda:selPerBanda(s.p1,DIAS)}))""")
    assert r["b"] == [1, 3] and r["pend"] == "2026-11-05" and r["pend2"] == "2026-11-05" and r["pendFinal"] is None
    assert r["c"]["desde"] == "2026-11-02" and r["banda"] == [2, 5]               # extremo abierto = hasta el borde del eje


@pytest.mark.parametrize("tz", ["America/Argentina/Buenos_Aires", "UTC", "Pacific/Kiritimati", "America/Los_Angeles"])
def test_sin_desfase_de_zona_horaria_el_2_11_es_el_2_11(tz):
    r = _js("s=selPerClick(s,DIAS[2]);s=selPerClick(s,DIAS[2]);console.log(JSON.stringify(C()))", tz)
    assert (r["desde"], r["hasta"]) == ("2026-11-02", "2026-11-02")


def test_la_logica_no_usa_date_ni_zona_horaria_y_el_grafico_toma_el_dia_del_eje():
    src = open(INDEX, encoding="utf-8").read()
    for n in FUNCS:
        f = extraer_funcion(src, n)
        assert "Date" not in f and "toISOString" not in f and "getTimezoneOffset" not in f, n
    assert "const dia=SELPER_DIAS[i]" in src          # el click usa el texto AAAA-MM-DD del eje (chartDays), no parsea la etiqueta «2/11»


def test_el_grafico_usa_todos_los_filtros_menos_las_fechas():
    src = open(INDEX, encoding="utf-8").read()
    g = extraer_funcion(src, "getFiltered")
    assert "const dataGraf=inst==='hist'?base(data):null" in g and "return{data1,data2,dataGraf}" in g
    i = g.index("const dataGraf")
    assert "fechaStr" not in g[i:i + 80]              # base() no filtra por fecha: las fechas se aplican después, solo a data1/data2
