---
name: debug-coach
description: "Activa /debug-coach para conducir depuración guiada socrática en 5 pasos con student-coach (read-only) y registrar causas raíz recurrentes en el Bestiario de Bugs vía db.py upsert-bestiary."
---

# `/debug-coach` — Depuración Guiada Socrática y Bestiario de Bugs (v2.0.0)

Guía al estudiante a diagnosticar por sí mismo errores y trazas en 5 pasos metódicos mediante `student-coach` (modo `DEBUG`, `read-only`), sin aplicar parches al código del estudiante ni revelar `.engine/hidden_tests/`, registrando causas raíz relevantes en la tabla `bestiary` para seguimiento a 7+ días.

## Guardas Estrictas

- **Prohibición de editar código del estudiante (REQ-11):** nunca corrijas archivos en `student/practices/`; guía al estudiante para que descubra y aplique la solución.
- **Bóveda sellada:** `student-coach` tiene bloqueada la lectura de `.engine/hidden_tests/` por `hook_guard.py`.
- **Techo estricto (REQ-22) y bilingüe (REQ-13):** diagnóstico en español usando solo `allowed_concepts` + tema activo (identificadores y errores en inglés).
- **Único subagente autorizado:** `student-coach` (modo `DEBUG`).

## Secuencia Operativa

### Paso 1 — Cargar Micro-Contexto del Tema Activo (Orquestador)

```powershell
uv run --no-project python -B .engine/scripts/get_topic_context.py --current --json
```

(Usa `--topic <topic_id> --json` si se depura una misión de otro tema.)

### Paso 2 — Depuración Socrática en 5 Pasos (`student-coach` Modo `DEBUG`)

Delega en `student-coach` el micro-contexto (`allowed_concepts`, `forbidden_concepts`, `bestiary`), la ruta del código del estudiante y el mensaje de error o traza provisto. `student-coach` guía al estudiante en 5 pasos:
1. **Reproducir** con la entrada mínima que falla.
2. **Contrastar** salida esperada vs. observada.
3. **Hipotetizar** una causa verificable dentro de `allowed_concepts`.
4. **Aislar** estado/variables línea por línea hasta hallar la causa raíz.
5. **Prevenir** formulando una regla concreta y emitiendo la ficha estructurada `BESTIARY_ENTRY`.

### Paso 3 — Persistir en el Bestiario (si se diagnosticó causa raíz valiosa) y Cerrar

Si la sesión identificó una causa raíz valiosa para prevención futura (programando ataque a 7+ días en `next_attack_at`), persiste en SQLite, sincroniza el vault y consulta la barra de estado:

```powershell
uv run --no-project python -B .engine/scripts/db.py upsert-bestiary --bug-id <bug_id> --topic <topic_id> --title "<titulo>" --category "<categoria>" --symptom "<sintoma>" --root-cause "<causa_raiz>" --prevention-rule "<regla>" --status active --next-attack-at <next_attack_iso> --json
uv run --no-project python -B .engine/scripts/vault_sync.py --json
uv run --no-project python -B .engine/scripts/statusline.py --json
```

Registra siempre la telemetría real (`<N>` = llamadas a `student-coach`):

```powershell
uv run --no-project python -B .engine/scripts/db.py log-metric --command debug-coach --topic-id <topic_id> --subagent-calls <N> --mode <eco|turbo> --json
```

## Formato de Respuesta al Estudiante (100% Español)

- Guía paso a paso del punto de depuración actual (o resumen final de causa raíz y regla de prevención).
- Si se guardó en el Bestiario, confirma `bug_id`, regla preventiva y actualización de `student/vault/Bestiario-de-Bugs.md`.

### 👉 Siguiente Paso Recomendado
`/review` (tras aplicar tu corrección y verificar tus pruebas locales)
- Alternativa 1: `/hint` (si después de aislar el bug necesitas orientación estructural sobre el algoritmo).
- Alternativa 2: `/warmup` (si tienes ataques vencidos del Bestiario pendientes de derrotar).
