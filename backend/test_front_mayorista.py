"""«Precio mayorista» del panel Jugar (docs/index.html: acMayoristaCalcular): por unidad base, unidades base totales, descuento, margen y pisos. Solo simulación."""
import json
import os
import re
import shutil
import subprocess

import pytest

from scripts.paridad_margenes import extraer_funcion

INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'docs', 'index.html')
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='sin node')
FNS = ('acPrecioUnit', 'acPrecioParaMargen', 'acMayoristaCalcular', 'acMayoSet', 'acMayoAgregar', 'acMayoQuitar', 'acMayoFrase', 'acMayoEjemplo', 'acMayoristaHtml')


def js(cuerpo):
    src = open(INDEX, encoding='utf-8').read()
    pre = ('const ML_COSTO_FIJO={tramos:[]};const fmt$=x=>String(x);const acNum=t=>parseFloat(String(t||"").replace(/\\./g,"").replace(",","."))||0;'
           'let _o=null;const acSimAbierto=()=>_o;const acJugarRefrescar=()=>{};const toast=()=>{};const acEsc=x=>String(x);const ico=()=>"";const fmtN=x=>String(x);const acMgHtml=m=>String(m);\n')
    cod = pre + '\n'.join(extraer_funcion(src, n) for n in FNS) + '\n' + cuerpo
    return json.loads(subprocess.run(['node', '-e', cod], capture_output=True, text=True, check=True).stdout)


CTX = 'const ctx={tc:1000,umbral:33000,margenAt:(T,iva,costo,pct)=>{const neto=T/iva,mars=neto*0.5-costo;return{m:neto>0?mars/neto:null,mars,d:{envio:7025,com:0}};}};'
F = 'const f={costoUsd:10,iva:1.21,pmML:30000};'


def test_fila_por_pack_y_unidad_base():
    r = js(CTX + F + 'const sim={q:0,px:{contado:30000},mayo:{pack:4,mObj:15,filas:[{k:5,p:100000,manual:true}]}};'
           'const c=acMayoristaCalcular(f,sim,ctx),x=c.filas[0];console.log(JSON.stringify(x))')
    assert r['uni'] == 20 and r['xu'] == 25000 and r['T'] == 500000       # 5 packs de 4 = 20 unidades base
    assert round(r['desc'], 1) == 16.7 and round(r['vsPm'], 1) == -16.7  # 25.000 contra 30.000
    assert round(r['mars']) == round(500000 / 1.21 * 0.5 - 10 * 20 * 1000) and round(r['envioU'], 2) == round(7025 / 20, 2)


def test_piso_con_margen_cero_deja_ganancia_nula():
    r = js(CTX + F + 'const sim={q:0,px:{},mayo:{pack:1,mObj:15,filas:[{k:10,p:20000,manual:true}]}};'
           'const x=acMayoristaCalcular(f,sim,ctx).filas[0];console.log(JSON.stringify({a:ctx.margenAt(x.ceroPack*10,1.21,x.uni*10*1000,0).mars,b:ctx.margenAt(x.objPack*10,1.21,x.uni*10*1000,0).m}))')
    assert r['a'] >= 0 and r['a'] < 5       # el redondeo hacia arriba deja ≈ 0 (nunca negativo)
    assert r['b'] >= 0.15


def test_filas_incompletas_y_sin_costo():
    r = js(CTX + 'const f={costoUsd:0,iva:1.21,pmML:30000};const sim={q:0,px:{},mayo:{pack:1,mObj:15,filas:[{k:0,p:0,manual:true},{k:2,p:50000}]}};'
           'const c=acMayoristaCalcular(f,sim,ctx);console.log(JSON.stringify({a:c.filas[0].ok,b:c.filas[1].m,c:c.filas[1].ceroPack,d:c.costoOk}))')
    assert r == {'a': False, 'b': None, 'c': None, 'd': False}


def test_script_sin_errores_de_sintaxis(tmp_path):
    src = open(INDEX, encoding='utf-8').read()
    bloques = re.findall(r'<script>(.*?)</script>', src, re.S)
    f = tmp_path / 'p.js'
    f.write_text(max(bloques, key=len), encoding='utf-8')
    subprocess.run(['node', '--check', str(f)], check=True)


def test_frase_en_palabras_y_ejemplo_y_encabezados():
    r = js(CTX + F + 'const sim={q:0,px:{contado:30000},mayo:{pack:4,mObj:15,filas:[{k:5,p:100000,manual:true}]}};const c=acMayoristaCalcular(f,sim,ctx);'
           'const fr=acMayoFrase(c.filas[0],c);_o={f,sim};acMayoEjemplo();const h=acMayoristaHtml(f,sim,ctx);'
           'const sc=Object.assign({},c,{costoOk:false});'
           'console.log(JSON.stringify({fr,sin:acMayoFrase(c.filas[0],sc),vacia:acMayoFrase({ok:false},c),filas:sim.mayo.filas.map(x=>[x.k,x.p]),pack:sim.mayo.pack,'
           'enc:["Unidades del SKU por pack","Packs en la orden","Precio por pack","Cargar ejemplo","Agregar escala"].map(t=>h.includes(t)),pasos:(h.match(/<li>/g)||[]).length,frases:(h.match(/A este precio/g)||[]).length}))')
    assert r['fr'].startswith('A este precio ganás ') and 'por unidad (' in r['fr'] and 'el piso con margen cero es ' in r['fr'] and 'tendrías que cobrar' in r['fr']
    assert r['sin'].startswith('Falta el costo') and r['vacia'] == ''
    assert r['filas'] == [[5, 112800], [20, 108000]] and r['pack'] == 4          # 30.000 × 4 × 0,94 y × 0,90
    assert all(r['enc']) and r['pasos'] == 3 and r['frases'] == 2               # una frase por escala
