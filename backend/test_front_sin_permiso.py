"""Full y Mis publicaciones en ML muestran cuántas publicaciones quedaron «sin permiso» (403) sin tirar la actualización."""
import os

from scripts.paridad_margenes import extraer_funcion

SRC = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()


def test_full_y_mis_publicaciones_muestran_las_sin_permiso():
    full = extraer_funcion(SRC, "fullPieRender")
    assert "payload.sin_permiso" in full and "sin permiso (ML respondió 403)" in full and "se omitieron y el resto se actualizó" in full
    mis = extraer_funcion(SRC, "acMlDetalleHtml")
    assert "d.sin_permiso" in mis and "${av}${sp}" in mis


def test_consulta_ml_tiene_la_caja_publicaciones_sin_permiso():
    assert 'id="cml-sp-ids"' in SRC and "Publicaciones sin permiso" in SRC and 'onclick="cmlSinPermiso()"' in SRC
    f = extraer_funcion(SRC, "cmlSinPermiso")
    assert "/ml-consulta/sin-permiso?ids=" in f and "cmlGet(" in f and "POST" not in f
    h = extraer_funcion(SRC, "cmlSinPermisoHtml")
    assert "cmlRotulo(m.dato)" in h and "cuenta_duena" in h and "f.sku" in h and "estado" in h
