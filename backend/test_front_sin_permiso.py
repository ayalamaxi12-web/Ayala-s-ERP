"""Full y Mis publicaciones en ML muestran cuántas publicaciones quedaron «sin permiso» (403) sin tirar la actualización."""
import os

from scripts.paridad_margenes import extraer_funcion

SRC = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "index.html"), encoding="utf-8").read()


def test_full_y_mis_publicaciones_muestran_las_sin_permiso():
    full = extraer_funcion(SRC, "fullPieRender")
    assert "payload.sin_permiso" in full and "sin permiso (ML respondió 403)" in full and "se omitieron y el resto se actualizó" in full
    mis = extraer_funcion(SRC, "acMlDetalleHtml")
    assert "d.sin_permiso" in mis and "${av}${sp}" in mis
