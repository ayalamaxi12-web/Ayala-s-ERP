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
FNS = ('acPrecioUnit', 'acPrecioParaMargen', 'acMayoristaCalcular', 'acMayoSet', 'acMayoAgregar', 'acMayoQuitar', 'acMayoEjemplo', 'acMayoPu', 'acMayoInfoHtml', 'acMayoInfoToggle', 'acMayoDesgloseHtml', 'acMayoDesgToggle', 'acMayoFilasHtml')


def js(cuerpo):
    src = open(INDEX, encoding='utf-8').read()
    pre = ('const ML_COSTO_FIJO={tramos:[]};const fmt$=x=>String(x);const acNum=t=>parseFloat(String(t||"").replace(/\\./g,"").replace(",","."))||0;'
           'let _o=null;const acSimAbierto=()=>_o;const acJugarRefrescar=()=>{};const toast=()=>{};const acEsc=x=>String(x);const ico=()=>"";const fmtN=x=>String(x);const acMgHtml=m=>String(m);const acMgColor=m=>"x";\n')
    cod = pre + '\n'.join(extraer_funcion(src, n) for n in FNS) + '\n' + cuerpo
    return json.loads(subprocess.run(['node', '-e', cod], capture_output=True, text=True, check=True).stdout)


CTX = 'const ctx={tc:1000,umbral:33000,margenAt:(T,iva,costo,pct)=>{const neto=T/iva,mars=neto*0.5-costo;return{m:neto>0?mars/neto:null,mars,d:{neto,com:neto*0.155,extra:0,envio:7025,iibb:neto*0.05,impch:neto*0.012,orden:149.12,costo}};}};'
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


def test_filas_integradas_por_unidad_sin_pasos_ni_frase():
    r = js(CTX + F + 'const sim={q:0,px:{contado:30000},mayo:{pack:4,mObj:15,filas:[]}};_o={f,sim};acMayoEjemplo();'
           'const h=acMayoFilasHtml(f,sim,ctx);const p0=sim.mayo.filas.map(x=>[x.k,x.p]);'
           'acMayoPu(0,"25000");const p1=sim.mayo.filas[0].p;acMayoInfoToggle(0);const h2=acMayoFilasHtml(f,sim,ctx);'
           'console.log(JSON.stringify({p0,p1,h,h2}))')
    assert r['p0'] == [[5, 112800], [20, 108000]]                      # 30.000 × 4 × 0,94 y × 0,90
    assert r['p1'] == 100000                                           # precio por unidad × unidades por pack
    h, h2 = r['h'], r['h2']
    assert 'Mayorista · pack de 4' in h and 'Unidades por pack' in h and 'Cargar ejemplo' in h and '＋ escala' in h
    assert 'packs (20 u.)' in h and 'packs (80 u.)' in h and '= 112800 por pack' in h
    assert '<li>' not in h and 'A este precio' not in h                 # sin pasos ni frase larga
    assert 'Piso con margen cero' not in h and 'Piso con margen cero' in h2 and 'Para ganar el' in h2 and 'Precio por pack' in h2   # el ⓘ solo trae lo que no está en el desglose
    assert 'Descuento contra 1 unidad' not in h2 and 'Ganancia total de la orden' not in h2
    # desglose por escala: mismas líneas que «Desglose contado», de la orden completa, con (est.) y el reparto por unidad
    assert h.count('▸ Desglose') == 2 and 'Orden completa: 5 packs (20 u.)' in h and 'Orden completa: 20 packs (80 u.)' in h
    for l in ('Venta sin IVA', 'Comisión ML', 'Costo fijo ML', 'Envío', 'IIBB', 'Imp. cheque', 'Costo por orden Ecom', 'Costo', 'Ganancia', 'Por unidad (÷ 20)', 'Reparto por unidad', 'sin ese reparto', 'Cada $1.000 más de envío'):
        assert l in h, l
    assert h.count('(est.)') >= 4
    assert 'est.' in h
