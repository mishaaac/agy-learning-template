---
name: cards
description: "Activa /cards como alias directo de /gallery para auditar la galería de Mastery/Boss Cards, sincronizar assets o forjar/evolucionar tarjetas desde SQLite con render_card.py sin subagentes."
---

# `/cards` — Alias Directo de `/gallery` (Fast-Path)

Esta skill es el **alias directo de `/gallery`** y ejecuta exactamente el mismo flujo determinista desde el agente principal (**Fast-Path: 0 subagentes**, `role is None` habilitado por `hook_guard.py` per ADR-045).

## Prohibiciones Absolutas

- **Prohibido escribir o editar manualmente `.html`, `.css`, `.js` o `.svg` en `student/cards/`.** Toda generación visual se delega estrictamente a `.engine/scripts/render_card.py`.
- **Prohibido incluir claves derivadas del estado** (`score_percent`, `rarity`, `version`, `attempts_count`, `mastered_date`) en `*.card_data.json`.
- **0 subagentes** y **0 mutaciones SQL directas**.

## Operación 1 — Regenerar Galería y Sincronizar Assets

- **Reconstrucción estándar (`index.html`, `map.html`, `glossary.html`, `manifest.js`):**
  ```powershell
  uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
  ```
- **Forzar sincronización de assets (`.engine/templates/assets/` → `student/cards/assets/`):**
  ```powershell
  uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --sync-assets --json
  ```

## Operación 2 — Forjar o Evolucionar Mastery Card o Boss Card

1. **Consultar contexto del tema (solo lectura):**
   ```powershell
   uv run --no-project python -B .engine/scripts/get_topic_context.py --topic <topic_id> --json
   ```
2. **Redactar `student/cards/data/<topic_id>.card_data.json` (o `student/cards/data/tier-<tier>.card_data.json` para Boss)** respetando estrictamente `ALLOWED_CARD_DATA_KEYS` (`topic_id`, `boss_id`, `title`, `subtitle`, `mental_model`, `analogy`, `core_rule`, `pitfall`, `code_snippet`, `mini_glossary`, `quick_flashback`, `diagram_svg`, `mascot`, `tags`, `key_takeaways`, `practice_notes`, `bestiary_notes`), exactamente **3 etiquetas** en `code_snippet.mini_glossary` o raíz `mini_glossary` (nunca ambos), prosa concisa en español anti-muro de texto y código en inglés (REQ-13).
3. **Validar esquema cerrado:**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py validate-card-data --input student/cards/data/<slug>.card_data.json --json
   ```
4. **Compilar la tarjeta verificada (compuerta `>= 90%` para temas `consolidated`/`decaying`, o `boss_fights.status == 'passed'` para Boss):**
   - Tema:
     ```powershell
     uv run --no-project python -B .engine/scripts/render_card.py render-topic --topic <topic_id> --card-data student/cards/data/<topic_id>.card_data.json --json
     ```
   - Boss:
     ```powershell
     uv run --no-project python -B .engine/scripts/render_card.py render-boss --tier <tier> --card-data student/cards/data/tier-<tier>.card_data.json --json
     ```
5. **Persistir términos del `mini_glossary` en SQLite (`glossary`) y reconstruir galería:**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-glossary --term "<term>" --definition "<definition>" --topic <topic_id> --category "<category>" --json
   uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
   ```

## Cierre y Telemetría (`0` subagentes)

```powershell
uv run --no-project python -B .engine/scripts/db.py log-metric --command cards --subagent-calls 0 --mode <eco|turbo> --json
```

Presenta en español las rutas generadas en `student/cards/`, el resumen de tarjetas/bosses y cualquier advertencia.

### 👉 Siguiente Paso Recomendado
`/export-showcase` (para generar tu Prueba de Maestría en `student/showcase/index.html`)
- Alternativa 1: `/next` (seguir con la siguiente prioridad curricular).
- Alternativa 2: `/roadmap` (ver qué temas o Boss Fights están próximos a consolidarse).
