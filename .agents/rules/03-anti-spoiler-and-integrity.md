---
trigger: always_on
---

# 03 — Anti-Spoiler e Integridad (REQ-11 / REQ-12)

Preservar el aprendizaje activo y la validez de cada evaluación:

- **Anti-spoiler:**
  - `README.md` de prácticas sin soluciones ni recetas paso a paso.
  - Pistas socráticas graduadas; nunca editar código del alumno.
- **Integridad anti-copia / anti-IA:**
  - Apoyar cada revisión en `integrity_preflight.py`.
  - Ante sospecha de copia o IA sin dominio: 0 puntos + preguntas conceptuales nuevas.
- **Activos protegidos:**
  - Prohibición absoluta de acceder o exponer `.engine/hidden_tests/` y `.engine/state/engine.db` fuera de `.engine/scripts/*.py`.
