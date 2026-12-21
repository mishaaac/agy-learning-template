---
name: create-practice
description: "Activa /create-practice para generar en 1 lote toda la batería práctica multi-ángulo de un tema o expansión DLC vía practice-architect, validar con qa_preflight --mode starter, registrar misiones y auditar en 1 turno con scope-auditor."
---

# `/create-practice` — Fábrica de Batería Práctica en Lote (v2.0.0)

Diseña y entrega en un único lote (*batch*) las 3–4 misiones multi-ángulo del tema activo (o expansión DLC) con presupuesto óptimo (**objetivo `<= 2` llamadas a subagentes**: 1 `practice-architect` + 1 `scope-auditor`), validación determinista `qa_preflight.py --mode starter` y registro ACID en `practice_missions`.

## Guardas Estrictas

- **Prerrequisito teórico:** para temas base, verifica `progress.theory_completed == 1` (para DLC, `expansion.status == 'in_progress'`). Si aún falta la teoría, detente con `--subagent-calls 0` y dirige a `/next-lesson` o `/expand`.
- **Anti-spoiler (REQ-11):** ningún `README.md` puede contener soluciones ni recetas paso a paso; los archivos iniciales son stubs mínimos (`NotImplementedError` / `TODO`).
- **Estándar bilingüe (REQ-13) y techo estricto (REQ-22):** `README.md` 100% en español; código, tests visibles y `.engine/hidden_tests/` 100% en inglés; cero `forbidden_concepts`.
- **Propiedad exclusiva (ADR-045):** solo `practice-architect` escribe en `student/practices/` y `.engine/hidden_tests/`; `scope-auditor` es `read-only` con acceso autorizado a `.engine/hidden_tests/`.

## Secuencia Operativa

### Paso 1 — Micro-Contexto y Política de Docs por Tier (ADR-042)

1. **Cargar micro-contexto acotado (`<= 4 KB`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
   ```
   (Usa `--topic <topic_id> --json` o `--expansion <expansion_id> --json` si el usuario indicó un objetivo concreto.)
2. **Política `fetch_docs.py` por Tier (ADR-042):**
   - **Tiers 0–2:** reutiliza directamente la pizarra `student/vault/pizarras/<slug>.md` sin nuevas consultas (`reuse_chalkboard`).
   - **Tiers 3–8:** consulta únicamente APIs sensibles a versión del lenguaje objetivo:
     ```powershell
     uv run --no-project python -B .engine/scripts/fetch_docs.py --command create-practice --tier <tier> --query "<api sensible a version>" --max-lines 100 --json
     ```

### Paso 2 — Generación en Lote (1 sola llamada a `practice-architect` Modo `BATCH_CREATE`)

Delega en `practice-architect` (modo `BATCH_CREATE`) la creación de **3 a 4 misiones complementarias** bajo `student/practices/<topic_slug>/` (trazado/predicción, guiada/Parsons, caja negra desde contrato y depuración/integración) con sus pruebas ocultas espejo en `.engine/hidden_tests/<mission_dir>/` y soporte opcional de VS Code CodeTour (`.tours/*.tour`) cuando ayude a orientar la lectura sin spoilers.

### Paso 3 — Compuerta Determinista `qa_preflight.py --mode starter` + Registro en SQLite

1. **Autoverificación 0-tokens en modo starter** (exige REQ-11/13/22 en verde, `starter_compile_ok: true`, `unexpected_errors: []` y `tests_fail_as_expected: true`):
   ```powershell
   uv run --no-project python -B .engine/scripts/qa_preflight.py --batch student/practices/<topic_slug> --topic <topic_id> --mode starter --json
   ```
2. **Registrar el lote de misiones en `practice_missions`** (vía flags individuales o lote JSON con `--file <ruta_json>`):
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-mission --id <mission_id> --topic <topic_id> --mission-type <standard|trace|guided|blackbox|debug|combo|dlc> --title "<titulo>" --slug <mission_slug> --path student/practices/<topic_slug>/<mission_dir> --status pending --json
   ```

### Paso 4 — Auditoría Semántica Independiente en 1 Turno (`scope-auditor`)

Envía a `scope-auditor` (`read-only`) el micro-contexto (`allowed_concepts`, `forbidden_concepts`, `subconcepts`), la confirmación `PASS` de `qa_preflight.py --mode starter` y la lista de rutas en `student/practices/` y `.engine/hidden_tests/`:
- Si `VEREDICTO: APROBADO` → entrega la batería al estudiante.
- Si `VEREDICTO: AJUSTAR | RECHAZADO` → ejecuta como máximo **1 ronda de corrección** en `practice-architect`, vuelve a validar con `qa_preflight.py --mode starter` y re-audita con `scope-auditor` antes de entregar.

### Paso 5 — Cierre y Telemetría (`<N>` = llamadas reales a `practice-architect` + `scope-auditor`)

```powershell
uv run --no-project python -B .engine/scripts/vault_sync.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command create-practice --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Lista de directorios creados en `student/practices/<topic_slug>/` (sin revelar jamás contenido ni rutas de `.engine/hidden_tests/`).
- Breve descripción de los ángulos cubiertos y cómo ejecutar los tests visibles localmente.
- Confirmación de auditoría en verde (`qa_preflight --mode starter` + `scope-auditor`) y barra `statusline.py`.

### 👉 Siguiente Paso Recomendado
`/review` (cuando hayas resuelto tu primera misión o la batería para evaluar pruebas visibles/ocultas y defensa conceptual)
- Alternativa 1: `/hint` (si te atascas y necesitas una pista socrática graduada sin spoilers).
- Alternativa 2: `/debug-coach` (si tienes un fallo o traza concreta que quieras diagnosticar paso a paso).
