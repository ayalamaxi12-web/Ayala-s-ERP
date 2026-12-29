# Frávega: costos desde el minuto 0 (plan por SKU, última liquidada, Sheet)

Solo lectura del lado de Frávega. No cambia márgenes de ninguna otra fuente; la liquidación real (quincenal o «próxima liquidación») sigue mandando.

## Cómo se estima una orden sin liquidar (en este orden)
1. **Tabla de planes** `fravega_plan_sku` (SKU + «vigente desde»: comisión base opcional, financiera, fee opcional). Editable: `GET/POST /fravega-planes`, `DELETE /fravega-planes/{id}`. Valores en % (10,6) o fracción (0,106).
2. **Última orden liquidada del mismo SKU, por fecha de compra** (no promedio ni moda): su % de comisión y su fee. Con las liquidaciones 1/11–15/12 (979 operaciones) Maxx midió 99 % de aciertos y +0,05 % de error en el costo total.
3. Promedio ponderado de lo liquidado (`fravega_comision_promedio`, 28,7 % si no hay historia) y 4. 25,6 % por defecto.
`POST /fravega-planes/recalcular-estimadas` re-estima las ventas aún sin liquidar (solo ERP).

## Fuente de cada fila
`venta_ecom.fuente_cargos` (migración `y9n0o1p2q3r4`) → columna «Criterio de cargos»: «liquidación real (quincena dd/mm–dd/mm/aaaa)», «última liquidada del SKU», «tabla de planes del SKU (desde …)», «estimado por promedio», «25,6% por defecto (estimado)». Las filas viejas sin dato se rotulan al vuelo.

## Sheet (M «Comision Venta» y O «Costo Envio» incluidos)
`/fravega-sync-sheet/*` (Simular → Aplicar, por tandas, reanudable, exclusión mutua con las otras herramientas del Sheet): compara M, O, Neto, Rentabilidad (+USD, %), SIN IVA, IVA recuperable y Criterio con el ERP y escribe solo lo que difiere. Valor anterior de cada celda en `correccion_iva_cargos` (`valores_sheet_viejos`) y diferencia contra la estimación anterior en `detalle` (comisión, envío, Neto, rentabilidad; resumen por fuente). Tras cargar una liquidación puede correr sola con `FRAVEGA_SYNC_AUTO=1` (apagado por defecto). `GET /fravega-sync-sheet/sin-liquidar?dias=20`: órdenes de Frávega con más de 20 días sin liquidar.

## Reportes
`GET /fravega-planes/reporte-estimacion?desde=&hasta=`: estimación contra real por SKU y **alerta de cambio de plan** (SKU cuyo % cambió más de 0,5 puntos contra su liquidada anterior). `GET /fravega-planes/fee-por-sku`: por qué el fee varía dentro de un SKU (unidades, franja de precio, mes). `POST /fravega-planes/seller-center`: lee el plan de cada publicación (`associatedPlan`), solo muestra; con `{"aplicar":true,"confirmar":true}` lo guarda sin pisar lo manual.
