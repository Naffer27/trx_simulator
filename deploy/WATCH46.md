# Centro 24/7 de Money

En Admin, abre **CORE OPERATIONS → Centro 24/7**. Ops y Metrics muestran el mismo resumen a quienes tienen permiso de Operaciones y segundo factor vigente. El enlace de entrada pasa por el inicio de sesión habitual y conserva el destino. Los administradores de Operaciones y el propietario pueden asumir y cerrar incidentes. Solo el propietario configura el calendario de ensayo y ejecuta el simulacro.

## Qué acredita cada señal

- El temporizador local consulta cada minuto los servicios, la base en modo lectura, el pulso de Celery, las copias, la cola por longitud, el disco, los certificados y la web de PAMM. Tras 180 segundos sin señal se desconoce el estado. Al reiniciarse, el observador registra el intervalo perdido. Actualiza el panel para consultar el ciclo más reciente.
- Money y Charts se verifican contra Nginx local con TLS y el nombre correcto. El WebSocket de prueba acepta la conexión y la cierra sin suscribirse. No verifica una operación autenticada, el DNS público ni la ruta desde Internet.
- Las dos cotizaciones de referencia proceden de la caché bajo demanda. Se verifica vigencia y origen. La ausencia de las tres claves figura como sin muestra. Solo si el símbolo se mantiene suscrito de forma continua se puede exigir su presencia con WATCH_EXPECT_BTCUSD o WATCH_EXPECT_EURUSD igual a 1 en la unidad. El intervalo FX excluye de viernes a las 17 a domingo a las 17 de Nueva York. No incluye festivos del proveedor.
- Primer ciclo del monitor de riesgo hasta 15 minutos. Conciliación de pagos, demoras de Tesorería y AML hasta 25 minutos. Solo se leen indicadores técnicos. Las nuevas demoras se refieren a detecciones y escaladas del último ciclo. Verificar el expediente en Tesorería antes de darlo por resuelto.
- Umbrales internos de aviso del monitor iniciales de 100 tareas en espera, menos de 14 días de certificado o menos del 15 % de disco libre. Por debajo del 5 % de disco el incidente es crítico. El diagnóstico privado responde 503 ante degradación. La ruta pública conserva su respuesta mínima.

## Turnos e incidentes

El calendario se repite cada semana en UTC. Selecciona dos puestos ficticios distintos por turno de ocho horas. Los huecos quedan visibles. El acuse admite 5, 10, 15 o 30 minutos desde la detección. Cada incidente conserva su plazo. Si hay una nueva caída antes del cierre se exige otro acuse. Los eventos de recuperación del buzón son simulados. El cierre requiere una señal recuperada y un observador vigente.

En el simulacro selecciona REAL o DEMO. El reloj de prueba registra detección, intento fallido, reintento, relevo, acuse y cierre. Ambos escenarios son ficticios y se mantienen fuera del registro de averías reales. El estado de los servicios compartidos se identifica como Común. No se leen cuentas para atribuir una avería a un libro.

## Operación

Usar las unidades money-watch46.service y money-watch46.timer con usuario trx_sim. Preparar el directorio privado .money-watch46 en la raíz de la instalación con modo 0700 y titular trx_sim. No publicarlo ni incluirlo en Git. El registro local conserva hasta 250 eventos recientes, el último ensayo y los casos pendientes. No sustituye al archivo de auditoría. Si falta el estado o el archivo está dañado, preservar el directorio, revisar el temporizador y recuperar la última copia válida antes de cerrar casos.

No hay transporte de notificaciones, guardias asignadas ni observador remoto. Para el siguiente hito se requiere autorizar un canal, demostrar la recepción y el acuse y medir la caída desde un equipo independiente. Para revertir, detener y deshabilitar únicamente el temporizador nuevo, retirar sus dos unidades y restaurar el perfil respaldado en una ventana sin actividad. Conservar el registro privado.
