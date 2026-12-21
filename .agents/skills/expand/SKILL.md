---
name: expand
description: "Activa /expand para estudiar una expansión DLC sin sobrescribir la pizarra v1.0 ni degradar el tema padre (ADR-018), aprobar la micro-batería delta y transicionar ready -> in_progress vía teacher."
---

# `/expand` — Expansión DLC Sin Degradar el Tema Padre (ADR-018)

Permite estudiar los subconceptos avanzados añadidos por libros posteriores en una expansión DLC (`expansions.status` en `ready` o `in_progress`), insertando el delta pedagógico en `student/vault/pizarras/<slug>.md` encima del ancla `<!-- agy:expansions-anchor -->` **sin sobrescribir jamás la pizarra v1.0 ni rebajar el estado/puntaje del tema padre**.

## Guardas Innegociables (ADR-018)

- **Preservación total del tema padre:** nunca cambies el estado (`provisional`/`consolidated`), el `score_percent`, el `consolidated_at` ni el HTML preservado de la Mastery Card del tema padre.
- **Compuerta de expansión:** solo proceden expansiones con `status` en `ready` o `in_progress`. Si la expansión está `locked` o no existe, detente con `--subagent-calls 0` y explica qué prerrequisitos faltan.
- **Único subagente autorizado:** `teacher` (modos `EXPAND` y `THEORY_EXAM` delta).
- **Techo estricto (REQ-22) y bilingüe (REQ-13):** cero `forbidden_concepts`, prosa en español y código 100% en inglés.

## Secuencia Operativa

### Paso 1 — Preflight de la Expansión (0 subagentes)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --expansion <expansion_id> --json
```

Verifica `expansion.status` (`ready` o `in_progress`), `expansion.version`, `expansion.parent_topic_id`, `expansion.subconcepts` y `scope.forbidden_concepts`. Si está `locked` o `completed`, informa al estudiante y cierra con `--subagent-calls 0`.

### Paso 2 — Documentación Oficial Obligatoria (ADR-042)

```powershell
uv run --no-project python -B .engine/scripts/fetch_docs.py --command expand --tier <tier> --query "<subconceptos DLC y APIs>" --max-lines 100 --json
```

### Paso 3 — Inserción DLC en la Pizarra (`teacher` Modo `EXPAND`)

Delega en `teacher` (modo `EXPAND`) para editar `student/vault/pizarras/<slug>.md`:
- Inserta `## ✨ Expansión v1.<version> (<Libro>)` **inmediatamente encima** de `<!-- agy:expansions-anchor -->`, dejando intacta la pizarra base `v1.0` y conservando el ancla al final para futuras versiones.
- Sincroniza la bóveda nativa:
  ```powershell
  uv run --no-project python -B .engine/scripts/vault_sync.py --json
  ```

### Paso 4 — Micro-Batería Teórica Delta Anti-Copia (`teacher` Modo `THEORY_EXAM`)

1. `teacher` formula **2 a 3 preguntas** conceptuales centradas en los subconceptos delta de la expansión.
2. Al responder el estudiante, ejecuta obligatoriamente el preflight anti-copia:
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
3. **Resolución y persistencia delta (`ready -> in_progress`):**
   - Si `risk_level == "high"` (`invalidate_and_reprobe_new_questions`) o `score < 90`: asigna `0` en copia/IA (con nuevas preguntas) o mantiene `status = 'ready'` sin degradar el tema padre:
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --expansion <expansion_id> --no-understanding-check-passed --score <score> --json
     ```
   - Si aprueba con **`score >= 90`** y comprensión genuina, transiciona `ready -> in_progress` preservando intacto el tema padre (ADR-018):
     ```powershell
     uv run --no-project python -B .engine/scripts/db.py record-theory --expansion <expansion_id> --theory-completed --understanding-check-passed --score <score> --json
     uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
     uv run --no-project python -B .engine/scripts/progression_engine.py recommend-next --apply --json
     uv run --no-project python -B .engine/scripts/vault_sync.py --json
     ```

### Paso 5 — Barra de Estado y Telemetría (`<N>` llamadas a `teacher`)

```powershell
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command expand --topic-id <parent_topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Confirma la inserción de la sección `## ✨ Expansión v1.<version>` en `student/vault/pizarras/<slug>.md` y la preservación intacta del tema padre (`parent_topic_preserved: true`).
- Reporta el nuevo estado de la expansión (`in_progress`), el puntaje delta y recuerda que, al superar la práctica DLC con `/review`, podrás evolucionar tu Mastery Card (`v1.0 -> v1.1`) mediante `/gallery`.

### 👉 Siguiente Paso Recomendado
`/create-practice` (para generar las misiones prácticas focalizadas en los subconceptos delta de la expansión DLC)
- Alternativa 1: `/gallery` (una vez completada la expansión en `/review`, evolucionar la Mastery Card a `v1.1`).
- Alternativa 2: `/roadmap` (revisar el estado actualizado de expansiones y Tiers).
