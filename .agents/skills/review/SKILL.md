---
name: review
description: "Activa /review para evaluar prácticas con code-reviewer en sandbox (visibles + hidden_tests + EMRN + micro-commit resiliente), conducir micro-defensa CS1-CR con student-coach y cerrar el progreso en 2 fases."
---

# `/review` — Revisión Técnica, Micro-Defensa CS1-CR y Cierre en 2 Fases (v2.0.0)

Orquesta la evaluación integral de las soluciones del estudiante en `student/practices/` siguiendo estrictamente la disciplina de **2 fases (ADR-044 / ADR-021)** con `code-reviewer` y `student-coach`, sin editar jamás el código del estudiante ni filtrar contenido de `.engine/hidden_tests/`.

## Guardas Estrictas

- **Mínimo privilegio:** `code-reviewer` lee `.engine/hidden_tests/` y ejecuta sandbox, pero nunca edita código del estudiante; `student-coach` es `read-only` y está bloqueado de `.engine/hidden_tests/`.
- **Micro-commit Git resiliente (ADR-023):** `git add` apunta exclusivamente a `student/practices/<topic_slug>/<mission_dir>`; si el sandbox bloquea `.git/` en solo lectura, nunca abortes: emite `GIT_COMMIT_HASH: sandbox-readonly` y `GIT_SUGGESTED_CMD`.
- **Anti-copia (REQ-12):** toda respuesta de micro-defensa pasa por `integrity_preflight.py` antes del veredicto final.
- **Protección DLC (ADR-018 / ADR-021):** al cerrar una expansión DLC `in_progress`, **omite `--topic <parent_topic_id>`** en `evaluate-route --apply` y usa `check-gate --mode expansion` para no tocar ni degradar `progress` del tema padre.

## Fase A — Verificación Técnica y Vista Previa Read-Only (`code-reviewer`)

1. **Cargar micro-contexto del tema o expansión:**
   ```powershell
   uv run --no-project python -B .engine/scripts/get_topic_context.py --topic <topic_id> --json
   ```
   (Usa `--expansion <expansion_id> --json` si la misión corresponde a una expansión DLC.)
2. **Micro-commit resiliente en sandbox (ADR-023):**
   ```powershell
   git status --short
   git diff -- student/practices/<topic_slug>/<mission_dir>
   git add student/practices/<topic_slug>/<mission_dir>
   git commit -m "wip(<topic_id>): attempt <N> on <mission_dir>"
   ```
3. **Preflight determinista en modo solución (visibles + `.engine/hidden_tests/` + sintaxis/linter + REQ-13 + REQ-22):**
   ```powershell
   uv run --no-project python -B .engine/scripts/qa_preflight.py --mission student/practices/<topic_slug>/<mission_dir> --topic <topic_id> --mode solution --json
   ```
