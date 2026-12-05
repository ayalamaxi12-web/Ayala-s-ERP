"""CLI (correr desde `backend/`):  python -m reestructura_ml <comando> --help

  autorizar    flujo OAuth de ML con la app propia (REESTRUCTURA_ML_APP_ID / _CLIENT_SECRET): `autorizar --cuenta IT|MT` guarda el refresh token en tokens_ml.json
  cuentas      GET /users/me con cada token: muestra user_id y nickname y cuál es IT / MT (smoke y extraer usan este mapeo)
  smoke        prueba cada endpoint de ML con pocos datos y muestra la forma de la respuesta (correr ANTES de extraer)
  extraer      baja a archivos publicaciones, ventas (24 m), visitas, categorías, catálogo y reputación; reanudable
  ecom-catalogo baja el catálogo de costos (USD) e IVA de Ecom con el código del ERP (la fuente de costo del margen)
  ecom-volcar  baja crudo `/api/mt_listings` de Ecom para descubrir dónde viene el SKU
  analizar     cruza, clasifica y escribe la planilla + CSV
  demo         corre todo contra una API de ML SIMULADA (datos inventados) para ver el resultado sin credenciales
"""
from __future__ import annotations

import argparse
import os
import sys

from .analizar import analizar, cargar_competencia, cargar_tc
from .ecom import cargar_costos, cargar_cantidades, cargar_inventario, cargar_vinculos, descargar_catalogo_ecom, volcar_listings
from .extraer import ESTADOS_DEFECTO, Almacen, Extractor, smoke
from .params import cargar_criterios_ml, cargar_params
from .tokens import GestorTokens, TokenError
from .salida import escribir


def _resumen(res: dict, salida: dict) -> None:
    r = res["reportes"]
    print(f"\nPublicaciones analizadas: {r['total']}")
    print(f"Sin match de SKU: {len(r['sin_match'])} | variantes sin resolver: {len(r['variantes_sin_resolver'])} | SKUs en ambas cuentas: {len(r['skus_en_ambas'])}")
    print(f"SKUs sin catálogo en ML: {len(r['skus_sin_catalogo'])} | no verificables (sin GTIN): {len(r['skus_no_verificables'])}")
    for c, cl in r["clases"].items():
        print(f"Clases {c}: " + ", ".join(f"{k} {v}" for k, v in cl.items()))
    print("Decisiones propuestas:", dict(r["decisiones"]))
    print(f"TC {res['tc']['tc']:,.2f} ({res['tc']['origen']}, {res['tc']['fecha']}) | margen calculado en {r['total'] - sum(r['margen_sin_calcular'].values())} de {r['total']} publicaciones | margen negativo: {len(r['margen_negativo'])}")
    print("Margen sin calcular por:", dict(r["margen_sin_calcular"]))
    if res["ds"]["fallos"]:
        print(f"ATENCIÓN: {len(res['ds']['fallos'])} lotes no se pudieron leer (ver crudo/fallos.jsonl): los datos pueden estar incompletos.")
    print("Archivos:", *salida.values(), sep="\n  ")


