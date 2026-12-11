"""Pantallas Campañas ML y Precios y ofertas ML: estado de los envíos reales (aviso verde/rojo) y motivos separados."""
import json
import os
import subprocess

from scripts.paridad_margenes import extraer_funcion

SRC = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()


def _node(js: str):
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _fn(*nombres):
    return "const acEsc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;');" + "".join(extraer_funcion(SRC, n) + "\n" for n in nombres)


def test_motivos_separados_con_el_codigo_del_error():
    js = _fn("envMotivosTxt") + "console.log(JSON.stringify(envMotivosTxt({sin_venta_60d:3,sin_shipping:2,fallo:{'403':1,'429':2},pendiente:1})))"
    t = _node(js)
    assert "3 sin venta pagada en 60 días" in t and "2 sin shipping_id (carrito o pack)" in t
    assert "3 falló la consulta (código 403: 1, código 429: 2)" in t and "1 pendientes de consultar" in t


def test_verde_cuando_esta_al_dia_y_rojo_con_el_motivo():
    js = _fn("envBannerHtml") + """console.log(JSON.stringify([
      envBannerHtml({nivel:'ok',mensaje:'Envíos reales actualizados el 10/12 03:00 · 120 publicaciones con envío real, 8 sin dato'}),
      envBannerHtml({nivel:'error',mensaje:'Los envíos reales no se actualizan hace 60 horas. Motivo: 403: sin permiso.'}),
      envBannerHtml({nivel:'aviso',mensaje:'x',sin_dato:{falla:2,pendiente:1,codigos:{'429':2}}}),
      envBannerHtml(null)]))"""
    ok, rojo, aviso, nada = _node(js)
    assert "✅ Envíos reales actualizados el 10/12 03:00 · 120 publicaciones con envío real, 8 sin dato" in ok and "var(--red)" not in ok
    assert 'role="alert"' in rojo and "var(--red)" in rojo and "hace 60 horas" in rojo and "403: sin permiso" in rojo
    assert "código 429: 2" in aviso and nada == ""


def test_las_dos_pantallas_usan_el_estado_y_el_boton_manual_sigue():
    assert "'/ml-envios/estado'" in SRC and "envBannerHtml(st)" in SRC
    cuerpo = extraer_funcion(SRC, "cpEnvioPanel")
    assert "envEstadoCargar" in cuerpo and "cpTraerEnvios()" in cuerpo                   # el botón manual sigue, pero solo si no está al día
    assert "ofmCostosEnvioRun()" in SRC and "Forzar actualización ahora" in SRC
    assert "Envío real de los últimos 60 días descontado" not in SRC                      # el aviso amarillo viejo ya no está
