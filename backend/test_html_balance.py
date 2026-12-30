"""docs/index.html: las tarjetas de Ventas & Rentabilidad (rq, ces, ccc) tienen que cerrarse antes de la siguiente; si no, el navegador anida toda la pantalla dentro del cuerpo colapsado de una tarjeta."""
from html.parser import HTMLParser
from pathlib import Path

INDEX = Path(__file__).resolve().parent.parent / "docs" / "index.html"
TARJETAS = ("rq-sec", "ces-sec", "ccc-sec", "cef-sec", "civ-sec", "dn-sec", "ley-sec", "cie-sec", "cfv-sec", "dfv-sec", "cfq-sec", "fec-sec", "can-sec", "syn-sec", "fvp-sec", "c0u-sec", "eli-sec", "epe-sec")
SIGUIENTES = ("dash-filters-bar", "page-dashboard")


class _P(HTMLParser):
    def __init__(self):
        super().__init__()
        self.pila: list[tuple[str, str | None]] = []
        self.prof_en: dict[str, list[tuple[str, str | None]]] = {}
        self.errores: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id") in TARJETAS + SIGUIENTES:
            self.prof_en[a["id"]] = list(self.pila)
        if tag in ("div", "details"):
            self.pila.append((tag, a.get("id")))

    def handle_endtag(self, tag):
        if tag not in ("div", "details"):
            return
        if not self.pila or self.pila[-1][0] != tag:
            self.errores.append(f"</{tag}> no coincide con {self.pila[-1] if self.pila else 'nada abierto'} (línea {self.getpos()[0]})")
            return
        self.pila.pop()


def _parsear() -> _P:
    p = _P()
    p.feed(INDEX.read_text(encoding="utf-8"))
    return p


def test_tarjetas_de_ventas_y_rentabilidad_estan_cerradas_y_no_anidadas():
    p = _parsear()
    for i in TARJETAS + SIGUIENTES:
        assert i in p.prof_en, f"falta #{i} en docs/index.html"
    base = p.prof_en["rq-sec"]
    for i in TARJETAS + SIGUIENTES:
        assert p.prof_en[i] == base, f"#{i} quedó anidado dentro de {[x for x in p.prof_en[i][len(base):]]}: falta cerrar una tarjeta anterior (</div></details>)"
    assert not any(t == "details" for t, _ in p.prof_en["page-dashboard"]), "page-dashboard quedó dentro de un <details>"


def test_no_hay_cierres_de_div_o_details_que_no_coincidan():
    """Ningún </div> ni </details> cierra otra cosa. (El `<div class="app-body">` que abre la pantalla queda abierto hasta </body>: el navegador lo cierra solo y es anterior a las tarjetas, por eso no se exige pila vacía.)"""
    p = _parsear()
    assert p.errores == [], p.errores[:5]
    assert all(t == "div" and i is None for t, i in p.pila), f"quedó abierto un <details> o un elemento con id: {p.pila[:5]}"