4. **Vista previa de ruta, fatiga (REQ-26A) y compuerta (SIN `--apply`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py evaluate-route --topic <topic_id> --emrn-grade <E|M|R|N> --tests-passed-ratio <ratio> --hints-used <hints> --failed-attempts <failed> --repeated-error-streak <streak> --same-bug-burst <burst> --impulsive-edits <impulsive> --json
   uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode day0 --topic <topic_id> --score <score> --battery-complete --defense-passed --json
   ```
   (Para expansión DLC usa `--mode expansion --expansion <expansion_id> --score <score> --defense-passed --json`.)

Si las pruebas/código no están listos para cierre (`R | N` o fallos críticos), entrega el diagnóstico en español sin revelar las pruebas ocultas, registra el intento fallido con `db.py upsert-mission` + `evaluate-route --apply` y guía a corregir antes de pasar a la micro-defensa.

## Fase Intermedia — Micro-Defensa CS1-CR (`student-coach` Modo `DEFENSE`)

Cuando la solución es candidata a aprobación (`E | M`):
1. Delega en `student-coach` (modo `DEFENSE` / `CS1_CR`, `read-only`, compatible con `/voice live`), entregándole únicamente la ruta del código del estudiante y el micro-contexto (nunca `.engine/hidden_tests/`).
2. `student-coach` formula **2 preguntas concretas** sobre decisiones de implementación, trazado y casos borde del código del estudiante y solicita nivel de confianza (`1–3`).
3. Al responder el estudiante, el orquestador ejecuta obligatoriamente el filtro anti-copia:
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
4. Pasa el JSON de `integrity_preflight.py` a `student-coach` para emitir `DEFENSE_VERDICT: PASS | FAIL`, `ILLUSION_OF_COMPETENCE_FLAGS` y `LOW_CONFIDENCE`.

## Fase B — Cierre Transaccional en SQLite

- **Si `DEFENSE_VERDICT: FAIL` o EMRN `R | N`:** no ejecutes `check-gate --apply` para promover el tema; persiste el intento, ruta diagnóstica y recomendación:
  ```powershell
  uv run --no-project python -B .engine/scripts/db.py upsert-mission --id <mission_id> --topic <topic_id> --status failed --emrn-grade <R|N> --score <score> --increment-attempts --json
  uv run --no-project python -B .engine/scripts/progression_engine.py evaluate-route --topic <topic_id> --emrn-grade <R|N> --tests-passed-ratio <ratio> --no-defense-interview-passed --illusion-of-competence-flags <N> --apply --json
  uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
  ```
- **Si `DEFENSE_VERDICT: PASS` y EMRN `E | M`:** ejecuta el cierre atómico completo:
  1. **Actualizar misión y registrar bug en Bestiario (si se detectó un patrón relevante):**
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py upsert-mission --id <mission_id> --topic <topic_id> --status passed --emrn-grade <E|M> --score <score> --increment-attempts --json
     uv run --no-project python -B .engine/scripts/db.py upsert-bestiary --bug-id <bug_id> --topic <topic_id> --title "<titulo>" --category "<categoria>" --symptom "<sintoma>" --root-cause "<causa_raiz>" --prevention-rule "<regla>" --status <active|contained|defeated> --json
     ```
  2. **Persistir ruta reiniciando rachas de fallo (ADR-021):**
     - Tema base:
       ```powershell
       uv run --no-project python -B .engine/scripts/progression_engine.py evaluate-route --topic <topic_id> --emrn-grade <E|M> --tests-passed-ratio <ratio> --defense-interview-passed --core-logic-passed --hidden-edge-cases-passed --failed-attempts 0 --repeated-error-streak 0 --apply --json
       ```
     - Expansión DLC `in_progress` (omite `--topic` para preservar intacto `progress` del tema padre):
       ```powershell
       uv run --no-project python -B .engine/scripts/progression_engine.py evaluate-route --emrn-grade <E|M> --tests-passed-ratio <ratio> --defense-interview-passed --core-logic-passed --hidden-edge-cases-passed --failed-attempts 0 --repeated-error-streak 0 --apply --json
       ```
  3. **Aplicar compuerta (`day0` o `expansion`) y actualizar FSRS-6 (nativo sin `--apply`):**
     - Tema base con batería completa (`>= 90%` → `provisional`):
       ```powershell
       uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode day0 --topic <topic_id> --score <score> --battery-complete --defense-passed --apply --json
       uv run --no-project python -B .engine/scripts/fsrs_engine.py review <topic_id> --rating <3|4> --review-type day0 --json
       ```
     - Tema base con batería aún parcial:
       ```powershell
       uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode day0 --topic <topic_id> --score <score> --no-battery-complete --defense-passed --apply --json
       ```
     - Expansión DLC aprobada (sin degradar el tema padre, ADR-018):
       ```powershell
       uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode expansion --expansion <expansion_id> --score <score> --defense-passed --apply --json
       ```
     - Si fue `/combo-practice` aprobada, acredita crédito implícito FIRe (`weight = 0.35`) a los temas previos integrados:
       ```powershell
       uv run --no-project python -B .engine/scripts/fsrs_engine.py implicit-credit --topics "<topic_prev_1>,<topic_prev_2>" --source-topic <topic_id> --weight 0.35 --json
       ```
  4. **Recalcular alcance, actividad diaria (ADR-028), recomendación, bóveda, barra y telemetría (`<N>` = llamadas a `code-reviewer` + `student-coach`):**
     ```powershell
     uv run --no-project python -B .engine/scripts/progression_engine.py recompute-scope --apply --json
     uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     uv run --no-project python -B .engine/scripts/vault_sync.py --json
     uv run --no-project python -B .engine/scripts/statusline.py --json
     uv run --no-project python -B .engine/scripts/db.py log-metric --command review --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
     ```

## Formato de Respuesta al Estudiante (100% Español)

Resume calificación EMRN, resultado de pruebas visibles/ocultas (solo síntomas, nunca código oculto), veredicto de micro-defensa, ruta asignada, estado de micro-commit (`GIT_COMMIT_HASH` / `GIT_SUGGESTED_CMD` si aplica), detección no punitiva de fatiga y barra `statusline.py`.

### 👉 Siguiente Paso Recomendado
`<recommendation.command>` (por ejemplo `/next-lesson` tras promover a `provisional`, `/review` si quedan misiones en la batería o `/gallery` tras completar una expansión DLC)
- Alternativa 1: `/combo-practice` (integrar temas previos mientras esperas la ventana de consolidación de 24 h).
- Alternativa 2: `/end-day` (cerrar tu jornada guardando racha y dashboard).
