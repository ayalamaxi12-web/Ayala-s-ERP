"""Verificar Táctica: un 0 cargado en el Sheet del PM es un valor real; una celda vacía es «sin dato»."""
import json
import shutil
import subprocess

import pytest

from test_front_analisis import INDEX, _fn

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='sin node')
SRC = open(INDEX, encoding='utf-8').read()


def _linea(prefijo):
    return next(l for l in SRC.split('\n') if l.startswith(prefijo))


# Filas de Táctica y celdas PM sin formato; corre las funciones reales de la pantalla.
_ARNES = """
const S={tacticaRows:[],pmData:{}};let FILTRO={},EXPORT=[];
const qs=id=>({value:FILTRO[id]||''}),getMSValues=()=>null,toast=()=>{};
const TACTICA_TOL=1.5,TACTICA_TOL_USD=0.1;
globalThis.Blob=class{constructor(p){EXPORT.push(p.join(''));}};
globalThis.URL={createObjectURL:()=>''};
globalThis.document={createElement:()=>({click(){}})};
"""


def correr(celdas, tac, filtro=None):
    """celdas/tac: {campo: valor}. Devuelve la fila calculada y los dos CSV."""
    cols = ['costo', 'web', 'l1', 'l2', 'l3', 'l4', 'l5']
    raw = [celdas.get(c, '') for c in cols]
    col = {c: i for i, c in enumerate(cols)}
    item = {'sku': 'X', 'skuL': 'x', **{c: tac.get(c, 0) for c in ['costo', 'l1', 'l2', 'l3', 'l4', 'l5']}}
    pm = {c: (celdas[c] if isinstance(celdas.get(c), (int, float)) else 0) for c in ['costo', 'l1', 'l2', 'l3', 'l4', 'l5']}
    js = _ARNES + '\n'.join(_fn(SRC, f) for f in ('dPct', 'esCeroSheet', 'pmCerosFila', 'tacDiff')) + '\n'
    js += '\n'.join(_linea(p) for p in ('const TAC_CAMPOS', 'function getTacticaData', 'function exportTacticaPrecios', 'function exportTacticaCostos'))
    js += f"""
S.tacticaRows=[{json.dumps(item)}];
S.pmData.x={{...{json.dumps(pm)},cero:pmCerosFila({json.dumps(raw)},{json.dumps(col)})}};
FILTRO={json.dumps(filtro or {})};
const filas=getTacticaData();exportTacticaPrecios();const p=EXPORT.splice(0)[0]||'';exportTacticaCostos();
console.log(JSON.stringify({{filas,precios:p,costos:EXPORT[0]||''}}));
"""
    return json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)


def test_sheet_en_cero_y_tactica_con_precio_es_diferencia_y_se_exporta_en_cero():
    r = correr({'l4': 0, 'l5': 0}, {'l4': 21.4, 'l5': 20.48})
    f = r['filas'][0]
    assert (f['estado'], f['dl4'], f['dl5'], f['enCero']) == ('diff', 100, 100, True)
    assert r['precios'].split('\n')[1:] == ['X,0,4', 'X,0,5']


def test_celda_vacia_o_guion_de_texto_no_se_compara():
    for vacio in ('', '-'):
        r = correr({'l4': vacio}, {'l4': 21.4})
        f = r['filas'][0]
        assert (f['estado'], f['dl4'], f['enCero']) == ('ok', None, False)
        assert r['precios'] == ''


def test_cero_en_los_dos_lados_es_ok():
    r = correr({'costo': 0, 'l3': 0}, {})
    f = r['filas'][0]
    assert (f['estado'], f['dcosto'], f['dl3'], f['enCero']) == ('ok', 0, 0, False)


def test_costo_en_cero_va_al_excel_de_costos():
    r = correr({'costo': 0}, {'costo': 12})
    assert r['filas'][0]['dcosto'] == 100
    assert r['costos'].split('\n')[1:] == ['X,0,1']


def test_l1_l2_derivadas_de_un_web_en_cero_tambien_son_cero():
    f = correr({'web': 0}, {'l1': 100, 'l2': 98})['filas'][0]
    assert (f['dl1'], f['dl2']) == (100, 100)


def test_filtro_por_estado():
    assert correr({'l4': 0}, {'l4': 5}, {'tactica-filter-estado': 'cero'})['filas']
    assert not correr({'l4': 10}, {'l4': 5}, {'tactica-filter-estado': 'cero'})['filas']


def test_la_tarjeta_precios_a_corregir_cuenta_las_cinco_listas():
    conteo = next(l for l in SRC.split('\n') if l.startswith('  data.forEach(r=>{if([1,2,3,4,5]'))
    filas = [{'item': {'skuL': f'l{n}', 'costo': 1, **{f'l{m}': 1 for m in range(1, 6)}}, 'dcosto': None, 'pmCosto': 0,
              **{f'pmL{m}': 0 for m in range(1, 6)}, **{f'dl{m}': (100 if m == n else None) for m in range(1, 6)}} for n in range(1, 6)]
    js = (f'const TACTICA_TOL=1.5,TACTICA_TOL_USD=0.1;const data={json.dumps(filas)};const preciosCorr=new Set(),costosCorr=new Set();\n{conteo}\n'
          'console.log(JSON.stringify([preciosCorr.size,costosCorr.size]));')
    assert json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout) == [5, 0]
