---
name: mock-interview
description: "Activa /mock-interview para realizar un simulacro de entrevista técnica de 30 minutos con student-coach (con bloqueo obligatorio BLOCKED_BEGINNER para principiantes absolutos) dentro de allowed_concepts."
---

# `/mock-interview` — Simulacro de Entrevista Técnica (REQ-17 / ADR-044)

Conduce un simulacro realista de entrevista técnica de **30 minutos** adaptado estrictamente al piso acumulativo (`allowed_concepts`), delegando la conducción en `student-coach` (modo `INTERVIEW`, `read-only`, compatible con `/voice live`) y aplicando estrictamente la compuerta **`BLOCKED_BEGINNER`** para principiantes absolutos sin base suficiente.

## Guardas Innegociables

- **Bloqueo obligatorio `BLOCKED_BEGINNER` (REQ-17):** si `profile.experience_level == "absolute_beginner"` y el estudiante aún no cuenta con base curricular suficiente (sin temas consolidados suficientes para entrevistas técnicas), **detén el simulacro inmediatamente**, emite la marca literal `BLOCKED_BEGINNER`, ofrece una explicación amable y motivadora en español y cierra con `--subagent-calls 0`.
- **Único subagente autorizado:** `student-coach` (modo `INTERVIEW`, `read-only`).
- **Techo estricto (REQ-22) y bilingüe (REQ-13):** entrevista, preguntas de seguimiento y feedback 100% en español; código, firmas y pruebas 100% en inglés; cero `forbidden_concepts`.
- **Anti-copia (REQ-12):** las explicaciones conceptuales escritas pasan por `integrity_preflight.py`.

## Secuencia Operativa

### Paso 1 — Preflight de Perfil y Base Curricular (0 subagentes)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
uv run --no-project python -B .engine/scripts/engine_cli.py roadmap --json
```

Evalúa `profile.initialized`, `profile.experience_level`, `scope.allowed_concepts` y el conteo de temas consolidados en `roadmap.tiers`:
- Si `profile.initialized == false` → dirige a `/agy-learning` (`--subagent-calls 0`).
- **Compuerta `BLOCKED_BEGINNER`:** si `profile.experience_level == "absolute_beginner"` y no existe base suficiente consolidada en el currículo, emite literalmente `BLOCKED_BEGINNER` con mensaje empático en español recomendando continuar el roadmap, registra telemetría y termina sin invocar subagentes:
  ```powershell
  uv run --no-project python -B .engine/scripts/db.py log-metric --command mock-interview --subagent-calls 0 --mode <eco|turbo> --json
  ```

### Paso 2 — Simulacro Técnico de 30 Minutos (`student-coach` Modo `INTERVIEW`)

Si el perfil está habilitado:
1. Delega en `student-coach` (modo `INTERVIEW`, compatible con `/voice live`) el micro-contexto (`profile`, `scope.allowed_concepts`, `scope.forbidden_concepts`) para plantear:
   - Preguntas conceptuales de profundidad sobre conceptos dominados.
   - Un problema de diseño/algoritmo resoluble estrictamente dentro de `allowed_concepts`, exigiendo análisis explícito de **complejidad temporal y espacial $O(\cdot)$**, invariantes, casos borde y trade-offs.
2. Para respuestas conceptuales escritas del estudiante, el orquestador ejecuta el filtro anti-copia y entrega el reporte a `student-coach`:
   ```powershell
   uv run --no-project python -B .engine/scripts/integrity_preflight.py --topic <slug> --answer "<respuesta del estudiante>" --json
   ```
3. Si el estudiante escribe código durante el simulacro, el orquestador puede ejecutar pruebas en un directorio temporal aislado en sandbox y pasar el resultado a `student-coach` para su evaluación (manteniendo `student-coach` estrictamente `read-only` y sin tocar `student/practices/`).

### Paso 3 — Veredicto, Actividad Diaria y Telemetría (`<N>` = llamadas a `student-coach`)

Si hubo práctica real de entrevista, registra actividad idempotente (ADR-028), barra de estado y telemetría:

```powershell
uv run --no-project python -B .engine/scripts/db.py record-study-activity --json
uv run --no-project python -B .engine/scripts/statusline.py --json
uv run --no-project python -B .engine/scripts/db.py log-metric --command mock-interview --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Si aplicó bloqueo: marca literal `BLOCKED_BEGINNER` + explicación empática y pasos concretos para construir la base.
- Si se completó el simulacro: veredicto estructurado (resolución del problema, calidad del código, análisis de complejidad, comunicación técnica) y plan concreto de mejora.

### 👉 Siguiente Paso Recomendado
`/next` (continuar avanzando en tu ruta curricular; si salió `BLOCKED_BEGINNER`, sigue con `/next-lesson` o `/roadmap`)
- Alternativa 1: `/teach-me` (practicar comunicación clara de conceptos técnicos que costó explicar).
- Alternativa 2: `/combo-practice` (reforzar en código los temas combinados donde hubo dudas).
