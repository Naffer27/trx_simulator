# Money local: sincronización 2026-11-06

Integración Luma recuperada del VPS: cotizaciones, notificaciones firmadas, acreditación, retiros manuales, QR local e instrucciones sin cuenta regresiva. Se conservan los cambios locales de interfaz y gráficos.

El acceso a depósitos para usuarios activos está incorporado en este commit. La comparación con el VPS confirma que este cambio ya figura en sus archivos publicados. Los retiros conservan la restricción de usuarios y el límite configurado.

La configuración privada de producción, sus credenciales y sus bases de datos NO se copian al repositorio. Luma permanece apagado localmente por defecto; requiere configuración explícita. Este commit no mueve fondos ni modifica registros de producción.

La recepción compartida y la atribución manual por cliente pertenecen al proyecto separado Luma. No se debe acreditar basándose únicamente en que coincida el importe.

## Validación local

Se ejecutaron 33 pruebas: 28 pasaron y 5 diagnósticos móviles fallaron porque el inyector de pruebas no encuentra `session.connect()` en la plantilla actual. No se modificó el gráfico para adaptar esos diagnósticos. Las pruebas de acceso a depósitos, paginación y rutas de escritorio pasaron. Se regeneraron los estáticos locales.
