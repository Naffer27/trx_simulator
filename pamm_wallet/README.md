# Ensayo local de billeteras PAMM

Desde la raíz del proyecto en el Mac, con las dependencias instaladas en `.venv`, ejecuta

```sh
./.venv/bin/python -m pamm_wallet --persistente --open
```

El panel abre en `http://127.0.0.1:8765/`. Terminal muestra las cuentas de prueba y sus contraseñas. En el primer inicio se crean las billeteras ficticias y el fondo Atlas FX con USD 16.000. Los siguientes inicios recuperan los mismos usuarios, aportes, rescates, firmas y motivos de retirada. Puedes cerrar el servidor con Ctrl+C y volver a ejecutar el comando.

La base SQLite y el perfil de acceso se guardan juntos en `~/Library/Application Support/Money Broker/PAMM pruebas/`, fuera del repositorio. Para abrir otro ensayo puedes pasar una carpeta privada vacía a `--persistente`. Cierra antes el servidor que ocupa el puerto.

El ensayo utiliza `pamm_wallet.settings`, con `PAMM_ENABLED=False`. Para verificar el cierre de USD 17.600 brutos, los USD 300 de comisión y el rescate posterior en una base temporal independiente, ejecuta

```sh
./.venv/bin/python -m pamm_wallet --verify
```

## Recorrido desde el portal de pruebas

El panel en `/home/` usa la sesión de Money Broker local y su libro de billeteras en USD. Cada inversor ve sus fondos asignados, sus pagos y sus movimientos. Para probar con el fondo de USD 16.000:

1. Entra como `inversor-c`, deposita USD 1.000 ficticios, abre **Mis fondos → Atlas FX → Mi inversión** y solicita un aporte de USD 1.000.
2. Como `operador`, abre **Ops → PAMM → Atlas FX → Probar proveedor ficticio**, elige **Resultado neto cero** y envía la valoración a segunda firma. Confirma como `revisor`. El aporte se convierte en unidades al cierre.
3. Como `inversor-c`, solicita un rescate del 100 % para el siguiente período. Repite el cierre a resultado cero con ambos firmantes. Los USD 1.000 vuelven a tu billetera.
4. En **Retirar**, solicita USD 1.000. La billetera reserva el importe. En **Ops → Money Ops**, `operador` y `revisor` firman por separado. El inversor ve el importe, la comisión del retiro y el neto en **Mis retiros**.

Las firmas de cierre y de retiro son acciones distintas. Los extremos de depósito y pago usan un proveedor simulado en la base local. El retiro usa un destino ficticio fijo. La prueba de una pasarela externa, sus webhooks, OTP y entrega en red corresponde a su entorno de certificación.

## Proveedor ficticio

Entra como `operador` y abre **Ops → PAMM → Atlas FX → Probar proveedor ficticio**. Elige un escenario y pulsa **Ejecutar prueba**. Puedes repetirlo para ver los informes de compra y venta. Con USD 16.000 de apertura, el escenario de ejecución completa devuelve USD 17.600 después de dos costes de USD 5. Si cuadra el extracto, pulsa **Enviar valoración a segunda firma**. Entra como `revisor` para confirmar el cierre en Ops. El borrador conserva los informes ficticios y su referencia.

Para probar un rescate completo, solicítalo como `inversor-a` en **Mi inversión** durante el período siguiente. Prepara ese cierre con **Resultado neto cero para probar un rescate** y repite la segunda firma. El escenario de ejemplo abona USD 10.800 y deja USD 6.500 en el fondo. Los escenarios de rechazo, desconexión, parcial pendiente y diferencias en el extracto bloquean el envío a firma. Los escenarios de caída tras un llenado parcial y de confirmación perdida con consulta posterior conservan las referencias en la base del ensayo. Los escenarios rápidos se recrean en memoria.

## Sustituir el conector en pruebas

El ajuste local `PAMM_REHEARSAL_ADAPTER_FACTORY` selecciona la función que construye el adaptador. Hoy apunta a `pamm_wallet.fictitious_venue.make_venue`. La función recibe un `RehearsalContext` con la cuenta, el período, el saldo de apertura y el escenario. El conector que se construya para la cuenta de certificación debe implementar `PammABookAdapter` en `simulator/pamm_execution.py`. El portal de producción conserva el adaptador desconectado.

