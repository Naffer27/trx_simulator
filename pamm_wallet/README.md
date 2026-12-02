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

## Proveedor ficticio

Entra como `operador` y abre **Ops PAMM → Probar proveedor ficticio**. Elige un escenario y pulsa **Ejecutar prueba**. Puedes repetirlo para ver los informes de compra y venta. Con USD 16.000 de apertura, el escenario de ejecución completa devuelve USD 17.600 después de dos costes de USD 5. Si cuadra el extracto, pulsa **Enviar valoración a segunda firma**. Entra como `revisor` para confirmar el cierre en Ops. El borrador conserva los informes ficticios y su referencia.

Para probar un rescate completo, solicítalo como `inversor-a` en **Mi inversión** durante el período siguiente. Prepara ese cierre con **Resultado neto cero para probar un rescate** y repite la segunda firma. El escenario de ejemplo abona USD 10.800 y deja USD 6.500 en el fondo. Los escenarios de rechazo, desconexión, parcial pendiente y diferencias en el extracto bloquean el envío a firma. Las órdenes del ejercicio se simulan en memoria cada vez que se pulsa el botón.
