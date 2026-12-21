---
name: audit-ai
description: "Activa /audit-ai para generar una misión de auditoría de código con bugs sutiles plausibles estrictamente dentro de allowed_concepts vía practice-architect, qa_preflight --mode starter y scope-auditor."
---

# `/audit-ai` — Auditoría de Código Aparentemente Limpio (v2.0.0)

Entrena pensamiento crítico y revisión de código: genera un módulo de aspecto profesional e idiomático (100% inglés) que oculta **1 a 3 bugs sutiles plausibles** construidos **estrictamente dentro de `allowed_concepts`** (cero `forbidden_concepts`), para que el estudiante los localice, explique y corrija.

## Guardas Estrictas

- **Techo estricto (REQ-22):** tanto el código con bugs como su corrección idiomática deben permanecer 100% dentro de `allowed_concepts` + tema activo, sin introducir construcciones de Tiers superiores.
- **Anti-spoiler (REQ-11):** el `README.md` (en español) plantea el escenario de auditoría y los requisitos funcionales sin delatar dónde están los errores ni ofrecer la solución.
- **Estándar bilingüe (REQ-13):** `README.md` en español; módulo auditado, comentarios, tests visibles y `.engine/hidden_tests/` 100% en inglés.
- **Presupuesto eficiente (`<= 2` subagentes):** 1 llamada a `practice-architect` (modo `AUDIT_AI`) + 1 turno de auditoría en `scope-auditor`.

## Secuencia Operativa

### Paso 1 — Micro-Contexto y Política de Docs (ADR-042)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
```

(Usa `--topic <topic_id> --json` si el estudiante indicó un tema específico.) En Tiers 3+, consulta APIs sensibles a versión solo si es necesario:

```powershell
uv run --no-project python -B .engine/scripts/fetch_docs.py --command create-practice --tier <tier> --query "<api sensible a version>" --max-lines 100 --json
```

### Paso 2 — Diseño del Módulo con Bugs Sutiles (1 llamada a `practice-architect` Modo `AUDIT_AI`)

Delega en `practice-architect` (modo `AUDIT_AI`) la creación de:
- `student/practices/<topic_slug>/<mission_dir>/README.md` (en español, escenario realista y contrato sin delatar los bugs).
- Código fuente en inglés con 1–3 defectos sutiles (casos límite, off-by-one, mutación inesperada, precedencia, estado) que **compilen limpiamente**.
- Pruebas visibles de humo y pruebas ocultas en `.engine/hidden_tests/<mission_dir>/` que fallen ante los bugs inyectados y pasen al corregirlos.

### Paso 3 — Validación `qa_preflight.py --mode starter` + Registro en `practice_missions`

En `--mode starter`, `qa_preflight.py` verifica que el módulo compile limpio (`starter_compile_ok: true`), cumpla REQ-11/13/22 y que la suite combinada (visibles + ocultas) **falle ante los bugs inyectados** (`tests_fail_as_expected: true`):

```powershell
uv run --no-project python -B .engine/scripts/qa_preflight.py --mission student/practices/<topic_slug>/<mission_dir> --topic <topic_id> --mode starter --json
uv run --no-project python -B .engine/scripts/db.py upsert-mission --id <mission_id> --topic <topic_id> --mission-type audit_ai --title "<titulo>" --slug <mission_slug> --path student/practices/<topic_slug>/<mission_dir> --status pending --json
```

### Paso 4 — Auditoría Semántica en 1 Turno (`scope-auditor`)

Envía a `scope-auditor` (`read-only`) el micro-contexto, la confirmación `PASS` de `qa_preflight.py --mode starter` y todas las rutas del desafío (visibles y ocultas) para confirmar que los bugs no violen REQ-22, no tengan spoilers en `README.md` y sean coherentes con las pruebas. Si emite `AJUSTAR` o `RECHAZADO`, realiza máximo 1 ajuste en `practice-architect` + re-preflight + re-auditoría.

### Paso 5 — Cierre y Telemetría (`<N>` llamadas a subagentes)

```powershell
uv run --no-project python -B .engine/scripts/vault_sync.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command audit-ai --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Ruta de la misión de auditoría en `student/practices/<topic_slug>/<mission_dir>/` y objetivo del encargo (sin revelar la ubicación de los bugs ni las pruebas ocultas).
- Instrucción clara: identifica los defectos, corrige el módulo y valida con tus pruebas antes de lanzar `/review`.

### 👉 Siguiente Paso Recomendado
`/review` (cuando hayas auditado y corregido el módulo para validar contra los tests ocultos y defender tus cambios)
- Alternativa 1: `/debug-coach` (si quieres investigar un síntoma paso a paso de forma socrática).
- Alternativa 2: `/hint` (si necesitas una pista graduada sobre qué ángulo revisar sin spoilers).
