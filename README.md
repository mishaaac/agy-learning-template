# agy learning — Plantilla Greenfield v2.0.0

Repositorio plantilla (`agy-learning-template`) del motor de aprendizaje agéntico **agy learning v2.0.0**, agnóstico al lenguaje de programación.

> **Regla de aislamiento por lenguaje:** nunca estudies dos lenguajes en el mismo repositorio. Clona esta plantilla en un repositorio independiente por cada lenguaje objetivo (por ejemplo: `agy-learning-rust`, `agy-learning-go`, `agy-learning-python`).

## Pilares de Arquitectura v2.0.0

- **Estado transaccional en SQLite + FTS5:** todo el progreso, currículo, deuda de conceptos, caché de documentación y programación FSRS-6 viven en `.engine/state/engine.db`, mutados exclusivamente vía subcomandos CLI deterministas.
- **6 subagentes especializados:** `curriculum-architect`, `teacher`, `practice-architect`, `student-coach`, `code-reviewer` y `scope-auditor`, combinados con rutas *Fast-Path* (0 subagentes vía `engine_cli.py`) para consultas y mantenimiento.
- **Arquitectura Zero-MCP:** acceso nativo por sistema de archivos a la bóveda de Obsidian en `student/vault/` sincronizada con `vault_sync.py`, y documentación oficial modernizada mediante `ctx7` CLI con caché local en SQLite (`docs_cache`, TTL 30 días).
- **Motor Python 3.10+ `stdlib` con `uv`:** todos los scripts de `.engine/scripts/` dependen únicamente de la biblioteca estándar y corren mediante `uv run --no-project python`, sin instalaciones globales con `pip` ni `.venv/` en la raíz.
- **Rigor pedagógico bilingüe:** explicaciones, pizarras, pistas socráticas, feedback y cards 100% en español; código fuente, identificadores y tests 100% en inglés; compuerta de dominio ≥ 90% en dos tiempos (`provisional` Día 0 → `consolidated` en frío 24–72 h vía `/warmup` + FSRS-6).

## Requisitos de Entorno

- **Sistema operativo:** Windows 11 o Linux (finales de línea LF normalizados por `.gitattributes`).
- **Git:** control de versiones con rama principal `main`.
- **`uv`:** lanzador reproducible de Python 3.10+ sin entornos virtuales locales en raíz.
- **Antigravity CLI (`agy`):** cliente agéntico que descubre `AGENTS.md`, reglas `always_on`, skills, subagentes y hooks del workspace.
- **Obsidian:** recomendado para navegar y repasar visualmente tus notas en `student/vault/`.
- **`ctx7` CLI:** recomendado para refrescar documentación oficial desde `fetch_docs.py`.

## Estructura Raíz (4 Elementos)

```text
agy-learning-<lenguaje>/
├── .agents/        # Reglas always_on, skills bajo demanda, 6 subagentes y hooks de ciclo de vida
├── .engine/        # Motor determinista: scripts Python, estado SQLite, plantillas, ingesta y hidden_tests
├── student/        # Espacio del estudiante: books (raw/formatted), vault, practices, cards y showcase
├── AGENTS.md       # Constitución operativa slim del ecosistema agéntico
└── README.md       # Guía rápida del repositorio plantilla
```

> En VS Code, `.vscode/settings.json` oculta `.engine/` para mantener el foco en `student/` y proteger `.engine/hidden_tests/`.

## Inicio Rápido tras Clonar

1. Clona la plantilla en un repositorio dedicado al lenguaje que vas a estudiar:

```bash
git clone <url-del-template> agy-learning-<lenguaje>
cd agy-learning-<lenguaje>
```

2. Abre el repositorio con Antigravity CLI (`agy`) y sigue el flujo principal:

| Paso | Comando | Propósito |
| :--- | :--- | :--- |
| 1 | `/agy-learning` | Inicializa el curso, lenguaje objetivo, modo (`eco`/`turbo`) y base SQLite. |
| 2 | `/doctor` | Verifica salud del entorno (`uv`, Git, SQLite, bóveda y utilidades). |
| 3 | `/format-chapter` | Normaliza capítulos desde `student/books/raw/` hacia `student/books/formatted/`. |
| 4 | `/ingest-books` | Indexa el material formateado en el motor para extraer temas y conceptos. |
| 5 | `/order` | Construye y ordena el currículo respetando dependencias y techo estricto. |
| 6 | `/next-lesson` | Imparte la siguiente lección bilingüe con pizarra interactiva. |
| 7 | `/create-practice` | Genera una práctica en `student/practices/` y pruebas en `.engine/hidden_tests/`. |
| 8 | `/review` | Evalúa tu código (integridad, tests ocultos, calidad y compuerta ≥ 90%). |
| 9 | `/warmup` | Consolida en frío (24–72 h) con repetición espaciada FSRS-6. |

## Convenciones de Trabajo

- **Activos protegidos:** no edites manualmente `.engine/state/engine.db` ni abras `.engine/hidden_tests/`.
- **Espacio de trabajo:** coloca tus libros en `student/books/raw/`, estudia tus notas en `student/vault/` y programa únicamente en `student/practices/`.
- **Perfiles de sesión:** usa modo `eco` por defecto para minimizar consumo de contexto y subagentes, o `turbo` cuando necesites análisis más profundo.
- **Ejecución reproducible:** toda utilidad del motor se ejecuta con `uv run --no-project python .engine/scripts/<script>.py`.

## Verificación Rápida del Entorno

Antes de iniciar tu primer curso, confirma desde la raíz del repositorio que las herramientas base responden correctamente:

```bash
uv --version
uv run --no-project python --version
git --version
ctx7 --version
```

> **Nota sobre hooks de ciclo de vida:** `.agents/hooks.json` define las guardas de sesión y herramientas del motor, manteniéndose listas para activación controlada conforme se despliega `.engine/scripts/hook_guard.py`.

