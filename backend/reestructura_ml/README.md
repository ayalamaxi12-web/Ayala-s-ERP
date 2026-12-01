# Reestructuración de publicaciones ML (GROUP=IT / ARG=MT) — Fase 1, solo lectura

Nada de este paquete modifica, pausa ni elimina nada en ML ni en Ecom. Todo son GET (más el login de Ecom). Se corre desde `backend/`.

## Cómo correrlo (con las variables de ML del backend: `ML_TOKEN`, `ML_REFRESH_TOKEN`, `ML_APP_ID`, `ML_CLIENT_SECRET`, `ML_TOKEN_2`, `ML_REFRESH_TOKEN_2`)

```bash
python -m reestructura_ml smoke --cuentas IT                 # 1) confirma la forma de cada endpoint con pocos datos
python -m reestructura_ml extraer                              # 2) baja todo a reestructura_ml_datos/crudo (reanudable: si se corta, se vuelve a correr igual)
python -m reestructura_ml ecom-volcar                          # 3) (opcional) vuelca crudo /api/mt_listings de Ecom para ver dónde viene el SKU
python -m reestructura_ml analizar --ecom-inventario ecom_inventario.csv --ecom-vinculos ecom_vinculos.csv   # 4) planilla + CSV en reestructura_ml_datos/salida
python -m reestructura_ml demo --dir /tmp/demo                 # sin credenciales: todo contra una API simulada (datos inventados)
```

Contrato de los archivos de Ecom: ver el docstring de `ecom.py`. `--competencia` (opcional) lee un CSV `sku, vendedores, precio_min` exportado de la Base de Competencia ML.
Por defecto se bajan publicaciones `active, paused, under_review, inactive`; para incluir cerradas: `extraer --estados active paused under_review inactive closed`.

## Qué hay que confirmar contra la API real (no se pudo probar sin credenciales)

1. **`GET /items/visits?ids=..&date_from=..&date_to=..`** (visitas por lote): forma de la respuesta y tope de ids/rango. `smoke` lo imprime; si difiere, se ajusta `Extractor._parsear_visitas` / el tamaño de lote.
2. **`GET /products/search?product_identifier=<GTIN>`** (¿existe producto de catálogo para ese GTIN?).
3. **Ecom**: el repo no documenta el esquema de inventario ni cómo viene el SKU en `/api/mt_listings`; por eso el cruce con Ecom lee CSV con contrato fijo.

## Aproximaciones a conocer

- **Velocidad "con stock activo"**: ML no entrega el historial de pausas/stock. Se aproxima con la fecha de inicio y, si hoy está pausada o sin stock, con su última modificación como fin de actividad.
- **Margen**: (precio sin IVA − costo Ecom) ÷ precio sin IVA, antes de comisión y envío (editable en «Parámetros»).
- **Reputación** es por cuenta (no por categoría). **Posicionamiento** no se mide: se muestra la participación en ventas $ por cuenta.
- La **decisión** propuesta es un snapshot con los cortes de arranque; la **clase** en la planilla es una fórmula viva sobre «Parámetros».
