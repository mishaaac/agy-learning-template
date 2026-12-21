---
name: pause
description: "Activa /pause para congelar de forma idempotente la racha y los relojes FSRS/Bestiario (ADR-027), actualizar la recomendación siguiente y sincronizar la bóveda sin subagentes."
---

# `/pause` — Pausa Idempotente de Racha y Reloj FSRS (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, ADR-027). Congela `pause_state.is_paused = 1` sin penalizar FSRS ni perder tu racha activa.

## Secuencia Determinista

1. **Si el usuario solicita simulación previa (`--dry-run`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py pause --reason "<motivo>" --dry-run --json
   ```
   (No muta SQLite ni registra telemetría.)

2. **Activar pausa idempotente en SQLite (`fsrs_engine.pause_schedule` vía `engine_cli.py`):**
   - Con motivo opcional indicado por el estudiante:
     ```powershell
     uv run --no-project python -B .engine/scripts/engine_cli.py pause --reason "<motivo>" --json
     ```
   - Sin motivo específico:
     ```powershell
     uv run --no-project python -B .engine/scripts/engine_cli.py pause --json
     ```
   (`engine_cli.py pause` es 100% idempotente: si el curso ya estaba en pausa conserva `paused_at` original e informa `pause.already_paused: true`.)

3. **Asegurar recomendación actualizada, sincronizar bóveda nativa, leer barra de estado y registrar telemetría (`0` subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command pause --subagent-calls 0 --mode <eco|turbo> --json
   ```

## Presentación al Estudiante (100% Español)

Informa en español con tono amable y no punitivo:
- Estado de pausa (`pause.is_paused`, `pause.paused_at`, `pause.already_paused`, `pause.reason`).
- Confirmación de que la racha y los vencimientos FSRS/Bestiario quedan congelados hasta ejecutar `/resume` (al volver se desplazará el calendario automáticamente con rampa progresiva de 3 días).
- Confirmación de sincronización de `student/vault/` y la línea final de `statusline.py` mostrando alerta `Paused`.

### 👉 Siguiente Paso Recomendado
`/resume` (cuando estés listo para retomar el curso con rampa suave de 3 días)
- Alternativa 1: `/start-day` (consultar el estado congelado en solo lectura sin romper la pausa).
- Alternativa 2: `/doctor` (verificar salud del entorno en solo lectura).
