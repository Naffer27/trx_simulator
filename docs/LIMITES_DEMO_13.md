# Money Broker · Límites de exposición de práctica

La migración 0126 agrega una tabla de revisiones vacía. El despliegue no asigna límites a nadie. Solo se evalúan estas reglas cuando el motor de órdenes ya identificó una cuenta DEMO. Se mantienen los nueve controles previos, las reglas de margen y todos los controles de producto. No se altera el tratamiento anterior de real, desafíos ni fondeo.

## Operación en Admin

1. Entrar en Risk rules → Límites de exposición · DEMO, o utilizar el vínculo del panel de riesgo DEMO. La consulta requiere permisos de consulta de RiskRule y BrokerSnapshot. Para publicar se necesitan también los permisos de cambio de ambos modelos.
2. Seleccionar una cuenta de práctica, un titular por ID de usuario de Money, un símbolo del catálogo o el ID de un IB (Referral). El asterisco en Cliente o IB crea un límite por grupo para todos los titulares o para cada afiliado. El criterio de titular es la cuenta de usuario y no intenta vincular varias identidades.
3. Introducir lotes brutos, nominal bruto en USD o ambos. El valor nominal usa el mismo precio, conversión y tamaño contractual del motor. La suma de lotes mezcla instrumentos y no representa un importe monetario. Las reglas de símbolo, cuenta, titular y red se comprueban conjuntamente. Una regla particular no amplía el cupo general.
4. Empezar en Observar, simular y comprobar los grupos afectados. Para aplicar, confirmar la simulación en menos de diez minutos. El aviso de uso es configurable y solo se muestra en el panel. Bloquear excesos permite igualar el máximo y rechaza rebasarlo. Una orden pendiente consume exposición al ejecutarse. Se vuelve a comprobar bajo el mismo bloqueo de apertura que las órdenes de mercado. Las ventas y compras se suman en bruto. Los cierres permanecen disponibles.
5. En la cuenta DEMO se puede partir del importe histórico de Max Exposure. La publicación con USD sincroniza ese campo con la versión confirmada. Los valores históricos que nunca se publicaron pueden proceder de una fracción del saldo. No convertirlos masivamente en topes. Si se detecta una divergencia con la revisión publicada, el motor impide nuevas aperturas de esa cuenta hasta revisar el valor.
6. Para revertir elegir Recuperar en el historial, revisar, simular y confirmar. Para retirar una regla seleccionar Desactivado con los topes vacíos. Si se retira el tope en USD de la cuenta, su referencia anterior se restituye. Revisar que no queden reglas más generales activas.

## Grupos, auditoría y alcance

El afiliado directo y cada superior reciben la exposición de cada cuenta una sola vez dentro de su propio grupo. Los clientes sin atribución conservan el resto de los controles. Los avisos y rechazos se registran en AuditLog bajo demo.exposure.limit. El historial muestra las 50 publicaciones más recientes y los últimos 25 avisos. Una nueva publicación conserva las revisiones anteriores.

Este control es interno. Las aprobaciones para producción, los límites comerciales por producto y el crédito y las ejecuciones del proveedor quedan fuera de este despliegue. No se habilita ningún envío externo ni se alteran saldos al publicar una regla.
