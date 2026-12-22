# Rotar `ML_CLIENT_SECRET` y reautorizar IT y MT (paso a paso)

Solo lo hacés vos: nadie pasa tokens ni secretos por chat. Hacelo en horario de poco uso: entre el paso 2 y el 5 las pantallas de ML dan error.

1. **Preparación.** Anotá el estado actual: `GET /ml/auth/estado` (con `X-ERP-Key`; devuelve por cuenta si hay fila en la base y cuándo vence, nunca tokens).
2. **Regenerar el secreto.** developers.mercadolibre.com.ar → «Mis aplicaciones» → la app del ERP → «Renovar Client Secret». Copiá el valor nuevo (no lo pegues en chats, tickets ni commits).
3. **Cargarlo en Railway.** Servicio del backend → Variables → `ML_CLIENT_SECRET` = valor nuevo. Hacelo también en el servicio Cron si tiene esa variable. Redeploy de ambos. (`ML_APP_ID` no cambia. `ML_REFRESH_TOKEN` / `ML_REFRESH_TOKEN_2` solo siembran la fila de la cuenta: con la rotación quedan inválidos, no hace falta tocarlos.)
4. **Reautorizar IT** (GLOBALELECTRONICSGROUP, seller 115764017). En una ventana de incógnito abrí `https://<tu-backend>/ml/auth/login`; ML pide autorización: entrá **con la cuenta IT**. Al volver, la URL de GitHub Pages trae `?code=TG-…` (un solo uso, vence en minutos).
5. **Canjear el código:** `POST /ml/exchange` con `{"code": "<el code>"}` y la cabecera `X-ERP-Key` (la pantalla Configuración del ERP lo hace por vos si está el botón; si no, `curl` desde tu máquina). Respuesta esperada: `{"ok": true, "cuenta": "IT", "seller_id": …}`. No devuelve tokens: los guarda en `ml_token_cuenta`.
6. **Reautorizar MT** (GLOBALELECTRONICSARG, seller 34801784): repetí 4 y 5 en otra ventana de incógnito **entrando con la cuenta MT**. Debe responder `"cuenta": "MT"`. Si ML devuelve otro usuario, el backend rechaza (la cuenta se decide por el `user_id` que devuelve ML).
7. **Verificar:** `GET /ml/auth/estado` → las dos cuentas con fila, `vence` en el futuro y sin «último rechazo». Después abrí Ofertas ML o Full ML y confirmá que cargan para IT y MT.
8. **Revocar lo viejo:** en cada cuenta de ML → Mi perfil → Seguridad / Aplicaciones conectadas → quitá las autorizaciones anteriores de la app.

Si algo falla: `/ml/auth/estado` muestra el último rechazo de ML por cuenta. «ML rechazó el código» = el code se usó o venció: pedí uno nuevo desde el paso 4.
