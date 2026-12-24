# Ensayo FIX 4.4 de Money

El punto 08 se divide en cuatro hitos de planificación. Los tres primeros se prueban sin contratar una LP. Equivalen al 75 % de esta lista de preparación. El último exige una contraparte externa. El porcentaje no mide la cobertura del protocolo ni certifica la ejecución real.

1. La sesión de laboratorio intercambia tramas FIX 4.4 con longitud, suma de control, identificadores y secuencias. Comprueba el inicio, una petición de prueba con su respuesta, la recuperación de huecos y el cierre.
2. La contraparte ficticia devuelve una cotización puntual con bid y ask. Recibe una orden de mercado en unidades y devuelve informes de ejecución. Permite cancelar el resto tras una ejecución parcial.
3. El simulador detecta informes repetidos e incompatibles, ensaya la recuperación después de una interrupción y compara el volumen confirmado con el extremo ficticio. Admin muestra la traza y las vistas DEMO de Ops y Metrics muestran el último resumen disponible.
4. Quedan pendientes las especificaciones y la certificación con la LP contratada.

## Cómo probarlo

En Admin abre Proveedores de liquidez y selecciona Simular FIX 4.4. Se aplican los permisos de consulta del proveedor y sus instrumentos y las protecciones de acceso del personal. El formulario utiliza POST con protección CSRF.

Prueba EUR/USD con compra de 1 lote a 1.10. Para ensayar una ejecución parcial indica 0.4 lotes ejecutados. La contraparte confirma la cancelación del resto. Para ensayar la desconexión sin confirmación deja en blanco el campo parcial. En ese caso el coste queda sin confirmar y el motor no reenvía la orden. En el ensayo de recuperación se pierde el informe final, se reabre la sesión y se recupera ese informe por secuencia. En la confirmación duplicada el segundo informe no incrementa el volumen.

Se admiten los símbolos de DEMO. En cruces se pide una tasa ficticia. Las cantidades se convierten de lotes a unidades con el contrato del instrumento o el del ensayo ficticio. Al elegir reglas de Admin se usan los límites y costes simulados configurados para proveedores habilitados. La dirección del precio es la del ejercicio, sin aplicar el spread dos veces. Los importes son estimaciones en USD.

Los dos extremos viven en memoria durante la solicitud. No se admiten hosts, claves ni cuentas de cliente. No se escriben decisiones de enrutamiento, órdenes de clientes ni apuntes de cartera. Los informes de prueba se excluyen de los totales. El resumen técnico sin identificadores, saldos ni precios caduca a los 15 minutos. Si la caché es local a cada proceso, otros procesos pueden mostrar un resumen diferente o vacío.

## Límites y pruebas

El perfil cubre A, 0, 1, 2, 4, 5, V, W, D, 8 y F. El diario dura solo el ensayo. Las comprobaciones de latido y reconexión son deterministas. No hay servicio permanente, flujo de mercado continuo, órdenes externas ni reintentos hacia terceros.

En una base temporal vacía se ejecuta la suite con `python manage.py test simulator.tests.test_fix_rehearsal`. Requiere la configuración de pruebas de Django. La prueba de 38 instrumentos usa cotizaciones ficticias.

Antes de integrar una LP se debe acordar versión y diccionario, canales de mercado y ejecución, símbolos, unidades, precisión, horarios, crédito, protección del transporte y credenciales. Faltan el adaptador de red, los temporizadores reales, el diario persistente y la recuperación tras reinicios, las pruebas de carga y la conciliación con los extractos de la LP. La certificación incluye incidencias, cancelaciones, ejecuciones tardías y validación de la política de riesgo. La integración A-Book y la cobertura automática corresponden a los puntos 10 y 11. Ninguna opción de este formulario las activa.
