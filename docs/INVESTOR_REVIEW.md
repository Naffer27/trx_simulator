# Sala temporal de revisión

La instalación y las pruebas se documentan en el informe de despliegue. La publicación del módulo no crea accesos ni autoriza destinatarios.

## Alcance

- Página independiente `/review/`, con métricas globales de cuentas reales y todo el historial.
- Registros históricos, FTD, conversión, depósitos acreditados, LTV observado, retención, alertas agregadas, lotes de apertura, comisiones, spread y resultado de contraparte.
- Sin nombres, correos, identificadores de clientes, documentos, wallets, direcciones, IP, referencias de pago ni listados de IB. No se pasan `sources`, `ib_options`, cohortes o cuentas individuales a la plantilla.
- Sin filtros, CSV o API de detalle. Todas las operaciones HTTP que modifican datos están rechazadas en la página del informe.
- Las cifras agregadas no son anonimización estadística: con muy pocos clientes y conocimiento externo puede inferirse información. No se ofrece detalle por cliente ni desagregación por IB.
- Los 13 registros del sistema no se presentan como 13 clientes reales. Las solicitudes pendientes no se presentan como pagos. El dinero depositado no se presenta como ganancia, y las partidas del broker no se presentan como beneficio neto ni caja de tesorería.

## Autenticación y aislamiento

`InvestorReviewAccess` NO es un usuario Django. La autenticación del portal usa claves de sesión independientes y nunca llama `django.contrib.auth.login`. No crea usuarios, wallets, cuentas de trading, permisos o grupos. Por tanto, la credencial no autentica al visitante en el admin, las rutas financieras ni los WebSockets existentes.

Acceso individual con identificador UUID, contraseña cifrada mediante hash de Django y autenticador TOTP obligatorio. El secreto TOTP se guarda cifrado con la clave Fernet existente; sin una clave válida se rechaza la configuración. Cinco intentos fallidos bloquean temporalmente la credencial durante 15 minutos. La etapa pendiente vence en diez minutos, el código TOTP no se puede reutilizar, y la sesión verificada dura como máximo ocho horas o hasta el vencimiento del acceso. Contraseñas y códigos no se incluyen en URLs.

Cada lectura valida vencimiento, revocación, bloqueo y sello de sesión ligado al hash de contraseña. Rotar la contraseña invalida sesiones anteriores. Revocar no borra registros. La creación y revocación solo se ofrecen a OwnerRoot con TOTP verificado; ser superusuario no sustituye esa autoridad.

Vencimiento predeterminado: siete días; el formulario permite una fecha dentro de los próximos treinta días. El aviso de confidencialidad debe aceptarse antes de consultar cifras; se guarda su versión y fecha. Se registran entradas, aceptación, consultas al resumen y salidas. No hay envío automático de correos. La primera configuración del autenticador se realiza después de presentar las credenciales entregadas por el dueño; deben entregarse por un canal acordado con cada destinatario.

Las únicas escrituras del portal son autenticación, sesión, aceptación del aviso y auditoría de consultas. El cálculo de cifras ejecuta exclusivamente SELECT; cada apertura autorizada deja un evento VIEW separado, sin tocar registros financieros. No hay llamadas a proveedores, tareas de pagos, ajustes, recálculos ni liquidaciones.

## Vista previa

`/staff/review-preview/` es exclusiva del dueño y exige TOTP. Hay un enlace desde la pantalla de métricas del dueño. Esa ruta consulta las métricas reales al abrirse y no concede permisos nuevos.

El artefacto local `preview/index.html` es HTML ya renderizado, con CSS incluido. Su captura procede de las cifras visibles en el CRM del dueño el 29 de noviembre de 2026 a las 20:58 UTC y del resumen de depósitos. No es una conexión en vivo: conserva la fecha de corte indicada. Los tres depósitos acreditados observados sumaban USD 65.00; se excluyeron todas las solicitudes sin abono. Solo se conservaron totales, sin datos personales.

## Verificación y publicación — 29 de noviembre de 2026

144 pruebas locales con Django 5.2.18 y **146/146 en PostgreSQL aislado del VPS** (120.452 segundos). Incluyen autenticación, cifrado, caducidad, revocación, bloqueo, CSRF, privacidad, permisos, consumidores WebSocket reales, aceptación del aviso y auditoría. Las dos pruebas exclusivas de PostgreSQL verificaron que un OTP concurrente solo crea una sesión verificada y que intentos simultáneos no pierden incrementos ni evitan el bloqueo.

