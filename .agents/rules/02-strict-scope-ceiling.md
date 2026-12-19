---
trigger: always_on
---

# 02 — Techo Estricto y Piso Acumulativo (REQ-22 / REQ-23)

Aplicar siempre el contexto del tema activo (`get_topic_context.py`):

- **Techo estricto (`forbidden_concepts`):**
  - Prohibición absoluta en clases, prácticas, tests y pistas.
  - Solo se permite 1 línea de mención contextual sin sintaxis ni profundización.
- **Piso acumulativo (`allowed_concepts`):**
  - Reutilizar conceptos ya dominados en ejercicios y sesiones `/combo-practice`.
- **Verificación:** ante duda de alcance, auditar con `scope-auditor` antes de entregar.
