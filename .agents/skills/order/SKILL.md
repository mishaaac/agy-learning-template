---
name: order
description: "Activa /order para construir o reordenar el grafo curricular topológico en la Escalera Universal (Tiers 0-8) con Tier 0 obligatorio, cuarentena de teasers y validación DAG/SQLite mediante curriculum-architect."
---

# `/order` — Ordenamiento Topológico en Escalera Universal (Tiers 0–8)

Construye o reordena el sílabo completo desde Cero Absoluto sobre los conceptos ya ingeridos en `.engine/state/engine.db`, delegando el diseño topológico en `curriculum-architect` (modo `ORDER`) y verificando estrictamente la aciclicidad, monotonía de Tiers, cuarentena de teasers e integridad SQLite.

## Invariantes Curriculares Obligatorios

- **Escalera Universal Tiers 0–8:** todo tema se ubica en su Tier exacto según prerrequisitos reales (`tier(prerequisite_id) <= tier(topic_id)`), nunca apilado cronológicamente al final.
- **Tier 0 obligatorio:** debe existir al menos 1 tema activo (`depth = 'full'`, `is_quarantined = 0`) en `tier = 0`; si los libros omiten fundamentos de entorno/sintaxis básica, `curriculum-architect` inyecta Tier 0 consultando documentación oficial vigente con `fetch_docs.py`.
- **Cuarentena estricta (`deferred_teaser`):** todo tema `teaser` debe tener `is_quarantined = 1` y `status = 'deferred_teaser'`; ningún tema activo ni expansión DLC puede depender de un tema en cuarentena.
- **Expansiones DLC:** si existen subconceptos avanzados sobre un tema base, se programan en `expansions` con prerrequisitos válidos sin colisión de IDs con `syllabus_topics.id`.
- **Preservación de progreso:** `db.py upsert-curriculum` usa `INSERT ... ON CONFLICT DO UPDATE`, preservando `progress` y `fsrs_cards` de los temas conservados.
- **Único subagente autorizado:** `curriculum-architect` (modo `ORDER`).

## Secuencia Operativa

### Paso 1 — Preflight Read-Only (0 subagentes)

Comprueba que existan conceptos ingeridos en SQLite y consulta el perfil vigente:

```powershell
uv run --no-project python -B .engine/scripts/validate_state.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
```

Si `counts.concepts == 0`, detente sin invocar subagentes, registra `--subagent-calls 0` y dirige al estudiante a `/ingest-books`.

### Paso 2 — Delegación a `curriculum-architect` (Modo `ORDER`)

Invoca a `curriculum-architect` en modo `ORDER` para diseñar el grafo curricular sobre los conceptos en `.engine/state/engine.db`:
1. Si falta Tier 0 en los libros ingeridos, consulta documentación oficial de la versión objetivo:
   ```powershell
   uv run --no-project python -B .engine/scripts/fetch_docs.py --tier 0 --query "<fundamentos e instalacion oficial>" --max-lines 100 --json
   ```
2. Genera el archivo efímero `.engine/ingested/<staging>.json` incluyendo `syllabus_tiers`, `syllabus_topics`, `topic_prerequisites`, `expansions` (si aplica) y `meta` (`syllabus_ordered: true`, `last_ordered_at` UTC ISO-8601).
3. Ejecuta simulación obligatoria, aplicación transaccional ACID y eliminación inmediata del staging temporal:
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --replace-syllabus --dry-run --json
   uv run --no-project python -B .engine/scripts/db.py upsert-curriculum --input .engine/ingested/<staging>.json --replace-syllabus --json
   Remove-Item .engine/ingested/<staging>.json
   ```

### Paso 3 — Validación Determinista, Alcance, Bóveda y Telemetría

Ejecuta y verifica `ok: true` en toda la cadena de cierre determinista (el conteo `<N>` refleja las invocaciones reales a `curriculum-architect`):

```powershell
uv run --no-project python -B .engine/scripts/validate_dag.py --json
uv run --no-project python -B .engine/scripts/validate_state.py --json
uv run --no-project python -B .engine/scripts/progression_engine.py recompute-scope --apply --json
uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
uv run --no-project python -B .engine/scripts/vault_sync.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command order --subagent-calls <N> --mode <eco|turbo> --json
```

Si `validate_dag.py` reporta cualquier ciclo, violación de monotonía de Tiers, falta de Tier 0 o fuga de cuarentena, devuelve el error exacto a `curriculum-architect` para corrección y revalidación antes de concluir.

## Formato de Respuesta al Estudiante (100% Español)

Presenta un mapa claro:
- Total de temas activos (`active_topic_count`), temas en cuarentena (`quarantined_count`), expansiones DLC (`expansion_count`) y Tiers poblados (`tiers_present`).
- Primeros temas listos (`ready`) comenzando por Tier 0, más confirmación de `validate_dag.py` (`valid`), `validate_state.py` (`pass`), `vault_sync.py` y `statusline.py`.

### 👉 Siguiente Paso Recomendado
`/next-lesson` (para iniciar la primera lección del temario ordenado en Tier 0)
- Alternativa 1: `/roadmap` (inspeccionar la Escalera completa de Tiers 0–8 y sus prerrequisitos).
- Alternativa 2: `/start-day` (ver tu ruta sugerida paso a paso para la jornada).
