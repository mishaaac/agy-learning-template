---
name: export-showcase
description: "Activa /export-showcase para compilar la Prueba de Maestría en student/showcase/index.html en modo local file:// o --standalone autocontenido vía render_card.py sin subagentes."
---

# `/export-showcase` — Compilación de Prueba de Maestría (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, ADR-029 y ADR-030). Compila `student/showcase/index.html` exclusivamente desde `.engine/state/engine.db` (`readonly=True`) mediante `render_card.py`.

## Prohibiciones Estrictas

- **Nunca escribas ni edites `student/showcase/index.html` manualmente** (`hook_guard.py` protege `student/showcase/` exclusivamente para scripts deterministas).
- **0 subagentes** y **0 mutaciones directas a SQLite**.

## Modos de Exportación

1. **Modo local `file://` (por defecto — enlaza assets locales de `../cards/assets/`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py export-showcase --json
   ```

2. **Modo `--standalone` autocontenido (CSS, JS y SVGs embebidos en base64 en un único archivo HTML portable):**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py export-showcase --standalone --json
   ```

3. **Simulación previa opcional (`--dry-run`, valida HTML con `hook_guard._validate_card_html` sin escribir):**
   ```powershell
   uv run --no-project python -B .engine/scripts/render_card.py export-showcase --standalone --dry-run --json
   ```

## Verificación y Telemetría (`0` subagentes)

- Cuando se genere el archivo real (sin `--dry-run`), registra telemetría Fast-Path:
  ```powershell
  uv run --no-project python -B .engine/scripts/db.py log-metric --command export-showcase --subagent-calls 0 --mode <eco|turbo> --json
  ```
- Comprueba en la salida JSON que `"ok": true`, revisa `output_path` (`student/showcase/index.html`), `standalone`, `consolidated_count`, `bosses_passed_count` y `embedded_svg_count` (mayor a `0` en modo `--standalone`).

## Presentación al Estudiante (100% Español)

Entrega un resumen claro con:
- Ruta exacta generada (`student/showcase/index.html`) y modo usado (`file://` local o `--standalone` autocontenido).
- Cantidad de temas consolidados (`consolidated_count`), Boss Fights superados (`bosses_passed_count`) y SVGs embebidos (`embedded_svg_count` si fue `--standalone`).
- Nota breve indicando cómo abrir o compartir el archivo HTML (e imprimir a PDF gracias a `@media print`).

### 👉 Siguiente Paso Recomendado
`/gallery` (para revisar o enriquecer tus Mastery/Boss Cards antes de una nueva exportación)
- Alternativa 1: `/export-showcase --standalone` (si generaste la versión local y ahora deseas el HTML autocontenido portable).
- Alternativa 2: `/next` (continuar con el siguiente tema o hito del temario).
