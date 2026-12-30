# Centro de Respaldos y Recuperación

En Admin, abrir Operaciones y luego Centro de Respaldos y Recuperación. El enlace también aparece en Ops y Metrics para personal con acceso a Operaciones, sesión vigente y doble factor. No hay descargas, botones de restauración ni acciones que alteren la base.

## Lectura del centro

- Cada tarea presenta el último intento y el último éxito, en UTC. Un intento fallido posterior o simultáneo al éxito requiere revisión. Un fallo de escritura del propio registro puede dejar una marca anterior. Contrastar también el estado de los servicios y su salida en el diario del sistema.
- El envío comprueba la huella del volcado al origen y después de la descarga. Se compara con la identidad, fecha, huella y tamaño del último volcado. Una copia nueva tiene dos horas para transferirse antes de alertar por desajuste. El plazo predeterminado de antigüedad es de 36 horas, configurable por tarea. Los registros anteriores a esta versión carecen de algunos campos hasta el siguiente ciclo.
- El recuento local se mide después de la rotación y se contrasta con la retención configurada. El recuento de archivos se verifica al crear el archivo. En producción se avisa ante inventario vacío o una caída superior al 50 % frente al mayor recuento registrado. Una reducción intencional también requiere revisión. Preservar los respaldos previos ante anomalías.
- Las alertas se consultan al cargar el panel. El centro no usa correo ni inicia copias desde la web.

## Ensayo técnico semanal

El temporizador money-recovery-lab.timer ejecuta el domingo a las 06:20 UTC, con un margen de cinco minutos. Usa un clúster temporal sin escucha TCP, PostgreSQL y migraciones básicas de Django. El entorno del proceso se reconstruye sin la configuración de producción. Se ensayan los scripts de respaldo, traslado a un directorio local con rclone, extracción de tres archivos ficticios y restauración de ambas fuentes. Se validan 10.000 asientos sintéticos y sus referencias. El ensayo no utiliza las credenciales del destino externo. Se guardan los últimos doce resultados, sin nombres de bases, documentos ni clientes. Más de ocho días sin ensayo satisfactorio requiere revisión.

Para repetir las pruebas de integración en un host de pruebas con initdb, PostgreSQL 16, Django, Bash, rclone y flock, usar una cuenta sin privilegios y la variable RESTORE_DRILL_TEST_REAL_PG=1. En una copia se puede ejecutar directamente con el intérprete del entorno virtual y las opciones -IB, seguidas de deploy/scripts/recovery_lab.py. No pasar parámetros de base ni rutas remotas.

## Evidencia independiente

La administración del servidor puede mantener /etc/money-recovery/review.json como archivo regular de root sin permisos de escritura de grupo ni de otros. Guardar en un directorio de root y conceder solo lectura al servicio. Un objeto JSON vacío deja todas las verificaciones pendientes. Para cada control, registrar exclusivamente la fecha UTC de evidencia comprobada, en formato ISO 8601. La constancia vence a los 90 días. El informe de respaldo y las autorizaciones se conservan por separado, sin claves en Git. Nunca completar por el solo hecho de que la tarea diaria terminó.

| Campo | Evidencia que corresponde verificar |
| --- | --- |
| retention | Inventario de versiones locales y remotas, plazos y prueba de lectura de una versión antigua |
| isolated | Independencia del almacenamiento ante pérdida del servidor y de sus credenciales |
| encryption | Cifrado en tránsito y reposo, permisos efectivos y revisión de accesos |
| immutable | Protección contra eliminación o copia desconectada comprobada |
| keys | Acceso de recuperación autorizado y separado del almacenamiento de las copias |
| roles | Roles globales de PostgreSQL, configuración, secretos recuperables, versiones, colas y servicios |
| coverage | Inventario contrastado de Money, PAMM y Luma, con responsables y objetivos de recuperación |
| restore | Ensayo autorizado de la copia externa completa y evidencia de conciliación y adjuntos |

## Incidencias y recuperación integral

1. Conservar el último éxito. Comprobar el código de salida de los tres servicios, espacio, permisos y fechas sin mostrar datos sensibles. Investigar primero el origen si el envío no coincide.
2. Si hay que recuperar una copia real, usar una máquina aislada con autorización específica, discos cifrados y salidas a pagos, órdenes, correos y tareas deshabilitadas. No restaurar sobre Money ni emplear el laboratorio sintético para abrir datos reales.
3. Comprobar origen, antigüedad, huella y versión. Restaurar los objetos globales necesarios, la base y sus archivos en destinos vacíos. Comprobar migraciones, conciliación por moneda, integridad y referencias de documentos. Revisar movimientos entre las distintas horas de corte.
4. Registrar el último instante recuperable y la duración completa. Contrastar con los objetivos aprobados. Tratar la puesta en servicio de un nuevo servidor como recuperación ante desastres, punto 43.
