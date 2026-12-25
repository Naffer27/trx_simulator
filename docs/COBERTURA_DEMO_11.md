# Cobertura automática de exposición · DEMO

En Admin, abrir **Proveedores de liquidez → Cobertura automática · DEMO**.
Solo hay una mesa y un proveedor ficticio. El proceso empieza en pausa, sin cupo, sin reglas y sin reservar capital. Guarda por separado el inventario simulado y cada respuesta de la contraparte local FIX 4.4. Las posiciones de los clientes y el cálculo oficial de riesgo permanecen íntegros.

## Uso

1. Un superadministrador con doble factor configura en USD el límite a conservar en Libro B por instrumento, el porcentaje del exceso a cubrir, el cupo global de la mesa y la respuesta simulada. Guardar un instrumento sustituye su regla y actualiza el cupo común. La revisión protege contra formularios obsoletos.
2. Iniciar la simulación. El comando de Django `hedge_demo_tick` procesa una pasada por minuto en el VPS. **Calcular ahora** ejecuta una pasada adicional. El bloqueo transaccional de PostgreSQL serializa ambos procesos y las ediciones. Un retraso de más de 150 segundos se marca en el panel. Ops y Metrics muestran el resumen en el ámbito DEMO para personal autorizado.
3. Para retirar una cobertura, poner su porcentaje en cero y comprobar el inventario tras el siguiente ciclo. **Pausar ahora** conserva el inventario y bloquea los ciclos siguientes. Un rechazo, parcial o falta de confirmación requiere pausar, revisar el informe y conciliar la simulación antes de reanudar. El escenario de desconexión local se corta antes de ejecutar. Este criterio solo sirve para el simulador.
4. Para comprobar el acceso y el historial, consultar el panel y los eventos de la mesa. Los identificadores FIX son ficticios. Los últimos 40 eventos son visibles en el panel. El historial completo se conserva en la tabla de eventos.

## Cálculo y límites

Se compensan las unidades compradas y vendidas del mismo instrumento DEMO usando el contrato guardado en cada posición. Se valora en USD con cotización validada de hasta 15 segundos. Los cruces requieren conversión vigente. Un símbolo sin valoración, cerrado o no apto queda en alerta. Una reserva incierta bloquea nuevos incrementos.

Se cubre la fracción elegida del exceso absoluto sobre el límite, en el sentido de la posición neta de clientes para compensar la posición contraria del intermediario. El volumen se redondea hacia abajo al paso de lote de la contraparte ficticia. Se reducen posiciones antes de aumentar otras. Un cambio de sentido pasa por cero. El reparto del cupo global usa el orden alfabético de los instrumentos. Se considera el valor al precio medio, no el coste de ejecución. La exposición puede superar transitoriamente el cupo si faltan precios, cambia el precio, hay límites de volumen o no se confirma una reducción.

Las evaluaciones históricas por orden y las etiquetas de candidato se conservan para auditoría. El conteo de tramos compatibles en Ops es un diagnóstico por filtro con precios de evaluación. El inventario de la mesa se calcula con posiciones abiertas DEMO y precios vigentes. Solo las respuestas del simulador actualizan ese inventario. Las capturas anteriores de exposición quedan identificadas como legacy.

## Despliegue y límites del ensayo

Migración 0125. Agrega HedgeDesk y HedgeEvent, identifica el ámbito de BrokerSnapshot y conserva por separado los perfiles de cada clase. Ante una reversión de código se mantienen el esquema y los registros. No revertir la clave de perfiles con capturas nuevas sin verificar duplicados.

La puesta en marcha del VPS programa un único trabajo en /etc/cron.d/mb-hedge-demo, bajo el usuario del servicio de Money. El comando puede ejecutarse localmente con el entorno de pruebas de Django. Sin configuración devuelve pausa. El simulador no se conecta a la LP. Siguen pendientes el contrato del proveedor, sus condiciones y sesiones FIX, límites y garantías reales, certificación, recuperación de confirmaciones pendientes y conciliación externa de posiciones, operaciones, comisiones y resultados.