El portal está publicado. La vista del dueño y su enlace desde Métricas se comprobaron en Chrome con cifras reales. Las cinco comprobaciones HTTP anónimas pasaron; las páginas privadas redirigen al acceso correspondiente y el formulario público no expone cifras. CSS, cookies seguras, encabezados sin caché y protección contra marcos se verificaron.

Se aplicaron únicamente las migraciones aditivas 0109 y 0110: control de acceso, aceptación de confidencialidad y eventos de revisión. Ninguna migra datos financieros. Los registros de 35 tablas protegidas permanecieron iguales durante la instalación. No se alteraron saldos, operaciones ni comisiones anteriores.

Respaldo del VPS: `/var/backups/money-investor-review-q6229vlo`, con acceso restringido al administrador. Incluye código previo, manifiestos, pruebas y copia PostgreSQL verificada. El servicio respondió HTTP 200 después de instalar.

Los 15 archivos de código, pruebas, plantillas y estilo instalados coinciden con la copia local; este documento se actualizó localmente después de publicar para registrar el resultado. El paquete probado y sus hashes se conservan como evidencia. No se creó un commit nuevo ni se hizo push en este paso.

## Aviso y títulos neutrales — 29 de noviembre de 2026

Se publicó «Sala de revisión» y «Acceso de revisión» en los títulos visibles. El aviso cordial «Un espacio de confianza», versión `2026-11-29-v2`, aparece al abrir `/review/login/`. Tras verificar las credenciales y el autenticador, el visitante debe aceptar explícitamente las condiciones antes de consultar las cifras; se guarda versión, fecha y evento de aceptación. Leer la página pública no registra una aceptación ni expone métricas.

Se aprobaron 64 pruebas locales focalizadas y **147/147 pruebas PostgreSQL aisladas** (111.968 segundos). La migración 0111 solo actualiza las etiquetas de los modelos. Las 37 tablas protegidas, incluidos los accesos y su auditoría, permanecieron iguales durante esta instalación. Respaldo: `/var/backups/money-review-notice-8c4__77j`. Servicio HTTP 200. Los ocho archivos instalados coinciden por SHA-256 con la copia local.

Se verificaron visualmente el aviso público en Safari, el título del resumen del dueño y las etiquetas del formulario en Chrome. El despliegue no creó accesos. No se creó un commit ni se hizo push.

## Habilitación de destinatarios

Al completar la publicación inicial había cero accesos externos. El dueño creó después «Vitor · Revisión CRM» el 29 de noviembre de 2026 a las 21:37 UTC, con identificador `daabd739-11d9-4709-bf5b-56239049cbfc`. Vence el **6 de diciembre de 2026 a las 21:34:14 UTC (16:34:14 de Nueva York)**. El dueño introdujo y guardó la contraseña. No se almacena en esta documentación. El acceso se puede revocar antes; al último control no tenía autenticador confirmado, aceptación ni consultas registradas.

1. Crear un acceso independiente por destinatario autorizado en `/secure-admin-staging/simulator/investorreviewaccess/`, conservando siete días de duración. El dueño introduce y guarda la contraseña nueva.
2. Entregar el identificador, la contraseña y el enlace por un canal privado acordado. No hay envío automático.
3. El destinatario lee el aviso en la entrada, configura su autenticador y acepta explícitamente el aviso antes de consultar cifras. Por instrucción del dueño, esta aceptación dentro del portal sustituye el paso antes propuesto de pedir aceptación en un grupo.
4. Consultar la auditoría de revisión y revocar desde el dueño cuando termine la revisión.

No se crean usuarios Staff para este propósito. El portal no da acceso al código del servidor ni al VPS. Lo visible en el navegador puede capturarse o transcribirse; el aviso registra el compromiso de confidencialidad, pero no impide técnicamente esas copias.

Para revertir la publicación, restaurar el código y manifiesto estático respaldados y dejar las tablas nuevas sin rutas activas. No borrar registros, restaurar la base sobre producción ni revertir migraciones financieras.


## Ampliación CRM, Ops y Métricas — preparación del 29 de noviembre de 2026

Estado: **publicado, comprobado y habilitado para Vitor** después de la confirmación explícita del dueño. Conserva su contraseña, autenticador independiente y vencimiento del 6 de diciembre de 2026 a las 21:34:14 UTC (16:34:14 de Nueva York). El formulario se guardó dejando vacía la contraseña; se comprobó el indicador de alcance ampliado en la lista del admin.

