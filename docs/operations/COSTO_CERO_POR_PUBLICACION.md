# Órdenes con costo 0: se resuelven por publicación de ML

Complementa la corrección de costo 0 (tarjeta «Corregir órdenes con costo 0», `rentabilidad/correccion_costo_cero.py`). Casi todas las órdenes que quedan «a mano» tienen el SKU vacío y salen de muy pocas publicaciones: se decide **el SKU de la publicación** y se aplica a todas sus órdenes.

## Por qué llegan con SKU vacío (de dónde sale cada dato)
La consulta de la ingesta (`ingesta_ecom_api._QUERY_ORDERS_PAGE`) pide por línea `variant { sku cost product { sku } }` y `listing { ownerId … permalink }`. `_sku_de_linea` toma `variant.sku` o `variant.product.sku`; el costo es `variant.cost × cantidad`.
- Si la publicación **no está vinculada a una variante en Ecom**, `variant` llega `null`: sin SKU, sin costo (costo 0) y sin cantidad guardada (`unidades` solo suma líneas con SKU).
- Si la variante existe pero **sin SKU cargado** (ni en la variante ni en el producto), pasa lo mismo.
- El SKU del vendedor en ML (`seller_sku` / `seller_custom_field`, del ítem o de la variante) **no se pide ni se guarda**: el ERP tampoco guarda la variante de ML de cada orden.
El botón «Diagnosticar» de cada grupo lo confirma con datos reales (una orden por publicación, solo lectura): trae la línea cruda de Ecom, los campos que Ecom ofrece por línea y, de ML, `GET /orders/{id}` (título, `variation_id`, SKU del vendedor) y `GET /items/{id}` (variantes y sus SKU). Si ML tiene el SKU se puede resolver con una consulta de solo lectura (por orden, o por publicación si las variantes comparten SKU); si la publicación tiene variantes con SKU distintos, un SKU por publicación no alcanza.

## Qué hace el PR
1. **Informe por publicación** (en la misma tarjeta, solo lectura): ID, título aproximado (del link), cantidad de órdenes, rango de fechas, cuenta (IT/MT por igualdad exacta del «Usuario Integracion»), canal, importe con IVA, SKUs con los que se vendió antes (órdenes, unidades y costo USD) y CSV con las órdenes de cada grupo.
2. **Mapeo manual** `publicacion_sku` (migración `t4i5j6k7l8m9`): se carga en la tarjeta (campo SKU + «Guardar» por grupo; «Quitar» en la lista). `GET/PUT /costo-cero-publicaciones/mapeo`, `DELETE …/mapeo/{id}`.
3. **Simular / Aplicar** usan el mapeo con prioridad sobre las demás reglas: corrigen todas las órdenes del grupo (costo × unidades), recalculan con `recalcular_venta_ecom` y escriben en el Sheet solo las columnas que dependen del costo (mismas garantías del #247: auditoría, tandas, exclusión mutua). Si el SKU mapeado no tiene costo > 0 (o es madre con variantes de costos distintos) no se corrige nada y el motivo lo dice.
4. **Ingesta**: si una línea no trae costo y su publicación está mapeada a un SKU con costo > 0, se usa ese costo (y el SKU/unidades de esa línea): las órdenes nuevas no entran con costo 0. Usa la última foto del catálogo de costos (nunca baja nada de Ecom). El costo propio de la línea siempre manda.
5. Aparte, sin tocarlas: órdenes **sin cantidad guardada** y órdenes que están en el **Sheet y no en el ERP**.

## Limitaciones conocidas
- El mapeo es por publicación: `variacion_id` está en la tabla pero hoy no se usa (la variante de cada orden no está guardada).
- Las órdenes corregidas por mapeo siguen con `skus_vendidos` vacío en el ERP (solo cambia costo y lo que depende de él).

## Adenda 29/12/2026 — cantidad de unidades leída de Ecom
Las órdenes con costo 0 que quedaban «a mano» por «no está guardada la cantidad de unidades de la orden» (la ingesta solo suma las líneas que traen SKU) ahora se resuelven en el Simular leyendo de Ecom, SOLO LECTURA, las líneas de la orden (`unidades_ecom.lineas_de_ordenes`: cantidad, SKU y publicación por línea; agrupado por día, ±1 día por el huso). Una línea / un producto: costo del SKU (de la línea o del mapeo de la publicación) × cantidad. **Carrito con varios productos:** solo se corrige si cada línea se resuelve con certeza (SKU de la línea o mapeo de su publicación, costo único en el catálogo): costo = Σ costo × cantidad por línea (regla `carrito_por_linea`); si alguna línea no se resuelve queda «a mano» con las líneas listadas para mapear la que falta. Aplicar guarda `unidades` en el ERP (valor anterior en `valores_erp_viejos`). Sin Ecom el plan queda como antes.
