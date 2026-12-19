---
title: "Panel de Control del Curso"
updated_at: "{{UPDATED_AT}}"
generated_by: "vault_sync.py"
---

# 🧭 Panel de Control — agy learning v2.0.0

## 1. Perfil y Estado del Curso

- **Estudiante:** {{STUDENT_NAME}}
- **Lenguaje objetivo:** `{{LANGUAGE}} {{LANGUAGE_VERSION}}`
- **Modo de cuota:** `{{QUOTA_MODE}}`
- **Tema activo:** [[pizarras/{{CURRENT_TOPIC_SLUG}}]] (`{{CURRENT_TOPIC_STATUS}}`)

## 2. Alertas del Día (Warmup, Consolidación y Bestiario)

- **Warmups pendientes (FSRS-6 / 24h):** `{{WARMUP_COUNT}}`
- **Ataques vencidos en el Bestiario:** `{{OVERDUE_BUGS_COUNT}}` — revisar [[Bestiario-de-Bugs]]
- **Pausa / Rampa de reintegración:** `{{PAUSE_STATUS}}`

## 3. Escalera Curricular (Tiers 0–8)

{{TIERS_TABLE_MD}}

## 4. Expansiones DLC y Jefes de Tier

{{EXPANSIONS_AND_BOSSES_MD}}

## 5. Navegación Rápida de la Bóveda

- [[Bestiario-de-Bugs]]
- [[pizarras/{{CURRENT_TOPIC_SLUG}}]]

### 👉 Siguiente Paso Recomendado
`{{NEXT_COMMAND}}`
