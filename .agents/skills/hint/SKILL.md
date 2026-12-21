---
name: hint
description: "Activa /hint para solicitar pistas socráticas graduadas (Nivel 1, 2 o 3) sobre la práctica actual mediante student-coach en modo solo lectura sin spoilers ni acceso a hidden_tests."
---

# `/hint` — Pistas Socráticas Graduadas Anti-Spoiler (v2.0.0)

Ofrece ayuda progresiva sin anular el aprendizaje activo delegando en `student-coach` (modo `HINT`, `read-only`), bloqueado por `hook_guard.py` de leer `.engine/hidden_tests/` y de modificar archivos en `student/practices/`.

## Guardas Estrictas

- **Anti-spoiler (REQ-11):** jamás entregues soluciones completas, código listo para copiar ni edites los archivos del estudiante.
- **Techo estricto (REQ-22) y estándar bilingüe (REQ-13):** pistas 100% en español (conservando identificadores y APIs en inglés), usando únicamente conceptos dentro de `allowed_concepts` + tema activo.
- **Único subagente autorizado:** `student-coach` (modo `HINT`, `read-only`).

## Secuencia Operativa

### Paso 1 — Cargar Micro-Contexto Acotado (Orquestador, 0 escrituras)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
```

(Usa `--topic <topic_id> --json` si el estudiante indicó una práctica de otro tema activo.)

### Paso 2 — Delegar Pista Graduada a `student-coach` (Modo `HINT`)

Envía a `student-coach` el micro-contexto (`allowed_concepts`, `forbidden_concepts`, `topic`, `missions`), la ruta de la misión en `student/practices/` y el nivel solicitado (por defecto **Nivel 1**; escala a Nivel 2 o Nivel 3 solo si el estudiante pide explícitamente mayor ayuda):
- **Nivel 1 (Conceptual):** 1–2 preguntas socráticas sobre el contrato, tipos o invariante clave.
- **Nivel 2 (Estructural / Traza):** señala el punto del flujo o caso borde donde la lógica actual diverge del contrato esperado, sin escribir el código de corrección.
- **Nivel 3 (Guía focalizada):** descompone el problema en subpasos mentales o plantea un mini-ejemplo análogo distinto a la misión para destrabar el razonamiento.

### Paso 3 — Registrar Telemetría (`<N>` = llamadas a `student-coach`)

```powershell
uv run --no-project python -B .engine/scripts/db.py log-metric --command hint --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

Presenta únicamente el nivel de pista entregado por `student-coach` (etiquetado claramente como `Nivel 1`, `Nivel 2` o `Nivel 3`) e invita al estudiante a probar su hipótesis antes de pedir el siguiente nivel.

### 👉 Siguiente Paso Recomendado
`/review` (cuando ajustes tu solución y quieras verificarla contra las pruebas completas)
- Alternativa 1: `/hint` (pedir el siguiente nivel de pista si la duda persiste tras intentarlo).
- Alternativa 2: `/debug-coach` (si tienes un error o traza concreta que prefieras depurar paso a paso).
