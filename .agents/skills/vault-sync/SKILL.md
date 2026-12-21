---
name: vault-sync
description: "Activa /vault-sync para sincronizar bajo demanda el Cerebro Virtual en student/vault/ (00-Dashboard.md, Bestiario-de-Bugs.md, wikilinks y CSS) desde SQLite sin subagentes ni tocar pizarras."
---

# `/vault-sync` — Sincronización Nativa del Cerebro Virtual (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, acceso nativo al sistema de archivos sin servidores MCP y lectura `readonly=True` de `.engine/state/engine.db`).

## Secuencia Determinista

1. **Si el usuario solicita simulación previa (`--dry-run`):**
   ```powershell
   uv run --no-project python -B .engine/scripts/vault_sync.py --dry-run --json
   ```
   (En simulación no escribe archivos ni telemetría.)

2. **Sincronización real del Cerebro Virtual:**
   ```powershell
   uv run --no-project python -B .engine/scripts/vault_sync.py --json
   ```
   Esta ejecución atómica:
   - Regenera `student/vault/00-Dashboard.md` y `student/vault/Bestiario-de-Bugs.md` desde `.engine/state/engine.db`.
   - Emite wikilinks condicionales únicamente hacia pizarras existentes en `student/vault/pizarras/`.
   - Sincroniza por SHA-256 `.engine/templates/obsidian-pizarra.css` hacia `student/vault/.obsidian/snippets/obsidian-pizarra.css`.
   - Audita enlaces rotos (`broken_wikilinks`) y pizarras huérfanas (`orphan_chalkboards`).
   - **Invariante estricto:** nunca edita, sobreescribe ni elimina ningún archivo en `student/vault/pizarras/*.md` (`pizarras_preserved: true`).

3. **Registrar telemetría Fast-Path (`0` subagentes) y consultar barra de estado:**
   ```powershell
   uv run --no-project python -B .engine/scripts/db.py log-metric --command vault-sync --subagent-calls 0 --mode <eco|turbo> --json
   uv run --no-project python -B .engine/scripts/statusline.py --json
   ```

## Presentación al Estudiante (100% Español)

Reporta de forma concisa los valores reales del JSON devuelto:
- **Archivos actualizados (`written_files`)** y confirmación de pizarras intactas (`pizarras_preserved`).
- **Snippet CSS de Obsidian (`css_status`):** `synced`, `unchanged`, `would_sync` o `template_missing`.
- **Auditoría de calidad:** `wikilinks_emitted`, `existing_chalkboards` (conteo), `broken_wikilinks` y `orphan_chalkboards` (listándolos si hay alguno para corrección).

### 👉 Siguiente Paso Recomendado
`<next_command reportado por statusline.py>` (por ejemplo `/next` o `/start-day`)
- Alternativa 1: `/roadmap` (revisar el estado completo de Tiers 0–8).
- Alternativa 2: `/gallery` (actualizar también la galería local de Mastery Cards).