def _con_tokens(a, crudo: str) -> int:
    """Comandos que hablan con ML: mapeo de cuentas por /users/me, tokens rotados persistidos y, al terminar, dónde quedó el token de cada cuenta. Nunca imprime tokens."""
    g = GestorTokens(a.tokens)
    try:
        if a.cmd == "cuentas":
            print("\n".join(g.reporte_cuentas()))
        else:
            print("\n".join(g.reporte_cuentas()))   # el mapeo que se va a usar: se muestra antes de empezar
            faltan = [c for c in a.cuentas if c not in g.mapa]
            if faltan:
                raise TokenError(f"No se puede seguir: ningún token corresponde a {', '.join(faltan)}.")
            if a.cmd == "smoke":
                smoke(Extractor(Almacen(crudo), token_fn=g.token_de), a.cuentas[0])
            else:
                from datetime import date
                ext = Extractor(Almacen(crudo), token_fn=g.token_de, hoy=date.fromisoformat(a.hoy) if a.hoy else None, log=lambda t: print(g.sin_secretos(t)))
                fallos = ext.todo(a.cuentas, a.pasos, a.estados)
                print(f"Listo. Lotes con fallo: {fallos}" + (" (ver crudo/fallos.jsonl; volver a correr reintenta lo pendiente)" if fallos else ""))
        rc = 0
    except Exception as e:  # noqa: BLE001  — cualquier error se muestra sin secretos
        print(f"ERROR ({type(e).__name__}): {g.sin_secretos(str(e))}", file=sys.stderr)
        rc = 1
    print("\nTokens vigentes:\n  " + "\n  ".join(g.informe()))
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="reestructura_ml", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pa = sub.add_parser("autorizar")
    pa.add_argument("--cuenta", required=True, choices=["IT", "MT"])
    pa.add_argument("--tokens", help="archivo donde se guardan los tokens (por defecto ./tokens_ml.json o REESTRUCTURA_TOKENS_ML)")
    for n in ("cuentas", "smoke", "extraer", "analizar", "demo", "ecom-volcar", "ecom-catalogo"):
        p = sub.add_parser(n)
        p.add_argument("--dir", default="reestructura_ml_datos", help="carpeta de trabajo (crudo/ y salida/)")
        if n in ("cuentas", "smoke", "extraer"):
            p.add_argument("--tokens", help="archivo donde se guardan los tokens renovados (por defecto ./tokens_ml.json o REESTRUCTURA_TOKENS_ML)")
        if n in ("smoke", "extraer"):
            p.add_argument("--cuentas", nargs="+", default=["IT", "MT"], choices=["IT", "MT"])
        if n == "extraer":
            p.add_argument("--pasos", nargs="+", choices=["items", "ventas", "visitas", "categorias", "catalogo", "reputacion", "tc"])
            p.add_argument("--estados", nargs="+", default=list(ESTADOS_DEFECTO), help="estados de publicación a bajar (agregar `closed` para incluir cerradas)")
            p.add_argument("--hoy", help="fecha de corte AAAA-MM-DD (por defecto hoy; queda fijada en la primera corrida)")
        if n == "analizar":
            p.add_argument("--ecom-inventario"), p.add_argument("--ecom-vinculos"), p.add_argument("--competencia"), p.add_argument("--params")
            p.add_argument("--ecom-catalogo", help="JSON de `ecom-catalogo` (por defecto crudo/ecom_catalogo.json si existe)")
            p.add_argument("--tc", type=float, help="TC a usar en lugar del consultado por `extraer`"), p.add_argument("--tc-fecha", help="fecha de referencia de ese TC")
            p.add_argument("--criterios-db", action="store_true", help="leer los criterios de ML de la página «Criterios de precio» guardada en la base del ERP (RENT_DATABASE_URL)")
    a = ap.parse_args(argv)
    if a.cmd == "autorizar":
        from .autorizar import autorizar
        return autorizar(a.cuenta, GestorTokens(a.tokens))
    crudo, salida = os.path.join(a.dir, "crudo"), os.path.join(a.dir, "salida")
    if a.cmd in ("cuentas", "smoke", "extraer"):
        return _con_tokens(a, crudo)
    elif a.cmd == "ecom-volcar":
        print(volcar_listings(os.path.join(crudo, "ecom_listings_crudo.jsonl")), "filas")
    elif a.cmd == "ecom-catalogo":
        os.makedirs(crudo, exist_ok=True)
        print(descargar_catalogo_ecom(os.path.join(crudo, "ecom_catalogo.json")), "SKUs en el catálogo de Ecom")
    elif a.cmd == "analizar":
        alm = Almacen(crudo)
        origen = cargar_criterios_ml(a.criterios_db)
        inv = cargar_inventario(a.ecom_inventario)
        cat_json = a.ecom_catalogo or (alm.ruta("ecom_catalogo.json") if alm.existe("ecom_catalogo.json") else None)
        res = analizar(alm, inv, cargar_vinculos(a.ecom_vinculos), cargar_params(a.params), cargar_competencia(a.competencia), cargar_costos(cat_json, inv),
                       cargar_cantidades(a.ecom_vinculos), cargar_tc(alm, a.tc, a.tc_fecha), origen)
        _resumen(res, escribir(res, salida))
    elif a.cmd == "demo":
        from .demo import HOY, MLSimulado
        import csv
        sim = MLSimulado()
        alm = Almacen(crudo)
        from datetime import datetime
        Extractor(alm, get_fn=sim, token_fn=lambda c: "x", hoy=HOY, tc_fn=lambda: {"tc": 1500, "source": "simulado", "fecha": datetime(2026, 12, 1, 9, 0)}).todo()
        for nombre, filas in (("ecom_inventario.csv", sim.ecom_inventario), ("ecom_vinculos.csv", sim.ecom_vinculos)):
            with open(os.path.join(a.dir, nombre), "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(filas[0]))
                w.writeheader()
                w.writerows(filas)
        inv = cargar_inventario(os.path.join(a.dir, "ecom_inventario.csv"))
        vinc_csv = os.path.join(a.dir, "ecom_vinculos.csv")
        res = analizar(alm, inv, cargar_vinculos(vinc_csv), cargar_params(), None, cargar_costos(None, inv), cargar_cantidades(vinc_csv), cargar_tc(alm), cargar_criterios_ml(False))
        _resumen(res, escribir(res, salida))
    return 0


if __name__ == "__main__":
    sys.exit(main())
