---
name: warmup
description: "Activa /warmup para ejecutar recuperación activa en frío (consolidación 24-72 h, FSRS vencido y Bestiario a 7+ días) con student-coach, promover a consolidated y forjar la Mastery Card HTML desde el agente principal."
---

# `/warmup` — Calentamiento en Frío, Consolidación FSRS y Forja de Mastery Card (v2.0.0)

Ejecuta la recuperación activa en frío (sin consultar pizarras) para consolidar temas `provisional` tras 24–72 h (`provisional -> consolidated`), recuperar tarjetas FSRS vencidas (`decaying`), cerrar deudas espiral y enfrentar ataques vencidos del Bestiario a 7+ días (deduplicados por `bug_id`, ADR-028). Al consolidar un tema (`score >= 90%`), **el propio agente principal (`role=None`, ADR-045) forja directamente la Mastery Card HTML sin invocar subagentes extra**.

## Guardas Estrictas

- **Compuerta de consolidación en 2 tiempos:** `progression_engine.py check-gate --mode consolidate` exige `>= 24 h` desde `provisional_at`, `score >= 90%` y `defense_passed = true`.
- **Anti-copia (REQ-12):** toda respuesta en frío pasa por `integrity_preflight.py`; ante `risk_level == "high"`, 0 puntos y preguntas nuevas.
- **Único subagente autorizado:** `student-coach` (modo `WARMUP_RETEST` / `WARMUP`, `read-only`, compatible con `/voice live`).
- **Forja segura de Cards HTML:** nunca escribas ni edites `.html`, `.css`, `.js` ni `.svg` manualmente; redacta únicamente `student/cards/data/<topic_id>.card_data.json` y compila con `render_card.py`.

## Secuencia Operativa

### Paso 1 — Preflight Determinista de Pendientes (0 subagentes)

```powershell
uv run --no-project python -B .engine/scripts/engine_cli.py start-day --json
uv run --no-project python -B .engine/scripts/fsrs_engine.py due --json
```

Revisa `signals.ready_consolidations_count`, `signals.effective_due_fsrs_count`, `signals.overdue_bestiary` (deduplicado por `bug_id`, ADR-028) y `signals.open_debts_count` respetando `signals.daily_cap` si la rampa de reintegración está activa.
- **Si no existe ningún pendiente vencido ni consolidación lista:** informa en español que el calentamiento está al día (**Fast-Path: 0 subagentes**), registra telemetría y termina limpiamente:
  ```powershell
  uv run --no-project python -B .engine/scripts/db.py log-metric --command warmup --subagent-calls 0 --mode <eco|turbo> --json
  ```
- Para cada tema objetivo del calentamiento, carga su micro-contexto acotado:
  ```powershell
  uv run --no-project python -B .engine/scripts/get_topic_context.py --topic <topic_id> --json
  ```

### Paso 2 — Recuperación en Frío (`student-coach` Modo `WARMUP_RETEST`) + `integrity_preflight.py`

1. Delega en `student-coach` (modo `WARMUP_RETEST` / `WARMUP`, compatible con `/voice live`) las preguntas en frío priorizando consolidaciones 24–72 h, tarjetas FSRS vencidas y ataques del Bestiario.
2. Al responder el estudiante, ejecuta el filtro anti-copia determinista y entrégalo a `student-coach` para el veredicto estructurado (`SCORE_PERCENT`, `SUGGESTED_FSRS_RATING`, `DEFENSE_PASSED`):
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```

### Paso 3 — Cierre Determinista de Consolidación, FSRS-6 y Bestiario

1. **Promoción `provisional -> consolidated` (cuando el tema es elegible a `>= 24 h` y `SCORE_PERCENT >= 90` con `DEFENSE_PASSED: true`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode consolidate --topic <topic_id> --score <score> --defense-passed --apply --json
   ```
2. **Registrar repaso FSRS-6 (nativo sin `--apply`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/fsrs_engine.py review <topic_id> --rating <1|2|3|4> --review-type warmup --json
   ```
3. **Actualizar Bestiario si se enfrentó un ataque vencido (`contained` o `defeated`, o reprogramar `next_attack_at` si sigue `active`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-bestiary --bug-id <bug_id> --status <contained|defeated> --record-attack --json
   ```
4. **Recalcular alcance, actividad de estudio (ADR-028), recomendación y bóveda nativa:**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py recompute-scope --apply --json
   uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
   uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   ```

### Paso 4 — Forja Directa de Mastery Card HTML (Agente Principal `role=None`, 0 Subagentes Extra)

**Solo si un tema acaba de consolidarse (`status == 'consolidated'` y `score >= 90%`):**
1. Redacta con `write_file` el archivo `student/cards/data/<topic_id>.card_data.json` respetando estrictamente `ALLOWED_CARD_DATA_KEYS`, **exactamente 3 etiquetas** en `code_snippet.mini_glossary` o raíz `mini_glossary` (nunca ambos), cero claves derivadas (`score_percent`, `rarity`, `version`, `attempts_count`, `mastered_date`), prosa concisa en español y código 100% en inglés.
2. Valida, compila la Mastery Card HTML, persiste los 3 términos en el glosario y reconstruye la galería:
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py validate-card-data --input student/cards/data/<topic_id>.card_data.json --json
   uv run --no-project python -B .engine/scripts/render_card.py render-topic --topic <topic_id> --card-data student/cards/data/<topic_id>.card_data.json --json
   uv run --no-project python -B .engine/scripts/db.py upsert-glossary --term "<term>" --definition "<definition>" --topic <topic_id> --category "<category>" --json
   uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
   ```

### Paso 5 — Barra de Estado y Telemetría (`<N>` = llamadas a `student-coach`)

```powershell
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command warmup --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

Resume temas consolidados (y ruta de la Mastery Card generada en `student/cards/cards/<topic_id>.html` si se forjó), próximas fechas FSRS, bugs derrotados/contenidos y barra `statusline.py`.

### 👉 Siguiente Paso Recomendado
`<recommendation.command>` (por ejemplo `/next-lesson`, `/boss-fight` si completaste un Tier o `/gallery` para admirar tu nueva Mastery Card)
- Alternativa 1: `/gallery` (explorar tu galería y mapa visual de tarjetas).
- Alternativa 2: `/end-day` (cerrar tu sesión tras el calentamiento).
