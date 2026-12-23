# Corrección futura de «Costo Envio» en el historial (NO aplicada)

Propuesta de regla y filas que cambiarían: `GET /ml-costo-envio/estado` (`propuesta.regla_propuesta`, `propuesta.filas_que_cambiarian_por_cuenta`) y pantalla «Costo de envío del Historial». Esta nota fija **cómo** se corregiría el historial cuando se decida aplicar la regla.

## 1. Qué columnas dependen de Costo Envio
Todas salen de la base (`venta_ecom`) y se exportan como **valores**, no fórmulas (`rentabilidad/export_ventas_ecom.py`, `_fila`). Si la planilla viva tiene fórmulas propias sobre estas columnas hay que revisarlo a mano antes de escribir; el código del repo no las genera.

| Columna del Sheet | Cómo se obtiene | Depende de Costo Envio |
|---|---|---|
| Costo Envio | valor guardado (`venta_ecom.costo_envio`) | es el dato a corregir |
| Costo Envio SIN IVA | **calculado al exportar**: `costo_envio ÷ 1,21` desde el 18/11/2026 (antes, igual al monto) | sí, directo |
| IVA de cargos recuperable | calculado al exportar: `(comisión + envío) − (comisión + envío) ÷ 1,21` desde el 18/11/2026; antes 0 | sí, directo |
| Neto | valor guardado, lo recalcula `recalcular_venta_ecom` (mismo motor, sin fórmula paralela) | sí |
| Costo Total | valor guardado, mismo recálculo | revisar (el motor lo recalcula junto con el resto) |
| Rentabilidad, % Rentabilidad, Rentabilidad USD | valores guardados, mismo recálculo | sí |
| Costo por Operacion Ecom, imp ch, IIBB | los fija el motor; se recalculan junto con el resto, no cambian por el envío salvo que el motor los base en el neto | verificar en el ensayo |

Por eso corregir solo la columna Costo Envio dejaría Neto, Rentabilidad y % Rentabilidad desalineados: el recálculo tiene que hacerse en la base y exportar de nuevo todas las columnas derivadas de esas filas.

## 2. Primero, un ensayo sobre una COPIA del Sheet
1. Duplicar la planilla (copia completa, con todas las pestañas) y apuntar la herramienta a la copia.
2. Ensayo de solo informe: por fila, valor actual → valor propuesto, y diferencia en Neto/Rentabilidad/% Rentabilidad. Sin escribir.
3. Escribir en la copia **solo** las filas cambiadas, buscando cada una por `Numero Orden` (nunca por n.º de fila), sin insertar ni borrar filas ni mover columnas.
4. Guardar el valor anterior en una columna nueva al final («Costo Envio (anterior)») para poder revertir.
5. Comparar contra el original: mismas filas, mismo orden, mismos totales salvo las filas cambiadas; recién entonces repetir en la planilla real.

## 3. No escribir mientras corre la acreditación
La acreditación de MP escribe en la misma planilla (`/mp-acreditacion`, escritura por lotes cada 200 filas). La corrección:
- se niega a empezar si hay una corrida de acreditación en curso (`mp_acreditacion.estado()["corriendo"]`) y la acreditación se niega a empezar mientras la corrección escribe;
- se hace en una ventana en que la acreditación esté detenida;
- escribe por lotes, igual que ella, y deja el resultado persistido.
