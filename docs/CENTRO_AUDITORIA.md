# Centro de Auditoría · operación y recuperación

Admin → Compliance → Centro de Auditoría. También accesible desde los dos registros históricos. No otorga permisos. Se exige sesión de personal con segundo factor y lectura de ambos registros. La exportación CSV exige además export_audit_center y la gestión manage_audit_center. La rotación exige dos superadministradores distintos y una orden separada. Las consultas de Admin, los cambios, las firmas, las exportaciones y las incidencias se anotan en AuditActivity.

## Al activar

La migración 0143 crea siete tablas vacías sin alterar las cuentas. Recargar Daphne y el trabajador Celery en ventana libre. Beat conserva la programación. La tarea simulator.cleanup_audit_log de las 02:00 UTC ignora el antiguo argumento de 30 días. Nunca borra eventos. Verificar en Ops el primer ciclo posterior a la activación. Sin plazo aprobado las filas siguen en línea. Elegir los días según la política que apruebe Cumplimiento. Se trata de la edad para copiar al archivo, no de un plazo legal de eliminación.

## Flujo

1. Proponer un plazo por registro y documentar la referencia de aprobación. Otra persona revisa y firma. Una pausa detiene las copias de ese origen y deja sin efecto las autorizaciones de rotación anteriores. Las reservas se mantienen y requieren a otra persona para levantarlas.
2. El proceso copia hasta 250 evidencias por origen y ciclo en la misma base, verifica el lote y revisa un lote anterior. No sustituye la copia independiente. Comparar periódicamente los volúmenes de entrada y de archivo. Si el atraso aumenta, ajustar la frecuencia con operaciones. El historial reúne ambos orígenes, evita duplicar la fila en línea y mantiene separados REAL, DEMO, fondeo y eventos generales sin clasificación de cuenta. Las referencias dependen de la información disponible en cada evento. El CSV contiene la página visible, sin los campos privados de detalle.
3. Si falla la escritura se intenta guardar el evento en la cola de la misma transacción. Un rollback también revierte el ticket. Si falla toda la base, el intento puede aparecer solo en el registro técnico como audit.retry_unavailable. Revisar los registros del servicio y conciliar con las fuentes antes de declarar el historial completo. No reconstruir hechos sin evidencia. Se recuperan hasta 50 por ciclo. Tras cinco intentos, resolver la causa y reprogramar desde el Centro. La recuperación escribe únicamente en las bitácoras. Nunca repite operaciones.
4. Para una reserva, usar el número del evento y su origen. Si falta una fila, revisar tanto las fuentes como la bitácora de incidencias. Las decisiones de riesgo, exposición y estrés que se usan como historial funcional se conservan en línea.

## Procedimiento de operador

La orden de gestión audit_archive usa un directorio privado del operador (0700) y un archivo exclusivo (0600). El contenido firmado puede contener datos personales. Usar un destino privado cifrado, con acceso restringido, y una copia independiente. La firma comprueba integridad y origen, no cifra el archivo. La recuperación exige una clave de firma compatible. Mantener la custodia de claves y probar la lectura antes de rotarlas.

- export con --file y --batch genera y vuelve a leer la copia de un lote. Verificar el archivo en el destino independiente con verify y --file.
- restore con --file y --confirm seguido del UUID repara las tablas de archivo sin insertar operaciones ni volver a crear los registros de origen. Se puede repetir. Probar primero en un entorno aislado autorizado.
- retry recupera solo las evidencias pendientes. Revisar el recuento de pendientes y el ciclo posterior en Ops.
- retire está reservado a operaciones autorizadas después de confirmar externamente el respaldo independiente, la política y la ausencia de obligaciones de conservación. Por defecto no hay rotación. Se requieren solicitud y segunda firma en el Centro, --file y --confirm con UUID. Solo retira filas idénticas de AuditLog, nunca BrokerAuditEvent. Comprueba el archivo firmado, la copia interna, la política vigente y las reservas. El programa no acredita por sí mismo que el fichero esté custodiado fuera del servidor. No existe eliminación definitiva del archivo desde la web.

Ante una anomalía, pausar el archivo, preservar las reservas y revisar la bitácora. Para volver a una versión anterior, impedir primero la ejecución de la antigua tarea de borrado. Conservar las tablas y copias de evidencia.
