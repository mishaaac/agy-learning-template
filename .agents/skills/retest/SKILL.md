---
name: retest
description: "Activa /retest para recalibrar en frío (3 preguntas aplicadas, REQ-26B) un tema ya cursado vía student-coach y fsrs_engine.py retest preservando siempre intacta la Mastery Card HTML."
---

# `/retest` — Recalibración FSRS en Frío Sin Revocar Tarjetas (REQ-26B / ADR-027)

Evalúa en frío con exactamente **3 preguntas aplicadas** la retención real de un tema ya estudiado (`provisional`, `consolidated` o `decaying`) y recalibra su tarjeta FSRS-6 **preservando siempre intactos `consolidated_at`, `card_version` y el HTML de la Mastery Card (`card_html_preserved: true`)**.

## Guardas Estrictas

- **Elegibilidad:** el tema indicado debe existir y haber sido cursado (`provisional | consolidated | decaying`). Si aún no fue estudiado (`locked | ready | in_progress`) o está en cuarentena, detente con `--subagent-calls 0` y dirige a `/next-lesson`.
- **Invariante REQ-26B:** jamás revoques ni sobrescribas una Mastery Card HTML ya ganada (`card_html_preserved: true`).
- **Anti-copia (REQ-12):** las 3 respuestas pasan obligatoriamente por `integrity_preflight.py`.
- **Único subagente autorizado:** `student-coach` (modo `WARMUP_RETEST` / `RETEST`, `read-only`, compatible con `/voice live`).

## Secuencia Operativa

### Paso 1 — Preflight del Tema (0 subagentes)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --topic <topic_id> --json
```

Verifica que `topic.status` o `progress.status` esté en `provisional | consolidated | decaying`. Si no es elegible, explica el motivo en español, registra `--subagent-calls 0` y detente.

### Paso 2 — Retest en Frío de 3 Preguntas (`student-coach` Modo `WARMUP_RETEST`) + `integrity_preflight.py`

1. Delega en `student-coach` (modo `WARMUP_RETEST` / `RETEST`) la formulación de exactamente **3 preguntas aplicadas en frío** sobre el tema (100% español pedagógico, código en inglés, sin conceptos prohibidos).
2. Al responder el estudiante, ejecuta el filtro anti-copia y entrégalo a `student-coach`:
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
   - Si `risk_level == "high"` (`invalidate_and_reprobe_new_questions`), invalida con 0 aciertos y genera 3 preguntas nuevas en frío.
   - Mapeo determinista (`fsrs_engine.py retest`): `3/3 -> rating 4 (strong)`, `2/3 -> rating 3 (retained)`, `1/3 -> rating 2 (fragile)`, `0/3 -> rating 1 (lapsed)`.

### Paso 3 — Recalibración FSRS-6 y Cierre Transaccional

```powershell
uv run --no-project python -B .engine/scripts/fsrs_engine.py retest <topic_id> --correct <correct> --total 3 --create-if-missing --json
uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
uv run --no-project python -B .engine/scripts/vault_sync.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command retest --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

Presenta:
- Puntaje (`<correct>/3`), calificación FSRS aplicada (`1..4`), veredicto (`strong | retained | fragile | lapsed`) y nueva fecha de repaso (`due_at`).
- Confirmación explícita de `card_html_preserved: true` (tu Mastery Card histórica sigue intacta).
- Si el resultado fue `fragile` o `lapsed`, sugiere brevemente un repaso puntual de la pizarra o `/teach-me`.

### 👉 Siguiente Paso Recomendado
`<recommendation.command>` (o `/teach-me` si el retest resultó `fragile`/`lapsed` para reforzar el modelo mental)
- Alternativa 1: `/warmup` (continuar con otros temas pendientes de repaso).
- Alternativa 2: `/roadmap` (revisar el estado global de tus temas consolidados).
