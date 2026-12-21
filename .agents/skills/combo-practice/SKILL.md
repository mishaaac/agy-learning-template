---
name: combo-practice
description: "Activa /combo-practice para crear una misión integradora acumulativa (REQ-23) combinando el tema actual con 2+ temas previos vía practice-architect, qa_preflight --mode starter y scope-auditor."
---

# `/combo-practice` — Práctica Integradora Acumulativa (REQ-23 + FIRe)

Diseña una misión práctica cohesiva que combina el **tema actual más al menos 2 temas previos** seleccionados de `scope.allowed_concepts` (priorizando deudas `debts` abiertas cuando existan), habilitando crédito implícito FSRS (FIRe) sobre los temas integrados al aprobar en `/review`.

## Guardas Estrictas

- **Piso acumulativo obligatorio (REQ-23):** requiere al menos 2 conceptos previos en `scope.allowed_concepts` (si aún no existen `>= 2` temas estudiados, detente con `--subagent-calls 0` y recomienda avanzar en `/create-practice` o `/next-lesson`).
- **Techo estricto (REQ-22), anti-spoiler (REQ-11) y bilingüe (REQ-13):** cero `forbidden_concepts`, `README.md` en español sin soluciones, código y tests (visibles y ocultos) 100% en inglés.
- **Presupuesto eficiente (`<= 2` subagentes):** 1 llamada a `practice-architect` (modo `COMBO`) + 1 auditoría en 1 turno a `scope-auditor`.

## Secuencia Operativa

### Paso 1 — Micro-Contexto, Selección de Temas Previos y Política de Docs (ADR-042)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
```

(Usa `--topic <topic_id> --json` si el estudiante eligió un tema concreto.) Verifica `scope.allowed_concepts` (`>= 2` conceptos previos), `debts` abiertas para priorizar remediación espiral y `scope.forbidden_concepts`. En Tiers 3+, consulta APIs sensibles a versión solo si es necesario:

```powershell
uv run --no-project python -B .engine/scripts/fetch_docs.py --command create-practice --tier <tier> --query "<api sensible a version>" --max-lines 100 --json
```

### Paso 2 — Generación de Misión Combo (1 llamada a `practice-architect` Modo `COMBO`)

Delega en `practice-architect` (modo `COMBO`) indicando exactamente los 2 a 4 temas previos elegidos de `allowed_concepts` (y deudas abiertas prioritarias) para crear `student/practices/<topic_slug>/<mission_dir>/` y sus casos borde integradores en `.engine/hidden_tests/<mission_dir>/`.

### Paso 3 — Validación `qa_preflight.py --mode starter` + Registro en `practice_missions`

```powershell
uv run --no-project python -B .engine/scripts/qa_preflight.py --mission student/practices/<topic_slug>/<mission_dir> --topic <topic_id> --mode starter --json
uv run --no-project python -B .engine/scripts/db.py upsert-mission --id <mission_id> --topic <topic_id> --mission-type combo --title "<titulo>" --slug <mission_slug> --path student/practices/<topic_slug>/<mission_dir> --status pending --metadata-json '{"integrated_topics":["<topic_prev_1>","<topic_prev_2>"]}' --json
```

### Paso 4 — Auditoría Semántica en 1 Turno (`scope-auditor`)

Envía el micro-contexto, el resultado `PASS` de `qa_preflight.py --mode starter` y todas las rutas visibles y ocultas a `scope-auditor` (`read-only`). Ante `AJUSTAR` o `RECHAZADO`, ejecuta máximo 1 ciclo de ajuste en `practice-architect`, re-valida `qa_preflight.py --mode starter` y re-audita antes de entregar.

### Paso 5 — Cierre y Telemetría (`<N>` llamadas a subagentes)

```powershell
uv run --no-project python -B .engine/scripts/vault_sync.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command combo-practice --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Ruta creada en `student/practices/<topic_slug>/<mission_dir>/` y lista exacta de temas previos integrados (junto con deudas espiral atacadas, si había).
- Recordatorio breve de que aprobar este combo en `/review` otorgará crédito implícito FIRe (`weight = 0.35`) en FSRS-6 a los temas previos integrados.

### 👉 Siguiente Paso Recomendado
`/review` (al completar tu implementación del combo para evaluar pruebas, micro-defensa y aplicar crédito implícito FIRe)
- Alternativa 1: `/hint` (obtener una pista socrática graduada sin spoilers).
- Alternativa 2: `/debug-coach` (depurar guiado un fallo concreto en el combo).
