# Cierre ERP vs Sheet — «Excluida en ERP»

Herramienta de la pantalla Ventas & Rentabilidad: «🧾 Cierre ERP vs Sheet» (`backend/rentabilidad/cierre_erp_sheet.py`, `/cierre-erp-sheet/*`).

## Qué resuelve
El ERP no cuenta las órdenes con estado de pago distinto de Cobrado / Cobro Parcial (Reembolsado, En Mediación, Sin Cobro), pero el Sheet las recibe una sola vez al crearse la orden y se queda con el estado viejo: suman facturación y rentabilidad que el ERP ya no cuenta.

## Motivos de exclusión (cambio en el ERP)
- `MotivoExclusion.ESTADO_PAGO` (nuevo): el motivo real está en `estado_pago`. Reemplaza al placeholder `MANUAL`.
- `MotivoExclusion.CANAL_EXTERNO` (nuevo): canal `mp_external_reference` cuando `canal_externo_facturacion` = 0.
- Migración `w7l8m9n0o1p2`: reclasifica las filas `MANUAL` cuyo estado de pago no es Cobrado / Cobro Parcial a `ESTADO_PAGO`. Una `MANUAL` con estado válido (puesta a mano) queda como está. Antes de hacerlo se verificó que ningún código compara contra `MANUAL`.
- El Sheet muestra el motivo real: «Reembolsado», «En Mediación», «Sin Cobro», «Nota de débito», etc.

## Canal `mp_external_reference` (decisión final de Maxx, 29/12/2026)
Son pagos de la cuenta nueva de globalelectronicsargentina para que Future Graphics (canal mayorista) facture en blanco. NO son ventas del ERP: no cuentan en facturación ni en rentabilidad, ni ahora ni a futuro.
- ERP: se guardan EXCLUIDAS con motivo `CANAL_EXTERNO` (sin Neto ni Rentabilidad). No se borra nada. `canal_externo_facturacion` = 0 por defecto (si falta el parámetro, también cuenta como 0).
- Cierre: «Excluida en ERP» = «Canal externo (mp_external_reference): no es una venta»; dejan de contar. Las filas del Sheet las borra Maxx a mano.
- Acreditación: las IGNORA (no consulta ni escribe nada, tampoco «No aplica»).
- Cómo evitar que reentren: el único lugar por donde llegan al Sheet es el export `GET /rentabilidad/reporte/ecom/ventas` (n8n) y «Agregar» del rechequeo, y los dos toman solo ventas no excluidas; el motor de rentabilidad las excluye al guardar (`persistencia`). El predicado único es `persistencia.es_canal_externo`. Propuesta: toda tabla o reporte nuevo que sume ventas debe filtrar `excluido = false` (las excluidas siguen guardadas para auditoría).

## Qué escribe en el Sheet
Solo: la columna nueva «Excluida en ERP» (al final; es el único encabezado que se agrega), `EstadoPago` y `EstadoVenta` con el valor actual del ERP. Si la orden vuelve a ser válida, vuelve a contar: se limpia la columna y los estados toman el valor del ERP. No renombra ni mueve encabezados, no ordena, no escribe en el ERP, Ecom, ML ni MP. La fila se ubica por «Numero Orden» y se verifica antes de escribir.

## Órdenes que no existen en Ecom ni en el ERP
Una orden del Sheet que no está en el ERP se busca en Ecom (solo lectura, el día de la orden y los vecinos). Si tampoco está en Ecom se excluye igual que una reembolsada, con el motivo «No existe en Ecom, probable cancelada» (columna «Excluida en ERP»; no se tocan EstadoPago ni EstadoVenta porque no hay valor del ERP). Si está en Ecom, queda en «no están en el ERP» (falta cargarla: Rechequeo → Agregar). Si Ecom no responde, o la orden tiene menos de 2 días (puede estar por entrar al ERP), no se decide nada. Tope de 300 consultas por corrida. Si después aparece en el ERP y cuenta, vuelve a contar y se limpia la columna.

