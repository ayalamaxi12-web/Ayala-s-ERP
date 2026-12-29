# Devoluciones de Frávega (excluir del ERP)

**Qué hace.** Excluye del ERP las órdenes de Frávega devueltas, con el motivo «Devolución Frávega» (`MotivoExclusion.DEVOLUCION_FRAVEGA`), igual que las reembolsadas de ML: dejan de contar en facturación y rentabilidad. No borra nada ni toca importes, estado de pago, Ecom, ML ni MP.

**Cruce por id.** El detalle de la orden de Ecom trae `ownerData.ownerId` = `FVG-v90781066frvg-01`; el ERP lo guarda sin prefijo en `venta_ecom.orden_externa`. Los ids que pasa Maxx (`v94192919frvg-01`, `v94192919`, `FVG-v94192919frvg-02`) se normalizan al id base `v94192919` y se cruzan con el id base de `orden_externa`.

**Pantalla / endpoints** (tarjeta «Devoluciones de Frávega», Ventas & Rentabilidad):
- `POST /devolucion-fravega/simular` (`{"texto": "..."}` o `{"ids": [...]}`) y `/simular-archivo` (CSV, TXT o Excel): solo lectura. Dice cuáles cruzan (a excluir / ya excluidas), facturación y rentabilidad que dejan de contar por mes y cuenta, avisos (liquidación neta positiva = devolución parcial), y **las que no cruzan por id** (tabla y `POST /devolucion-fravega/reporte-no-cruzan.csv`). Como dato, lista las órdenes con liquidación neta ≤ 0 que no estaban en la lista.
- `POST /devolucion-fravega/aplicar` (`confirmar: true`): guarda cada id en `devolucion_fravega` (también los que aún no cruzan) y excluye las ventas que cruzan, guardando el valor anterior. Si una orden entra o se vuelve a guardar el cierre del período, la ingesta la excluye sola (no se reincorpora).
- La columna «Excluida en ERP» del Sheet la completa el cierre ERP vs Sheet con el texto «Devolución Frávega».

Migración `x8m9n0o1p2q3` (valor de enum + tabla `devolucion_fravega`), cuelga de `w7l8m9n0o1p2`. El número de factura de Frávega no lo guarda Ecom en lo que consulta el ERP: el cruce es solo por id.
