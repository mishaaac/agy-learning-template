---
name: teach-me
description: "Activa /teach-me para practicar la Técnica Feynman invertida explicando un tema a student-coach (principiante curioso read-only), verificar comprensión con integrity_preflight.py y detectar lagunas mentales."
---

# `/teach-me` — Técnica Feynman Invertida (v2.0.0)

Invierte los roles: el estudiante enseña el concepto elegido a `student-coach` (modo `FEYNMAN`, principiante curioso e inquisitivo, `read-only` y compatible con `/voice live`), revelando lagunas de comprensión, saltos lógicos o jerga no explicada.

## Guardas Estrictas

- **Único subagente autorizado:** `student-coach` (modo `FEYNMAN`, `read-only`).
- **Techo estricto (REQ-22) y bilingüe (REQ-13):** diálogo 100% en español (identificadores y micro-ejemplos de código en inglés), sin exigir ni introducir `forbidden_concepts`.
- **Verificación anti-copia (REQ-12):** las explicaciones escritas extensas del estudiante pasan por `integrity_preflight.py` antes de cerrar la evaluación de dominio.

## Secuencia Operativa

### Paso 1 — Cargar Micro-Contexto del Tema (Orquestador)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --topic <topic_id> --json
```

(Si el estudiante no especificó tema, usa `--current --json`.)

### Paso 2 — Sesión Feynman Interactiva (`student-coach` Modo `FEYNMAN`)

1. Delega en `student-coach` el micro-contexto (`topic`, `concept`, `subconcepts`, `allowed_concepts`, `forbidden_concepts`) en modo `FEYNMAN`:
   - `student-coach` adopta el rol de principiante curioso, pregunta "por qué" ante jerga técnica sin explicar, solicita ejemplos simples y plantea contraejemplos cotidianos (compatible con `/voice live`).
2. Cuando el estudiante responda por escrito, ejecuta el preflight anti-copia determinista y compártelo con `student-coach`:
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
   - Si `risk_level == "high"` (`invalidate_and_reprobe_new_questions`), `student-coach` pide reformular con palabras propias y un ejemplo cotidiano inédito.
3. Al cerrar la sesión, `student-coach` entrega un diagnóstico constructivo: qué quedó claro, qué **lagunas mentales** aparecieron y si conviene reforzar algún subconcepto específico.

### Paso 3 — Registro de Actividad y Telemetría (`<N>` = llamadas a `student-coach`)

Si hubo intercambio real de estudio Feynman, registra actividad idempotente (ADR-028), barra de estado y telemetría:

```powershell
uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command teach-me --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Resumen de puntos explicados con claridad.
- Lista concreta de lagunas mentales o jerga por afinar (y micro-refuerzo sugerido si aplica).
- Barra actualizada de `statusline.py`.

### 👉 Siguiente Paso Recomendado
`/next` (continuar con la siguiente acción prioritaria del curso)
- Alternativa 1: `/retest` (verificar con 3 preguntas en frío si las lagunas quedaron resueltas).
- Alternativa 2: `/create-practice` (poner a prueba en código lo que acabas de explicar).