## Garantías
Simular antes de Aplicar (no escribe nada); tandas de 100; auditoría `cierre_erp_sheet` con el valor anterior de cada celda; reanudable y se puede frenar; exclusión mutua con acreditación, «Agregar», censo, costo 0, Flex.

## Simular
Cuántas filas cambian, por motivo, con la facturación y la rentabilidad que salen del conteo, por cuenta, mes y cuenta·mes; órdenes del Sheet que no están en el ERP (no se tocan; revisar con `/ecom-venta-ml`). Con período (`desde`/`hasta`): «solo en el ERP» e «importe distinto», cada una con su motivo, y CSV (`/cierre-erp-sheet/csv/{job}/{lista}`).

## Automático
Con `CIERRE_ERP_SHEET_AUTO=1`, al terminar el cierre diario (`POST /cierres/ecom`) se simula y aplica solo lo que cambió, con las mismas garantías; si hay otra tarea pesada, no hace nada y lo retoma la próxima corrida. Apagado por defecto.

## Ajuste 29/12/2026 (Maxx): Posventa y verificación en Ecom
- **Posventa nunca se excluye** desde el cierre: son ventas de $0 con costo de reposición real. Si el Sheet las tenía marcadas, vuelven a contar (se limpia «Excluida en ERP»). Ojo: la ingesta del ERP excluye una Posventa cuyo estado de pago no es Cobrado / Cobro Parcial (`excluidas_por_estado_pago`); eso NO se cambió aquí porque modifica el conteo de rentabilidad del ERP.
- **«No existe en Ecom, probable cancelada» solo para Mercado Libre de las cuentas IT y MT** (validado con el caso 1464504). La consulta a Ecom (`ecom_sonda.ubicar`) no filtra por canal (busca el `customOrderId` en las pestañas «closed» y «active» del día, ±1 día), pero solo se validó con ML IT/MT; en Woocommerce y en MERCADOECOMSA no se sabe si el número y la fecha del Sheet coinciden con los de Ecom. Esas filas no se consultan ni se excluyen: salen en «no están en el ERP» con `revisar_canal` y el contador `a_revisar_canal_sin_verificacion`.

## Fechas de texto → fecha real (29/12/2026)
Desde el 28/12 las filas nuevas traían FechaCreacionVenta y FechaPago como texto ISO. **ERP:** `HojaSheet.agregar/actualizar` ahora escriben esas columnas (`COLUMNAS_FECHA`) como número de serie con formato d/m/yyyy (antes, ISO con USER_ENTERED, que queda como texto si la celda tiene formato «texto sin formato»). **Existentes:** `POST /fechas-sheet/simular` (solo lectura; por columna: fecha real / texto ISO / d/m/aaaa en texto / otro texto, y por día) y `POST /fechas-sheet/aplicar {revision_id}` (solo esas celdas, valor anterior en `cierre_erp_sheet.valores_sheet_viejos`, acción `fecha_a_fecha_real`; Reanudar/Frenar del cierre). Por defecto FechaCreacionVenta y FechaPago; `columnas` puede sumar «Fecha de acreditacion»; «Ultima verificacion» es una marca con hora que `mp_acreditacion` lee como texto: solo se informa. Si n8n escribe las filas del día, hay que cambiar su nodo (ver abajo) o se vuelve a generar el texto.


## Paso aparte: «Cancelada (cierre)» en EstadoPago (29/12/2026)
El Aplicar del cierre marca «No existe en Ecom, probable cancelada» en «Excluida en ERP» pero dejaba EstadoPago (columna F) en «Cobrado». `POST /cierre-erp-sheet/canceladas/simular` (solo lectura) lista esas filas y `POST /cierre-erp-sheet/canceladas/aplicar {revision_id}` escribe «Cancelada (cierre)» solo en la columna F, con el valor anterior en la auditoría (`cierre_erp_sheet.valores_sheet_viejos`, acción `marcar_cancelada`). No toca lo que cuenta (ya estaban excluidas); las que ahora están en el ERP no se tocan y se listan. Reanudar y Frenar son los del cierre.
