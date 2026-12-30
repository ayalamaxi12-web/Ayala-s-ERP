# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Ayala's ERP — an internal operations tool for Global Electronics covering sales dashboards, price
verification across sales channels (MercadoLibre, Ecom, Web/WooCommerce, Fravega), competitor
price tracking, and MercadoLibre offer management. There is no build system, package manager, or
test suite — the whole app is two files:

- `docs/index.html` — the entire frontend. A single static HTML file (~4500 lines: CSS, then one
  `<script>` block) with no framework, no bundler, no npm. It calls the Google Sheets API directly
  from the browser and calls the Python backend for anything requiring a secret (ML tokens, Ecom
  session cookies, Fravega API keys) or server-side scraping.
- `backend/main.py` — a FastAPI app that proxies/authenticates to MercadoLibre, Ecom
  (app.ecomexperts.com), Fravega, and does scraping/spreadsheet jobs. One file, no sub-modules.

## Running it

Backend (from `backend/`):
```
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```
Requires a `credentials.json` Google service account file in `backend/` (or a `GOOGLE_CREDENTIALS_JSON`
env var containing the same JSON) for Sheets/Drive access, plus `ML_TOKEN`, `ML_REFRESH_TOKEN`,
`ML_APP_ID`, `ML_CLIENT_SECRET`, `ML_TOKEN_2`, `ML_REFRESH_TOKEN_2` for MercadoLibre.

