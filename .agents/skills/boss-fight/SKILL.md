---
name: boss-fight
description: "Activa /boss-fight para verificar la compuerta de Tier >= 90%, crear el mini-proyecto CLI con practice-architect/scope-auditor, evaluarlo con code-reviewer y defensa arquitectónica con student-coach, y forjar la Boss Card HTML."
---

# `/boss-fight` — Proyecto Integrador de Tier, Defensa Arquitectónica y Boss Card (ADR-033)

Orquesta el desafío integrador de fin de Tier `<N>` en dos modos (creación del proyecto y evaluación/defensa), garantizando la compuerta estricta `>= 90%` en **todos los temas core activos del Tier** y forjando la Boss Card HTML directamente desde el agente principal (`role=None`) al derrotar al Boss.

## Guardas Innegociables (ADR-033 / ADR-057)

- **Compuerta de Tier obligatoria:** todos los temas core (`depth = 'full'`, `is_quarantined = 0`) del Tier `<N>` deben estar en `provisional | consolidated` con `score_percent >= 90%`. Si falta alguno, **bloquea el Boss Fight con `--subagent-calls 0`** y lista los temas bloqueantes.
- **Techo estricto (REQ-22):** el proyecto CLI integra todos los temas del Tier `<= N` con **cero** conceptos de Tiers `> N`.
- **Anti-copia (REQ-12):** las 5 respuestas de la defensa arquitectónica pasan por `integrity_preflight.py`.
- **Forja segura de Boss Card:** nunca edites manualmente `.html`, `.css`, `.js` ni `.svg`; genera solo `student/cards/data/boss-tier-<tier>.card_data.json` y compila con `render_card.py render-boss`.

## Paso 1 — Preflight Estricto de Compuerta de Tier (0 subagentes)

```powershell
uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode boss --tier <tier> --json
```

Si `"passed": false`, muestra `blocking_topics` y `reasons` en español, registra telemetría y detente:

```powershell
uv run --no-project python -B .engine/scripts/db.py log-metric --command boss-fight --subagent-calls 0 --mode <eco|turbo> --json
```

## Modo A — Creación e Inicio del Boss Fight

1. **Habilitar el registro de compuerta del Boss en SQLite:**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode boss --tier <tier> --apply --json
   ```
2. **Diseñar el mini-proyecto CLI multi-archivo (`practice-architect` Modo `BOSS_FIGHT`):**
   Delega en `practice-architect` la creación del proyecto en `student/practices/<boss_dir>/` (`README.md` en español con especificación completa sin spoilers, estructura starter mínima en inglés, tests de humo visibles) y la suite oculta en `.engine/hidden_tests/<boss_dir>/`.
3. **Validar en modo starter y registrar inicio (`in_progress`) en `boss_fights`:**
   ```powershell
   uv run --no-project python -B .engine/scripts/qa_preflight.py --mission student/practices/<boss_dir> --mode starter --json
   uv run --no-project python -B .engine/scripts/db.py upsert-boss-fight --tier <tier> --slug <boss_slug> --project-path student/practices/<boss_dir> --status in_progress --json
   ```
4. **Auditoría semántica en 1 turno (`scope-auditor`):** verifica REQ-22, REQ-11, REQ-13 y coherencia con tests ocultos (máximo 1 ajuste en `practice-architect` si responde `AJUSTAR | RECHAZADO`).
5. **Sincronizar bóveda, barra y telemetría:**
   ```powershell
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command boss-fight --subagent-calls <N> --mode <eco|turbo> --json
   ```

## Modo B — Entrega, Defensa Arquitectónica y Forja de Boss Card

1. **Verificación técnica en sandbox (`code-reviewer`):**
   Ejecuta `qa_preflight.py --mode solution`, pruebas visibles + ocultas, linter y micro-commit Git resiliente (`student/practices/<boss_dir>`):
   ```powershell
   uv run --no-project python -B .engine/scripts/qa_preflight.py --mission student/practices/<boss_dir> --mode solution --json
   ```
2. **Defensa arquitectónica de 5 preguntas (`student-coach` Modo `DEFENSE` / `BOSS_ARCHITECTURE`):**
   Compatible con `/voice live`. El orquestador pasa las respuestas por `integrity_preflight.py` antes del veredicto:
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <boss_slug> --answer "<respuesta del estudiante>" --json
   ```
3. **Cierre determinista en SQLite:**
   - **Si falla pruebas (`score < 90`) o `DEFENSE_VERDICT: FAIL`:**
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py upsert-boss-fight --tier <tier> --status failed --score <score> --no-defense-passed --increment-attempts --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     ```
   - **Si aprueba (`score >= 90` y `DEFENSE_VERDICT: PASS`):**
     ```powershell
     uv run --no-project python -B .engine/scripts/progression_engine.py check-gate --mode boss --tier <tier> --apply --json
     uv run --no-project python -B .engine/scripts/db.py upsert-boss-fight --tier <tier> --status passed --score <score> --defense-passed --increment-attempts --json
     uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     uv run --no-project python -B .engine/scripts/vault_sync.py --json
     ```
4. **Forja directa de Boss Card HTML (Agente Principal `role=None`, 0 subagentes extra):**
   Al marcarse `status == 'passed'`:
   - Redacta con `write_file` el archivo `student/cards/data/boss-tier-<tier>.card_data.json` respetando `ALLOWED_CARD_DATA_KEYS`, 3 etiquetas `mini_glossary` y cero claves derivadas del estado.
   - Valida, compila la Boss Card HTML, guarda los términos en `glossary` y reconstruye la galería:
     ```powershell
     uv run --no-project python -B .engine/scripts/render_card.py validate-card-data --input student/cards/data/boss-tier-<tier>.card_data.json --json
     uv run --no-project python -B .engine/scripts/render_card.py render-boss --tier <tier> --card-data student/cards/data/boss-tier-<tier>.card_data.json --json
     uv run --no-project python -B .engine/scripts/db.py upsert-glossary --term "<term>" --definition "<definition>" --category "<category>" --json
     uv run --no-project python -B .engine/scripts/render_card.py rebuild-gallery --json
     ```
5. **Barra de estado y telemetría (`<N>` = llamadas reales a subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command boss-fight --subagent-calls <N> --mode <eco|turbo> --json
   ```

## Formato de Respuesta al Estudiante (100% Español)

En Modo A entrega la ruta del proyecto y reglas del encargo sin spoilers; en Modo B entrega calificación, veredicto de defensa arquitectónica, ruta de la Boss Card (`student/cards/bosses/tier-<tier>.html`) si fue derrotado y barra `statusline.py`.

### 👉 Siguiente Paso Recomendado
`/gallery` (si derrotaste al Boss, para inspeccionar tu Boss Card y mapa de Tiers; o `/boss-fight` en modo entrega cuando completes el proyecto)
- Alternativa 1: `/export-showcase --standalone` (actualizar tu Prueba de Maestría portable con el nuevo Boss superado).
- Alternativa 2: `/next` (avanzar al siguiente Tier desbloqueado).
