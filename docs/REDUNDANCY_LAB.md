# Money Broker · Laboratorio de redundancia

**Punto 39 · 50 % interno.** Este ensayo permite comprobar el relevo de PostgreSQL en una sola máquina. La redundancia entre servidores independientes queda pendiente.

## Ejecutar la prueba

Desde la carpeta del proyecto, sin privilegios de administrador, en un equipo de pruebas con Python 3.11 o superior, PostgreSQL 16 y 512 MiB libres en el directorio temporal, ejecutar

```sh
python3 -IB tests/test_redundancy_lab.py
python3 -IB deploy/scripts/redundancy_lab.py --simulate
```

El laboratorio busca los binarios de PostgreSQL 16 en las rutas habituales de Ubuntu o Homebrew. Si el sistema impide crear memoria compartida, debe usarse una terminal local con esa capacidad o un equipo Linux de pruebas. No necesita credenciales, conexiones a Money, claves de la LP, Docker ni acceso a Internet.

El programa crea sus propios directorios privados en la carpeta temporal del sistema. Usa sockets locales sin escucha TCP y descarta la configuración de PostgreSQL del entorno. No acepta direcciones de servidores, rutas de datos ni archivos de producción. Arranca al solicitar el ensayo y se detiene al terminar.

## Qué debe suceder

1. A arranca vacío. B obtiene una copia física y pasa a modo de solo lectura. A espera la aplicación de las escrituras en B.
2. Un registro de ensayo guarda cinco eventos ficticios. Con A activo, B debe rechazar la promoción.
3. Se pausa la aplicación de cambios en B y se genera una marca en el registro de PostgreSQL. Se detiene A. B sigue sin poder ascender hasta aplicar esa marca.
4. Una vez al día, B asume el servicio. Debe conservar las cinco entradas y el saldo de ensayo. Se crea una reserva C desde B. La instancia A permanece detenida.
5. El laboratorio reenvía el lote, intenta reutilizar una referencia con otro importe y envía dos veces en paralelo una segunda orden. B y C deben terminar con las mismas seis entradas, dos órdenes distintas, un retiro y 92.300 centavos ficticios.
6. Se detienen las instancias y se retiran los directorios de ensayo. Si no se puede comprobar la parada, se conserva el directorio afectado y se informa del error para revisión. No borrar archivos de una instancia que pueda seguir activa.

## Leer el resultado

| Campo | Resultado esperado |
|---|---|
| `result`, `cleaned` | `ok` y `true` tras finalizar y limpiar |
| `writer_guard`, `paused_guard` | `true` para ambos intentos de promoción rechazados |
| `concurrent_retry`, `conflict_rejected` | `true` para el reenvío simultáneo y la clave incompatible |
| `replays_ignored` | 6 reintentos reconocidos, incluidos cinco del lote inicial |
| `events`, `orders`, `withdrawals`, `cents` | 6, 2, 1 y 92300 en los dos nodos restantes |
| `reserve_rebuilt` | `true` cuando C ha aplicado los cambios y coincide con B |
| `promotion_seconds` | Tiempo de promoción local desde que B está al día hasta verificar sus datos. Excluye detección, espera, red y reconexión de clientes. |

Un código de salida distinto de cero indica un ensayo sin validar. La medición local no predice el tiempo de recuperación de Money.

## EUR/USD en la copia de pruebas

La suite aísla el generador de precios de fondo cuando el caso proporciona sus propias cotizaciones. Mantiene la detección de posiciones, la transmisión de precios, el cliente Redis y el cálculo del resultado. El caso de transición comprueba que un precio simulado deje de servir para valorar una posición y que un precio válido restablezca la valoración. La comprobación de aislamiento de Redis utiliza un servidor temporal propio.

Para reproducir las pruebas Django se requiere una copia desechable con PostgreSQL de ensayo, Redis exclusivo, correo en memoria y credenciales externas ausentes. Se incluyen en los módulos de pruebas de recuperación del feed, cobertura de posiciones y procedencia de precios. El comando del laboratorio de PostgreSQL funciona por separado.

## Qué falta para producción

El registro sintético verifica las reglas del ensayo. El motor de órdenes, Luma, las colas y las cuentas reales quedan fuera del laboratorio. Los siguientes hitos son preparar un segundo servidor independiente y ensayar el cambio de tráfico y el retorno con Money, Charts, PAMM, documentos, Redis y tareas. Antes de activar hay que validar el aislamiento del antiguo servidor, reconciliar los movimientos y aprobar límites de interrupción y pérdida de datos. La LP es independiente de este trabajo.
