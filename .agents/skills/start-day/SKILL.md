---
name: start-day
description: "Activa /start-day para mostrar el resumen de inicio de jornada (tema activo, racha, consolidaciones listas, Bestiario vencido, DLC y ruta paso a paso para hoy) sin subagentes."
---

# `/start-day` — Resumen de Inicio de Jornada (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, estrictamente en modo solo lectura con 0 sidecars WAL/SHM).

## Secuencia Determinista (Solo Lectura)

1. **Obtener el paquete diario consolidado:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py start-day --json
   ```
2. **Complementar con el mapa curricular y barra de estado si el perfil ya está inicializado (para desglosar avance global hacia 90% y perfil RPG):**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py roadmap --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   ```

> **Higiene WAL:** `/start-day` no muta `.engine/state/engine.db` ni registra `log-metric`, preservando lectura limpia sin sidecars `-wal`/`-shm`.

## Presentación al Estudiante (100% Español)

Organiza el briefing diario usando estrictamente los campos reales devueltos (`profile`, `streak_days`, `current_topic`, `signals`, `recommendation`, `roadmap.tiers`, `statusline.line`):

1. **Estado y Racha:**
   - Muestra `statusline.line`, el lenguaje/versión (`profile.language`, `profile.language_version`), modo de cuota (`profile.quota_mode`), racha activa (`streak_days` días) y resumen de progreso global de temas consolidados/provisionales frente a la meta del **90%**.
   - Si el perfil aún no está inicializado (`initialized: false`), omite métricas vacías y dirige directo a `/agy-learning`.
   - Si `signals.is_paused` es `true`, informa que el curso está en pausa y dirige a `/resume`.
   - Si `signals.reintegration_active` es `true`, destaca el día de rampa (`signals.reintegration_day`/3) y el tope diario suave (`signals.daily_cap`).
2. **Foco Actual y Pendientes Críticos:**
   - **Tema actual (`current_topic`):** `id`, `title`, `status`, puntaje actual vs. umbral (`threshold * 100%`).
   - **Consolidaciones en frío listas (24–72 h):** `signals.ready_consolidations_count` y tarjetas FSRS debidas (`signals.effective_due_fsrs_count`).
   - **Ataques del Bestiario vencidos:** `signals.overdue_bestiary_count` (listando `bug_id` y `title` de `signals.overdue_bestiary` si existen).
   - **Expansiones DLC y Boss Fights listos:** `signals.ready_expansions` y `signals.ready_bosses`.
   - **Deudas abiertas / Fatiga:** `signals.open_debts_count` y aviso no punitivo si `signals.fatigue_alert` es `true`.
3. **Ruta Sugerida Paso a Paso para Hoy:**
   Propón un plan realista de 2 a 4 pasos en orden de prioridad real (empezando por `recommendation.command`, seguido de la fase siguiente del tema o cierre con `/end-day`).

### 👉 Siguiente Paso Recomendado
`<recommendation.command>`
- Alternativa 1: `/roadmap` (revisar la Escalera de Tiers 0–8).
- Alternativa 2: `/pause` (si hoy no podrás estudiar y deseas congelar tu reloj FSRS y racha).
