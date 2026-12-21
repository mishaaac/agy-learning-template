---
name: next
description: "Activa /next para obtener al instante la brújula determinista del siguiente comando prioritario, tipo de práctica recomendada y barra de estado sin invocar subagentes."
---

# `/next` — Brújula Instantánea de Progresión (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, estrictamente en modo solo lectura por defecto).

## Secuencia Determinista (Solo Lectura)

1. **Evaluar el árbol de prioridad determinista en `progression_engine.py` vía `engine_cli.py`:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py next --json
   ```
2. **Leer la barra de estado compacta para mostrar alertas y avance del tema activo:**
   ```powershell
   uv run --no-project python -B .engine/scripts/statusline.py --json
   ```

> **Higiene WAL:** `/next` corre sin `--apply` y sin escribir `log-metric` para mantenerse en solo lectura (`readonly=True`, 0 sidecars `-wal`/`-shm`).

## Presentación al Estudiante (100% Español)

Usando exactamente los campos devueltos (`recommendation.command`, `recommendation.priority`, `recommendation.target_id`, `recommendation.reason`, `current_topic`, `signals`, `statusline.line`):

1. **Barra de estado actual:** muestra `line` de `statusline.py`.
2. **Acción prioritaria única:**
   - **Comando:** `recommendation.command` (con `recommendation.target_id` si no es nulo).
   - **Prioridad:** traduce claramente `recommendation.priority` (`onboarding`, `paused`, `curriculum_setup`, `warmup`, `boss_fight`, `dlc_expansion`, `active_lesson`, `active_practice_review`, `create_practice`, `decaying_recovery`, `debt_remediation`, `next_topic`, `consolidation_wait_combo`, `awaiting_consolidation`, `completed`).
   - **Motivo:** resume `recommendation.reason` y, cuando aplique, el tipo de práctica o actividad concreta que corresponde (teoría, batería de práctica, revisión, combo integrador, warmup en frío, expansión DLC o Boss Fight).
3. **Alertas relevantes:** si `signals.fatigue_alert` es `true`, recuerda de forma no punitiva la opción de descanso o `/pause`; si hay `overdue_bestiary_count > 0` o `ready_consolidations_count > 0`, destácalo en una línea.

### 👉 Siguiente Paso Recomendado
`<recommendation.command>`
- Alternativa 1: `/start-day` (ver el panorama completo del día antes de empezar).
- Alternativa 2: `/roadmap` (consultar el mapa de Tiers 0–8 y expansiones).