| Método del adaptador | Qué debe traducir de la API o FIX |
| --- | --- |
| `submit_market_order` | La cuenta, el instrumento, el sentido y las unidades a los identificadores y lotes del proveedor. Una referencia de cliente repetida debe identificar una única orden, incluso tras un reinicio. |
| `lookup_order` | La referencia local y externa, el estado, la cantidad ejecutada acumulada, el precio medio, el efecto de caja antes de costes y los costes acumulados en USD. Una consulta ambigua devuelve `unknown`. Solo una ausencia confirmada devuelve `not_found`. |
| `read_pool_valuation` | El extracto del corte anterior a los movimientos de inversores, con la cuenta, el período, una referencia estable, fecha con zona horaria, divisa, patrimonio, efectivo disponible, retenciones de efectivo y confirmación de posiciones cerradas. |

En la prueba de sustitución, un segundo adaptador conserva el estado entre consultas, cobra USD 2,50 por orden y mantiene USD 100 retenidos. Ops obtiene los importes del conector. Al preparar la segunda firma con ese adaptador, Ops únicamente consulta las órdenes existentes. La liquidación y la billetera usan la misma lógica con ambos adaptadores.

Para la certificación se necesitan el acceso al *sandbox*, la documentación de autenticación y reintentos, la cuenta autorizada, las especificaciones de instrumentos y un extracto de muestra. El adaptador debe aplicar el multiplicador y las conversiones de divisa del instrumento al normalizar el efecto de caja. Las credenciales pertenecen a la configuración privada del entorno. Este ensayo cubre una compra y una venta con el fondo en USD y sin posiciones abiertas al inicio ni al cierre. La operación continua del master y la valoración de posiciones abiertas requieren pruebas distintas con el proveedor elegido.

## Certificación de la API de liquidez

Para conectar la cuenta de pruebas del proveedor, implementa la interfaz `PammCertificationAdapter` de `simulator.pamm_execution`. La fábrica recibe el identificador `Pool.execution_account` y debe comprobar con el proveedor que la cuenta pertenece a su sandbox antes de declarar `environment = "sandbox"`. Configura el destino y las credenciales en el almacén privado de esa integración.

En una instancia persistente ya inicializada, el archivo privado `pamm-certificacion.json` se guarda junto a `instancia-pamm.json`, con el mismo propietario y modo `0600`. Asocia cada cuenta autorizada con la función instalada. Ejemplo de formato, con una ruta de módulo que reemplazará el integrador:

```json
{"ensayo-atlas-usd": "integracion_del_proveedor.pamm.crear_sandbox"}
```

Reinicia el servicio de ensayo para cargar la asignación. El ajuste afecta al fondo seleccionado. Las solicitudes de clientes conservan sus permisos, su billetera y sus firmas.

| Entrada del proveedor | Comportamiento en el portal de certificación |
| --- | --- |
| `sandbox_instruments` | El master opera con los símbolos autorizados, mínimo, máximo y paso en unidades. El adaptador aplica las reglas del contrato, margen y riesgo de la cuenta y normaliza las unidades. |
| `submit_market_order` y `lookup_order` | El panel del master guarda la instrucción antes de enviarla. El adaptador conserva la misma clave de cliente en sus reintentos y distingue una ausencia definitiva de una ejecución aún sin confirmar. |
| `read_period_orders` | El adaptador entrega una `PeriodOrderList` completa para el corte, incluida la última página. La referencia debe identificar el mismo extracto que devuelve `read_pool_valuation`. |
| `read_pool_valuation` | Ops contrasta órdenes, identificadores, unidades, costes, efecto de caja, margen retenido y patrimonio. Al firmar se compara otra vez el mismo corte, incluida su fecha original. Un cambio requiere revisar el borrador. |

**Recorrido.** El master abre su fondo, introduce el instrumento y las unidades y envía la orden de prueba. Para una confirmación pendiente usa **Reintentar esta referencia**. Ops abre **Conciliar extracto del proveedor**, revisa el detalle y envía el cierre a segunda firma. El revisor consulta el mismo extracto antes del abono. Una segunda firma repetida sobre el cierre confirmado recupera el resultado guardado.

