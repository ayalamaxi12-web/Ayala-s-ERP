# Corrección de comisión y fee logístico de Frávega

`backend/rentabilidad/correccion_cargos_fravega.py`, `/correccion-cargos-fravega/{simular,aplicar,reanudar,frenar,progreso}`, tarjeta «Corregir comisión y fee logístico de Frávega» en Ventas & Rentabilidad.

- **Motor consciente del canal:** `calculators.canal_divide_cargos` / `criterio_sin_iva(fecha, marca, canal, usuario)`. ÷ 1,21 solo en ML IT y MT. Ejemplo: orden 1464180 (Frávega): «Comision Venta SIN IVA» $167.140,28 = $202.239,74 ÷ 1,21 es incorrecto; debe quedar $202.239,74.
- **Qué corrige:** ventas de Frávega desde el 18/11/2026 con Neto guardado coincidente con el cálculo sin IVA. Neto y Rentabilidad bajan en (comisión − comisión ÷ 1,21) + (envío − envío ÷ 1,21); % y USD se recalculan desde ahí; marca `cargos_sin_iva = False`. No toca cheque, IIBB, costo ni costo por operación. Si el guardado ya coincide con el cálculo con IVA, solo pone la marca. Si no coincide con ninguno, se lista y no se aplica.
- **Simular (no escribe):** por categoría, canal y cuenta, mes y cuenta·mes; la rentabilidad que sobraba; cuánto de la cuenta «otra» es Frávega; lo que queda por verificar canal por canal (Web, Megatone, OnCity, MERCADOECOMSA…, con la rentabilidad que sobraría si no correspondiera dividir) sin tocar.
- **Aplicar:** tandas, valor anterior guardado en `correccion_iva_cargos` (categorías `fravega_*`), Sheet solo con las columnas de cargos («Neto», «Rentabilidad», «Rentabilidad USD», «% Rentabilidad», «Comision Venta SIN IVA», «Costo Envio SIN IVA», «IVA de cargos recuperable», «Criterio de cargos»), exclusión mutua con las demás herramientas.
- **Pendiente:** verificar Web, Megatone, OnCity y MERCADOECOMSA canal por canal; confirmar con Maxx que Ecom trae con IVA la comisión y el envío de ML.
