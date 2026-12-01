# Programa IB por volumen y porcentajes

## Regla implementada

El IB directo conserva su comisión completa por lote. Hasta cinco superiores
reciben un porcentaje adicional de esa comisión: 60/20/10/5/5 por defecto.
Con un lote elegible a $10, el directo genera $10 y sus superiores $6, $2,
$1, $0,50 y $0,50. El costo máximo de la red es $20, no $10.

Referencia comprobada: [Liquid Program One](https://liquidbrokers.kb.help/liquid-brokers-affiliate-program/).
Esto implementa el acuerdo por volumen; no replica excepciones de Liquid por
instrumento, cuenta o contrato. Conserva la definición actual de lote elegible
de Money y las tarifas PER_LOT existentes. No establece $10 para todos los IB.

## Configuración

- Dueño: Administración → Programas IB por porcentajes. También hay acceso
  desde Directorio IB → cambiar tarifa.
- Un programa sin IB seleccionado es general. Uno con IB seleccionado se
  aplica a la comisión directa de ese IB y a su cadena de superiores.
- Cada nivel admite 0 a 100%, hasta tres decimales; la suma no supera 100%.
- Guardar crea una versión con fecha de vigencia. No se permite reemplazar
  silenciosamente una versión editada desde otra ventana.
- La tarifa por lote se cambia con la pantalla ya existente del Directorio
  IB. Conserva sus permisos y genera una nueva versión de tarifa.
- Una versión con cinco ceros suspende nuevas comisiones de superiores en
  ese ámbito; no reactiva el cálculo antiguo ni cancela deudas anteriores.

## Historial y controles

Se eligen tarifa, programa y vínculos según la fecha original de ejecución.
Una operación antigua procesada con retraso conserva sus condiciones. Las
obligaciones ya generadas no se recalculan ni se duplican al reintentar.
El cálculo anterior por presupuesto/divisor permanece para los eventos sin
programa porcentual vigente en su fecha.

La base es el importe monetario congelado de la comisión directa, con su
redondeo original. Las fracciones subcentavo de superiores se acumulan con
aritmética exacta; los remanentes anteriores se conservan. No hay compresión
ni redistribución cuando falta un nivel o está congelado. No hay sexto nivel.
Demo, challenge y funded sintéticos no generan estas deudas pagables.

Una comisión directa retenida, cancelada o revertida detiene el nuevo cálculo
de superiores y queda pendiente de revisión. Esto no introduce reversiones
automáticas de obligaciones anteriores. La revisión, aprobación y pago
siguen pasando por la tesorería existente. Guardar un programa y calcular
obligaciones PENDING no modifica wallets, saldos, operaciones ni el ledger.

El vínculo `percentage_plan` y los snapshots en obligación/acumulación
identifican la versión y la base usadas. El tipo `SUB_IB_PER_LOT` se conserva
para integrarse con tesorería; su FK `rule` apunta a la tarifa directa y la
FK `percentage_plan` al programa aplicado.

## Instalación y activación

La migración 0108 solo añade estructura. No crea programas ni modifica
importes históricos. Primero respaldar código y base, comprobar las versiones
exactas, probar en una base aislada, aplicar 0108 y reiniciar los procesos
web y trabajadores que importan el motor. No ejecutar un barrido ni abonos
como prueba sobre cuentas reales.

Activación inicial explícita, con el ID del OwnerRoot comprobado:

```sh
python manage.py initialize_ib_percentage_plan --owner-id ID --reason 'Activación autorizada'
python manage.py initialize_ib_percentage_plan --owner-id ID --reason 'Activación autorizada' --apply
```

La primera orden es una vista previa. La segunda conserva las tarifas y
activa el programa general desde ese momento. Repetirla con la misma
configuración inicial no duplica versiones. Los cambios posteriores se
realizan desde administración. Nunca se admite una fecha retroactiva.

Si hay un incidente tras activar, detener el procesamiento IB y revisar
antes de revertir código. No borrar la migración, programas ni obligaciones
que ya tengan historia. Una versión de ceros permite suspender futuros
devengos sin borrar los anteriores.

## Validación

Pruebas: `simulator.tests.test_ib_percentage_plan`, `test_ib_network` y
`test_ib_per_lot_launch`. Las pruebas de concurrencia requieren PostgreSQL;
SQLite no verifica bloqueos entre procesos. La batería completa `test_ib*.py`
se compara con la copia previa, pues contiene fallos previos de textos del
portal y de la lista de tareas programadas.