- Nuevo permiso individual `full_review`, desactivado por defecto, con evento de auditoría `SCOPE_CHANGE` al modificarlo.
- Rutas `/review/crm/`, `/review/ops/` y `/review/metrics/`, con vistas previas del dueño bajo `/staff/review-preview/`. La navegación enlaza Resumen, CRM, Ops y Métricas.
- CRM: directorio y fichas de tres clientes ficticios; cuentas, verificación, soporte, afiliados y catálogo ilustrativos. Son datos constantes de presentación: no se crean usuarios, cuentas, tickets ni movimientos en producción.
- Ops: recuentos globales reales de soporte, KYC, retiros, cuentas reales, posiciones y auditoría. La salud consulta la base y el servicio de cola sin mostrar errores internos, direcciones, secretos o registros individuales. No reutiliza la vista operativa original, que contiene datos privados y actualiza contadores.
- Métricas: cifras globales reales; fuentes, cohortes y detalle de CRM usan ejemplos explícitamente rotulados. No se permiten filtros individuales, exportaciones ni identificadores de clientes reales.
- Las nuevas páginas vuelven a comprobar contraseña verificada, TOTP, vencimiento, revocación, alcance y aceptación del aviso antes de consultar cifras. Solo admiten GET y auditan las visitas. No conceden acceso al admin, Ops original, Métricas original, servidor o código.
- Es un recorrido de revisión con contenido seleccionado. No sustituye una auditoría independiente de seguridad, pruebas de carga ni la validación de todos los flujos operativos.

Pruebas locales: **82/82 aprobadas** y sin migraciones pendientes de generar. Cubren aislamiento, métodos de escritura rechazados, privacidad, navegación de ejemplo, permisos, caducidad y auditoría. La migración aditiva 0112 solo incorpora el alcance de revisión y las nuevas clases de eventos; no migra datos financieros.

Los 12 archivos se guardaron con respaldo previo en `outputs/money-review-full-20261129/backup/` de la carpeta de trabajo de Codex. No se creó commit ni se hizo push en este paso.


### Resultado de publicación y activación

**165/165 pruebas PostgreSQL aprobadas** en 125.730 segundos, sobre una copia aislada del VPS. Respaldo verificado: `/var/backups/money-review-full-68bkqm3t`, con código anterior, manifiesto estático y copia PostgreSQL. Solo se aplicó la migración aditiva 0112. Se preservaron los registros de 37 tablas protegidas durante la instalación y los archivos de configuración, motor y contabilidad comprobados. El servicio respondió HTTP 200.

Las cuatro comprobaciones HTTP anónimas en producción pasaron: las tres páginas nuevas y la vista previa del CRM redirigieron al acceso correspondiente con protección de caché. Se verificaron en Chrome las seis secciones del CRM, una ficha de demostración, Ops y Métricas con cifras agrupadas reales y los nuevos estilos.

El despliegue dejó `full_review=False` en el único acceso existente. Después de mostrar la vista previa, el dueño respondió «Sí, activar para Vitor». Se marcó únicamente «CRM, Ops y Métricas de revisión» en su registro y se guardó correctamente. La lista del admin confirmó `full_review=True`, sin revocación, con el mismo vencimiento. Vitor todavía no tenía TOTP confirmado ni último acceso al finalizar esta comprobación: debe configurar su autenticador y aceptar el aviso antes de entrar.

La ampliación no concede permisos de Django Staff, admin, código o servidor. El portal es de consulta; el contenido visible puede capturarse. Se mantiene la separación entre ejemplos ficticios y totales reales. Evidencia y capturas en `outputs/money-review-full-20261129/` de la carpeta de trabajo de Codex. No se creó commit ni se hizo push.


## Entrada simplificada por solicitud del dueño — 29 de noviembre de 2026

Se retiró el texto largo de bienvenida de la entrada y del paso de aceptación. La entrada muestra «Acceso confidencial» con el formulario; después de contraseña y autenticador, el botón «Acepto y entrar» envía explícitamente la aceptación. El aviso corto tiene versión `2026-11-29-v3`, distinta del anterior; no se reescriben aceptaciones históricas. Las restricciones, credenciales y vencimiento de Vitor se mantienen.

56/56 pruebas locales aprobadas. Respaldo de código: `/var/backups/money-review-login-xnmzq_oh`. Salud y login HTTP 200. Sin comandos de base de datos ni migraciones. Tres archivos locales y publicados coincidentes por hashes. Sin commit ni push. Evidencia en `outputs/money-review-login-20261129/` de la carpeta de trabajo.