**Alcance contable.** Esta versión admite fondos en USD que empiezan y terminan el corte sin posiciones abiertas. Acepta múltiples instrumentos y órdenes, incluidas cancelaciones definitivas con ejecución parcial y costes conocidos. Para mantener posiciones de un período a otro se requiere valoración de apertura y cierre por instrumento y conciliación del P&L no realizado. El adaptador también debe conciliar el efectivo de aportes, rescates y comisiones en la cuenta del proveedor con el patrimonio de apertura del fondo.

**Material para el alta.** Solicita al proveedor documentación y acceso a su sandbox, identificación de la cuenta, reglas de negociación y margen por símbolo, alcance de su clave idempotente, consulta de ejecuciones y un extracto completo con costes, moneda y hora de corte. Verifica la recepción de órdenes, la recuperación tras una confirmación perdida y el circuito de efectivo con su sandbox antes de decidir sobre producción.

La regresión independiente de proveedor se ejecuta en una base temporal del ensayo:

```sh
DJANGO_SETTINGS_MODULE=pamm_wallet.settings ./.venv/bin/python -B -m django test pamm_wallet.test_certification simulator.tests.test_pamm_execution --noinput
```

## Portal privado de pruebas en el VPS

El servicio `money-pamm-pruebas.service` ejecuta `python -m pamm_wallet.stage_server /var/lib/money-pamm-pruebas` en loopback, puerto 18765. El código y las dependencias se instalan en una versión independiente bajo `/opt/money-pamm-pruebas`. El directorio persistente contiene la base SQLite y el perfil privado de cuentas de prueba. Las actualizaciones deben conservar ambos. El portal usa cookies propias y el proveedor ficticio.

Con el túnel SSH abierto, visita `http://localhost:18765/`. El usuario `operador` entra por **Ops → PAMM → Atlas FX**, ejecuta la prueba del proveedor y prepara el cierre. El usuario `revisor` entra por el mismo menú y confirma con la segunda firma. El historial muestra quién preparó y quién aprobó cada cierre. **Money Ops** muestra la cola de retiros ficticios.

La instalación verifica el archivo del commit, prepara copias independientes de las bibliotecas de Python, ejecuta la suite PAMM y registra un servicio de systemd con usuario dinámico y acceso de red limitado a loopback. `deploy/verify_close.py` recorre los enlaces con sesiones de inversor, operador y revisor. Solo prepara el período 2 del ensayo inicial o comprueba el cierre ya firmado. Con `--read-only` únicamente verifica el historial.

## Interrumpir y reintentar un cierre de pruebas

Prepara un borrador en **Ops → PAMM**. La herramienta de ensayo usa el fondo, período, versión, solicitudes y valoración del borrador. Para observar un abono interrumpido, prepara un cierre con un rescate positivo o una comisión. El revisor debe ser una cuenta autorizada distinta de quien lo preparó.

En el VPS de pruebas, con los dos archivos de `deploy` juntos, ejecuta:

```bash
bash run_interrupt_trial.sh --reviewer revisor
```

Si hay varios borradores, añade `--fund "Atlas FX"`. Para repetir una ejecución concreta, conserva `--period N --revision R` con los valores del borrador. Una ejecución que apunta a una versión ya firmada muestra su estado y termina.

La herramienta respalda la base y el perfil antes del corte. Abre un proceso independiente con el usuario de pruebas, lo detiene entre la escritura de la segunda firma y el commit, y compara el estado contable desde una conexión nueva. Después aprueba el mismo borrador, reenvía la aprobación y comprueba abonos, firmas, unidades, billeteras y registros de pagos. El informe y el respaldo quedan juntos en un subdirectorio privado de la instancia.

### OANDA Practice y los dos primeros cierres

La reproducción usa una cuenta ficticia, una base temporal y el flujo de firmas de Ops. Ejecuta desde la raíz del repositorio:

```bash
python -m django test pamm_wallet.test_oanda_practice --settings=pamm_wallet.settings
```

