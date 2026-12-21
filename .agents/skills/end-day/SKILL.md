---
name: end-day
description: "Activa /end-day para cerrar la jornada de forma idempotente: registrar actividad de estudio (ADR-028), actualizar la recomendación siguiente, sincronizar el vault y refrescar la galería sin subagentes."
---

# `/end-day` — Cierre Idempotente de Jornada (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, arquitectura SQLite-native y Zero-MCP, cumpliendo ADR-025 y ADR-028).

## Secuencia Determinista de Cierre

1. **Registrar actividad de estudio idempotente (SOLO si hubo actividad real de estudio en esta sesión):**
   - Si el estudiante completó lección, práctica, revisión, warmup, expansión o Boss Fight hoy, ejecuta:
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
     ```
     (`record-study-activity` es 100% idempotente: no incrementa la racha dos veces el mismo día, no muta si `pause_state.is_paused = 1` ni si la fecha es anterior a `last_study_date`.)
   - Si el estudiante solo abrió el curso sin estudiar o está en pausa, omite este paso y explícalo brevemente.

2. **Persistir la recomendación determinista para mañana:**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
   ```

3. **Sincronizar la bóveda Obsidian nativa (`00-Dashboard.md`, `Bestiario-de-Bugs.md`, CSS):**
   ```powershell
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   ```
   (Nunca modifica `student/vault/pizarras/*.md`.)

4. **Refrescar la galería local de Mastery/Boss Cards (cuando existan maestrías/cards o cambios de progreso):**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
   ```

5. **Leer barra de estado final y registrar telemetría Fast-Path (`0` subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command end-day --subagent-calls 0 --mode <eco|turbo> --json
   ```

## Presentación al Estudiante (100% Español)

Entrega un resumen claro y breve del cierre de jornada:
- **Actividad y racha (ADR-028):** `last_study_date`, `streak_days`, `best_streak_days` (o `skipped_reason` si ya estaba registrada hoy o en pausa).
- **Bóveda nativa:** archivos sincronizados (`written_files`), estado de CSS (`css_status`) y conteo de enlaces rotos/pizarras huérfanas si apareciera alguno.
- **Galería:** confirmación de reconstrucción (`topics_count`, `bosses_count`) si se ejecutó.
- **Barra de estado final:** muestra `line` de `statusline.py`.
- **Plan exacto para abrir mañana:** destaca el comando devuelto por `recommend-next` (`recommendation.command` y `recommendation.reason`).

### 👉 Siguiente Paso Recomendado
`/start-day` (al iniciar tu próxima jornada; comando prioritario calculado: `<recommendation.command>`)
- Alternativa 1: `/pause` (si vas a ausentarte varios días y quieres congelar tu reloj FSRS).
- Alternativa 2: `/gallery` (si deseas revisar o forjar tarjetas de temas ya consolidados).
