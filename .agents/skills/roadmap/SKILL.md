---
name: roadmap
description: "Activa /roadmap para visualizar el mapa curricular completo de la Escalera de Tiers 0-8, estados de temas, progreso hacia 90%, expansiones DLC, Boss Fights y deudas abiertas sin subagentes."
---

# `/roadmap` — Mapa Curricular de la Escalera Universal (Fast-Path)

Ejecuta esta skill directamente desde el agente principal (**Fast-Path: 0 subagentes**, estrictamente en modo solo lectura con 0 sidecars WAL/SHM).

## Secuencia Determinista (Solo Lectura)

1. **Leer el mapa curricular desde SQLite:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py roadmap --json
   ```
2. **Consultar señales en vivo de deudas abiertas, consolidaciones pendientes y siguiente acción recomendada:**
   ```powershell
   uv run --no-project python -B .engine/scripts/engine_cli.py next --json
   ```

> **Higiene WAL:** `/roadmap` opera exclusivamente en modo lectura (`readonly=True`) y no escribe telemetría en `engine.db`.

## Presentación al Estudiante (100% Español)

Estructura la salida en español usando los campos reales devueltos (`syllabus_ordered`, `current_topic_id`, `tiers`, `expansions`, `quarantined`, `signals.open_debts_count`, `next_command`):

1. **Encabezado de estado global:**
   - Indica si el temario está ordenado (`syllabus_ordered`), cuál es `current_topic_id`, cuántos temas están en cada estado y cuántas deudas técnicas abiertas existen (`signals.open_debts_count`).
2. **Escalera de Tiers 0–8:**
   - Para cada Tier en `tiers`, muestra el encabezado (`Tier N — <name>`) y su Boss Fight asociado (`boss.status` y `boss.score_percent` si existe).
   - Lista cada tema con su `id`, `title`, estado (`locked`, `ready`, `in_progress`, `provisional`, `consolidated`, `decaying`) y su avance frente a la compuerta del **90%** (`score_percent`). Marca claramente el tema activo (`current_topic_id`).
   - Si no existen temas aún, explica que el temario está vacío y dirige a `/ingest-books` o `/order`.
3. **Expansiones DLC (`expansions`):**
   - Muestra `id`, `version`, `parent_topic_id`, `title` y `status` (`locked`, `ready`, `in_progress`, `completed`), destacando las que están `ready` o `in_progress`.
4. **Temas en cuarentena (`quarantined` / `deferred_teaser`):**
   - Muestra solo el conteo y lista breve de teasers diferidos sin adelantar sintaxis ni romper el techo estricto (REQ-22).

### 👉 Siguiente Paso Recomendado
`<next_command reportado por roadmap/next>`
- Alternativa 1: `/next` (recibir la brújula inmediata con el motivo prioritario).
- Alternativa 2: `/vault-sync` (reflejar el mapa actualizado en `student/vault/00-Dashboard.md`).
