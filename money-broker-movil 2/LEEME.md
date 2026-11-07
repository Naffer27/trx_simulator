# Money Broker — diseño móvil (HTML limpio)

Estas son las 5 pantallas del diseño, en HTML, CSS y JavaScript normales.
Ábrelas con doble clic en el navegador para verlas (mejor en modo teléfono: F12 → ícono de móvil).

## Archivos

| Archivo | Qué es |
|---|---|
| `tema.css` | **Todos** los colores y estilos. Día y noche en variables. |
| `app.js` | Cambio de tema y formatos de números. |
| `grafico.html` | Gráfico con líneas de entrada / SL / TP, lote con − y +, Vender / Comprar. |
| `watch.html` | Watchlist. |
| `trade.html` | Panel de orden (lo abre el botón **Trade**). |
| `posiciones.html` | Posiciones abiertas con resumen de cuenta. |
| `historial.html` | Historial agrupado por día. |

## Día / noche

- Ver en día: abre `grafico.html?tema=dia`. En noche: `grafico.html?tema=noche`.
- En código: `MB.setTheme('dia')` o `MB.setTheme('noche')`. Se recuerda solo.
- El tema es el atributo `data-theme` en `<html>`. Todos los colores salen de las variables de `tema.css`.

## Lo que es DEMO (hay que conectar al motor)

Todo lo que está dentro de `var DATA`, `SYMBOLS`, `QUOTES`, `POSITIONS` y `DAYS` en cada HTML son datos de ejemplo.
Las velas de `grafico.html` también son de ejemplo: en la app real va tu gráfico (Lightweight Charts) con los colores de `tema.css`, y las líneas de entrada, SL y TP con `createPriceLine`.

## Prompt para Claude Code

Copia la carpeta `money-broker-movil` dentro de `trx_sim` y pégale esto:

```
En la carpeta money-broker-movil/ está el diseño móvil FINAL de la app (5 pantallas HTML + tema.css + app.js).
Es la referencia exacta: el resultado tiene que verse idéntico.

Reglas:
1. Usa tema.css TAL CUAL como hoja de estilos del móvil. No cambies colores, tamaños, espacios ni fuentes. Si necesitas un estilo nuevo, agrégalo al final de tema.css usando sus variables.
2. Convierte cada HTML en un template de Django manteniendo la misma estructura y las mismas clases. La barra de abajo (nav.tabbar) va en un include compartido.
3. Reemplaza SOLO los datos de ejemplo (DATA, SYMBOLS, QUOTES, POSITIONS, DAYS) por los datos reales del motor de trading que ya existe. No cambies la lógica del motor.
4. En grafico.html, reemplaza las velas demo por el gráfico real que ya usamos, con los colores --candle-up / --candle-down de tema.css, y dibuja entrada, SL y TP con createPriceLine cuando haya una posición abierta (colores: entrada = --entry-line, TP = --buy, SL = --sell-text).
5. Los botones VENDER / COMPRAR y el lote − / + deben llamar a las mismas funciones de orden que ya existen.
6. El tema día/noche: <html data-theme="dia|noche"> y MB.setTheme(). Pon el interruptor en la pantalla Cuenta.

Hazlo pantalla por pantalla, empezando por grafico.html. Al terminar cada una, para y dime qué archivos tocaste.
```
