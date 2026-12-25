# Riesgo interno · punto 12

En Admin, abra **Broker revenue snapshots → Broker Control Center** y elija una categoría.
El enlace Exposure conserva real o DEMO. Para fondeo hay dos enlaces, desafío y fondeada.
Las categorías sin correspondencia con Exposure no enlazan a una DEMO por defecto.

## Cómo leer el panel

- Control Center consulta datos cada 10 segundos en una pestaña visible. La caché por categoría dura como máximo 5 segundos. La antigüedad parte del inicio del cálculo en el servidor. A los 20 segundos, al perder la conexión o al recibir una respuesta inválida, trate el último dato visible como histórico.
- Ops renueva solo la sección de riesgo. Exposure Desk renueva su informe con el mismo filtro. Los avisos y las lecturas automáticas no envían órdenes, guardan capturas ni envían correos.
- Las bandas visuales del Control Center aplican al valor absoluto. Una exposición neta de cero puede ocultar importes brutos importantes. Consulte los dos lados de la posición. Si falta valoración, revise los símbolos indicados y la cobertura de precios.
- Ops cuenta todas las pérdidas antes de recortar el detalle a las 20 mayores. Muestra un riesgo crítico aunque otra consulta falle. Las alertas operativas de margen conservan los umbrales preventivos de 200 y 130 % y consideran umbrales contractuales más altos. Los niveles efectivos de ejecución siguen en su motor.
- Salud, auditoría y seguimiento globales incluyen todas las categorías, incluso cuando la categoría elegida no tiene posiciones. Los avisos del filtro se presentan por separado.

## Guardia y seguimiento

El observador existente registra incidencias globales graves con su propia frecuencia y deduplicación. El equipo puede abrir el historial después de cerrar el panel. Los avisos específicos del filtro se calculan al consultar la pantalla. Solo las observaciones globales registradas se incorporan a la bandeja de seguimiento.

El personal autorizado para consultar el libro del bróker y su auditoría puede confirmar recepción o escalar una revisión. El cierre requiere un superadministrador. Cada transición añade una entrada a AuditLog con usuario, hora, identificador del aviso y estado. Varios clics simultáneos de recepción de la misma observación generan una entrada. El cierre deja visible cualquier riesgo que siga activo. Silenciar el título en una pestaña es temporal y no confirma recepción.

En la bandeja se presentan diez registros por página, con acceso a los anteriores. La guardia debe consultar el panel. No hay notificación externa al cerrar la pestaña. Antes de dar por resuelto un incidente, compruebe la lectura actual y la hora de la última actualización correcta.

## Límites y pruebas

Este panel informa del riesgo interno. La confirmación de coberturas externas, el crédito y la conciliación con el proveedor de liquidez requieren su conexión. No se habilita ruteo externo ni se modifica la política de las cuentas. Sin nuevas migraciones. Casos reproducibles en una base de prueba aislada con PostgreSQL en simulator.tests.test_risk_panel.
