# Reestructuración de publicaciones ML (GROUP=IT / ARG=MT) — Fase 1, solo lectura

Nada de este paquete modifica, pausa ni elimina nada en ML ni en Ecom. Todo son GET (más el login de Ecom). Se corre desde `backend/`.

## Cómo correrlo (con las variables de ML del backend: `ML_TOKEN`, `ML_REFRESH_TOKEN`, `ML_APP_ID`, `ML_CLIENT_SECRET`, `ML_TOKEN_2`, `ML_REFRESH_TOKEN_2`)

```bash
python -m reestructura_ml cuentas                              # 0) GET /users/me con cada token: user_id, nickname y cuál es IT / MT
python -m reestructura_ml smoke --cuentas IT                 # 1) confirma la forma de cada endpoint con pocos datos
python -m reestructura_ml extraer                              # 2) baja todo a reestructura_ml_datos/crudo (reanudable: si se corta, se vuelve a correr igual)
python -m reestructura_ml ecom-catalogo                        # 3) costo USD + IVA por SKU, con el código del ERP (RENT_ECOM_EMAIL / RENT_ECOM_PASSWORD)
python -m reestructura_ml ecom-volcar                          #    (opcional) vuelca crudo /api/mt_listings de Ecom para ver dónde viene el SKU
python -m reestructura_ml analizar --ecom-inventario ecom_inventario.csv --ecom-vinculos ecom_vinculos.csv [--criterios-db]   # 4) planilla + CSV
python -m reestructura_ml demo --dir /tmp/demo                 # sin credenciales: todo contra una API simulada (datos inventados)
```

Contrato de los archivos de Ecom (costo en **USD**, IVA, cantidad de packs): ver el docstring de `ecom.py`. `--competencia` (opcional) lee un CSV `sku, vendedores, precio_min` exportado de la Base de Competencia ML.
Por defecto se bajan publicaciones `active, paused, under_review, inactive`; para incluir cerradas: `extraer --estados active paused under_review inactive closed`.

## Autorizar las cuentas con la app PROPIA de ML (`autorizar`)

La app de ML de este proceso es nueva y distinta de la del ERP: usa SUS variables (`REESTRUCTURA_ML_APP_ID`, `REESTRUCTURA_ML_CLIENT_SECRET`, y opcional `REESTRUCTURA_ML_REDIRECT_URI`); no lee `ML_APP_ID` / `ML_CLIENT_SECRET`.

```bash
python -m reestructura_ml autorizar --cuenta IT     # imprime la URL, pegás el code (o la URL de retorno), canjea, verifica con /users/me y guarda
python -m reestructura_ml autorizar --cuenta MT
python -m reestructura_ml cuentas                   # confirma el mapeo con los tokens guardados
```

- **redirect_uri a registrar en la app de ML:** `https://localhost/` (o la que pongas en `REESTRUCTURA_ML_REDIRECT_URI`): tiene que estar registrada IDÉNTICA. La página no necesita cargar: el `code` queda en la barra de direcciones. La app debe tener el permiso «offline access» para que ML entregue refresh token.
- Si iniciás sesión con la otra cuenta, avisa y NO guarda nada. Los tokens quedan en `tokens_ml.json` (600, `.gitignore`) y se renuevan con las variables propias; si las dos cuentas tienen token propio, las variables del ERP ni se tocan.

## Tokens de ML (persistidos) y cuentas

`ml_auth.py` guarda el refresh token rotado solo en `os.environ` (ML invalida el anterior al renovar). Dentro de `reestructura_ml`, `tokens.py` lo resuelve sin tocar `ml_auth.py` ni el resto del ERP:

