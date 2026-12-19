# agy learning v2.0.0 — Constitución

Motor de aprendizaje agéntico agnóstico al lenguaje.
Cada lenguaje opera en un repositorio clonado independiente.
Raíz estricta (4 elementos): `.agents/`, `.engine/`, `student/`, `AGENTS.md` + `README.md`.

## Estado y Runtime
- **Estado único:** SQLite + FTS5 en `.engine/state/engine.db`.
- **Escrituras:** solo vía subcomandos CLI de `.engine/scripts/*.py` (nunca mutación directa).
- **Python determinista:** Python 3.10+ (`stdlib` puro) ejecutado con:
  `uv run --no-project python .engine/scripts/<script>.py`
- **Aislamiento:** sin `pip` global ni `.venv/` en raíz.
- **Zero-MCP diario:** acceso nativo a `student/vault/` + `vault_sync.py`;
  docs oficiales vía `fetch_docs.py` (`ctx7` CLI + caché SQLite `docs_cache`, TTL 30d).

## Orquestación
- **Fast-Path:** consultas y mantenimiento ejecutan 0 subagentes vía `engine_cli.py`.
- **6 subagentes fuertes** en `.agents/agents/`:
  - `curriculum-architect`, `teacher`, `practice-architect`
  - `student-coach`, `code-reviewer`, `scope-auditor`
- **Delegación:** procedimientos detallados en `.agents/skills/<cmd>/SKILL.md`.

## Invariantes Globales
- **Compuerta ≥ 90% en 2 tiempos:** `provisional` (Día 0) → `consolidated` en frío (24–72 h) vía `/warmup` + FSRS-6.
- **Bóveda sellada:** `.engine/hidden_tests/` es intocable para estudiante y tutores.

## Reglas `always_on`
- `.agents/rules/01-bilingual-standard.md`
- `.agents/rules/02-strict-scope-ceiling.md`
- `.agents/rules/03-anti-spoiler-and-integrity.md`
- `.agents/rules/04-proactive-copilot-cli.md`
