# Métricas de clientes (CRM)

Entrada: `/staff/metrics/`, desde el enlace «Métricas de clientes» del Ops.
Acceso: usuario activo registrado en `OwnerRoot`. Ser staff, Ops o superusuario
por sí solo no concede acceso. HTML y CSV comparten el control. Cuando la
política de 2FA para staff está activa, el propietario debe verificar su sesión;
si no tiene dispositivo, se le dirige a configuración. La respuesta es privada
(`never_cache`) y solo admite GET.

## Alcance

El servicio `simulator.crm_metrics.build_metrics` solo consulta tablas existentes.
No hay modelos nuevos, migraciones, sincronizaciones, tareas programadas, llamadas
al proveedor, operaciones de trading ni escrituras financieras. El único cambio
a vistas previas existentes es un enlace en Ops, visible para el propietario.
Los cambios de ejecución y de valoración anteriores permanecen intactos.

El selector de período representa **fecha de registro del usuario en UTC**.
Se consulta toda la actividad acumulada de ese grupo hasta la hora del informe.
Un usuario antiguo con depósito nuevo no se convierte en un registro nuevo.
Al recargar se leen registros existentes y nuevos. No se duplica ni importa a
los usuarios. Las alertas pertenecen a los usuarios seleccionados, no al universo
completo cuando se ha filtrado por período/fuente/IB.

## Fuentes y definiciones

- Usuarios: tabla de autenticación existente (también puede incluir operadores
  que tengan un registro de usuario). No se borran ni excluyen clientes inactivos.
- Atribución: `ReferralAttribution` y `Referral`; Sub-IB identifica la existencia
  del vínculo actual en `IBNetworkLink`. El filtro de IB es atribución directa,
  no suma automáticamente todos los descendientes. Sin atribución se informa
  «Sin información», nunca se inventa fuente directa, UTM o campaña.
- FTD: primer depósito acreditado histórico del usuario. Luma requiere estado
  CREDITED, fecha de acreditación y asiento único DEPOSIT coincidente en usuario
  e importe. Los depósitos del proveedor histórico deben tener `credited=True`,
  fecha y monto positivo; se usa el monto confirmado cuando existe. Se excluyen
  compras de challenges, solicitudes pendientes y transferencias internas.
  Si una fila histórica comparte el mismo crédito wallet con Luma, cuenta una vez.
  Una fila Luma incompleta o inconsistente no se presenta como crédito confirmado.
- Conversión: usuarios con FTD / usuarios del grupo. Redepósito: usuarios con dos
  o más depósitos acreditados. Los eventos son los registros de origen, no cada
  webhook recibido. Días al FTD: mediana de las diferencias no negativas.
- KYC: estado actual y fecha de envío existentes. Las etapas del embudo son
  recuentos independientes; no suponen que una etapa cumpla la anterior.
- LTV observado: resultado acumulado con signo del `BrokerLedger`, dividido por
  los usuarios seleccionados. Solo asientos asociados a sus cuentas reales;
  excluye ajustes y asientos sin cuenta. Incluye contraparte (puede ser negativa)
  y costos asentados. No representa efectivo de tesorería ni una proyección;
  los costos/obligaciones fuera del libro no se imputan automáticamente.
- Actividad: aperturas registradas en `LotExecutionEvent`, aperturas/cierres en
  `Trade`, posiciones abiertas existentes y depósitos acreditados. Las fechas se
  deduplican para medir presencia, no para contabilizar dinero.
- Retención 30 d: actividad entre los días 30 inclusive y 60 exclusivo desde FTD,
  con denominador limitado a clientes que ya completaron 60 días. No se castigan
  cohortes inmaduras. Inactividad 30 d usa el último evento y clientes cuyo FTD
  tiene al menos 30 días; no afirma abandono definitivo.
- Cohortes: mes calendario UTC del FTD, últimas seis cohortes disponibles, meses
  0 a 3. Mes 0 es 100% por definición del depósito inicial; meses posteriores
  incompletos aparecen como «—», no como 0%.
- TraderScore: recuento de **cuentas** por clasificación actual, no usuarios. No
  dispara recalificación. Se muestran por separado las cuentas sin evaluación.
- Lotes: suma de eventos de apertura guardados; no se reconstruyen eventos
  ausentes del historial. Nunca se vuelve a ejecutar una operación para medirla.
- DEMO: solo clientes que tienen cuenta DEMO y actividad de esas cuentas. No
  representa depósitos ni ingresos monetarios reales. FTD/LTV se muestran como
  no aplicables. Registros/KYC siguen siendo datos del usuario.
- Alertas Luma: REVIEW y solicitudes QUOTED/REQUESTING/WAITING de más de 24 h se
  muestran por separado. Esperar instrucciones o pago no prueba fondos recibidos.
  Son alertas visuales al consultar; no constituyen un monitor con notificaciones.
- CPL/costo FTD: pendiente hasta tener gasto y atribución verificable. No se
  muestran cifras de ejemplo en el módulo de producción.

## Verificación y reversión

Pruebas: `python manage.py test simulator.tests.test_crm_metrics
simulator.tests.test_ops_dashboard simulator.tests.test_reporting_scope --noinput`.
La ejecución efectuada en esta entrega usa una base en memoria, red externa
bloqueada y correo/cache/canales aislados. Incluye comprobación de SELECT-only,
acceso, CSV, historial, deduplicación, IB y separación real/DEMO.

No se ha desplegado en el VPS. Para una publicación futura deben compararse los
archivos del servidor con la base de este cambio antes de aplicarlo; no se debe
sobrescribir una versión que haya cambiado. Se necesitan únicamente archivos del
módulo, enlace y ruta, y la publicación habitual de estáticos. No hay migraciones.

Para revertir, restaurar `simulator/urls.py` y la plantilla Ops desde el respaldo
de esta entrega y retirar únicamente los archivos nuevos del módulo. Nunca
restaurar una base de datos para revertir este panel de lectura.