- Los tokens renovados se guardan en **`tokens_ml.json`** (carpeta desde donde se corre, o `--tokens RUTA`, o `REESTRUCTURA_TOKENS_ML`), con permisos 600 y en `.gitignore`. Se escribe ANTES de usar el access token nuevo.
- En la corrida siguiente se lee **primero el archivo**; si la variable de entorno (`ML_REFRESH_TOKEN` / `ML_REFRESH_TOKEN_2`) cambió desde entonces (token nuevo generado a mano), gana la variable.
- `cuentas` y, antes de empezar, `smoke` / `extraer` muestran qué cuenta es cada token (por `GET /users/me`, cruzado con IT 115764017 / MT 34801784). **No se asume cuál es cuál**: `--cuentas IT MT` usa ese mapeo, y si ninguno coincide con una cuenta pedida el comando se detiene.
- Al terminar `cuentas`, `smoke` y `extraer` informan dónde quedó el token vigente de cada cuenta (ruta del archivo o variable de entorno). Nunca se imprimen tokens ni secrets.
- **Ojo**: si el backend del ERP (Railway) usa estos MISMOS refresh tokens, renovarlos desde acá invalida los del backend. Conviene tokens propios para este proceso.

## Margen neto por publicación (replica la cuenta del ERP)

No hay fórmulas propias: `margen.py` llama a `rentabilidad.motor_precios.precio_a_margen` (canal ML) y la planilla repite esa misma cuenta con fórmulas vivas
(un test las compara contra el motor). Reglas: `docs/business/CRITERIOS_MARGEN.md` y `RENTABILIDAD_FUNCIONAL.md.md`.

`venta sin IVA − costo (USD × TC) − comisión − cuotas − costo fijo − envío` (estos cuatro SIN IVA, ÷ 1,21) `− imp. cheque (1,2 % s/ precio con IVA) − IIBB (5 % s/ venta sin IVA) − costo por orden de Ecom`.

- **Costo e IVA**: catálogo de Ecom del ERP (`ecom-catalogo`; USD). El IVA solo acepta 21 % / 10,5 %; sin costo o sin IVA el margen queda en blanco con el motivo escrito (no se inventa).
- **TC**: BNA dólar billete venta, el mismo del motor (`extraer --pasos tc`, con su fecha); a mano: `analizar --tc 1500 --tc-fecha 2026-12-01`. Editable en «Parámetros», que recalcula todo.
- **Criterios de ML** (comisión, cuotas, costo fijo, IIBB, cheque, costo por orden): por defecto los valores iniciales del código; `--criterios-db` lee la página «Criterios de precio» guardada en el ERP.
- **Cuotas**: el plan sale de los tags de la publicación (`3x_campaign`, `cuota-simple-N`), como Ofertas ML. **Packs**: el costo se multiplica por `cantidad` si la vinculación de Ecom la informa.
- **Resúmenes**: ponderados por ventas (margen unitario × unidades vendidas en 365 días), no promedio simple.
- **Margen negativo** → decisión «corregir» (precio), nunca «eliminar». **Sectorización** → cuenta con mayor margen neto $ por categoría.
- Lo que el módulo no tiene (comisión por tipo/categoría, cuota «reducida», envío real por publicación, aporte de ML en campañas…) está listado al final de «Reportes».

## Qué hay que confirmar contra la API real (no se pudo probar sin credenciales)

1. **`GET /items/visits?ids=..&date_from=..&date_to=..`** (visitas por lote): forma de la respuesta y tope de ids/rango. `smoke` lo imprime; si difiere, se ajusta `Extractor._parsear_visitas` / el tamaño de lote.
2. **`GET /products/search?product_identifier=<GTIN>`** (¿existe producto de catálogo para ese GTIN?).
3. **Ecom**: el repo no documenta el esquema de inventario ni cómo viene el SKU en `/api/mt_listings`; por eso el cruce con Ecom lee CSV con contrato fijo.

## Aproximaciones a conocer

- **Velocidad "con stock activo"**: ML no entrega el historial de pausas/stock. Se aproxima con la fecha de inicio y, si hoy está pausada o sin stock, con su última modificación como fin de actividad.
- **Margen**: proyectado (precio publicado hoy × costo vigente × TC de hoy); ver sección «Margen neto» arriba.
- **Reputación** es por cuenta (no por categoría). **Posicionamiento** no se mide: se muestra la participación en ventas $ por cuenta.
- La **decisión** propuesta es un snapshot con los cortes de arranque; la **clase** en la planilla es una fórmula viva sobre «Parámetros».
