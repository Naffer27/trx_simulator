# Motor B-Book · Cierres y conciliación

## Alcance
La política de liquidación protegida está activa en DEMO. Los perfiles ECN, RETAIL, STANDARD y CRYPTO se ensayan únicamente con datos ficticios y una selección explícita de productos en los tests. La instalación no define BBOOK_PROTECTED_PRODUCTS, no modifica cuentas, no toca saldos históricos y no activa FIX ni requiere una LP. Se mantiene la política existente de fondeo y desafíos.

La lista de productos es una decisión del servidor. El código acepta únicamente un conjunto inmutable de tipos conocidos. Los valores de cliente, los comodines y los nombres desconocidos no habilitan la política. Cualquier activación futura para dinero real requiere una decisión separada y el mismo despliegue de configuración en los procesos de Charts y riesgo.

## Criterios verificables
- Los tres canales de cierre usan la misma protección. Si el saldo tras el resultado y la comisión es negativo, el diario del cliente registra el déficit a su favor y el del bróker registra la contrapartida negativa. Ambos apuntes se vinculan al cierre dentro de la transacción. No hay movimiento en la cartera.
- En una liquidación conjunta por stop out o un cierre forzado por Admin, los abonos netos preceden a las pérdidas. Una posición con resultado positivo de 60 y otra con resultado negativo de 150 sobre saldo de 100 dejan 10, independientemente de su orden inicial. Dos cierres manuales independientes siguen siendo operaciones distintas.
- El umbral de stop out sale de la cuenta. Se liquida por debajo del umbral, respetando la igualdad. La ausencia de un valor usa el 50 %. Las cotizaciones incompletas aplazan la liquidación.
- Los cierres individuales usan los bloqueos de cuenta y posición existentes. Si un cierre falla durante la liquidación automática protegida, se detiene el lote y se vuelve a valorar lo que queda. Los cierres ya confirmados se conservan.
- La comprobación de concurrencia de Charts y el proceso automático exige PostgreSQL. Debe existir una operación, una contrapartida y un único ajuste por déficit. Si falla el asiento del bróker, la transacción debe revertirse.

## Verificación
Ejecutar únicamente en una copia con base temporal, sin claves ni datos de cliente. La batería específica se encuentra en simulator.tests.test_book_b_settlement y la de DEMO en simulator.tests.test_margin_parity. Los resultados del laboratorio no acreditan la operación con dinero real. La revisión histórica y la aprobación de límites de exposición quedan separadas del cambio.
