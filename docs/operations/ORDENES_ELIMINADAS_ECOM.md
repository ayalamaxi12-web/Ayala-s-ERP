# Órdenes eliminadas en Ecom y costo manual por orden

## Eliminadas en Ecom que siguen en el ERP o en el Sheet (`rentabilidad/eliminadas_ecom.py`, `/eliminadas-ecom/*`)

- **Problema:** Ecom guarda las órdenes eliminadas en el tab `trash` («Eliminadas»). La ingesta solo mira `active` y `closed`, así que una orden eliminada **después** de guardarse en el ERP quedaba para siempre (cobrada, sumando facturación). Pedido de Maxx, 30/12/2026: 1434565 y 1452119.
- **Simular** (`POST /eliminadas-ecom/simular`, opcional `{"desde","hasta","ordenes"}`; por defecto los últimos 120 días y las órdenes 1434565, 1452119, 1438200): solo lectura. Pide la papelera del período a Ecom, la cruza con `venta_ecom` y con los números de orden del Sheet, y consulta una por una las órdenes de la lista (tab y estado de pago en Ecom). Devuelve `a_excluir` (siguen contando en el ERP), `ya_excluidas`, `solo_en_sheet` (eliminadas en Ecom que están en el Sheet y no en el ERP), `consultadas`, `estado_distinto_en_ecom` (solo informe) y por cuenta y mes la facturación y la rentabilidad que salen.
- **Aplicar** (`POST /eliminadas-ecom/aplicar {revision_id}`): solo el ERP. Excluye las ventas con motivo `ELIMINADA_ECOM` («Eliminada en Ecom»): no se borra nada, el estado anterior queda en `orden_eliminada_ecom` y `POST /eliminadas-ecom/revertir {numero_orden}` lo deshace. Dejan de contar en facturación y rentabilidad.
- **Sheet:** se actualiza con el «Cierre ERP vs Sheet» (Simular → Aplicar), que ya escribe en «Excluida en ERP» el motivo de cada venta excluida («Eliminada en Ecom»).
- `GET /eliminadas-ecom/diagnostico?orden=&fecha=`: solo lectura, una orden: lo que tiene el ERP (SKU, costo, Neto, estado, exclusión), lo que tiene Ecom (tab, estado de pago, líneas con SKU) y si está en el Sheet.
- Tarjeta «Órdenes eliminadas en Ecom que siguen en el ERP o en el Sheet» (`eli-sec`) en Ventas & Rentabilidad.
- **Limitaciones:** lo que se pide a Ecom es por fecha de **creación**; el rechequeo general no busca cambios de estado de pago (reembolsos) en órdenes ya guardadas: solo informa las de la lista (`estado_distinto_en_ecom`) y no las modifica.

## «Canceladas» y las reembolsadas en Ecom (caso 1438200)

La tarea «canceladas» (`/cierre-erp-sheet/canceladas/*`) solo toma filas del **Sheet** marcadas «No existe en Ecom, probable cancelada» que **no están en el ERP**. Una orden que el ERP tiene guardada como cobrada (aunque Ecom la muestre reembolsada) sale en su lista «ahora en el ERP, no se tocan». Y el cierre normal usa el estado de pago que el ERP guardó al ingresar la orden, que no se actualiza después. Hoy ninguna herramienta actualiza el estado de pago de una orden ya guardada.

## Costo manual por orden (`costo_manual_orden`)

- Costo total de UNA orden en USD (p. ej. un combo que Ecom no resuelve). Endpoints: `GET/PUT /costo-cero-publicaciones/costo-manual`, `DELETE /costo-cero-publicaciones/costo-manual/{orden}`.
- La corrección de costo 0 lo usa **con prioridad sobre toda otra regla** (regla `costo_manual_orden`): Simular lo lista en «Con costo manual por orden»; Aplicar escribe el costo en el ERP, recalcula con el motor de siempre y lo copia al Sheet (mismas tandas, auditoría, Reanudar y Frenar).
- Cargado de entrada por la migración: **1459397 = USD 32,55** (KL116COMBOGAMERRGB 8,34 + MONI-OFFICE-21.5IFHD 24,21). No cambia nada hasta Simular y Aplicar en la tarjeta «Costo 0: unidades de Ecom y costo manual».
- Solo corrige órdenes con costo 0 en el ERP, no excluidas y no corregidas antes por esta herramienta.

## Reembolsadas o canceladas en Ecom después de ingresar (`/estado-pago-ecom`)

El ERP no actualiza `estado_pago` después de ingresar la orden. Herramienta `rentabilidad/estado_pago_ecom.py` (tarjeta «Reembolsadas o canceladas en Ecom después de ingresar»):
- **Simular** (solo lectura): lee de Ecom `active` + `closed` del período, y lista las órdenes que el ERP cuenta y que Ecom ya no tiene Cobrado / Cobro Parcial (por estado, cuenta y mes, con facturación y rentabilidad que salen). Consulta puntual por orden (por defecto 1438200).
- **Aplicar** (solo ERP, 60 min, un solo uso): guarda el estado nuevo en `estado_pago` y excluye con motivo `ESTADO_PAGO` (el motivo visible es ese estado); valor anterior en `orden_estado_pago_ecom`.
- **Revertir** por orden. El Sheet se refleja con «Cierre ERP vs Sheet» (`motivo_erp` ya muestra el estado de pago).
