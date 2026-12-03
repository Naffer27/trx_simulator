# Plan de equipo — Money Broker (trx_sim)

Archivo único de coordinación entre Naffer, Claude y Codex.
Quien empieza a trabajar lo lee; quien termina lo actualiza. La fuente de verdad de los cambios es `git log`.

Última actualización: 2026-12-03

## Carriles

| Quién | Hace | No toca |
|---|---|---|
| Naffer | Decide reglas de negocio, aprueba cambios de Regla 1, despliega al VPS | |
| Codex | Módulo PAMM (`pamm_wallet`): cierre diario, rescates, comisión configurable, conector a proveedor, ensayos | Ops, CRM, `views.py` general |
| Claude | Ops y CRM (solo lectura), revisión del trabajo de Codex, investigación de proveedores, documentos, diagnóstico del VPS | `pamm_wallet` y el motor |

## Reglas

1. Una rama por tarea. Nadie trabaja directo sobre `main`.
2. Avisar antes de tocar archivos de otro carril.
3. Un solo despliegue a la vez, hecho por Naffer.
4. Regla 1: motor, ledger, wallets y cálculos solo con autorización expresa de Naffer por cada cambio.
5. No correr `migrate` en el VPS hasta decidir activar PAMM (hay migraciones 0005–0007 durmientes).

## 1. Estado actual

- Producción (VPS `/opt/trx_sim`, servicio `daphne`): Ops con tabla "Cuentas del alcance" y página "Análisis de cuenta" (commits 17da2ad y d350f07), ambos solo lectura.
- PAMM (`pamm_wallet`): código presente pero apagado en producción (no está en INSTALLED_APPS ni urls; `PAMM_ENABLED` solo en desarrollo). Pool de pruebas ficticio "Atlas FX".
- Routing/liquidez: Shadow Mode apagado (`ROUTING_ENGINE_ENABLED=False`). 0 decisiones registradas en producción. El motor solo emite `INTERNAL`.
- CRM `/staff/metrics/`: embudo, fuentes/IB, cohortes. Las academias pueden modelarse como IB. Captura UTM/campaña requeriría modelo + migración (Regla 1).
- Servicios VPS: daphne, celery-worker, celery-beat, money-pamm-pruebas activos; `money-lab-tests` falla (sin diagnosticar).
- Despliegue: en el VPS `git pull https://github.com/Naffer27/trx_simulator.git main` y `sudo systemctl restart daphne`.

## 2. Decisiones tomadas

- PAMM arranca en Libro B (interno).
- Camino realista a liquidez real: PoP/bridge antes que LP Tier-1 directo.
- Primero testnets / demo (Binance o Bybit testnet, LMAX demo) antes de dinero real.
- Simulación de Codex: comisión del 20% sobre la ganancia, cobrada al rescatar (aritmética verificada).
- Las comisiones deben ser configurables (ej. 5% un mes, 10% otro), solo hacia adelante.

## 3. Decisiones pendientes

- Reglas de comisión configurable: versionadas, solo prospectivas, doble firma, aviso previo, tope.
- Tope de rescate cuando hay posiciones abiertas.
- Fuente y hora del precio de valoración (NAV).
- Riesgo intradía / stop-out del pool.
- Reglas de ruteo: cuándo cubrir (tamaño, símbolo, exposición neta, perfil) — requiere Regla 1.
- Revisión legal antes de cualquier piloto con dinero real.

## 4. Siguiente tarea de cada uno

- **Claude:** (1) revisar cambios de Codex antes del próximo despliegue; (2) completar análisis de cuenta en Ops (duración, hora del día, balance vs depósitos); (3) diagnosticar `money-lab-tests.service` y la línea 75 del `.env`; (4) confirmar que las cuentas demo de Ernesto y Naffer aparecen en Ops.
- **Codex:** adaptador contra testnet (Binance/Bybit) y LMAX demo; comisión configurable.
- **Naffer:** decidir los puntos de la sección 3; desplegar cuando se apruebe.
