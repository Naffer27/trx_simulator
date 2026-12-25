# Punto 10 · Libro A y modelo híbrido en el laboratorio

El módulo de Admin simula una distribución y su cierre con precios ficticios. La regla inicial deja todo en Libro B. Publicar en el laboratorio solo añade una versión de simulación. Los procesos que reciben órdenes de clientes no consultan estas reglas. Los resultados del ejercicio se guardan separados de las cuentas y del libro contable del bróker.

## Recorrido de prueba

1. En Admin abre Proveedores de liquidez y entra en el laboratorio híbrido con segundo factor. Se necesitan permisos para consultar proveedores y reglas por instrumento. Para guardar un ensayo o una regla hace falta también permiso de modificación del proveedor.
2. Para probar una regla acotada, selecciona cuenta, introduce SIM-01, elige EUR/USD y asigna 50 % al Libro A simulado. Las reglas de cuenta tienen prioridad sobre las de grupo y las generales. Dentro de cada nivel se busca primero el símbolo y después el comodín. Revertir genera otra versión.
3. Ensaya 1 lote con ejecución completa. Las dos partes deben marcar 0,50 lotes. Repite con ejecución parcial de 0,20. Quedan 0,30 sin ejecutar del tramo A y 0,80 de exposición simulada tras la apertura. Un tramo incompatible con los lotes del instrumento se rechaza.
4. Comprueba rechazo, duplicado, desconexión e informe tardío. Recuperar un informe usa el identificador original y la respuesta ficticia guardada. Un reintento con el mismo identificador y datos debe mantener un solo ensayo. El resultado compara la apertura, el cierre, los costes y el P/L con el extracto simulado.
5. Revierte la regla de la cuenta y verifica qué regla queda vigente. El historial conserva las versiones y los ensayos anteriores.

## Comprobaciones de riesgo y registro

- El análisis experimental calcula la parte residual de una posición agrupada por cantidad. Ante datos ambiguos conserva exposición. La validación oficial de órdenes DEMO y reales no descuenta coberturas ficticias.
- Ops distingue las evaluaciones de liquidez de las coberturas seleccionadas. Una etiqueta de ruta externa sin confirmación se informa como pendiente de comprobar. No acredita una ejecución en A ni genera un beneficio de cobertura.
- La migración 0124 solo añade las tablas de reglas y ensayos. En una reversión de código se conservan ambas y su historial. Probar la marcha atrás de la migración únicamente en bases vacías desechables.

## Alcance del avance

El 75 % es una estimación de preparación técnica en cuatro bloques de igual peso. Se cubren las reglas reversibles, los ensayos FIX y la conciliación simulada con controles de riesgo. Falta el cuarto bloque, que requiere especificaciones y contrato de LP, conexión y credenciales de prueba, adaptación de mensajes, conciliación con extractos externos, pruebas de recuperación y certificación. Ninguna regla de este laboratorio habilita operar con un proveedor real.
