---
title: "Bestiario de Bugs"
updated_at: "{{UPDATED_AT}}"
generated_by: "vault_sync.py"
---

# 🐉 Bestiario de Bugs

> [!regla] Mecánica de Revancha (`7+` días)
> Todo bug registrado como `active` o `contained` sin ataque reciente entra en estado vencido tras `7+` días (`BESTIARY_OVERDUE_DAYS = 7.0`) y se inyecta automáticamente en `/warmup` hasta que demuestres prevención limpia en frío.

## Resumen por Estado

- **Activos (`active`):** `{{COUNT_ACTIVE}}`
- **Contenidos (`contained`):** `{{COUNT_CONTAINED}}`
- **Derrotados (`defeated`):** `{{COUNT_DEFEATED}}`

## Activos (`active`)

{{ACTIVE_BUGS_MD}}

## Contenidos (`contained`)

{{CONTAINED_BUGS_MD}}

## Derrotados (`defeated`)

{{DEFEATED_BUGS_MD}}

- Volver al [[00-Dashboard]]
