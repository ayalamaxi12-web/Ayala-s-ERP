"""Pantalla «Consulta ML» (docs/index.html: cml*): rótulos CONFIRMADO/SUPUESTO, tabla de envío real y que no se cuele ningún secreto."""
import json
import os
import re
import shutil
import subprocess

import pytest

from scripts.paridad_margenes import extraer_funcion

INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'docs', 'index.html')
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='sin node')


def js(cuerpo):
    src = open(INDEX, encoding='utf-8').read()
    pre = "const acEsc=t=>String(t==null?'':t).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));const fmt$=x=>'$'+x;\n"
    cod = pre + '\n'.join(extraer_funcion(src, n) for n in ('cmlRotulo', 'cmlValor', 'cmlPubHtml', 'cmlTablaHtml')) + '\n' + cuerpo
    return json.loads(subprocess.run(['node', '-e', cod], capture_output=True, text=True, check=True).stdout)


def test_rotulos_y_escape():
    h = js('console.log(JSON.stringify(cmlPubHtml({mla:"MLA1",titulo:"<b>x</b>",datos:[{dato:"A",valor:{a:1},estado:"CONFIRMADO",fuente:"f"},{dato:"B",valor:"v",estado:"SUPUESTO",fuente:"g"}]})))')
    assert 'badge-green' in h and 'badge-yellow' in h and '&lt;b&gt;' in h and '<b>x</b>' not in h


def test_tabla_envio():
    h = js('console.log(JSON.stringify(cmlTablaHtml({minimo_ordenes:5,descartadas:{sin_vinculo:2},tramos:[{sku:"a",tramo:"6-11",n_ordenes:9,n_usadas:8,outliers:1,sin_cargo:0,mediana:7000,p25:6500,p75:7600,suficiente:true},'
           '{sku:"b",tramo:"1",n_ordenes:3,n_usadas:3,outliers:0,sin_cargo:0,mediana:5000,p25:4000,p75:6000,suficiente:false}]},"X")))')
    assert 'sin vinculo 2' in h and 'no (&lt;5)' in h and '$7000' in h


def test_pagina_y_rutas_de_solo_lectura():
    src = open(INDEX, encoding='utf-8').read()
    assert 'id="page-consulta-ml"' in src and "if(page==='consulta-ml')cmlEntrar();" in src
    cuerpo = ''.join(extraer_funcion(src, n) for n in ('cmlGet', 'cmlConsultar', 'cmlEnvioCorrer', 'cmlExcel'))
    assert 'method' not in cuerpo and 'POST' not in cuerpo and 'X-ERP-Key' not in cuerpo           # solo GET, sin clave


def test_mensaje_fijo_sobre_escalas_ajenas():
    src = open(INDEX, encoding='utf-8').read()
    assert 'Las escalas de otros vendedores no se pueden leer por API.' in src.split('id="page-consulta-ml"')[1].split('id="page-accesos"')[0]


def test_script_sin_errores_de_sintaxis(tmp_path):
    bloques = re.findall(r'<script>(.*?)</script>', open(INDEX, encoding='utf-8').read(), re.S)
    f = tmp_path / 'p.js'
    f.write_text(max(bloques, key=len), encoding='utf-8')
    subprocess.run(['node', '--check', str(f)], check=True)
