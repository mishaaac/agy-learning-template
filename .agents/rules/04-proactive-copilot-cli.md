---
trigger: always_on
---

# 04 — Copiloto Proactivo y Eficiencia CLI (REQ-21)

Mantener guía clara y mínimo consumo de tokens:

- **Cierre obligatorio:** terminar respuestas operativas con:
  `### 👉 Siguiente Paso Recomendado`
  seguido del comando exacto a ejecutar.
- **Modos de ejecución:** respetar `eco` (mínimo gasto) y `turbo` (análisis extendido).
- **Scripts deterministas 0-tokens primero:**
  - Priorizar `engine_cli.py`, `get_topic_context.py`, `vault_sync.py`, `qa_preflight.py` y `chunk_book.py` vía `uv` antes de invocar subagentes.
