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


_ISO_FECHA = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$")
FORMATO_FECHA = {"numberFormat": {"type": "DATE", "pattern": "d/m/yyyy"}}


def a_serial_fecha(valor):
    """«2026-12-28» (o con hora) → número de serie de Google Sheets (días desde 1899-12-30, con fracción si trae hora); cualquier otro valor vuelve igual. Se escribe como número y se le da formato de fecha: así queda FECHA REAL aunque la celda
    esté con formato «texto sin formato» o la escritura sea RAW (un texto ISO en una celda así queda como texto y los filtros por fecha no lo ven)."""
    from datetime import date as _d
    m = _ISO_FECHA.match(valor.strip()) if isinstance(valor, str) else None
    if not m:
        return valor
    try:
        dias = (_d(int(m[1]), int(m[2]), int(m[3])) - _d(1899, 12, 30)).days
    except ValueError:
        return valor
    return dias + ((int(m[4]) * 3600 + int(m[5]) * 60 + int(m[6] or 0)) / 86400 if m[4] else 0)


def dar_formato_fecha(ws, rangos: list[str]) -> bool:
    """Formato de fecha d/m/yyyy a esos rangos A1 (un pedido). Devuelve False si no se pudo (los valores ya están escritos como número de serie)."""
    if not rangos:
        return True
    try:
        if hasattr(ws, "batch_format"):
            ws.batch_format([{"range": r, "format": FORMATO_FECHA} for r in rangos])
        else:
            for r in rangos:
                ws.format(r, FORMATO_FECHA)
        return True
    except Exception:  # noqa: BLE001
        return False


def agregar_desde_a(ws, valores: list[list], value_input_option: str = "USER_ENTERED") -> int:
    """Agrega filas completas desde la columna A de la primera fila libre. Devuelve cuántas escribió."""
    return agregar_desde_a_fila(ws, valores, value_input_option)[1]


def agregar_desde_a_fila(ws, valores: list[list], value_input_option: str = "USER_ENTERED") -> tuple[int, int]:
    """Como `agregar_desde_a` pero devuelve (primera fila escrita, cuántas)."""
    if not valores:
        return 0, 0
    n = primera_fila_libre(ws)
    ancho = max(len(f) for f in valores)
    rango = f"{rowcol_to_a1(n, 1)}:{rowcol_to_a1(n + len(valores) - 1, ancho)}"
    exigir_desde_columna_a(rango)
    if getattr(ws, "row_count", None) is not None and n + len(valores) - 1 > ws.row_count:
        ws.add_rows(n + len(valores) - 1 - ws.row_count)
    ws.update(rango, valores, value_input_option=value_input_option)
    return n, len(valores)