Frontend: `docs/index.html` is opened directly / served as a static file (it's a GitHub Pages site
at the repo's `docs/` folder). It has no dependency install step. On first load it needs a backend
URL entered in the "Configuración" page (saved to `localStorage` as `erp_backend_url`) and a Google
Sheets API key (`localStorage` `sheetsKey`) to pull data.

Deploy: the backend deploys to Railway via `backend/Dockerfile` + `backend/railway.json`
(`uvicorn main:app --host 0.0.0.0 --port ${PORT}`). The frontend deploys as GitHub Pages from
`docs/`. There are no CI checks, linters, or tests in this repo — verify changes by exercising the
page/endpoints manually.

## Architecture

### Backend (`backend/main.py`)

A single FastAPI app, organized into clearly delimited sections (look for the `# ══...` banner
comments) rather than routers/modules:

- **ML token** (`/ml/token`, `backend/ml_auth.py`) — refreshes and caches MercadoLibre OAuth tokens for two seller
  accounts ("IT" and "MT"). ML rotates the refresh token on every renewal, so the live pair is stored in Postgres
  (`ml_token_cuenta`, one row per account, shared by backend and cron; row locked with `SELECT … FOR UPDATE` while renewing).
  `ML_REFRESH_TOKEN[_2]` only seed the row. Re-authorize an account via `GET /ml/auth/login` + `POST /ml/exchange`
  (stores the pair, returns no tokens); `GET /ml/auth/estado` shows status without secrets.
- **ML proxy** (`/ml-proxy*`) — generic passthrough to `api.mercadolibre.com` so the frontend never
  holds API secrets directly; accepts a caller-supplied token via the `x-vk-token` header, falling
  back to the server's own token. Includes a paginated "fetch all active listing ids for a seller"
  endpoint that has to page through MercadoLibre's `items/search` in three sort orders to work
  around its result-window limits.
- **ML auth** (`/ml/exchange`) — OAuth code exchange, redirect URI is hardcoded to the GitHub Pages
  URL.
- **ML tracker** (`/ml/tracker/run` + status polling) — background job that reads competitor
  MercadoLibre links from the "ML Competencia" tab of a fixed Google Sheet (`SPREADSHEET_ID`),
  scrapes each item/product via the ML API, and writes price/discount/installments back into the
  sheet.
- **ML vendedor** (`/ml/vendedor/run` + status polling) — background job using Selenium
  (headless Chrome via `webdriver-manager`) to scrape a competitor's full MercadoLibre storefront
  (title/price/discount/installments per listing), paginating through search results, and writes
  each vendor's catalog into its own `V - <nombre>` sheet tab.
- **Job status** — all background jobs (`tracker_job`, `vendedor_job`, `refresh_job`) share one
  `job_status` in-memory dict keyed by job id; there's no persistence, so job history is lost on
  restart. `/jobs` and `/jobs/{id}/log` expose it generically.
- **Ecom proxy** (`/ecom/*`) — logs into app.ecomexperts.com (`ecom_login`, extracts the `CAKEPHP`
  session cookie) and updates per-channel prices there. Price updates are the trickiest part: Ecom
  has no clean price-update API, so `ecom_update_price` fetches an HTML fragment
  (`prices_index`), scrapes hidden form field names/values out of it with regex
  (`ecom_parse_variants`) to recover each price-list row's ids, then re-POSTs the changed field as
  a form-encoded save. `name_map` normalizes loose price-list names ("web", "ml", "lista 1"...)
  to Ecom's exact list names.
- **Competidores refresh** (`/competidores/refresh`) — background job that reads every `V - *`
  vendor sheet tab (populated by the vendedor scraper), re-fetches current MercadoLibre prices for
  every MLA found, and appends a dated snapshot to a `Historial Competidores` tab, capped at
  `MAX_HISTORY_DATES` (10) distinct dates (oldest date's rows get pruned).
- **Tipo de cambio** (`/tc/bna`) — scrapes the Banco Nación page for the USD sell rate, regex-parsed
  out of the rendered HTML table, cached for 1 hour.

Google Sheets access always goes through `get_gs()`, which prefers `GOOGLE_CREDENTIALS_JSON` (env,
for Railway) over a local `credentials.json` file (for local dev).

### Frontend (`docs/index.html`)

Single-page app, no routing library: `goPage(pageName, el)` toggles `.page` divs
(`id="page-<name>"`) and sidebar items, and lazily loads each page's data the first time it's
visited (flags like `dashLoaded`/`histLoaded`/`cobrLoaded`/`brLoaded` prevent reloading). All
mutable app state lives in one global `S` object (tokens, connected-sheet configs, loaded rows,
pagination/sort state, tolerance thresholds) plus a handful of page-specific globals
(`allSalesData`, `COMP`, `intelHistory`, `ofertasData`, etc.). Persistence is `localStorage` only —
`saveStor()`/`loadStor()` round-trip most of `S`, and several features (Fravega creds, backend URL,
per-feature caches) use their own dedicated `localStorage` keys.

Data sources, none of which require the backend for *reading*:
- **Google Sheets, read via the public Sheets REST API** (`https://sheets.googleapis.com/v4/...`)
  called directly from the browser with an API key (`S.sheetsKey` or the fallback `API_KEY`
  constant). Each feature area has its own hardcoded spreadsheet id/tab/gid constants near the top
  of the script (`CATS_ID`, `TACTICA_ID`, `DASH_SHEET_ID`, `COMP_SHEET_ID`, `OFERTAS_ID`,
  `FRAVE_PUB_ID`, `WEB_WOO_ID`, `WEB_ECOM_ID`, etc.) — there is no config UI for most of these,
  they're baked into the code, so changing which sheet a feature reads means editing the constant.
  The "PM" sheets (`pm1..pm4`, one per price-manager person) are the exception: those ids/tabs are
  user-configurable in the Configuración page and stored in `S.sheets`.
- **CSV upload** for Ecom/Fravega exports, parsed client-side (`parseCSV`/`splitLine`, handles
  both `,` and `;` delimiters and quoted fields) via drag-and-drop or file input (`setupDZ`).
- **The FastAPI backend** for anything needing a secret or server execution: ML token exchange/
  proxying, Ecom login + price writes, Fravega API calls, competitor scraping jobs, BNA exchange
  rate. `getBackendUrl()` reads the URL the user configured; nearly every backend call fails
  silently into a toast if it's unset or unreachable.

Cross-cutting concepts used across most "verify X" pages (Ecom, ML, Táctica, Web, Fravega):
- **PM (price manager) data** — the source-of-truth prices per SKU, loaded from the pm1-4 sheets
  into `S.pmData[sku]`. Each "Verificar X" page compares what's live on that channel against the
  matching PM price and flags mismatches beyond `S.tolGreen`/`S.tolYellow` tolerance percentages.
- **RULES** — a fixed list of MercadoLibre "pricing rule" names → multiplier (e.g. installment
  markups, kit/pack discounts). `getRulePct()` + `calcExp()` derive the *expected* ML price from a
  PM base price, a rule, and a combo quantity, adding `S.shippingCost` once price crosses
  `S.shippingThreshold`.
- **Categories** — a separate sheet (`CATS_ID`, tab `GRAL CATEGORIAS`) mapping SKU → categoria/
  subcategoria/PM owner, loaded into `S.catData` and looked up via `catRec()`/`getCat()` (SKUs are
  normalized and a `pv-` prefix is stripped as a fallback lookup).
- **SKU normalization** (`normSku`) strips whitespace/zero-width characters and lowercases — used
  as the join key between PM data, category data, and each channel's rows, so most bugs in "why
  didn't this SKU match" trace back to normalization or a missing `normSku()` call somewhere in the
  chain.

Sidebar pages, grouped by what they do:
- **Ventas & Rentabilidad / Histórico / Cobranzas / Brasil** — sales dashboards built from the
  `DASH_SHEET_ID` sheet (multiple monthly tabs listed in `DASH_SHEETS`), with client-side filtering
  (date range, canal, categoria, PM, SKU) and Chart.js visualizations.
- **Herramientas del Sheet de ventas (tarjetas en Ventas & Rentabilidad; todas con Simular → Aplicar → Reanudar/Frenar, valor anterior guardado, y exclusión mutua entre las que escriben el Sheet; orden y qué no corre junto en `docs/operations/PANTALLAS_TAREAS_PESADAS.md`):**
  - #257 Devoluciones de Frávega: Simular/Aplicar con motivo «Devolución Frávega».
  - #258 Frávega sin liquidación: se estima con el promedio ponderado real (28,7 %), no con 25,6 % fijo.
  - #260 Frávega desde el minuto 0: tabla de planes por SKU (`/fravega-planes`), última liquidada del SKU, fuente por fila en «Criterio de cargos» y sincronización del Sheet (`/fravega-sync-sheet`).
  - #261 Cierre: paso aparte «Cancelada (cierre)» en EstadoPago (`/cierre-erp-sheet/canceladas/*`).
  - #262 Verificar Táctica: un 0 cargado en el Sheet del PM es un valor real.
  - #263 Flex: «ya en 0 en el ERP» también mira el Sheet (pendientes solo-Sheet) y lista candidatas fuera del censo.
  - #264 Fechas del Sheet: el ERP escribe fecha real (número de serie + formato) y Simular/Aplicar convierte las de texto (`/fechas-sheet/*`).
  - #265 Costo 0: unidades leídas de Ecom (solo lectura), guardadas al aplicar; carritos por línea.
  - #266 Flex: Aplicar también con filas pendientes solo en el Sheet; tablas por cuenta y mes de pendientes y fuera del censo.
  - #267 Cinco tarjetas nuevas (fechas, canceladas, sincronización y planes de Frávega, costo 0 con unidades; funciones `pt*`/`fvp*`).
  - #268 Censo de envíos: reintenta las «sin Id Pago MP», `?solo_escalera=true`, escalera por mes; Flex dice por qué cada venta quedó fuera del censo.
  - #270 Órdenes eliminadas en Ecom (`/eliminadas-ecom/*`, tarjeta `eli-sec`) y costo manual por orden en Costo 0 (`costo_manual_orden`).
  - #271 Censo desde el ERP (`?desde_erp=true`, envío de ML vía Ecom), Flex solo-ERP si el Sheet ya está en 0, `POST /ml-costo-envio/censo/confirmar-ecom` para MERCADOECOMSA.
- **Verificar Ecom / Táctica / ML** — the price-reconciliation pages described above (Ecom's
  comparison table has Web and Fravega price-list columns built in — those are not separate pages);
  each has its own `render*()` function, its own sort/pagination state on `S`, and (for Ecom/ML)
  inline "fix" actions that write the corrected price back to the channel via the backend.
- **Rentabilidad Táctica** — margin/profitability calculator for the "Táctica" sales channel.
- **Cierres** (`page-cierres`, `cz*` en `docs/index.html`) — TODAS las herramientas de cierre del Sheet en una sola sección: lista ordenada de pasos plegados (Agregar/Rechequear, costo 0, acreditación MP, Flex y censo, IVA de cargos, Frávega, eliminadas y estado de pago de Ecom, cierre, canceladas, fechas, consultas), cada uno con estado (pendiente / simulado / aplicado con fecha y hora, en `localStorage` `erp_cierres_estado`), «Simular» y «Aplicar» a la vista y lo demás en «Avanzado»; resultados bajo «Ver detalle»; cola de Aplicar (de a uno, espera los 409, reanuda los cortes por 429; aprieta los botones de cada tarjeta) y aviso de la tarea pesada en curso. Solo interfaz: `czMontar()` MUEVE al cargar las tarjetas existentes (con sus ids; las funciones `pt*`, `cie*`, `eli*`… no cambian) y observa los `fetch` que ya hacían; ningún cálculo ni endpoint cambió. Una tarjeta de cierre nueva se agrega a `CZ_PASOS`.
- **Ofertas ML** — bulk-manages MercadoLibre seller campaign offers/promotions across both seller
  accounts (IT/MT). The list is a compact table (25 per page) with a predictive search combobox; the six summary numbers are buttons that filter it and the active filters are removable chips (presentation/filtering only: margin and PM-expected maths unchanged).
  Además trae «Cargar un lote de ofertas por Excel» (un Excel por cuenta: SKU, MLA, tachado, final; `backend/ml_ofertas_excel.py`, `/ml-ofertas/excel/*`): analiza en solo lectura (bloqueos «no se puede» y avisos; el margen solo avisa), lista las campañas propias con cuántos MLA pueden participar y aplica en la elegida con tachado y final exactos (`activar_en_campana_tradicional(..., tachado_exacto=)`); las que no entran quedan pendientes para otra campaña.
- **Campañas ML** — sube el Excel de la Central de Promociones. En campañas donde ML propone el precio («Sumate al Cyber»: ACTION «Aplicar propuesta», `CP.modo==='propuestas'`) la pantalla se parece a Precios y ofertas ML: sin margen objetivo ni cuota a elegir, una fila por propuesta con su margen real (contado y cuotas) y rentabilidad $, filtros por PM / categoría / ticket / participación, casilla «Participa» por fila y en lote, precio final editable y «⬇ Excel para subir a ML» (`POST /campanas-ml/exportar-corregido`, `campanas_ml_xlsx.aplicar_decisiones`: edita solo `FINAL_PRICE` y `ACTION` de las filas que cambian, el resto del archivo queda igual). No escribe en ML. Además «▶ Participar en ML» suma las publicaciones marcadas a la campaña del evento por la API (`backend/ml_campanas_participar.py`, `/campanas-ml/ml/*`): «🔎 Verificar con ML» (solo lectura) lee el tipo real de la campaña, la prueba con UNA publicación se verifica en ML y recién después se manda el resto; sin subir otro Excel.
- **Full ML** — conciliación de stock, simulador de reposición y «Candidatos a Full» (`backend/ml_full_candidatos.py`, `/ml-full/candidatos/*`, solo lectura): publicaciones activas con stock propio que NO son `fulfillment` y vendieron ≥ N unidades en D días, por cuenta.
- **Consultas C/D (solo lectura, solo admin, sin X-ERP-Key)** — `backend/ml_consulta.py`: `GET /ml-consulta/publicacion?mla=` (precios por escala `GET /items/{id}/prices`, datos y cotización de envío de una MLA propia) y `GET /ml-consulta/envio-real` (tabla de costo de envío real por SKU y tramo de unidades 1/2-5/6-11/12+, solo ML sin Full y de un SKU, mínimo 5 órdenes, mediana y p25-p75, outliers por Tukey, ventanas 90 y 180 días). No cambia ningún cálculo del motor.
  Pantalla **Consulta ML** (solo admin, `cml*` en `docs/index.html`): pide una MLA y muestra escalas, tipo de envío y cotización, cada dato rotulado CONFIRMADO/SUPUESTO (`rotular_publicacion`), y corre la tabla de envío real (90 y 180 días, tramos en unidades base con el vínculo de Ecom, `GET /ml-consulta/envio-real[.xlsx]`, descarga en Excel). Sin tokens ni X-ERP-Key; solo GET.
- **Reestructura ML** (etapa 1) — módulo `reestructura-ml` (paquete `backend/reestructura_ml/`, rutas `/reestructura-ml/*`): extracción SOLO LECTURA de las publicaciones de IT/MT guardada en la base (`rml_*`), en segundo plano, reanudable (latido + dueño; vigilante al arrancar; «Reanudar» solo admin) y con ritmo limitado. Usa los tokens de `ml_auth` y el catálogo de Ecom del ERP. Análisis y pantalla completa: etapas 2 y 3. Tras una corrida, el panel cuenta por cuenta qué quedó sin datos (`pendientes.py`: ítems, visitas, ventanas de ventas; fallos resueltos/definitivos/pendientes, corridas viejas aparte) y «Reintentar fallos» (solo admin, `POST /reestructura-ml/extraccion/reintentar-fallos`, anda con la corrida «Completa») vuelve a pedir solo lo pendiente sin `attributes`. El análisis marca `datos_incompletos` y manda a «revisar»: nunca «eliminar» ni 0 por dato faltante. **Etapa 2** (`analisis_db.py`, `/reestructura-ml/analisis*`): corre el análisis existente sobre la corrida guardada (cruce con Ecom por `seller_custom_field` + catálogo de costos/IVA del ERP, clases, margen con el motor, sectorización ARG/GROUP, estructura final), guarda `analisis_resumen/filas` en la base, lo muestra en el panel y baja la planilla con fórmulas vivas; solo lectura. El catálogo de Ecom no trae atributos de variantes ni vínculos MLA↔SKU: lo no cruzable queda «sin match»/«variante sin resolver» → revisar. La etapa de extracción `vinculos` (una consulta a Ecom por publicación, reanudable, solo lectura) guarda la vinculación MLA→SKU/variantes/cantidad de pack con la misma fuente del módulo Full (`factor_pack` + `_resolver_vinculacion`); el análisis la usa para cruzar cuando `seller_custom_field` no alcanza y para costear el pack/kit con su cantidad real (no toca la clasificación).
- **Precio mayorista (en «Jugar mi precio»)** — simulación sin escritura: selector «Unid.» con «Otro / manual» y sección «Precio mayorista» (`acMayoristaCalcular`/`acMayoristaHtml`): por escala (packs × precio por pack) precio por unidad base, unidades base totales, descuento vs 1 unidad, margen y ganancia por unidad y de la orden, comparación con el PM por unidad, piso (margen 0) y precio para el margen objetivo. El envío sale del motor actual y se rotula «est.»; no cambia ningún cálculo.
- **Análisis de Competencia** — la pantalla de competencia vigente: Por SKU (con Histórico y Jugar mi precio), Por categoría y Eventos (lista, umbral de «baja fuerte»
  configurable y CSV), sobre `GET /competencia/analisis`. Filtro de vendedores: el buscador es predictivo (SKU + todos los vendedores que coinciden, sin mayúsculas ni tildes), los elegidos son chips y «Ver todos los vendedores» abre la lista completa; solo filtra en pantalla. Reemplaza a **Intel. Competitiva** (jubilada: su link viejo lleva a la vista Eventos; no existe más en el código).
- **SKUs & Referencias** — jubilada (era de solo lectura; Maca carga las referencias en su planilla y el scraper las sincroniza). Su link viejo abre Análisis de Competencia. **Entidades, Referencias y Mix siguen vigentes** (comparten el cargador `intelCargarEntidades` / `intelCargarReferencias`).
- **Competidores ML** — **retirado** (28/10): su link viejo abre Análisis de Competencia. El envío de precio a Ecom vive en «Jugar mi precio» («Enviar a Ecom», `POST /competencia/enviar-precio-ecom`, escritura apagada por defecto). `POST /competidores/refresh` sigue en el backend sin caller (ver `docs/business/COMPETENCIA_JUBILACION_AUDITORIA.md`).
- **Fuera del menú (28/10):** Precios & Márgenes, Verificar ML, Entidades, Referencias, Mix y ML Tools. Sus links viejos redirigen (`MENU_RETIRADOS` en `goPage`: Motor, Precios y ofertas ML, Análisis de Competencia o Configuración); el código de las páginas sigue en `docs/index.html` hasta la limpieza final. El backend no cambió (la sincronización de las planillas PM la hace `scripts/ecom_diario.py`).
- **Configuración / Reglas de Precio** — connects the backend URL, ML/Ecom accounts, PM
  sheets, and Sheets API key; edits the `RULES` multiplier table.

## Working in this codebase

- Forma común (tokens en `:root`): radios `--r-control` 12 / `--r-boton` y `--r-recuadro` 14 / `--r-tarjeta` 16 / `--r-chip` píldora; las casillas numéricas llevan `.campo-num` (ancho mínimo `--campo-num-min` 78 px, relleno `--campo-num-pad`, texto a la derecha) y la agrega `campoNumMarcar()` sola, también a las que se dibujan después. Las secciones largas de parámetros usan `colapsableMontar(id,titulo,resumenFn)` (cabecera con resumen visible).

- Estilo «tienda web» (ver `docs/ESTETICA_ERP_GLOBAL.md` §11): fuente única Montserrat (`--fuente`), tarjetas blancas sin borde con `--sombra-tarjeta`, botones en píldora, barra lateral clara. Las páginas que ya lo llevan están en `PAGINAS_ESTILO_NUEVO` (body[data-nuevo]); el resto conserva su interior oscuro hasta su PR. En Ventas & Rentabilidad, la bandera `VENTAS_EN_VIVO` (false) oculta la «Consulta en vivo» y la pestaña «En vivo».

- Both main files are effectively monolithic and minified-by-convention (long single-line
  functions, no whitespace formatting) rather than reformatted/refactored piecemeal — match the
  existing density when editing nearby code rather than reformatting whole functions.
- The frontend has no module system: every function and `const` in the `<script>` block is a
  global, and features are attached to `S` and looked up by page name string (`page-<name>` id,
  `data-page` attribute, and the `if(page==='...')` dispatch in `goPage`) — adding a new page means
  touching the sidebar HTML, a `page-<name>` div, and a branch in `goPage`.
- Secrets (ML tokens, Ecom cookie, Fravega keys, Sheets API key) live in the browser's
  `localStorage` and/or are passed through the backend per-request; there is no server-side user
  auth or session model.
