---
name: resume
description: "Activa /resume para reactivar el curso desde pausa desplazando fechas FSRS/Bestiario con rampa de reintegración de 3 días (ADR-027), recalcular alcance y sincronizar la bóveda sin subagentes."
---

# `/resume` — Reactivación con Rampa de Reintegración de 3 Días (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, ADR-027). Reactiva el curso desde `pause_state.is_paused = 1`, desplaza fechas de vencimiento de tarjetas FSRS y ataques del Bestiario por los días pausados y activa la rampa progresiva (`Día 1: tope 1`, `Día 2: tope 2`, `Día 3: tope 3`).

## Secuencia Determinista

1. **Si el usuario solicita simulación previa (`--dry-run`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py resume --dry-run --json
   ```
   (No muta SQLite ni registra telemetría.)

2. **Ejecutar reactivación atómica (`fsrs_engine.resume_schedule` + alcance + recomendación vía `engine_cli.py`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py resume --json
   ```

3. **Confirmar recálculo de techo/piso (`recompute-scope`), recomendación siguiente (`recommend-next`), sincronización del vault, barra de estado y telemetría (`0` subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py recompute-scope --apply --json
   uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command resume --subagent-calls 0 --mode <eco|turbo> --json
   ```

## Presentación al Estudiante (100% Español)

Reporta los resultados reales del JSON devuelto (`resume`, `scope`, `recommendation`, `statusline.line`):
- **Tiempo en pausa y ajuste de calendario:** `resume.was_paused`, `resume.paused_days`, tarjetas FSRS desplazadas (`resume.shifted_cards`) y ataques del Bestiario desplazados (`resume.shifted_bestiary`).
- **Rampa de reintegración de 3 días:** día activo (`resume.reintegration.reintegration_day`) y tope diario suave (`resume.reintegration.daily_cap`).
- **Alcance y bóveda:** conceptos permitidos/prohibidos recalculados, `vault_sync.py` actualizado y barra `statusline.py`.

### 👉 Siguiente Paso Recomendado
`<recommendation.command>` (habitualmente `/warmup` acotado al tope diario de la rampa, o `/start-day`)
- Alternativa 1: `/start-day` (ver tu plan completo de reintegración para hoy).
- Alternativa 2: `/roadmap` (recordar tu posición exacta en la Escalera de Tiers 0–8).
