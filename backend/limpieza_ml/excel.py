"""Excel «Exportar decisiones aprobadas»: lo decidido (todavía no ejecutado) para revisar antes de la fase 2."""
from __future__ import annotations

import os
import tempfile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

COLS = [("cola", "Cola", 10), ("item_id", "MLA", 16), ("sku", "SKU", 18), ("titulo", "Título", 46), ("cuenta", "Cuenta", 8), ("categoria", "Categoría", 28), ("estado_ml", "Estado ML", 10),
        ("stock", "Stock", 8), ("forma_venta", "Forma de venta", 22), ("ventas_90", "Ventas 90 (u.)", 10), ("ventas_365", "Ventas 365 (u.)", 10), ("visitas_365", "Visitas 365", 10),
        ("edad_dias", "Edad (días)", 10), ("decision", "Decisión", 11), ("responsable", "Responsable", 13), ("decidido_por", "Decidió", 13), ("decidido_en", "Cuándo", 19),
        ("avisos", "Avisos confirmados", 34), ("nota", "Nota", 30), ("permalink", "Link ML", 40)]


def generar(filas: list[dict]) -> str:
    wb = Workbook()
    ws = wb.active
    ws.title = "Decisiones aprobadas"
    for j, (_k, t, w) in enumerate(COLS, 1):
        c = ws.cell(row=1, column=j, value=t)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3A5F")
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(j)].width = w
    for i, f in enumerate(filas, 2):
        for j, (k, _t, _w) in enumerate(COLS, 1):
            v = f.get(k)
            ws.cell(row=i, column=j, value=("sin dato" if v is None and k in ("visitas_365",) else v))
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLS))}{max(2, len(filas) + 1)}"
    carpeta = tempfile.mkdtemp(prefix="lm_")
    ruta = os.path.join(carpeta, "limpieza_ml_decisiones.xlsx")
    wb.save(ruta)
    return ruta
