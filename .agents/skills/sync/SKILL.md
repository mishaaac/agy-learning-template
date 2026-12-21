---
name: sync
description: "Activa /sync para sincronizar incrementalmente nuevos libros o capítulos con caché SHA-256 (chunk_book.py), pre-filtrado léxico FTS5 BM25 (get_topic_context.py) y regla de 2 ramas/DLC vía curriculum-architect."
---

# `/sync` — Sincronización Incremental Multi-Libro a Escala (FTS5 BM25 + ADR-015 / ADR-018)

Integra libros y capítulos nuevos o actualizados sobre un currículo existente (escalando a 15–50+ libros sin saturar contexto) mediante pre-procesamiento SHA-256, pre-filtrado léxico FTS5 BM25 en 0 tokens y clasificación incremental de 4 casos con `curriculum-architect` (modo `SYNC`).

## Guardas Estrictas

- **Prohibido volcar toda la base de datos al contexto:** la detección de candidatos duplicados o emparentados usa obligatoriamente `get_topic_context.py --sync-candidates` (FTS5 BM25, top-5 por concepto).
- **Invariante ADR-018 (protección de maestría):** nunca degrades ni reinicies el estado ni el puntaje de un tema ya en `provisional` o `consolidated` (`>= 90%`) al añadir un libro nuevo; cualquier contenido delta sobre un tema ya dominado entra como expansión DLC en `expansions`.
- **Único subagente autorizado:** `curriculum-architect` (modo `SYNC`).
- **Staging temporal efímero:** `.engine/ingested/<staging>.json` se elimina inmediatamente tras confirmar `db.py upsert-curriculum`.

## Secuencia Operativa

### Paso 1 — Detección Incremental SHA-256 (0 tokens)

1. **Procesar archivos nuevos o modificados en `student/books/raw/`:**
   ```powershell
   uv run --no-project python -B .engine/scripts/chunk_book.py --json
   ```
   (`chunk_book.py` compara `chapters.sha256` en SQLite y salta capítulos sin cambios en `< 5 ms`.)
2. **Evaluación de Fast-Path por delta vacío:**
   - Si `processed == 0` y no existen capítulos nuevos sin ingerir en `student/books/formatted/` respecto a `chapters`/`concepts`, informa en español que el currículo ya está sincronizado al día (**0 subagentes**), registra telemetría y termina limpiamente:
     ```powershell
     uv run --no-project python -B .engine/scripts/statusline.py --json
     uv run --no-project python -B .engine/scripts/db.py log-metric --command sync --subagent-calls 0 --mode <eco|turbo> --json
     ```
   - Si `needs_llm_review_count > 0`, ejecuta o recomienda primero `/format-chapter` para rescatar los capítulos complejos antes de sincronizar conceptos.

### Paso 2 — Pre-filtrado Léxico FTS5 BM25 y Clasificación en 4 Casos (`curriculum-architect` Modo `SYNC`)

1. **Pre-filtrado determinista (0 tokens):** por cada concepto o subconcepto candidato detectado en los capítulos delta, se consulta el índice FTS5 BM25 para recuperar únicamente los top-5 conceptos existentes más cercanos:
   ```powershell
   uv run --no-project python -B .engine/scripts/get_topic_context.py --sync-candidates --query "<concepto o subconcepto>" --limit 5 --json
   ```
