---
name: format-chapter
description: "Activa /format-chapter para limpiar capítulos crudos de student/books/raw/ hacia student/books/formatted/ usando chunk_book.py con caché SHA-256 (0 tokens) y fallback selectivo de curriculum-architect solo si needs_llm_review es true."
---

# `/format-chapter` — Limpieza Determinista y Rescate Editorial de Capítulos (ADR-010)

Convierte capítulos crudos de `student/books/raw/<libro>/<cap>.(txt|md)` en Markdown limpio en `student/books/formatted/<libro>/<cap>.md` priorizando siempre el procesador determinista de 0 tokens (`chunk_book.py` con caché SHA-256) y reservando al subagente `curriculum-architect` únicamente para capítulos complejos marcados con `needs_llm_review: true`.

## Guardas Innegociables

- **Convención ADR-010:** empareja cada archivo por ruta relativa y stem (`student/books/raw/<book_slug>/<rel>.(txt|md)` → `student/books/formatted/<book_slug>/<rel>.md`).
- **Inmutabilidad absoluta de `raw/`:** nunca modifiques, renombres ni elimines archivos dentro de `student/books/raw/`.
- **Propiedad exclusiva (ADR-045):** solo `chunk_book.py` y el subagente `curriculum-architect` pueden escribir en `student/books/formatted/`.
- **Único subagente permitido:** `curriculum-architect` en modo `FORMAT_FALLBACK` (solo cuando `needs_llm_review_count > 0`).
- **Estado único en SQLite:** nunca mutes `.engine/state/engine.db` directamente; toda persistencia pasa por `.engine/scripts/*.py`.

## Secuencia Operativa

### Paso 1 — Pre-procesamiento Determinista Obligatorio (`chunk_book.py`, 0 tokens)

Ejecuta SIEMPRE primero `chunk_book.py` (para todos los libros o filtrado por `--book <book_slug>` si el estudiante indicó un libro específico):

- **Todos los libros en `student/books/raw/`:**
  ```powershell
  uv run --no-project python -B .engine/scripts/chunk_book.py --json
  ```
- **Libro específico (`<book_slug>`):**
  ```powershell
  uv run --no-project python -B .engine/scripts/chunk_book.py --book <book_slug> --json
  ```
- **Simulación previa opcional (`--dry-run`, sin escribir en disco ni SQLite):**
  ```powershell
  uv run --no-project python -B .engine/scripts/chunk_book.py --book <book_slug> --dry-run --json
  ```

Analiza la salida JSON real: `books_processed`, `processed`, `skipped_unchanged`, `needs_llm_review_count`, `elapsed_ms` y la lista `chapters` (`book_id`, `relative_path`, `stem`, `status`, `needs_llm_review`, `review_reasons`, `output_path`).

### Paso 2 — Decisión Fast-Path vs. Fallback Selectivo

- **Rama A — Fast-Path puro (`needs_llm_review_count == 0`):**
  - Todos los capítulos fueron saltados por caché SHA-256 (`skipped_unchanged`) o formateados limpiamente sin alertas editoriales.
  - **No invoques ningún subagente (`subagent_calls = 0`).**
  - Registra telemetría ligera:
    ```powershell
    uv run --no-project python -B .engine/scripts/db.py log-metric --command format-chapter --subagent-calls 0 --mode <eco|turbo> --json
    ```

- **Rama B — Rescate selectivo (`needs_llm_review_count > 0`):**
  - Filtra estrictamente los capítulos con `"needs_llm_review": true` (por motivos `complex_table_or_columns`, `latex_math_blocks`, `dense_figures_or_diagrams`, `ocr_control_or_replacement_chars`, `high_fragmented_line_ratio`).
  - Delega **únicamente esos capítulos** en `curriculum-architect` (modo `FORMAT_FALLBACK`), pasando la lista exacta de rutas de `student/books/raw/...`, sus destinos en `student/books/formatted/...` y los `review_reasons`.
  - Si `curriculum-architect` actualiza metadatos de capítulos (`needs_llm_review: false`) mediante staging JSON en `.engine/ingested/<staging>.json`, valida que siga el flujo oficial:
    ```powershell
    uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --dry-run --json
    uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --json
    Remove-Item .engine/ingested/<staging>.json
    uv run --no-project python -B .engine/scripts/validate_state.py --json
    ```
  - Registra el conteo exacto de invocaciones reales a `curriculum-architect` (`<N>`):
    ```powershell
    uv run --no-project python -B .engine/scripts/db.py log-metric --command format-chapter --subagent-calls <N> --mode <eco|turbo> --json
    ```

## Formato de Respuesta al Estudiante (100% Español)

Resume claramente:
- Libros escaneados (`books_processed`), capítulos procesados (`processed`), saltados por caché SHA-256 (`skipped_unchanged`) y tiempo en ms (`elapsed_ms`).
- Si hubo capítulos con `needs_llm_review: true`, detalla cuáles fueron refinados por `curriculum-architect` y confirma que `student/books/raw/` permanece intacto.
- Conteo real de llamadas a subagentes (`0` en Fast-Path o `N` en fallback).

### 👉 Siguiente Paso Recomendado
`/ingest-books` (si es tu carga inicial de libros) o `/sync` (si ya tienes un temario ordenado y agregaste capítulos/libros nuevos)
- Alternativa 1: `/doctor` (verificar integridad de SQLite y acceso al entorno).
- Alternativa 2: `/roadmap` (consultar el estado actual del temario antes de sincronizar).
