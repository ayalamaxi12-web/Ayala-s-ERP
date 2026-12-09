"""Panel de Reestructura ML (docs/index.html): «Error crítico» se distingue de «Completa con datos parciales» y las visitas por el límite de 2 años se muestran aparte."""
import os
import re
import shutil
import subprocess

import pytest

INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'docs', 'index.html')
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='sin node')


def test_estados_y_limite_de_2_anios_en_el_panel(tmp_path):
    src = open(INDEX, encoding='utf-8').read()
    assert "parcial:'Completa con datos parciales'" in src and "error:'Error crítico" in src
    assert "visitas_ventana_2_anios" in src and "c.estado==='parcial'" in src
    f = tmp_path / 'p.js'
    f.write_text(max(re.findall(r'<script>(.*?)</script>', src, re.S), key=len), encoding='utf-8')
    subprocess.run(['node', '--check', str(f)], check=True)
