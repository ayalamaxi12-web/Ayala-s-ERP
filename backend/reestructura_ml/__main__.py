"""CLI (correr desde `backend/`):  python -m reestructura_ml <comando> --help

  smoke        prueba cada endpoint de ML con pocos datos y muestra la forma de la respuesta (correr ANTES de extraer)
  extraer      baja a archivos publicaciones, ventas (24 m), visitas, categorías, catálogo y reputación; reanudable
  ecom-volcar  baja crudo `/api/mt_listings` de Ecom para descubrir dónde viene el SKU
  analizar     cruza, clasifica y escribe la planilla + CSV
  demo         corre todo contra una API de ML SIMULADA (datos inventados) para ver el resultado sin credenciales
"""
from __future__ import annotations

import argparse
import os
import sys

from .analizar import analizar, cargar_competencia
from .ecom import cargar_inventario, cargar_vinculos, volcar_listings
from .extraer import ESTADOS_DEFECTO, Almacen, Extractor, smoke
from .params import cargar_params
from .salida import escribir


def _resumen(res: dict, salida: dict) -> None:
    r = res["reportes"]
    print(f"\nPublicaciones analizadas: {r['total']}")
    print(f"Sin match de SKU: {len(r['sin_match'])} | variantes sin resolver: {len(r['variantes_sin_resolver'])} | SKUs en ambas cuentas: {len(r['skus_en_ambas'])}")
    print(f"SKUs sin catálogo en ML: {len(r['skus_sin_catalogo'])} | no verificables (sin GTIN): {len(r['skus_no_verificables'])}")
    for c, cl in r["clases"].items():
        print(f"Clases {c}: " + ", ".join(f"{k} {v}" for k, v in cl.items()))
    print("Decisiones propuestas:", dict(r["decisiones"]))
    if res["ds"]["fallos"]:
        print(f"ATENCIÓN: {len(res['ds']['fallos'])} lotes no se pudieron leer (ver crudo/fallos.jsonl): los datos pueden estar incompletos.")
    print("Archivos:", *salida.values(), sep="\n  ")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="reestructura_ml", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("smoke", "extraer", "analizar", "demo", "ecom-volcar"):
        p = sub.add_parser(n)
        p.add_argument("--dir", default="reestructura_ml_datos", help="carpeta de trabajo (crudo/ y salida/)")
        if n in ("smoke", "extraer"):
            p.add_argument("--cuentas", nargs="+", default=["IT", "MT"], choices=["IT", "MT"])
        if n == "extraer":
            p.add_argument("--pasos", nargs="+", choices=["items", "ventas", "visitas", "categorias", "catalogo", "reputacion"])
            p.add_argument("--estados", nargs="+", default=list(ESTADOS_DEFECTO), help="estados de publicación a bajar (agregar `closed` para incluir cerradas)")
            p.add_argument("--hoy", help="fecha de corte AAAA-MM-DD (por defecto hoy; queda fijada en la primera corrida)")
        if n == "analizar":
            p.add_argument("--ecom-inventario"), p.add_argument("--ecom-vinculos"), p.add_argument("--competencia"), p.add_argument("--params")
    a = ap.parse_args(argv)
    crudo, salida = os.path.join(a.dir, "crudo"), os.path.join(a.dir, "salida")
    if a.cmd == "smoke":
        smoke(Extractor(Almacen(crudo)), a.cuentas[0])
    elif a.cmd == "extraer":
        from datetime import date
        ext = Extractor(Almacen(crudo), hoy=date.fromisoformat(a.hoy) if a.hoy else None)
        fallos = ext.todo(a.cuentas, a.pasos, a.estados)
        print(f"Listo. Lotes con fallo: {fallos}" + (" (ver crudo/fallos.jsonl; volver a correr reintenta lo pendiente)" if fallos else ""))
    elif a.cmd == "ecom-volcar":
        print(volcar_listings(os.path.join(crudo, "ecom_listings_crudo.jsonl")), "filas")
    elif a.cmd == "analizar":
        res = analizar(Almacen(crudo), cargar_inventario(a.ecom_inventario), cargar_vinculos(a.ecom_vinculos), cargar_params(a.params), cargar_competencia(a.competencia))
        _resumen(res, escribir(res, salida))
    elif a.cmd == "demo":
        from .demo import HOY, MLSimulado
        import csv
        sim = MLSimulado()
        alm = Almacen(crudo)
        Extractor(alm, get_fn=sim, token_fn=lambda c: "x", hoy=HOY).todo()
        for nombre, filas in (("ecom_inventario.csv", sim.ecom_inventario), ("ecom_vinculos.csv", sim.ecom_vinculos)):
            with open(os.path.join(a.dir, nombre), "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(filas[0]))
                w.writeheader()
                w.writerows(filas)
        res = analizar(alm, cargar_inventario(os.path.join(a.dir, "ecom_inventario.csv")), cargar_vinculos(os.path.join(a.dir, "ecom_vinculos.csv")))
        _resumen(res, escribir(res, salida))
    return 0


if __name__ == "__main__":
    sys.exit(main())
