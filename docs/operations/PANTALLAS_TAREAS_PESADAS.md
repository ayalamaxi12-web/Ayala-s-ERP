# Pantallas de las tareas pesadas del Sheet (Ventas y Rentabilidad)

Cinco tarjetas nuevas en «Ventas & Rentabilidad», junto a la del cierre. Cada una llama a los endpoints ya existentes; no cambian ningún cálculo. Todas las que escriben el Sheet siguen el mismo ciclo: **Simular** (no escribe nada; el resumen sale en pantalla con las mismas columnas que el endpoint) → **Aplicar** (pide confirmación, guarda el valor anterior de cada celda) → **Reanudar** / **Frenar** (aparecen solos según el progreso).

| Tarjeta (id) | PR | Endpoints | Qué hace |
|---|---|---|---|
| 📅 Fechas del Sheet (`fec-sec`) | #264 | `/fechas-sheet/*`, Reanudar/Frenar/Progreso: `/cierre-erp-sheet/*` | Pasa a fecha real las celdas de FechaCreacionVenta / FechaPago (y opcional «Fecha de acreditacion») que están como texto. |
| 🚫 «Cancelada (cierre)» (`can-sec`) | #261 | `/cierre-erp-sheet/canceladas/*` + Reanudar/Frenar/Progreso del cierre | Escribe «Cancelada (cierre)» en EstadoPago (col. F) de las filas «No existe en Ecom, probable cancelada». |
| 🔄 Sincronizar Frávega (`syn-sec`) | #260 | `/fravega-sync-sheet/*` | Lleva al Sheet la comisión, el fee, el Neto, la rentabilidad y «Criterio de cargos» que usó el ERP; lista las órdenes con +20 días sin liquidar. |
| 🧮 Planes de Frávega (`fvp-sec`) | #260 | `/fravega-planes/*` | Tabla de planes por SKU (alta, baja), recalcular estimadas (solo ERP), reporte estimación contra real con alerta de cambio de plan, fee por SKU, lectura (y guardado) de planes del Seller Center. No tiene Aplicar al Sheet: eso lo hace la tarjeta de sincronización. |
| 🧾 Costo 0: unidades de Ecom y costo manual (`c0u-sec`) | #265 | `/correccion-costo-cero/*`, `/costo-cero-publicaciones/costo-manual` | Mismo Simular/Aplicar de la corrección de costo 0, mostrando las unidades leídas de Ecom, los carritos por línea, el costo manual por orden y lo que queda a mano. |
| 🗑️ Eliminadas en Ecom (`eli-sec`) | — | `/eliminadas-ecom/*` | Simular (solo lectura) / Aplicar (solo ERP) / Revertir de las órdenes que Ecom tiene en «Eliminadas» y el ERP sigue contando; diagnóstico de una orden. Ver `ORDENES_ELIMINADAS_ECOM.md`. Va **antes** del Cierre ERP vs Sheet (que después refleja la exclusión en el Sheet). |

## Orden recomendado para correr las tareas pesadas

Todas las que **escriben** en el Sheet comparten un candado: **no pueden correr a la vez** (si se intenta, el Aplicar responde «No se puede aplicar ahora: está corriendo …»). Son: costo 0, Flex, IVA de cargos, cargos de Frávega, sincronización de Frávega, cierre, canceladas y fechas (canceladas y fechas usan el mismo ejecutor que el cierre), y también el ingreso de filas nuevas al Sheet. Esperar a que termine una (Progreso en su tarjeta) antes de aplicar la siguiente. Los **Simular** solo leen: se pueden hacer en cualquier momento, aunque conviene volver a simular justo antes de aplicar (valen 60 minutos y se usan una sola vez).

1. **Costo 0 con unidades** (ERP + Sheet): cambia costo y rentabilidad en el ERP; conviene antes que lo que lee esos números.
2. **Flex** (ERP + Sheet): corrige Costo Envio de las ventas Flex.
3. **Frávega**, en este orden: cargar/ajustar **planes** → «Recalcular estimadas» (solo ERP) → **Sincronizar** el Sheet (después de los pasos 1 y 2 porque escribe Neto y rentabilidad de las filas de Frávega).
4. **Cierre** (columna «Excluida en ERP») y después **canceladas**: canceladas solo tiene sentido sobre filas que el cierre ya marcó «No existe en Ecom».
5. **Fechas**: no cambia números, solo el tipo de celda; va al final porque toca muchas filas y el resto no depende de ella.

Lo que fija el orden es la dependencia de datos (1→3, 4 antes de canceladas); el resto es recomendación, no una restricción del código.
