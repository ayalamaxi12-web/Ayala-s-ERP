# Corrección de «Costo Envio» de las ventas Flex (self_service)

**Estado: implementada** (este documento reemplaza a la nota «corrección futura, NO aplicada» de los PR #244/#245).

## 0. Regla y evidencia
- Censo por tipo logístico completo (`ml_censo_envio`, PR #245/#246): de 9.258 filas con Costo Envio > 0, 3.569 son `self_service` (Flex) por $28,18M con IVA (IT 2.163 / $17,10M; MT 1.406 / $11,08M). Los montos 4.491, 6.291, 8.091 y 8.990 son 100% self_service y ningún otro monto lo es.
- En una venta Flex ML no cobra envío al vendedor: solo comisión, costo fijo y una «Bonificación por envío» a favor. El `listCost` es la tarifa de lista, no un cargo. **Regla: `logistic_type = self_service` → Costo Envio = 0.** No se tocan cross_docking ni fulfillment (cargos reales). La bonificación Flex se trata a fin de mes: no hay columna por orden.

## 0.1 Filas nuevas (ingesta) — `rentabilidad/ingesta_ecom_api.py`
- `_costo_envio_ml_detalle(orden, es_full, es_flex)`: Flex → 0 en todas las ramas (también «MP no cobró y no es Full», que era `listCost − cost`).
- Fuente del tipo logístico (la más barata): **Ecom ya filtra por `logistic_type`**, igual que para Full: una consulta liviana por período (`ids_flex`, filtro `self_service`), sin consultar ML envío por envío. Si esa consulta falla o devuelve cero órdenes (filtro no soportado) → el tipo es «desconocido» y rige el último recurso: Costo Envio exactamente 4491/6291/8091/8990 (y sin cargo de envío en MP, no Full) → 0, con AVISO en el log de la corrida. Cualquier otro monto no se toca.
- El log de cada corrida cuenta las órdenes por regla (`flex_self_service`, `flex_por_monto_exacto`, `cargo_mp`, `full`, `listcost_menos_cost`).
- Quién escribe la columna: solo el ERP (n8n copia `/rentabilidad/reporte/ecom/ventas`). «Agregar» del rechequeo y la pisada de Frávega toman las filas frescas de la ingesta (ya corregida); ninguna otra escritura reemplaza `venta_ecom.costo_envio` de una venta ML guardada (`persistencia.py` solo lo reescribe en Frávega).

## 0.2 Historial — `rentabilidad/correccion_costo_envio_flex.py` (tarjeta en Ventas & Rentabilidad, `/correccion-costo-envio-flex/*`)
1. **Simular** (no escribe nada): usa el censo guardado en `ml_foto` (orden → envío → tipo) y toma las ventas del ERP con `costo_envio > 0` de órdenes `self_service`. Muestra filas, envío que se quita e impacto en la rentabilidad por cuenta, por mes y por cuenta y mes, más un informe copiable. Aparte: 1460157, 1460159 y 1460160 («recalcular desde Ecom», valor viejo guardado: no se aplican hasta confirmarlo) y las órdenes sin neto («a mano»: primero el costo 0).
2. **Aplicar** (solo con botón, sobre una simulación de menos de una hora): `costo_envio = 0` + `recalcular_venta_ecom` (la misma función de siempre) y, en el Sheet, solo estas columnas, por «Numero Orden»: Costo Envio, Costo Envio SIN IVA, IVA de cargos recuperable, Neto, Rentabilidad, Rentabilidad USD, % Rentabilidad. Imp ch, IIBB, Costo Total y Costo por Operacion no dependen del envío (se verifica en un test). No se tocan encabezados ni columnas de acreditación MP.
3. Auditoría y estado en la tabla `correccion_costo_envio` (valores anteriores del ERP y del Sheet por orden), por tandas de 100, con contador, «Frenar» y «Reanudar». Una orden `completa` no se vuelve a tocar.
4. Exclusión mutua: no corre con acreditación MP, «Agregar», censo, corrección de costo 0 ni otra corrida de ésta, y ninguna de ellas arranca mientras corre.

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

## 3. No escribir mientras corre la acreditación
La acreditación de MP escribe en la misma planilla (`/mp-acreditacion`, escritura por lotes cada 200 filas). La corrección:
- se niega a empezar si hay una corrida de acreditación en curso (`mp_acreditacion.estado()["corriendo"]`) y la acreditación se niega a empezar mientras la corrección escribe;
- se hace en una ventana en que la acreditación esté detenida;
- escribe por lotes, igual que ella, y deja el resultado persistido.

## Adenda 29/12/2026 — «ya en 0 en el ERP» no alcanza: también hay que mirar el Sheet
`ya_en_0` miraba solo el ERP. Ahora el Simular lee el Sheet (solo lectura) y separa «ya en 0 en ERP y en Sheet» de «ya en 0 en el ERP, pendiente en el Sheet» (`sheet_pendiente`, también para órdenes fuera del censo con monto exacto 4491/6291/8091/8990 en el Sheet). Aplicar escribe solo el Sheet (envío, SIN IVA, IVA recuperable, Neto, rentabilidad, USD y %) con el valor anterior en `correccion_costo_envio` (`detalle.tipo = sheet_pendiente`); el ERP no cambia. `candidatas_por_monto_fuera_del_censo` lista (sin aplicar) las de ML con el ERP todavía en un monto exacto de Flex y sin tipo logístico confirmado. `?incluir=1460157,...` suma a «se corrigen» las «recalcular desde Ecom» que Maxx confirme.

## Adenda: Aplicar con filas pendientes solo en el Sheet

La tarjeta «Corregir Costo Envio de ventas Flex» mostraba «Aplicar» únicamente si «se corrigen» era mayor que 0. Cuando el ERP ya estaba en 0 y quedaban filas pendientes en el Sheet (`sheet_pendiente`), el botón no aparecía aunque el backend sí las aplica. Ahora aparece también con filas pendientes, rotulado «Aplicar (solo el Sheet: N filas)», y la confirmación aclara que solo se escribe el Sheet y cuántas filas. Usa las mismas tandas, Reanudar y Frenar. Además la tarjeta muestra las tablas por cuenta, por mes y por cuenta y mes de las pendientes en el Sheet y de las que están fuera del censo con monto exacto de Flex y ERP con envío (estas últimas no se aplican); solo informe, sin cambiar ningún cálculo.

## Adenda: censo de meses anteriores (septiembre) y por qué una venta queda fuera del censo

- **El censo no tiene filtro de mes:** `POST /ml-costo-envio/censo` toma TODAS las filas de ML (IT/MT) del Sheet con Costo Envio > 0. Para cubrir septiembre y cualquier mes anterior no hace falta cambiar nada: hay que correrlo de nuevo (reanudable; lo ya resuelto no se vuelve a pedir; mismas tandas y topes `MP_CENSO_TOPE_MP` / `MP_CENSO_TOPE_ML`). Nuevo `?solo_escalera=true`: limita esa corrida a las filas con 4491 / 6291 / 8091 de cualquier mes (las que importan para Flex), mucho más chica.
- **Fix:** una fila que quedó «sin Id Pago MP (todavía no acreditada)» antes quedaba así para siempre; ahora se reintenta cuando el Sheet ya trae el Id.
- **`GET /ml-costo-envio/censo`** devuelve `escalera_por_mes`: por mes, cuántas de la escalera son self_service, de qué otro tipo, sin resolver y pendientes (% self_service de las resueltas). Así se ve si septiembre es 100 % self_service.
- **Simular de Flex:** no filtra por mes; lo que el censo marca self_service entra en «se corrigen» y en el Aplicar. Cada «fuera del censo con monto de Flex» trae ahora el motivo (`motivo_fuera_del_censo`, resumen `candidatas_por_motivo`). Las que el censo SÍ consultó y no son self_service salen aparte (`en_censo_otro_tipo`: el monto coincide con la escalera pero el envío es real) en vez de contarse como «fuera del censo».
