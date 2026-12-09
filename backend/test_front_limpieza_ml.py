"""Pantalla «Limpieza ML» (docs/index.html, funciones lm*): filtros hacia el servidor, «sin dato», cuerpo de selección y que no haya ningún camino a ML. Pruebas en node."""
import json
import os
import re
import shutil
import subprocess

import pytest

from scripts.paridad_margenes import extraer_funcion

INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'docs', 'index.html')
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='sin node')


def js(fns, cuerpo, pre=''):
    src = open(INDEX, encoding='utf-8').read()
    cod = pre + '\n'.join(extraer_funcion(src, n) for n in fns) + '\n' + cuerpo
    return json.loads(subprocess.run(['node', '-e', cod], capture_output=True, text=True, check=True).stdout)


def test_script_sin_errores_de_sintaxis(tmp_path):
    src = open(INDEX, encoding='utf-8').read()
    f = tmp_path / 'p.js'
    f.write_text(max(re.findall(r'<script>(.*?)</script>', src, re.S), key=len), encoding='utf-8')
    subprocess.run(['node', '--check', str(f)], check=True)


def test_filtros_hacia_el_servidor_sin_vacios_y_mis_pendientes():
    r = js(['lmFiltrosBody'], 'console.log(JSON.stringify([lmFiltrosBody({estado:"pendientes",cuenta:"",categoria_id:"MLA1",pausadas_sin_stock:true,visitas_min:"10",visitas_max:"",edad_min:"365",q:"",orden:"edad"},false),'
                              'lmFiltrosBody({estado:"pendientes",pausadas_sin_stock:false},true)]))')
    assert r[0] == {'estado': 'pendientes', 'categoria_id': 'MLA1', 'pausadas_sin_stock': True, 'visitas_min': 10, 'edad_min': 365, 'orden': 'edad'}
    assert r[1] == {'estado': 'pendientes', 'mis': True}


def test_sin_dato_nunca_cero():
    r = js(['lmNum'], 'const fmtN=x=>String(x);console.log(JSON.stringify([lmNum(null),lmNum(0),lmNum(12),lmNum(undefined)]))')
    assert 'sin dato' in r[0] and r[1] == '0' and r[2] == '12' and 'sin dato' in r[3]


def test_cuerpo_de_seleccion_ids_o_todo_lo_filtrado():
    pre = 'const LM={quien:"Maca",mis:false,sel:new Set(["A","B"]),todo:false,filtros:{estado:"pendientes",cuenta:"IT"}};'
    r = js(['lmFiltrosBody', 'lmSelBody'], 'const a=lmSelBody({accion:"mantener"});LM.todo=true;const b=lmSelBody({});console.log(JSON.stringify([a,b]))', pre)
    assert r[0]['ids'] == ['A', 'B'] and r[0]['usuario'] == 'Maca' and r[0]['accion'] == 'mantener'
    assert r[1]['ids'] == [] and r[1]['filtros'] == {'estado': 'pendientes', 'cuenta': 'IT'}        # «todo lo filtrado» = filtros, nunca ids vacío sin filtros


def test_pagina_registrada_en_menu_y_sin_llamadas_a_ml():
    src = open(INDEX, encoding='utf-8').read()
    assert 'data-page="limpieza-ml"' in src and "if(page==='limpieza-ml')lmEntrar();" in src and 'id="page-limpieza-ml"' in src
    cuerpo = ''.join(extraer_funcion(src, n) for n in ('lmLlamar', 'lmColaCargar', 'lmDecidir', 'lmExcel', 'lmSincronizar'))
    assert 'mercadolibre' not in cuerpo.lower() and '/ml-proxy' not in cuerpo and '/limpieza-ml' in cuerpo
