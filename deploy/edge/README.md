# Centro de Protección DDoS

Admin → CORE OPERATIONS → Centro de Protección DDoS. Los resúmenes de Ops y Metrics tienen un enlace al centro. Solo se muestran a personal autorizado con segundo factor. Los indicadores son globales para ambas modalidades de cuenta.

## Qué mide

Nginx envía etiquetas fijas a un socket local de systemd. El observador agrega los 15 últimos minutos de calendario UTC y publica un resumen cada cinco segundos. Django marca la lectura como vencida después de 25 segundos. No se almacenan direcciones, consultas, cabeceras, cuerpos ni identificadores en el resumen. El registro habitual de Nginx sigue su propia política.

Las peticiones terminadas se cuentan al cerrar la conexión, incluso las de WebSocket. Puede haber pérdida de datagramas bajo carga. Comparar el pulso del observador con el tráfico conocido y las estadísticas del proveedor. Un origen mixto también puede corresponder a comprobaciones locales. Las peticiones detenidas fuera del VPS no llegan a este contador.

Los umbrales de ensayo son 10 solicitudes por segundo por dirección, sitio y grupo con una ráfaga de 30, y 24 solicitudes simultáneas por clave. Los límites nuevos están en observación. No aplicar bloqueos generales a operaciones, reconexiones o callbacks. El formulario de acceso y el envío de credenciales conservan los límites de aplicación en contadores independientes.

## Instalación y comprobación

1. Respaldar los archivos del perfil activo y la configuración de Nginx. Comparar las redes de ambos archivos conf con https://www.cloudflare.com/ips/ antes del despliegue y en revisiones periódicas. Ejecutar las pruebas del recolector y check_nginx.py en una copia con sockets Unix.
2. Instalar observer.py en /usr/local/lib/money-ddos/ y las unidades en /etc/systemd/system/. Activar primero money-ddos.socket y arrancar money-ddos.service. El usuario de Django lee /run/money-ddos/summary.json a través de su grupo. El socket pertenece al usuario de Nginx.
3. Incluir money-ddos.conf en http y real-ip.conf solo en los bloques propios de Money y Charts. En los proxies que llegan a la aplicación, fijar X-Forwarded-For y X-Real-IP a $remote_addr. Validar nginx -t y recargar sin terminar conexiones existentes.
4. Verificar un pulso reciente, muestras de ambos dominios, la salud por HTTPS y que las vistas privadas siguen exigiendo autenticación. Si falta un pulso, revisar ambas unidades y la entrega del socket. Revertir los archivos respaldados de la aplicación y de Nginx, validar y recargar antes de retirar el observador. Esperar una ventana libre para reiniciar Daphne.

## Activación externa independiente

Conservar una exportación completa de DNS y la delegación anterior. Cotejar alias, MX, TXT, CAA, correo, verificaciones y DNSSEC antes de cambiar los servidores de nombres. Mantener el correo en solo DNS. Usar el plan Free, TLS Full (strict) con certificados válidos, WebSockets y exclusión de caché para tráfico privado. Verificar que los callbacks de pagos, el acceso y las reconexiones no reciban desafíos interactivos.

Validar zona activa, DNS, certificado, cabeceras de borde y tráfico desde Cloudflare en cada host publicado. Comprobar también la renovación de certificados y los clientes de acceso directo antes de restringir el origen. Preparar una vía de recuperación fuera de banda. La presencia de una IP de Cloudflare no acredita que el acceso directo esté cerrado. No afirmar protección completa basándose en estos contadores.
