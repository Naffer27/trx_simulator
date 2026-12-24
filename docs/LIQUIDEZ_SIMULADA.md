# Liquidez simulada de Money Broker

## Ensayar sin conectar una LP

En Admin abre Proveedores de liquidez → Ensayar liquidez. Requiere permiso para consultar proveedores y condiciones de instrumento, con los controles de acceso de Admin. Marca «Usar proveedor ficticio sin guardar» para practicar sin crear datos. Prueba USD/JPY, venta de 1 lote a 155. Con el contrato de 100.000, el nominal son 100.000 USD y el coste de 2 pips son 2.000 JPY, aproximadamente 12,90 USD. En ejecución parcial de 0,4 lotes quedan 60.000 USD pendientes. Un rechazo o una desconexión conserva el volumen completo pendiente. Los cruces requieren el precio ficticio del par de conversión indicado.

Los ensayos son cálculos bajo demanda. No escriben órdenes, decisiones, apuntes ni movimientos de cuenta. No reenvían el remanente y no aparecen como operaciones en Ops.

## Configurar condiciones

En la ficha del proveedor se definen símbolos, spread en pips y capacidad máxima por orden en USD. Se admiten XAUUSD y XAU/USD. La ficha de cada instrumento permite indicar disponibilidad, mínimo, máximo, paso, límite, spread, deslizamiento y comisión en USD por lote. Solo se usan estas condiciones adicionales en DEMO y en los ensayos. Un instrumento sin regla hereda el spread y el límite del proveedor.

La comparación utiliza el coste total de los lotes solicitados. A igualdad de coste se elige el menor límite suficiente y después el nombre. El tope es por orden y no reserva crédito acumulado. La valoración observacional utiliza la misma conversión que margen. Si falta la tasa, se omite la simulación. Se usa el contrato congelado de la posición DEMO. Los precios ficticios del formulario nunca alimentan Charts.

## Control y conciliación

Ops abarca todas las cuentas del filtro, incluso las que exceden las 300 filas visibles. Metrics aplica los filtros de registro, fuente, afiliado y ámbito de su cohorte. No se suman como USD los importes de la versión anterior del motor. El nominal histórico acumulado tampoco mide la exposición abierta. Las alertas señalan cierres con decisión sin apunte, apuntes duplicados, diferencias de signo o cantidad y asociaciones incoherentes. La revisión es de solo lectura. Un aviso se investiga antes de cualquier ajuste.

La migración 0123 solo añade la tabla de condiciones por instrumento. La publicación no activa ROUTING_ENGINE_ENABLED ni LIQUIDITY_ENGINE_ENABLED. Los apuntes son del simulador. Para la fase externa quedan el contrato y límites de crédito, las especificaciones de símbolos, el adaptador del proveedor, la certificación de sesiones, las confirmaciones, la recuperación y la conciliación contra extractos de la LP. No se permite asumir una cobertura real a partir de este informe.
