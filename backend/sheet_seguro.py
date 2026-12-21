"""Escritura segura en la pestaña de ventas del Historial: las filas nuevas SIEMPRE empiezan en la columna A.

Por qué existe: `ws.append_rows(...)` sin rango deja que Google Sheets «detecte la tabla» y decida dónde arranca la fila; si la tabla detectada no empieza en la A (p. ej. por
datos sueltos a la derecha), las filas quedan corridas (una vez quedaron desde la columna AI y el ERP las veía vacías). Acá se calcula el rango a mano, se exige que empiece en
la columna A y se aborta con aviso (sin escribir nada) si el rango o el estado de la hoja no son los esperados.
"""
import re

from gspread.utils import rowcol_to_a1


class EscrituraFueraDeColumnaA(Exception):
    """El rango a escribir no empieza en la columna A (o la hoja tiene filas corridas): no se escribe nada."""


def columna_de(rango: str) -> str:
    m = re.match(r"^(?:'[^']*'!|[^!]*!)?\$?([A-Za-z]+)\$?\d+", str(rango).strip())
    return m.group(1).upper() if m else ""


def exigir_desde_columna_a(rango: str) -> None:
    c = columna_de(rango)
    if c != "A":
        raise EscrituraFueraDeColumnaA(f"Escritura abortada: el rango «{rango}» no empieza en la columna A (empieza en «{c or '?'}»). No se escribió nada.")


def _hay_algo(celdas) -> bool:
    return any(str(c).strip() for fila in (celdas or []) for c in fila)


def primera_fila_libre(ws) -> int:
    """Siguiente fila libre según la columna A. Si debajo de esa fila hay datos en OTRAS columnas (filas corridas), aborta: escribir ahí las pisaría o las dejaría mezcladas."""
    n = len(ws.col_values(1)) + 1
    total = getattr(ws, "row_count", n - 1)
    ancho = getattr(ws, "col_count", None)
    if ancho and total >= n:
        resto = ws.get(f"{rowcol_to_a1(n, 1)}:{rowcol_to_a1(total, ancho)}") or []
        corridas = [i for i, f in enumerate(resto) if _hay_algo([f])]
        if corridas:
            raise EscrituraFueraDeColumnaA(f"Escritura abortada: hay {len(corridas)} fila(s) con datos pero con la columna A vacía desde la fila {n + corridas[0]} (datos corridos a la derecha). "
                                           "Corregilas (moverlas a la columna A) y reintentá. No se escribió nada.")
    return n


def agregar_desde_a(ws, valores: list[list], value_input_option: str = "USER_ENTERED") -> int:
    """Agrega filas completas desde la columna A de la primera fila libre. Devuelve cuántas escribió."""
    if not valores:
        return 0
    n = primera_fila_libre(ws)
    ancho = max(len(f) for f in valores)
    rango = f"{rowcol_to_a1(n, 1)}:{rowcol_to_a1(n + len(valores) - 1, ancho)}"
    exigir_desde_columna_a(rango)
    if getattr(ws, "row_count", None) is not None and n + len(valores) - 1 > ws.row_count:
        ws.add_rows(n + len(valores) - 1 - ws.row_count)
    ws.update(rango, valores, value_input_option=value_input_option)
    return len(valores)
