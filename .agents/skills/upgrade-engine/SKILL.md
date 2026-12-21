---
name: upgrade-engine
description: "Activa /upgrade-engine para actualizar de forma segura solo el motor (.agents/, .engine/scripts/, .engine/templates/) con dry-run obligatorio, confirmación previa y protección total de student/ y engine.db sin subagentes."
---

# `/upgrade-engine` — Actualización Segura del Motor (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, REQ-19 / ADR-032). Actualiza exclusivamente `.agents/`, `.engine/scripts/` y `.engine/templates/`, protegiendo de forma inmutable `.engine/state/engine.db`, `.engine/ingested/`, `.engine/hidden_tests/`, `student/`, `.git/` y `.vscode/`.

## Flujo Obligatorio en 2 Pasos (Dry-Run + Confirmación Explícita)

### Paso 1 — Simulación Obligatoria (`--dry-run` SIEMPRE PRIMERO)

Nunca ejecutes `--apply` sin correr antes `--dry-run` y mostrar el plan al estudiante. Según el origen indicado por el usuario (`--source <ruta>` para directorio o `.tar`, o `--ref <git_ref>` para referencia Git):

- **Desde ruta local o archivo `.tar`:**
  ```powershell
  uv run --no-project python -B .engine/scripts/upgrade_engine.py --source <ruta_origen> --dry-run --json
  ```
- **Desde referencia Git (`git archive` validado contra `SAFE_REF_RE`):**
  ```powershell
  uv run --no-project python -B .engine/scripts/upgrade_engine.py --ref <git_ref> --dry-run --json
  ```

Presenta al estudiante en español el plan exacto devuelto por `--dry-run`:
- **Origen (`source`)** y prefijos permitidos (`allowed_prefixes`: `.agents/`, `.engine/scripts/`, `.engine/templates/`).
- **Cambios planificados:** conteo y lista breve de `added`, `updated` y `unchanged`.
- **Rutas protegidas inmutables confirmadas (`skipped_protected`):** `.engine/state/engine.db`, `.engine/ingested/`, `.engine/hidden_tests/`, `student/`, `.git/`, `.vscode/`.
- **¿Cambian assets visuales (`assets_changed`)?:** avisa si será recomendable correr `/gallery --sync-assets` después.
- **DETENTE y solicita confirmación explícita del estudiante** antes de continuar al Paso 2.

### Paso 2 — Aplicación Atómica y Validación (SOLO tras confirmación explícita)

1. **Aplicar la actualización aprobada:**
   - Desde `--source`:
     ```powershell
     uv run --no-project python -B .engine/scripts/upgrade_engine.py --source <ruta_origen> --apply --json
     ```
   - Desde `--ref`:
     ```powershell
     uv run --no-project python -B .engine/scripts/upgrade_engine.py --ref <git_ref> --apply --json
     ```

2. **Validar integridad de `.engine/state/engine.db` tras la actualización:**
   ```powershell
   uv run --no-project python -B .engine/scripts/validate_state.py --json
   ```

3. **Registrar telemetría Fast-Path (`0` subagentes):**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py log-metric --command upgrade-engine --subagent-calls 0 --mode <eco|turbo> --json
   ```

## Regla de Assets Tras la Actualización

- `upgrade_engine.py` **nunca modifica `student/` automáticamente**.
- Si el resultado reporta `"assets_changed": true` (o `"recommended_followup": "/gallery --sync-assets"`), recomienda explícitamente ejecutar `/gallery` con `--sync-assets` para propagar los nuevos assets a `student/cards/assets/` de forma controlada.

### 👉 Siguiente Paso Recomendado
`/gallery --sync-assets` (si `assets_changed: true`; en caso contrario `/doctor` para verificar el motor actualizado)
- Alternativa 1: `/doctor` (ejecutar diagnóstico integral Zero-MCP tras la actualización).
- Alternativa 2: `/vault-sync` (actualizar el snippet CSS de Obsidian si cambió `.engine/templates/obsidian-pizarra.css`).
