"""Pantalla «Cierres» (docs/index.html): solo interfaz. Todas las tarjetas de cierre tienen su paso, el menú y goPage la conocen y el seguimiento de estados clasifica bien los pedidos de siempre."""
import json
import re
import subprocess
from pathlib import Path

from scripts.paridad_margenes import extraer_funcion
from test_html_balance import TARJETAS

SRC = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")


def _pasos() -> str:
    i = SRC.index("var CZ_PASOS=[")
    return SRC[i:SRC.index("];", i) + 2]


def test_menu_pagina_y_gopage_conocen_cierres():
    assert 'data-page="cierres"' in SRC and 'id="page-cierres"' in SRC and "if(page==='cierres')czEntrar();" in SRC
    assert SRC.count("sidebar-section-label\">Cierres<") == 1


def test_cada_tarjeta_de_cierre_y_los_bloques_de_consulta_ml_tienen_su_paso():
    pasos = _pasos()
    for t in TARJETAS:
        assert f"'{t}'" in pasos, t                      # si se agrega una tarjeta nueva de cierre, tiene que entrar en un paso de «Cierres»
    assert "['mpa-x','.card']" in pasos and "['cenv','.card']" in pasos                      # acreditación y censo viven en Cierres
    ids = re.findall(r"\{id:'([a-z0-9]+)',n:", pasos)
    assert len(ids) == len(set(ids)) >= 18


def test_el_orden_recomendado_empieza_por_rechequear_y_termina_con_fechas_antes_de_las_consultas():
    ids = re.findall(r"\{id:'([a-z0-9]+)',n:", _pasos())
    assert ids[0] == "rq" and ids.index("c0") < ids.index("fx") < ids.index("cie") < ids.index("can") < ids.index("fec") < ids.index("ces")


def _clasifica(casos):
    js = extraer_funcion(SRC, "czClasifica")
    rutas = SRC[SRC.index("var CZ_RUTAS=["):SRC.index("];", SRC.index("var CZ_RUTAS=[")) + 2]
    prog = f"{rutas}\n{js}\nconsole.log(JSON.stringify({json.dumps(casos)}.map(c=>czClasifica(c[0],c[1],c[2]))));"
    return json.loads(subprocess.run(["node", "-e", prog], capture_output=True, text=True, check=True).stdout)


def test_seguimiento_clasifica_simular_aplicar_y_no_confunde_progreso_ni_canceladas():
    casos = [["/eliminadas-ecom/simular", "POST", ""], ["/eliminadas-ecom/simular/elim_1", "GET", ""], ["/eliminadas-ecom/aplicar", "POST", ""], ["/eliminadas-ecom/excluidas", "GET", ""],
             ["/cierre-erp-sheet/canceladas/aplicar", "POST", ""], ["/cierre-erp-sheet/aplicar", "POST", ""], ["/cierre-erp-sheet/progreso", "GET", ""], ["/cierre-erp-sheet/reanudar", "POST", ""],
             ["/correccion-costo-cero/aplicar", "POST", ""], ["/rentabilidad/rechequeo/ecom", "POST", "{\"ejecutar\":true}"], ["/rentabilidad/rechequeo/ecom", "POST", "{}"],
             ["/mp-acreditacion/prueba", "POST", ""], ["/mp-acreditacion/ejecutar", "POST", ""], ["/ml-costo-envio/censo", "POST", ""], ["/estado-pago-ecom/aplicar", "POST", ""]]
    r = _clasifica(casos)
    assert r == [{"paso": "eli", "tipo": "sim"}, {"paso": "eli", "tipo": "simfin"}, {"paso": "eli", "tipo": "apl"}, None, {"paso": "can", "tipo": "apl"}, {"paso": "cie", "tipo": "apl"}, None, None,
                 {"paso": "c0", "tipo": "apl"}, {"paso": "rq", "tipo": "apl"}, {"paso": "rq", "tipo": "sim"}, {"paso": "ac", "tipo": "sim"}, {"paso": "ac", "tipo": "apl"}, None, {"paso": "epe", "tipo": "apl"}]


def test_la_cola_espera_los_409_y_reanuda_los_cortes_y_no_cambia_endpoints():
    cola = SRC[SRC.index("async function czAplicarUno"):SRC.index("function czFrenarCola")]
    assert "409" in cola and "reanudable" in cola and "/reanudar" in cola and "Primero hay que simular" in cola
    assert "/aplicar" not in cola                       # la cola aprieta los botones de las tarjetas: no llama endpoints de aplicar por su cuenta
