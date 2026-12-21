---
name: ingest-books
description: "Activa /ingest-books para ingerir capítulos formateados de student/books/formatted/ en conceptos y subconceptos atómicos (REQ-15) con modernización vía fetch_docs.py y persistencia ACID en SQLite mediante curriculum-architect."
---

# `/ingest-books` — Ingesta Atómica Multi-Libro hacia SQLite (REQ-15)

Transforma los capítulos limpios de `student/books/formatted/<libro>/` en conceptos y subconceptos atómicos dentro de `.engine/state/engine.db` delegando la extracción semántica en `curriculum-architect` (modo `INGEST`), validando APIs vigentes con `fetch_docs.py` (ADR-042) y aplicando persistencia transaccional ACID vía `db.py upsert-curriculum`.

## Guardas Estrictas

- **Prohibido «1 capítulo = 1 tema» (REQ-15):** cada capítulo debe pulverizarse en conceptos enseñables independientes con `subconcepts` ordenados por `sort_order`.
- **Clasificación obligatoria de `depth`:** todo concepto se clasifica en `full` (autosuficiente), `teaser` (mención breve para cuarentena) u `overview` (panorama sin profundidad operativa).
- **Único subagente autorizado:** `curriculum-architect` (modo `INGEST`).
- **Staging temporal estricto:** el archivo `.engine/ingested/<staging>.json` es efímero; tras validar y aplicar `db.py upsert-curriculum`, se elimina inmediatamente.
- **Zero-MCP y SQLite único:** nunca escribas en `.engine/state/engine.db` fuera de `.engine/scripts/*.py`.

## Secuencia Operativa

### Paso 1 — Preflight de Perfil y Capítulos (0 subagentes)

1. **Verificar que el perfil esté inicializado y conocer lenguaje/versión y cuota:**
   ```powershell
   uv run --no-project python -B .engine/scripts/statusline.py --json
   ```
   - Si `"configured": false`, detente antes de delegar, registra telemetría con `--subagent-calls 0` e indica al estudiante ejecutar `/agy-learning`.
2. **Asegurar capítulos limpios en `student/books/formatted/`:**
   - Si existen archivos crudos pendientes o modificados en `student/books/raw/`, ejecuta primero el chunker determinista (0 tokens):
     ```powershell
     uv run --no-project python -B .engine/scripts/chunk_book.py --json
     ```
   - Si no hay ningún libro ni en `student/books/raw/` ni en `student/books/formatted/`, informa en español cómo depositar archivos `.md`/`.txt` en `student/books/raw/<libro>/` y detente sin invocar subagentes.
   - Si `chunk_book.py` reporta `needs_llm_review_count > 0`, recomienda o ejecuta primero `/format-chapter` antes de ingerir esos capítulos complejos.

### Paso 2 — Delegación a `curriculum-architect` (Modo `INGEST`)

Invoca a `curriculum-architect` en modo `INGEST` entregándole el lenguaje/versión del perfil (`profile.language`, `profile.language_version`) y los libros/capítulos de `student/books/formatted/<libro>/` a ingerir. El subagente ejecuta:
1. Lectura de los capítulos formateados y extracción atómica (REQ-15) en `books`, `chapters`, `concepts` (con `depth` en `full | teaser | overview` y `source_refs_json`) y `subconcepts`.
2. Cuando detecte sintaxis obsoleta o APIs deprecadas respecto a la versión objetivo, consulta documentación oficial vigente bajo política ADR-042 y techo REQ-22:
   ```powershell
   uv run --no-project python -B .engine/scripts/fetch_docs.py --query "<api o sintaxis vigente>" --max-lines 100 --json
   ```
   registrando notas concisas en `concepts.context7_notes`.
3. Generación de staging temporal `.engine/ingested/<staging>.json` (solo con las 9 claves válidas del contrato de `db.py upsert-curriculum`), simulación obligatoria y aplicación ACID:
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --dry-run --json
   uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --json
   Remove-Item .engine/ingested/<staging>.json
   ```

### Paso 3 — Cierre Determinista y Verificación

Tras recibir el reporte de `curriculum-architect`, confirma estado íntegro, barra de estado y registra telemetría exacta (`<N>` = llamadas reales realizadas a `curriculum-architect`):

```powershell
uv run --no-project python -B .engine/scripts/validate_state.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command ingest-books --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

Presenta un resumen conciso:
- Libros y capítulos ingeridos (`books`, `chapters`).
- Total de conceptos atómicos y subconceptos creados (`concepts`, `subconcepts`), desglosando `full` vs. `teaser`/`overview` y el índice FTS5 (`fts_indexed`).
- Modernizaciones de APIs aplicadas con `fetch_docs.py` (si hubo).
- Resultado de `validate_state.py` (`ok: true`, `sidecars_present: false`) y `statusline.py`.

### 👉 Siguiente Paso Recomendado
`/order` (para ordenar los conceptos ingeridos en la Escalera Universal de Tiers 0–8 y validar el DAG acíclico)
- Alternativa 1: `/format-chapter` (si deseas agregar o refinar capítulos adicionales antes de ordenar).
- Alternativa 2: `/doctor` (verificar el estado de la base SQLite y el entorno).
