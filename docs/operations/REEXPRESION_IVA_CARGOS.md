# Reexpresión del histórico con comisión y envío SIN IVA (÷ 1,21)

Herramienta: tarjeta «Reexpresar comisión y envío SIN IVA» (Ventas & Rentabilidad), `backend/rentabilidad/correccion_iva_cargos.py`, rutas `/correccion-iva-cargos/*`.

## Qué resuelve
Las ventas anteriores al 18/11/2026 se calcularon con la comisión y el envío CON IVA (como los trae Ecom), así que su Neto y su Rentabilidad están por debajo de lo real (17,4 % de comisión + envío). Maxx decidió reexpresar TODO el histórico con el mismo criterio que rige desde el corte.

## Qué NO cambia
- Impuesto al cheque: 1,2 % sobre el precio con IVA (decisión de Maxx; pendiente de la confirmación de Leandro).
- Costo por operación de Ecom ($149,12): tal cual (pendiente confirmar si lleva IVA).
- Los montos de comisión y envío que trae Ecom (`comision_venta`, `costo_envio`): no se modifican; cambia el criterio con el que entran al Neto.

## Pasos
1. **Simular** (no escribe nada): ventas con Neto calculado que (a) son anteriores al corte y no tienen la marca, o (b) son desde el corte y su Neto guardado no coincide con el recalculado (cargadas con el criterio viejo antes del deploy del #187, u otra tasa/OP). Muestra cantidad, impacto en rentabilidad por comisión / envío / otros efectos, por categoría, cuenta, mes y cuenta·mes; lista las de (b); informe copiable. Las excluidas se listan pero no suman al impacto.
2. **Aplicar** (solo después de Simular, una hora de vigencia): por tandas de 100, para cada venta guarda el valor anterior (`correccion_iva_cargos.valores_erp_viejos`), pone `cargos_sin_iva = True`, recalcula con `recalcular_venta_ecom`, y en el Sheet escribe solo Neto, Rentabilidad, Rentabilidad USD, % Rentabilidad, Comision Venta SIN IVA, Costo Envio SIN IVA, IVA de cargos recuperable y Criterio de cargos, por «Numero Orden», verificando que la fila siga siendo esa orden y guardando los valores anteriores de las celdas (`valores_sheet_viejos`). Reanudable, se puede frenar; lo `completa` no se repite.
3. **Exclusión mutua:** no corre con acreditación MP, censo, «Agregar», corrección de costo 0 ni Flex, y ninguna de esas arranca mientras esta corre.

## Orden recomendado con Flex
Aplicar primero esta reexpresión y después «Aplicar» de Flex: el recálculo de Flex recalcula la fila entera y, sobre una fila con el criterio viejo, arrastraría este efecto (el Simular de Flex lo separa como «otros efectos»).

## Para volver atrás
La tabla `correccion_iva_cargos` guarda el valor anterior de cada campo del ERP (incluida la marca) y de cada celda del Sheet.
