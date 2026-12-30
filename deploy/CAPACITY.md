# Punto 44 · Centro de Carga y Escalabilidad

En Admin, abre **Core Operations → Centro de Carga y Escalabilidad**.
El equipo de Operaciones entra con su permiso habitual, sesión vigente y doble factor. Solo el propietario puede guardar el número de usuarios, los minutos sostenidos y la meta de apertura p95 como borrador. Dejar un campo vacío retira esa referencia. Se compara el último escalón con el borrador, sin modificar límites de cuentas ni disparar ensayos.

El informe contiene agregados de una ejecución local. La fecha es el inicio UTC del recorrido, tras preparar la base. El panel pone el avance interno en 75 % cuando se validan los tres escalones de 10, 25 y 50 y al menos 1.800 segundos en el último nivel. Esta referencia de proyecto no certifica capacidad productiva ni constituye un acuerdo de servicio.

## Reproducir en un laboratorio de desarrollo

Usar una copia limpia y desechable del código completo con sus pruebas, sin .git, .env, datos privados, SQLite ni secretos. Ejecutar como usuario normal en un equipo de desarrollo fuera de /opt, con un entorno virtual aparte, Python 3.12 o 3.13, PostgreSQL 16 de laboratorio en socket local /tmp (puerto 5432), comandos de PostgreSQL 16 y redis-server en PATH. El usuario local debe poder crear y retirar bases temporales. Reservar conexiones para la prueba. No emplear un servidor que atienda clientes.

~~~sh
python3 -m pip install -r load_tests/requirements-load-test.txt
sh load_tests/run_load_test.sh --levels 2 --hold 3
sh load_tests/run_load_test.sh --levels 10,25,50 --hold 1800
~~~

Para repetir el perfil de producción en la copia, generar el árbol con deploy/scripts/production.py build en un destino nuevo y añadir los tests y el directorio load_tests desde **la misma versión** antes de invocar el comando. El despliegue web excluye los generadores. No apuntar a un sitio real ni modificar LOAD_TEST_MODE. Los nombres de los generadores antiguos se conservan como avisos de retirada.

- Hasta tres niveles crecientes de 1 a 50 usuarios. El último dura de 1 a 1.800 segundos. Las etapas iniciales realizan dos rondas cortas. El bucle completa la última ronda y cierra conexiones antes de registrar la duración.
- El parámetro opcional --p95-ms exige un máximo por escalón entre 1 y 30.000 ms. Cero deja la meta sin evaluar. El borrador del Admin se mantiene separado del ejecutor.
- Se reserva un único ensayo por usuario local y se comprueban las conexiones disponibles. Dos pruebas simultáneas que comparten el mismo PostgreSQL pueden agotar sus conexiones aunque usen bases distintas. Detener con Control+C y esperar la limpieza. El proceso limita el tiempo de espera, usa una base de nombre aleatorio y verifica su identificador antes de retirarla. Redis usa un socket privado y trabaja sin puerto TCP.
- Un fallo de autenticación, límite HTTP, aviso inesperado, tiempo de espera, respuesta incompleta, precio incorrecto, cambio de saldo sin justificar o reintento duplicado interrumpe el ensayo. Revisar localmente la etapa y el código de respuesta. Conservar la última medición válida y registrar por separado el incidente. Un corte eléctrico o un cierre forzado requiere verificar la limpieza manualmente, siempre identificando la base de prueba por nombre e identificador.
- Una ejecución válida deja un archivo result-*.json con el prefijo SHA-256 del contenido en su nombre. Para una nueva publicación, validar la huella del escenario, el perfil y los recuentos. Incluir en simulator/load_evidence.json el objeto con las claves sha256 (huella completa del archivo original) y sample (su contenido JSON). Repetir las pruebas de Admin y el perfil de despliegue antes de promoverlo. La huella detecta cambios accidentales, no acredita la procedencia del archivo.

## Interpretación y siguientes pasos

Se crea una identidad y una DEMO por participante, con acceso por contraseña temporal simplificada y verificación CSRF. La sesión alimenta dos conexiones ASGI, gráfico de EUR/USD y lista de precios. Se prueban historial, pendientes, cancelaciones, confirmación y ejecución de una apertura, cierre y un segundo intento de cierre que debe rechazarse. Se reconecta el grupo. La fase sostenida alterna cotizaciones sintéticas, consulta de cartera, pulso de Charts y una tarea de Celery en memoria. Los 30 minutos corresponden a esta fase, no a una apertura continua de órdenes.

El p95 de apertura va desde el envío hasta la confirmación de ejecución. La consulta de bloqueo incluye tanto espera como ejecución SQL. La entrega de precio mide hasta que cada gráfico recibe la cotización esperada. La CPU media corresponde al proceso local y puede exceder el 100 % al usar varios núcleos. La memoria máxima acumula los escalones. El consumo de Redis se toma al final de cada etapa. El ensayo verifica que las conexiones vuelvan a cero, contrasta el cierre de cada cuenta con su libro y comprueba las contrapartidas. El total de cuentas suma los tres niveles. La concurrencia máxima corresponde a un único nivel.

Para cerrar el 25 % pendiente, acordar el volumen, las latencias y la reserva de capacidad. Repetir con datos sintéticos representativos en preproducción comparable, generador separado, navegador, red, TLS, Nginx, Daphne, trabajadores y colas distribuidas. Comparar una y varias instancias, picos sostenidos de órdenes y reconexiones, saturación, recuperación y conciliación final sin duplicar trabajo. Medir latencias de LP y pagos solo en sus entornos de prueba autorizados si se incluyen en el alcance.