2. **Delegación a `curriculum-architect` (modo `SYNC`):** clasifica cada candidato en exactamente 1 de los 4 casos aplicando la **regla de 2 ramas (ADR-015)**:
   - **Caso 1 — `duplicate_ref`:** el concepto ya existe con el mismo alcance; solo fusiona la nueva referencia de libro/capítulo en `concepts.source_refs_json` (y actualiza `books`/`chapters`).
   - **Caso 2 — Concepto nuevo (`full` o `teaser`):** inserta el concepto y su fila en `syllabus_topics` dentro de su Tier exacto (`0..8`) con prerrequisitos acíclicos (o en cuarentena `is_quarantined = 1`, `status = 'deferred_teaser'` si es `teaser`).
   - **Caso 3 — Promoción `teaser -> full` (ADR-013 / ADR-015):** si el nuevo libro explica a fondo un concepto previamente en cuarentena, promueve `concepts.depth = 'full'`, `syllabus_topics.depth = 'full'`, `is_quarantined = 0` y asigna `status = 'ready'` (o `'locked'` si tiene prerrequisitos pendientes) para validación DAG.
   - **Caso 4 — Expansión DLC (`v1.1+`, REQ-20 / ADR-018):** si el nuevo libro agrega subconceptos avanzados sobre un tema ya `provisional` o `consolidated` (`>= 90%`), inserta una expansión en `expansions` (`status = 'ready'` si sus prerrequisitos están cumplidos, o `'locked'` si faltan prerrequisitos; `id` único sin colisión con `syllabus_topics.id`) **sin modificar jamás el puntaje ni degradar el estado del tema padre**.
   - Si detecta APIs obsoletas frente a `profile.language_version`, moderniza notas bajo REQ-22 con:
     ```powershell
     uv run --no-project python -B .engine/scripts/fetch_docs.py --query "<api o sintaxis vigente>" --max-lines 100 --json
     ```

### Paso 3 — Persistencia ACID y Regla de 2 Ramas (ADR-015)

1. **Simular, aplicar y limpiar staging temporal:**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --dry-run --json
   uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --json
   Remove-Item .engine/ingested/<staging>.json
   ```
2. **Aplicación de la Regla de 2 Ramas:**
   - **Rama 1 — Solo `duplicate_ref`:** si el delta contiene **únicamente** referencias duplicadas (`books`/`chapters`/`source_refs_json`), **omite** el reordenamiento topológico del sílabo y valida integridad directa:
     ```powershell
     uv run --no-project python -B .engine/scripts/validate_state.py --json
     uv run --no-project python -B .engine/scripts/statusline.py --json
     uv run --no-project python -B .engine/scripts/db.py log-metric --command sync --subagent-calls <N> --mode <eco|turbo> --json
     ```
   - **Rama 2 — Cambios estructurales (conceptos nuevos, promociones `teaser -> full` o expansiones DLC):** ejecuta la secuencia completa de validación DAG, recálculo de alcance, recomendación siguiente y sincronización del vault:
     ```powershell
     uv run --no-project python -B .engine/scripts/validate_dag.py --json
     uv run --no-project python -B .engine/scripts/validate_state.py --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recompute-scope --apply --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     uv run --no-project python -B .engine/scripts/vault_sync.py --json
     uv run --no-project python -B .engine/scripts/statusline.py --json
     uv run --no-project python -B .engine/scripts/db.py log-metric --command sync --subagent-calls <N> --mode <eco|turbo> --json
     ```

## Formato de Respuesta al Estudiante (100% Español)

Resume los resultados reales del delta:
- Capítulos nuevos/modificados (`processed`) vs. saltados por SHA-256 (`skipped_unchanged`).
- Desglose de los 4 casos: referencias fusionadas (`duplicate_ref`), temas nuevos insertados por Tier, promociones `teaser -> full` y expansiones DLC creadas (confirmando preservación íntegra de los temas padre).
- Rama aplicada (solo referencias vs. actualización estructural con DAG) y resultados de `validate_dag.py` / `validate_state.py` / `statusline.py`.

### 👉 Siguiente Paso Recomendado
`<next_command reportado por statusline.py>` (por ejemplo `/expand` si se desbloqueó una expansión DLC, o `/roadmap` para revisar los nuevos temas integrados)
- Alternativa 1: `/roadmap` (visualizar dónde se insertaron los nuevos temas y expansiones DLC en Tiers 0–8).
- Alternativa 2: `/vault-sync` (confirmar el Dashboard de Obsidian actualizado si solo hubo `duplicate_ref`).
