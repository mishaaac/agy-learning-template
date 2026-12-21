---
name: doctor
description: "Activa /doctor para ejecutar el diagnóstico integral Zero-MCP del entorno, herramientas del lenguaje, bóveda nativa, hooks y base SQLite en modo solo lectura sin subagentes."
---

# `/doctor` — Diagnóstico Integral Zero-MCP (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, estrictamente en modo solo lectura para preservar 0 sidecars `-wal`/`-shm` en `.engine/state/engine.db`).

## Secuencia Determinista (Solo Lectura)

1. **Ejecutar el diagnóstico Zero-MCP principal:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py doctor --json
   ```
2. **Complementar con verificación explícita de estado SQLite, DAG y barra de estado si el usuario pide detalle técnico o existe algún fallo bloqueante:**
   ```powershell
   uv run --no-project python -B .engine/scripts/validate_state.py --json
   uv run --no-project python -B .engine/scripts/validate_dag.py --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   ```

> **Higiene WAL:** `/doctor` es estrictamente de solo lectura y no escribe en `session_metrics` para garantizar que `.engine/state/engine.db` nunca se modifique ni genere sidecars durante un chequeo diagnóstico.

## Interpretación de Checks Reales (`checks` en `engine_cli.py doctor --json`)

Presenta en español una tabla o lista concisa con el estado real de cada componente:
- **`mcp_config`:** valida `.agents/mcp_config.json` (Zero-MCP activo con `{"mcpServers": {}}`).
- **`vault_native`:** confirma acceso nativo lectura/escritura a `student/vault/` sin archivos temporales.
- **`ctx7_cli`:** reporta modo detectado (`direct`, `npx` o `unavailable`) y binarios (`ctx7`, `node`, `npx`).
- **`hooks`:** verifica `.agents/hooks.json` (`5/5` hooks habilitados).
- **`database_state`:** reporta `db_status`, `schema_version` (`2.0.0`), `table_count` (`22`), `sidecars_present` y lista de `errors`.
- **`database_dag`:** reporta `dag_status` (`valid` o `empty_syllabus`), `topic_count`, `active_topic_count` y `errors`.
- **`statusline`:** muestra `configured` y la línea real `line`.
- **`language_tools` y `base_tools`:** herramientas del lenguaje configurado (`python`/`uv`, `rustc`/`cargo`, `go`, `node`/`npm`, etc.) más `uv` y `git`.

## Acciones Correctivas ante Fallos o Advertencias

- Si `database_state` falla por ausencia de base de datos, sugiere inicializarla con el CLI oficial (`db.py init`).
- Si `ctx7_cli` está en `unavailable`, indica instalar Node.js/`ctx7` CLI para consultas de documentación oficial con caché local en `docs_cache`.
- Si `language_tools` emite `warn`, indica instalar el toolchain del lenguaje configurado en `profile.language`.
- Si `statusline.configured` es `false`, prioriza `/agy-learning`.

### 👉 Siguiente Paso Recomendado
`<next_command reportado por doctor>` (por ejemplo `/agy-learning` si falta perfil, `/ingest-books` si el temario está vacío o `/next` si todo está saludable)
- Alternativa 1: `/start-day` (ver resumen completo de la jornada).
- Alternativa 2: `/roadmap` (inspeccionar la Escalera de Tiers 0–8).
