---
name: agy-learning
description: "Activa /agy-learning para configurar el onboarding en Modo Camaleón (perfil, lenguaje, ritmo, nivel) o cambiar rápidamente el modo de cuota eco/turbo en SQLite sin subagentes."
---

# `/agy-learning` — Onboarding Modo Camaleón y Selector de Cuota (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, arquitectura SQLite-native y Zero-MCP).

## Guardas Estrictas

- **0 subagentes:** nunca invoques subagentes durante onboarding ni al cambiar de modo de cuota.
- **Estado único en SQLite:** toda persistencia en `.engine/state/engine.db` se realiza exclusivamente mediante `.engine/scripts/engine_cli.py` o `.engine/scripts/db.py` (nunca SQL directo ni edición de archivos `.db`).
- **Invariante ADR-014:** nunca establezcas `--initialized true` sin un `--student-name` no vacío.
- **Estándar bilingüe (REQ-13):** toda la entrevista, resumen y guía al estudiante van 100% en español.

## Detección de Intención

1. **Cambio rápido de cuota (`/agy-learning eco` o `/agy-learning turbo`):**
   Si el usuario solo solicita alternar entre `eco` y `turbo`, **no repitas la entrevista completa**:
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py set-profile --quota-mode <eco|turbo> --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   uv run --no-project python -B .engine/scripts/db.py log-metric --command agy-learning --subagent-calls 0 --mode <eco|turbo> --json
   ```
   Confirma en español el modo activo (`eco` = mínimo gasto de tokens; `turbo` = análisis extendido) y cierra con el bloque recomendado.

2. **Onboarding inicial o reconfiguración completa (`/agy-learning`):**
   Ejecuta primero un diagnóstico rápido de entorno para conocer herramientas ya disponibles:
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py doctor --json
   ```
   Realiza una entrevista breve y clara en español (en un único turno si faltan datos) recopilando:
   - **Nombre del estudiante** (`--student-name`, obligatorio para `--initialized true`).
   - **Lenguaje objetivo y versión** (`--language`, `--language-version`, ej. `Python` / `3.12`, `Rust` / `1.84`).
   - **Objetivo o ámbito principal** (`--goal`, ej. CLI, sistemas, backend, ciencia de datos).
   - **Nivel de experiencia (Modo Camaleón)** (`--experience-level`):
     - `absolute_beginner`: desde cero, analogías cotidianas y ritmo progresivo.
     - `dev_new_language`: ya programa en otro lenguaje, foco en modismos y modelo mental.
   - **Ritmo semanal** (`--pace`): `light`, `steady` o `intensive`.
   - **Modo de cuota** (`--quota-mode`): `eco` (recomendado por defecto) o `turbo`.
   - **Opcionales si aplican:** `--context7-library-id` (ej. `/rust-lang/book`) y `--environment-json` con herramientas detectadas (compilador/intérprete, runner de pruebas, linter).

## Persistencia y Verificación

1. **Persistir perfil inicializado y recalcular recomendación inicial:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py init-profile --student-name "<student_name>" --language "<language>" --language-version "<language_version>" --goal "<goal>" --experience-level <absolute_beginner|dev_new_language> --pace <light|steady|intensive> --quota-mode <eco|turbo> --initialized true --json
   ```
2. **Validar entorno completo y barra de estado actualizada:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py doctor --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   ```
3. **Registrar telemetría ligera Fast-Path (`0` subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py log-metric --command agy-learning --subagent-calls 0 --mode <eco|turbo> --json
   ```

## Formato de Respuesta al Estudiante

Presenta en español:
- Resumen del perfil guardado (estudiante, lenguaje y versión, nivel Modo Camaleón, ritmo, cuota).
- Estado de `doctor` (destacando si falta alguna herramienta del lenguaje o `ctx7` CLI) y la línea real de `statusline.py`.
- **Instrucción clara de ingesta:** indica al estudiante que deposite sus libros o capítulos en `student/books/raw/<nombre-del-libro>/` (archivos `.md` o `.txt`) antes de ejecutar `/ingest-books`.

### 👉 Siguiente Paso Recomendado
`/ingest-books`
- Alternativa 1: `/doctor` (revisar detalle completo del entorno y herramientas del lenguaje).
- Alternativa 2: `/agy-learning turbo` (o `/agy-learning eco`) para ajustar el modo de consumo.
