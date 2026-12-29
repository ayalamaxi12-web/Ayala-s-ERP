# Cierre ERP vs Sheet — «Excluida en ERP»

Herramienta de la pantalla Ventas & Rentabilidad: «🧾 Cierre ERP vs Sheet» (`backend/rentabilidad/cierre_erp_sheet.py`, `/cierre-erp-sheet/*`).

## Qué resuelve
El ERP no cuenta las órdenes con estado de pago distinto de Cobrado / Cobro Parcial (Reembolsado, En Mediación, Sin Cobro), pero el Sheet las recibe una sola vez al crearse la orden y se queda con el estado viejo: suman facturación y rentabilidad que el ERP ya no cuenta.

## Motivos de exclusión (cambio en el ERP)
- `MotivoExclusion.ESTADO_PAGO` (nuevo): el motivo real está en `estado_pago`. Reemplaza al placeholder `MANUAL`.
- `MotivoExclusion.CANAL_EXTERNO` (nuevo): canal `mp_external_reference` cuando `canal_externo_facturacion` = 0.
- Migración `w7l8m9n0o1p2`: reclasifica las filas `MANUAL` cuyo estado de pago no es Cobrado / Cobro Parcial a `ESTADO_PAGO`. Una `MANUAL` con estado válido (puesta a mano) queda como está. Antes de hacerlo se verificó que ningún código compara contra `MANUAL`.
- El Sheet muestra el motivo real: «Reembolsado», «En Mediación», «Sin Cobro», «Nota de débito», etc.

## Canal `mp_external_reference` (decisión pendiente de Maxx / Natalia)
No se sabe si son ventas reales a costear (hay tickets de $182k a $813k). Sin cerrar esa puerta:
- Se marca «Sin costo»: en el ERP sin Neto ni Rentabilidad (nada de 100 % falso) y con la observación; en el Sheet «Excluida en ERP» = «Sin costo (mp_external_reference)» y se vacían Rentabilidad, Rentabilidad USD y % Rentabilidad.
- No se borra nada. La facturación: parámetro `canal_externo_facturacion` (1 = cuenta, valor por defecto; 0 = no cuenta y la fila queda excluida con `CANAL_EXTERNO`). Cuando se decida, se cambia ese valor.

## Qué escribe en el Sheet
Solo: la columna nueva «Excluida en ERP» (al final; es el único encabezado que se agrega), `EstadoPago` y `EstadoVenta` con el valor actual del ERP, y en «Sin costo» las tres columnas de rentabilidad. Si la orden vuelve a ser válida, vuelve a contar: se limpia la columna y los estados toman el valor del ERP. No renombra ni mueve encabezados, no ordena, no escribe en el ERP, Ecom, ML ni MP. La fila se ubica por «Numero Orden» y se verifica antes de escribir.

## Garantías
Simular antes de Aplicar (no escribe nada); tandas de 100; auditoría `cierre_erp_sheet` con el valor anterior de cada celda; reanudable y se puede frenar; exclusión mutua con acreditación, «Agregar», censo, costo 0, Flex.

## Simular
Cuántas filas cambian, por motivo, con la facturación y la rentabilidad que salen del conteo, por cuenta, mes y cuenta·mes; órdenes del Sheet que no están en el ERP (no se tocan; revisar con `/ecom-venta-ml`). Con período (`desde`/`hasta`): «solo en el ERP» e «importe distinto», cada una con su motivo, y CSV (`/cierre-erp-sheet/csv/{job}/{lista}`).

## Automático
Con `CIERRE_ERP_SHEET_AUTO=1`, al terminar el cierre diario (`POST /cierres/ecom`) se simula y aplica solo lo que cambió, con las mismas garantías; si hay otra tarea pesada, no hace nada y lo retoma la próxima corrida. Apagado por defecto.
