---
topic_id: "{{TOPIC_ID}}"
concept_id: "{{CONCEPT_ID}}"
title: "{{TITLE}}"
tier: "{{TIER}}"
language: "{{LANGUAGE}}"
language_version: "{{LANGUAGE_VERSION}}"
status: "{{STATUS}}"
prerequisites:
  - "{{PREREQUISITE_ID}}"
tags:
  - "pizarra"
  - "{{LANGUAGE_SLUG}}"
  - "tier-{{TIER}}"
source_refs:
  - "{{SOURCE_REF}}"
updated_at: "{{UPDATED_AT}}"
---

# {{TITLE}}

> [!regla] 1. Contexto y Objetivo de la Lección
> - **Tier:** `{{TIER}}` | **Tema:** `{{TOPIC_ID}}`
> - **Qué dominarás hoy:** {{LESSON_OBJECTIVE}}
> - **Piso acumulativo (conceptos previos):** {{ALLOWED_CONCEPTS_SUMMARY}}

> [!gancho] 2. Gancho e Intuición (Analogía)
> {{ANALOGY_HOOK}}

## 3. Dibujo Mental (Mapa Visual)

```mermaid
%%{init: {'look': 'handDrawn', 'theme': 'dark'}}%%
flowchart LR
    A["{{NODE_INPUT}}"] --> B["{{NODE_CORE}}"]
    B --> C["{{NODE_OUTPUT}}"]
```

## 4. Primer Vistazo al Código

```{{CODE_FENCE_LANG}}
{{FIRST_LOOK_CODE}}
```

> [!pausa] 5. Pausa Activa (Predict–Run)
> Antes de ejecutar el bloque anterior, responde en tus propias palabras:
> 1. {{PREDICT_QUESTION_1}}
> 2. {{PREDICT_QUESTION_2}}

## 6. Trampa Clásica (❌ vs. ✅)

| ❌ Error frecuente | ✅ Forma correcta |
| :--- | :--- |
| {{ANTI_PATTERN_DESC}} | {{CORRECT_PATTERN_DESC}} |

> [!trampa] Por qué falla el antipatrón
> {{PITFALL_EXPLANATION}}

> [!puente] 7. Puente Técnico (De la Intuición a la Especificación)
> {{TECHNICAL_BRIDGE}}

> [!resumen] Resumen Operativo (Quick Flashback)
> - {{TAKEAWAY_1}}
> - {{TAKEAWAY_2}}
> - {{TAKEAWAY_3}}

<!-- agy:expansions-anchor -->
