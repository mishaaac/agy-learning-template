---
name: next-lesson
description: "Activa /next-lesson para estudiar el siguiente tema desbloqueado mediante pizarra interactiva con Onda Semántica en student/vault/pizarras/ y examen teórico anti-copia vía teacher."
---

# `/next-lesson` — Lección Interactiva y Examen Teórico Anti-Copia (v2.0.0)

Orquesta el ciclo completo de estudio teórico del siguiente tema elegible del sílabo usando micro-contexto SQLite acotado, documentación oficial vigente (`fetch_docs.py`), el subagente `teacher` (propiedad exclusiva de `student/vault/`) y verificación anti-copia determinista (`integrity_preflight.py`). Alias directo: `/lesson`.

## Guardas Estrictas

- **Compuerta `>= 90%` obligatoria:** si el tema previo activo no ha alcanzado `>= 90%` o el tema objetivo sigue en estado `locked` o `is_quarantined = 1`, detente antes de invocar subagentes (`--subagent-calls 0`) y guía al estudiante a completar las prácticas pendientes.
- **Único subagente de esta skill:** `teacher` (modos `LESSON` y `THEORY_EXAM`).
- **Estándar bilingüe (REQ-13) y techo estricto (REQ-22):** 100% español pedagógico, 100% inglés en código/identificadores y cero `forbidden_concepts`.
- **Anti-copia (REQ-12):** toda respuesta teórica del estudiante pasa obligatoriamente por `integrity_preflight.py` antes de calificar.

## Secuencia Operativa

### Paso 1 — Preflight Determinista (0 subagentes)

1. **Verificar estado del perfil, orden del sílabo y tema elegible:**
   ```powershell
   uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --json
   uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
   ```
   (Si el estudiante indicó un tema específico desbloqueado, usa `--topic <topic_id> --json`.)
2. **Evaluación de bloqueos previos:**
   - Si `initialized == false` → dirige a `/agy-learning`.
   - Si `syllabus_ordered == false` o no hay temas → dirige a `/ingest-books` o `/order`.
   - Si el tema previo activo sigue en `in_progress` con `theory_completed == 1` y puntaje `< 90%`, o el tema solicitado está `locked` por prerrequisitos `< 90%`, **bloquea la nueva lección**, registra telemetría con `--subagent-calls 0` y dirige a `/create-practice` o `/review`:
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py log-metric --command next-lesson --subagent-calls 0 --mode <eco|turbo> --json
     ```

### Paso 2 — Documentación Oficial Obligatoria (ADR-042)

Consulta documentación oficial de la versión instalada (`profile.language_version`) filtrada al Tier del tema (respetando REQ-22):

```powershell
uv run --no-project python -B .engine/scripts/fetch_docs.py --command next-lesson --tier <tier> --query "<concepto y APIs oficiales>" --max-lines 100 --json
```

### Paso 3 — Pizarra Viva en `student/vault/pizarras/<slug>.md` (`teacher` Modo `LESSON`)

Delega en `teacher` (modo `LESSON`) pasando el micro-contexto de `get_topic_context.py` y el extracto de `fetch_docs.py`:
1. Redacta `student/vault/pizarras/<slug>.md` siguiendo `.engine/templates/pizarra_template.md`:
   - 11 claves de frontmatter YAML sin placeholders `{{...}}`.
   - 7 bloques de Onda Semántica, 6 tizas exactas (`[!regla]`, `[!gancho]`, `[!pausa]`, `[!trampa]`, `[!puente]`, `[!resumen]`), diagrama Mermaid con `%%{init: {'look': 'handDrawn', 'theme': 'dark'}}%%`, código mínimo 100% inglés y ancla literal `<!-- agy:expansions-anchor -->` al final.
2. Marca el tema activo y sincroniza el vault:
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py set-current-topic --topic <topic_id> --json
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   ```
3. Presenta al estudiante la lección guiada en español y formula el **examen teórico anti-copia** (`teacher` modo `THEORY_EXAM`, **mínimo 5 preguntas** variadas: predicción de salida, diagnóstico de error, contraejemplo, aplicación y explicación propia).

### Paso 4 — Evaluación Anti-Copia y Cierre Transaccional (`teacher` Modo `THEORY_EXAM`)

Cuando el estudiante envíe sus respuestas:
1. **Ejecutar preflight determinista anti-copia / anti-IA:**
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
   (Para respuestas extensas o multilínea, usa `--answer-file <ruta_respuesta>`.)
2. **Aplicar veredicto según `risk_level` y `recommended_action`:**
   - **`risk_level == "high"` o `recommended_action == "invalidate_and_reprobe_new_questions"` (REQ-12):** asigna **0 puntos**, persiste el intento invalidado y exige a `teacher` generar **5 preguntas completamente nuevas**:
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --topic <topic_id> --no-theory-completed --no-understanding-check-passed --score 0 --increment-attempts --json
     ```
   - **`risk_level == "medium"` (`probe_with_followup`):** realiza 1–2 repreguntas breves sobre casos borde antes de cerrar.
   - **Fallo honesto (`score < 90`, sin copia):** refuerza los puntos fallados y registra:
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --topic <topic_id> --theory-completed --no-understanding-check-passed --score <score> --increment-attempts --json
     ```
   - **Aprobado (`score >= 90` y comprensión real verificada):**
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --topic <topic_id> --theory-completed --understanding-check-passed --score <score> --increment-attempts --json
     uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     uv run --no-project python -B .engine/scripts/vault_sync.py --json
     ```
3. **Leer barra de estado y registrar telemetría real (`<N>` = llamadas efectivas a `teacher`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command next-lesson --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
   ```

## Formato de Respuesta al Estudiante (100% Español)

Al aprobar el examen teórico, entrega:
- Confirmación de pizarra creada (`student/vault/pizarras/<slug>.md`) y calificación teórica.
- **Hoja de Misiones:** vista breve de los objetivos prácticos que deberá dominar en la batería del tema (sin spoilers ni soluciones).
- Barra actualizada de `statusline.py`.

### 👉 Siguiente Paso Recomendado
`/create-practice` (para generar en un lote la batería multi-ángulo del tema recién aprobado)
- Alternativa 1: `/teach-me` (practicar explicación Feynman del tema antes de programar).
- Alternativa 2: `/roadmap` (ver el progreso actualizado en la Escalera de Tiers 0–8).
