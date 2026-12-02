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

Para probar un rescate completo, solicítalo como `inversor-a` en **Mi inversión** durante el período siguiente. Prepara ese cierre con **Resultado neto cero para probar un rescate** y repite la segunda firma. El escenario de ejemplo abona USD 10.800 y deja USD 6.500 en el fondo. Los escenarios de rechazo, desconexión, parcial pendiente y diferencias en el extracto bloquean el envío a firma. Las órdenes del ejercicio se simulan en memoria cada vez que se pulsa el botón.

## Sustituir el conector en pruebas

El ajuste local `PAMM_REHEARSAL_ADAPTER_FACTORY` selecciona la función que construye el adaptador. Hoy apunta a `pamm_wallet.fictitious_venue.make_venue`. La función recibe un `RehearsalContext` con la cuenta, el período, el saldo de apertura y el escenario. El conector que se construya para la cuenta de certificación debe implementar `PammABookAdapter` en `simulator/pamm_execution.py`. El portal de producción conserva el adaptador desconectado.

| Método del adaptador | Qué debe traducir de la API o FIX |
| --- | --- |
| `submit_market_order` | La cuenta, el instrumento, el sentido y las unidades a los identificadores y lotes del proveedor. Una referencia de cliente repetida debe identificar una única orden, incluso tras un reinicio. |
| `lookup_order` | La referencia local y externa, el estado, la cantidad ejecutada acumulada, el precio medio, el efecto de caja antes de costes y los costes acumulados en USD. Una consulta ambigua devuelve `unknown`. Solo una ausencia confirmada devuelve `not_found`. |
| `read_pool_valuation` | El extracto del corte anterior a los movimientos de inversores, con la cuenta, el período, una referencia estable, fecha con zona horaria, divisa, patrimonio, efectivo disponible, retenciones de efectivo y confirmación de posiciones cerradas. |

En la prueba de sustitución, un segundo adaptador conserva el estado entre consultas, cobra USD 2,50 por orden y mantiene USD 100 retenidos. Ops obtiene los importes del conector. Al preparar la segunda firma con ese adaptador, Ops únicamente consulta las órdenes existentes. La liquidación y la billetera usan la misma lógica con ambos adaptadores.

Para la certificación se necesitan el acceso al *sandbox*, la documentación de autenticación y reintentos, la cuenta autorizada, las especificaciones de instrumentos y un extracto de muestra. El adaptador debe aplicar el multiplicador y las conversiones de divisa del instrumento al normalizar el efecto de caja. Las credenciales pertenecen a la configuración privada del entorno. Este ensayo cubre una compra y una venta con el fondo en USD y sin posiciones abiertas al inicio ni al cierre. La operación continua del master y la valoración de posiciones abiertas requieren pruebas distintas con el proveedor elegido.

## Portal privado de pruebas en el VPS

El servicio `money-pamm-pruebas.service` ejecuta `python -m pamm_wallet.stage_server /var/lib/money-pamm-pruebas` en loopback, puerto 18765. El código y las dependencias se instalan en una versión independiente bajo `/opt/money-pamm-pruebas`. El directorio persistente contiene la base SQLite y el perfil privado de cuentas de prueba. Las actualizaciones deben conservar ambos. El portal usa cookies propias y el proveedor ficticio.

Con el túnel SSH abierto, visita `http://localhost:18765/`. El usuario `operador` entra por **Ops → PAMM → Atlas FX**, ejecuta la prueba del proveedor y prepara el cierre. El usuario `revisor` entra por el mismo menú y confirma con la segunda firma. El historial muestra quién preparó y quién aprobó cada cierre. **Money Ops** muestra la cola de retiros ficticios.

La instalación verifica el archivo del commit, prepara copias independientes de las bibliotecas de Python, ejecuta la suite PAMM y registra un servicio de systemd con usuario dinámico y acceso de red limitado a loopback. `deploy/verify_close.py` recorre los enlaces con sesiones de inversor, operador y revisor. Solo prepara el período 2 del ensayo inicial o comprueba el cierre ya firmado. Con `--read-only` únicamente verifica el historial.
