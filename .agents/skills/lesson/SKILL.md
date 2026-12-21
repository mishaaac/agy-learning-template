---
name: lesson
description: "Activa /lesson como alias directo autocontenido de /next-lesson para estudiar el tema desbloqueado con pizarra Onda Semántica y examen teórico anti-copia vía teacher."
---

# `/lesson` — Alias Directo de `/next-lesson` (v2.0.0)

Esta skill es el **alias directo autocontenido de `/next-lesson`** y ejecuta exactamente el mismo flujo pedagógico v2.0.0: preflight de compuerta `>= 90%`, documentación oficial `fetch_docs.py` (ADR-042), pizarra interactiva vía `teacher` en `student/vault/pizarras/<slug>.md`, examen teórico filtrado por `integrity_preflight.py` y persistencia transaccional en SQLite.

## Guardas Estrictas

- **Compuerta `>= 90%`:** bloquea el avance si un prerrequisito tiene puntaje `< 90%` o si el tema está `locked` / `is_quarantined = 1` (cierra con `--subagent-calls 0`).
- **Único subagente autorizado:** `teacher` (modos `LESSON` y `THEORY_EXAM`).
- **Estándar bilingüe (REQ-13), techo estricto (REQ-22) y anti-copia (REQ-12):** 100% español pedagógico, código 100% inglés, cero `forbidden_concepts` y verificación obligatoria con `integrity_preflight.py`.

## Secuencia Operativa

1. **Preflight determinista (0 subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --json
   uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
   ```
   (Si se indicó un tema específico desbloqueado, usa `--topic <topic_id> --json`. Si hay bloqueo por perfil/sílabo/compuerta `< 90%`, registra telemetría con `--subagent-calls 0` y detente.)

2. **Documentación oficial obligatoria (ADR-042):**
   ```powershell
   uv run --no-project python -B .engine/scripts/fetch_docs.py --command next-lesson --tier <tier> --query "<concepto y APIs oficiales>" --max-lines 100 --json
   ```

3. **Pizarra Onda Semántica (`teacher` modo `LESSON`) y registro de tema activo:**
   Delega en `teacher` la redacción de `student/vault/pizarras/<slug>.md` (11 claves YAML, 7 bloques Onda Semántica, 6 tizas, Mermaid `handDrawn`, ancla `<!-- agy:expansions-anchor -->`) y actualiza estado y bóveda:
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py set-current-topic --topic <topic_id> --json
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   ```

4. **Examen teórico anti-copia (`teacher` modo `THEORY_EXAM`, `>= 5` preguntas) e `integrity_preflight.py`:**
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
   - **`risk_level == "high"` (`invalidate_and_reprobe_new_questions`):** 0 puntos + 5 preguntas nuevas:
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --topic <topic_id> --no-theory-completed --no-understanding-check-passed --score 0 --increment-attempts --json
     ```
   - **Fallo honesto (`score < 90`):**
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --topic <topic_id> --theory-completed --no-understanding-check-passed --score <score> --increment-attempts --json
     ```
   - **Aprobado (`score >= 90`):**
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --topic <topic_id> --theory-completed --understanding-check-passed --score <score> --increment-attempts --json
     uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     uv run --no-project python -B .engine/scripts/vault_sync.py --json
     ```

5. **Barra de estado y telemetría (`--command lesson`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command lesson --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
   ```

Entrega en español el resultado del examen, la Hoja de Misiones sin spoilers y el estado actualizado.

### 👉 Siguiente Paso Recomendado
`/create-practice` (para generar en lote la batería de prácticas del tema aprobado)
- Alternativa 1: `/teach-me` (reforzar el modelo mental con técnica Feynman).
- Alternativa 2: `/roadmap` (consultar tu posición en la Escalera de Tiers 0–8).
