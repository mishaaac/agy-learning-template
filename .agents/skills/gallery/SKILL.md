---
name: gallery
description: "Activa /gallery para regenerar y auditar la galería local de Mastery/Boss Cards, sincronizar assets o forjar/evolucionar tarjetas desde SQLite con render_card.py sin subagentes."
---

# `/gallery` — Galería Local, Forja de Mastery/Boss Cards y Glosario Vivo (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, `role is None` habilitado por `hook_guard.py` per ADR-045). Alias directo: `/cards`.

## Prohibiciones Absolutas

- **Nunca escribas ni edites manualmente archivos `.html`, `.css`, `.js` ni `.svg` en `student/cards/`.** Toda compilación HTML/JS/CSS y sincronización de assets pasa obligatoriamente por `.engine/scripts/render_card.py`.
- **Nunca inventes ni escribas claves derivadas del estado** (`score_percent`, `rarity`, `version`, `attempts_count`, `mastered_date`) dentro de `*.card_data.json`: `.engine/state/engine.db` es la fuente única de verdad.
- **0 subagentes** y **0 escrituras SQL directas**.

## Modo 1 — Regenerar / Auditar Galería y Sincronizar Assets

- **Reconstrucción estándar** (`index.html`, `map.html`, `glossary.html`, `manifest.js`):
  ```powershell
  uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
  ```
- **Forzar sincronización de assets** (cuando el usuario pide `--sync-assets` o tras `/upgrade-engine` con `assets_changed: true`):
  ```powershell
  uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --sync-assets --json
  ```

## Modo 2 — Forjar o Evolucionar Mastery Card de Tema o Boss Card

### Requisitos de Compuerta (verificados por `render_card.py` y `hook_guard.py`)
- **Mastery Card de tema (ADR-030):** estado `consolidated` o `decaying`, `score_percent >= 90`, `theory_completed = 1`, `battery_complete = 1`, `defense_passed = 1` y `emrn_grade` en `E | M`.
- **Boss Card de Tier (ADR-033):** `boss_fights.status == 'passed'` y todos los temas core del Tier con `>= 90%`.

### Paso a Paso Determinista

1. **Consultar contexto en solo lectura (para temas):**
   ```powershell
   uv run --no-project python -B .engine/scripts/get_topic_context.py --topic <topic_id> --json
   ```

2. **Redactar el JSON de datos infográficos** con `write_file` en `student/cards/data/<topic_id>.card_data.json` (o `student/cards/data/tier-<tier>.card_data.json` para Boss) cumpliendo estrictamente el esquema cerrado:
   - **Solo claves de `ALLOWED_CARD_DATA_KEYS`:** `topic_id`, `boss_id`, `title`, `subtitle`, `mental_model`, `analogy`, `core_rule`, `pitfall`, `code_snippet`, `mini_glossary`, `quick_flashback`, `diagram_svg`, `mascot`, `tags`, `key_takeaways`, `practice_notes`, `bestiary_notes`.
   - **Cero claves derivadas del estado** (`score_percent`, `rarity`, `version`, `attempts_count`, `mastered_date`).
   - **Regla estricta de 3 etiquetas `mini_glossary`:** incluye **exactamente 3 términos** en `code_snippet.mini_glossary` (preferido) **o** en raíz `mini_glossary` (**nunca en ambos**).
   - **Diseño infográfico anti-muro de texto (A4 imprimible):** prosa en español ultra-concisa (1–2 frases por bloque), `code_snippet` breve y limpio 100% en inglés (REQ-13), y `diagram_svg` opcional solo con SVG puro sin scripts ni URLs externas (`render_card.py` compacta automáticamente a `MAX_VISIBLE_PRACTICE_ROWS = 6` y `MAX_VISIBLE_BESTIARY_ITEMS = 2`).

3. **Validar `card_data.json` antes de compilar:**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py validate-card-data --input student/cards/data/<slug>.card_data.json --json
   ```
   Corrige cualquier error reportado hasta obtener `"ok": true`.

4. **Compilar la tarjeta HTML verificada:**
   - **Tarjeta de tema:**
     ```powershell
     uv run --no-project python -B .engine/scripts/render_card.py render-topic --topic <topic_id> --card-data student/cards/data/<topic_id>.card_data.json --json
     ```
   - **Tarjeta de Boss Fight:**
     ```powershell
     uv run --no-project python -B .engine/scripts/render_card.py render-boss --tier <tier> --card-data student/cards/data/tier-<tier>.card_data.json --json
     ```

5. **Persistir los 3 términos del `mini_glossary` en el Glosario Vivo (`glossary`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-glossary --term "<term>" --definition "<definition>" --topic <topic_id> --category "<category>" --json
   ```
   (También puedes insertar un lote en una sola transacción con `--file <ruta_json> --json`.)

6. **Reconstruir la galería completa (`index.html`, `map.html`, `glossary.html`, `manifest.js`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
   ```

## Cierre y Telemetría (`0` subagentes)

```powershell
uv run --no-project python -B .engine/scripts/db.py log-metric --command gallery --subagent-calls 0 --mode <eco|turbo> --json
```

Reporta al estudiante en español las rutas generadas (`student/cards/index.html`, `student/cards/map.html`, `student/cards/glossary.html`, tarjeta renderizada), conteo de temas/bosses, estado de `assets_sync` y cualquier advertencia.

### 👉 Siguiente Paso Recomendado
`/export-showcase` (para compilar tu Prueba de Maestría compartible en `student/showcase/index.html`)
- Alternativa 1: `/next` (continuar con el siguiente objetivo prioritario del curso).
- Alternativa 2: `/vault-sync` (mantener sincronizado el Dashboard de `student/vault/`).