El primer cierre conserva en Tesorería el saldo de 100.000 USD menos 0,0003 USD de pérdida. En el segundo, un miembro aporta 1.000 USD desde su billetera antes de la compra mínima de EUR/USD. El aporte permanece en la reserva del PAMM. Ops elige **a prorrata** o **solo inversor** antes del aporte y la regla se fija al emitir las unidades. El recibo de cada titular conserva su fracción de centavo. La prueba reproduce ambas opciones, la pérdida de confirmación de las órdenes, la revisión de un extracto cambiado y el reenvío de la segunda firma.

Para una cuenta demo reservada, asigna su identificador a `pamm_wallet.oanda_practice.venue.PracticeVenue` en el `pamm-certificacion.json` del portal privado. El fondo debe usar ese identificador como cuenta de ejecución. Para el segundo cierre, vincula la billetera de pruebas al fondo, selecciona la modalidad en Ops y confirma el aporte desde Mi inversión. Con el número del fondo y el período abierto, el siguiente comando **envía una compra demo y cierra ese mismo trade**. Solicita el token con entrada oculta.

```bash
python -m pamm_wallet.oanda_practice --portal "$PORTAL_PRIVADO" --pool "$FONDO" --period "$PERIODO"
```

El diario y los extractos quedan dentro del directorio privado del portal. Reanuda con el mismo fondo y período si se pierde un acuse. Una vez conciliado el extracto, el operador prepara el cierre y otro usuario autorizado lo confirma en Ops. Este recorrido cubre una cuenta plana de Tesorería y el primer aporte individual. Los períodos posteriores con varios inversores o posiciones abiertas requieren su propia conciliación.

## Conciliación interna y PostgreSQL de prueba

En el portal de ensayo, el personal autorizado puede abrir **Ops → Libro de comisiones → Conciliar** y elegir el cierre de un fondo. La vista es de solo lectura. Permite contrastar la apertura, los aportes, los rescates y la comisión del gestor y del bróker con las participaciones y los asientos registrados. El control distingue los cierres automáticos de las aprobaciones con dos personas.

Los cierres manuales y diarios del simulador vuelven a comprobar los movimientos contabilizados dentro de la misma transacción. Una diferencia anula la aprobación. Un aporte que ya compró unidades antes del corte forma parte de la apertura y queda fuera de las altas al cierre. En el modo de abono diario, cada recibo detalla el importe pagado a cartera. El control contrasta los lotes y los asientos de cada inversor con la salida del fondo, los rescates y la comisión correspondiente a la tarifa aceptada. Las ganancias abiertas quedan fuera del abono diario. El reintento del mismo cierre conserva los asientos.

El ensayo reproducible de abono a cartera usa un producto ECN ficticio, una base temporal y conexiones de red bloqueadas. Desde la raíz del proyecto se puede ejecutar con `PYTHONPATH=. ./.venv/bin/python -B pamm_wallet/deploy/daily_wallet/ensayo.py`. El comprobante del ensayo se guarda junto al script.

Para simular 60 períodos y la salida total, ejecuta desde la raíz de Money en una sesión sin ajustes externos de Django

```sh
./.venv/bin/python -B -m pamm_wallet.control
```

El ensayo produce un resumen JSON con USD ficticios. Parte de una base vacía y usa el proveedor simulado. Comprueba cada cierre y cada reintento, incluidos cuatro supuestos en los que falta una valoración válida. La diferencia global coteja el saldo de las carteras, el fondo y los ingresos del bróker con el capital inicial más los resultados acumulados.

Para ejecutar la batería completa con PostgreSQL, añade a PATH las herramientas de PostgreSQL 16 y usa un usuario sin privilegios

```sh
./.venv/bin/python -B -m pamm_wallet.control.postgres
```

El lanzador crea una instancia temporal sin puerto de red. En macOS se puede usar la opción `--mac-local` con un servidor de desarrollo ya iniciado en el socket local de `/tmp`. En ese caso crea y retira exclusivamente una base de prueba aleatoria del usuario local. El ensayo comprueba su identidad, propietario y conexión local. El portal ordinario sigue usando SQLite. La prueba con PostgreSQL no habilita operaciones reales.

Quedan fuera de este ensayo la conciliación con un extracto auténtico de la contraparte, el pago externo y la habilitación de capital real.
