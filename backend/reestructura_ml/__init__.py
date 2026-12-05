"""Reestructuración de publicaciones de Mercado Libre (GROUP=IT / ARG=MT) — FASE 1, SOLO LECTURA.

Nada de este paquete escribe en Mercado Libre ni en Ecom: solo hace GET (más el login de Ecom, que no modifica datos).
Etapas: `extraer` (a archivos, reanudable) -> `analizar` (cruce SKU, clasificación, catálogo, sectorización) -> planilla.
Uso: ver `python -m reestructura_ml --help` (se corre desde `backend/`).
"""
