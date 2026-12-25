# Registro y creación de cuentas

## Alcance

El registro y la DEMO siguen disponibles antes de verificar el correo, los términos y el KYC. La apertura de cuenta real conserva sus controles de correo, términos, restricciones y fondos. Los retiros mantienen sus propios controles. Esta versión no reclasifica usuarios históricos, fusiona correos ni mueve saldos existentes.

## Operación

- Ops y Metrics usan el mismo criterio de alta de clientes sin personal ni superusuarios. Para cotejar, elegir «Últimos 7 días» en Metrics, sin filtro de afiliado, origen o DEMO, y comparar el mismo instante. En Ops el resumen superior es global. Las listas por tipo de cuenta y los estados de verificación son dimensiones diferentes.
- Admin → Usuarios → cliente muestra los estados que cada empleado puede consultar. «Sin registro» cuenta como correo pendiente. El cliente puede solicitar el reenvío.
- Cada formulario de apertura lleva su propio identificador. Para solicitar otra cuenta de forma intencional, abrir nuevamente el catálogo. Una pestaña anterior al despliegue sin identificador consolida peticiones iguales de la misma sesión, producto e importe.
- El alta web se serializa en PostgreSQL para un mismo correo normalizado. Esto protege ese flujo, sin imponer una restricción nueva a importaciones o cuentas preexistentes.
- Los avisos al cliente y a la primera dirección de ADMINS se procesan por separado. Configurar ADMIN_EMAIL en el entorno. Un fallo al encolar se registra sin incluir el contenido del correo en las tablas nuevas.
- Ejecutar cada cinco minutos con el usuario de la aplicación «python manage.py retry_customer_notices --apply». Sin --apply solo informa de totales. Se procesan hasta 100 pendientes por pasada. Tras nueve intentos fallidos, revisar el servicio de cola y los avisos agotados. Los avisos encolados o cancelados se purgan a los 30 días. Los comprobantes de apertura se conservan para reconocer reintentos.
- «queued» confirma la entrega a Celery. La entrega al destinatario depende del servicio de correo y de los reintentos del trabajador. Si el proceso cae justo después de enviar el aviso y antes de registrar la entrega a la cola, se puede repetir el correo. La cuenta queda protegida por el comprobante independiente.

## Instalación y reversión

La migración simulator 0127 solo añade dos tablas vacías y sus índices. Probar antes en una copia de PostgreSQL. En caso de reversión detener el reintento de avisos, restaurar los archivos y recargar Daphne en ventana libre. Conservar las tablas y los registros nuevos. Comprobar siempre la coherencia del esquema antes de volver a publicar. No ejecutar una migración inversa sobre datos de clientes.
