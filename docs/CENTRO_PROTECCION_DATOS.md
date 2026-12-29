# Centro de Protección de Datos · Money Broker

Admin → Compliance → Centro de Protección de Datos. La entrada usa la ruta de Admin configurada en cada entorno. Ops y Metrics muestran solo totales globales a personal autorizado.

## Acceso

Se requiere personal activo con segundo factor confirmado y sesión vigente. El catálogo añade seis permisos sin asignarlos. Para ver el centro se usa view_privacy_center. Añadir manage_privacy para proponer o registrar, approve_privacy para la segunda firma y export_privacy para totales CSV. Una persona no puede firmar su propia propuesta. La cuenta de superadministración conserva el comportamiento de Django.

La ficha de identidad oculta el número. El permiso reveal_kyc_number exige además acceso a la ficha y un expediente ajeno. El titular puede consultar sus propios archivos. El revisor de identidad conserva los originales. Para otro lector se necesitan view_kycprofile y view_kyc_original. El centro documenta actor, fecha, referencia, acción y resultado sin guardar números de documento, imágenes o destinatarios en esos eventos. El CSV agrupa por categoría y resultado.

## Conservación sin ejecución

Los responsables de cada categoría deben justificar plazos en el expediente interno de la organización. Usar una referencia como PD-123. Ningún plazo viene preasignado. La validez del domicilio es independiente. Para acceso y rectificación, registrar el ID interno del objeto y tramitar la respuesta por el canal autorizado. Reservar impide simular una disposición sobre la misma categoría e ID. Levantar una reserva exige otro firmante. Rechazar las solicitudes obsoletas antes de volver a presentarlas.

Solo se evalúan identidad y domicilio rechazados con fechas completas y plazo aprobado cumplido, sin reservas ni trámites pendientes sobre ese objeto. Se revisa la misma versión al firmar. El plazo cuenta desde la última fecha registrada para el ensayo. La firma registra una simulación. El sistema no ejecuta supresiones, anonimización ni cambios a fondos o expedientes. La política definitiva y la retención de copias requieren aprobación independiente.

## Cifrado y recuperación

En staging y producción los nuevos envíos web cifran el número y los originales mediante Fernet. Se asocian al ID de expediente, versión y campo. Se utiliza el servicio de claves de domicilio existente como primera generación. El archivo opcional /etc/money-kyc/identity.keys debe ser regular y propiedad de root con acceso limitado al servicio, modo 0640, una clave Fernet por línea, la nueva primero. Conservar las anteriores y la clave inicial para poder restaurar. Guardar las claves por separado del respaldo y fuera de Git. Desarrollo requiere PRIVACY_TEST_KEYS para ensayar el cifrado con claves ficticias. Jamás colocar claves reales en pruebas. Una clave ausente o inválida en el servicio impide el nuevo envío protegido.

Los archivos anteriores conservan el formato original. Al reemplazar una ficha antigua, se guarda una referencia cifrada a su versión. Los archivos que ya estaban desvinculados no se atribuyen automáticamente. El buscador de huérfanos es un diagnóstico independiente de la pantalla de recuentos. Usar en una copia autorizada de desarrollo con claves de ensayo, datos y medios restaurados. Ejecutar python manage.py privacy_check --files. Comprobar cantidades, ausentes y accesos con clave anterior y con ambas claves. El diagnóstico sin --files solo cuenta sesiones, actividad y desafíos caducados. No programar limpiezas.

La migración 0144 crea cuatro tablas independientes. No reconvertir históricos ni retroceder a lectores antiguos después de aceptar un envío cifrado. Ante una incidencia posterior, conservar tablas, medios, claves y reservas. Pausar las nuevas cargas y restaurar una versión compatible en un entorno aislado antes de reabrirlas. La migración histórica, retirada definitiva de claves, política legal y recuperación integral externa quedan fuera de este cambio.
