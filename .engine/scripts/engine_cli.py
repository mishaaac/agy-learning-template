"""Fast-Path deterministic CLI (0 subagents) for agy learning v2.0.0 (ADR-038, ADR-041).

Implements 9 Fast-Path subcommands (`doctor`, `roadmap`, `next`, `start-day`,
`pause`, `resume`, `metrics`, `log-metric`, `init-profile`) strictly over
SQLite + native filesystem without mandatory MCP servers. Read-only and
`--dry-run` flows open SQLite with `readonly=True` (zero WAL/SHM sidecars).
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import fsrs_engine  # noqa: E402
import progression_engine  # noqa: E402
import statusline  # noqa: E402
import validate_dag  # noqa: E402
import validate_state  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
SUBAGENT_AVG_TARGET: float = 7.0
EXPECTED_HOOK_KEYS: tuple[str, ...] = (
    "agy-learning-session-start",
    "agy-learning-pre-tool-use",
    "agy-learning-post-tool-use",
    "agy-learning-pre-invocation",
    "agy-learning-stop",
)

_LANGUAGE_TOOLCHAINS: dict[str, tuple[str, ...]] = {
    "python": ("python", "uv"),
    "rust": ("rustc", "cargo"),
    "go": ("go",),
    "golang": ("go",),
    "javascript": ("node", "npm"),
    "typescript": ("node", "npm"),
    "java": ("java", "javac"),
    "c": ("gcc", "clang", "cl"),
    "c++": ("g++", "clang++", "cl"),
    "cpp": ("g++", "clang++", "cl"),
    "c#": ("dotnet",),
    "csharp": ("dotnet",),
    "ruby": ("ruby",),
    "kotlin": ("kotlinc", "java"),
    "zig": ("zig",),
}


def _checkpoint_and_close(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _with_next_step(body: str, command: str) -> str:
    return (
        body.rstrip()
        + "\n\n### 👉 Siguiente Paso Recomendado\n"
        + f"`{command}`\n"
    )


def _check_mcp_config(repo_root: Path) -> dict[str, Any]:
    """Validate Zero-MCP config `.agents/mcp_config.json` (ADR-041)."""
    cfg_path = repo_root / ".agents" / "mcp_config.json"
    if not cfg_path.is_file():
        return {
            "status": "warn",
            "path": str(cfg_path),
            "servers": [],
            "warnings": ["No se encontró .agents/mcp_config.json."],
        }
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "status": "fail",
            "path": str(cfg_path),
            "servers": [],
            "errors": [f"JSON inválido en .agents/mcp_config.json: {exc}"],
        }

    if not isinstance(parsed, dict) or not isinstance(parsed.get("mcpServers"), dict):
        return {
            "status": "fail",
            "path": str(cfg_path),
            "servers": [],
            "errors": ["El archivo .agents/mcp_config.json debe definir el objeto 'mcpServers'."],
        }

    servers = sorted(str(k) for k in parsed["mcpServers"].keys())
    if not servers:
        return {
            "status": "pass",
            "path": str(cfg_path),
            "servers": [],
            "detail": "Zero-MCP activo ({'mcpServers': {}}).",
        }

    warnings: list[str] = []
    legacy_keys = [s for s in servers if s.lower() in ("context7", "obsidian")]
    if legacy_keys:
        warnings.append(
            "Se detectaron claves heredadas opcionales en mcpServers: "
            + ", ".join(legacy_keys)
            + " (la arquitectura v2.0.0 usa acceso nativo + ctx7 CLI)."
        )
    return {
        "status": "info",
        "path": str(cfg_path),
        "servers": servers,
        "warnings": warnings,
        "detail": f"{len(servers)} servidor(es) MCP opcional(es) configurado(s).",
    }


def _check_vault_native_access(repo_root: Path) -> dict[str, Any]:
    """Validate native R/W access to `student/vault/` without writing temp files."""
    vault_dir = repo_root / "student" / "vault"
    if not vault_dir.is_dir():
        return {
            "status": "fail",
            "path": str(vault_dir),
            "readable": False,
            "writable": False,
            "detail": "El directorio student/vault/ no existe.",
        }

    readable = False
    try:
        # Listing entries verifies native read access without mutating disk.
        _ = list(vault_dir.iterdir())
        readable = True
    except OSError:
        readable = False

    writable = bool(os.access(vault_dir, os.W_OK))
    ok = readable and writable
    return {
        "status": "pass" if ok else "fail",
        "path": str(vault_dir),
        "readable": readable,
        "writable": writable,
        "detail": (
            "Acceso nativo R/W verificado sin archivos temporales."
            if ok
            else "Permisos insuficientes en student/vault/."
        ),
    }


def _check_ctx7_cli() -> dict[str, Any]:
    """Detect cross-platform availability of `ctx7`, `node`, and `npx` in PATH."""
    ctx7_bin = shutil.which("ctx7")
    node_bin = shutil.which("node")
    npx_bin = shutil.which("npx")

    if ctx7_bin:
        mode = "direct"
        status = "pass"
    elif node_bin and npx_bin:
        mode = "npx"
        status = "info"
    else:
        mode = "unavailable"
        status = "warn"

    return {
        "status": status,
        "mode": mode,
        "binaries": {
            "ctx7": ctx7_bin,
            "node": node_bin,
            "npx": npx_bin,
        },
    }


def _check_hooks_json(repo_root: Path) -> dict[str, Any]:
    hooks_path = repo_root / ".agents" / "hooks.json"
    if not hooks_path.is_file():
        return {
            "status": "fail",
            "path": str(hooks_path),
            "enabled_count": 0,
            "errors": ["No se encontró .agents/hooks.json."],
        }
    try:
        parsed = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "status": "fail",
            "path": str(hooks_path),
            "enabled_count": 0,
            "errors": [f"JSON inválido en .agents/hooks.json: {exc}"],
        }
    if not isinstance(parsed, dict):
        return {
            "status": "fail",
            "path": str(hooks_path),
            "enabled_count": 0,
            "errors": [".agents/hooks.json debe ser un objeto JSON."],
        }

    missing = [k for k in EXPECTED_HOOK_KEYS if k not in parsed]
    disabled = [
        k for k in EXPECTED_HOOK_KEYS
        if k in parsed and not (isinstance(parsed[k], dict) and parsed[k].get("enabled") is True)
    ]
    enabled_count = sum(
        1 for v in parsed.values() if isinstance(v, dict) and v.get("enabled") is True
    )
    errors: list[str] = []
    if missing:
        errors.append("Faltan entradas de hook: " + ", ".join(missing))
    if disabled:
        errors.append("Hooks desactivados: " + ", ".join(disabled))

    return {
        "status": "pass" if not errors else "fail",
        "path": str(hooks_path),
        "total_entries": len(parsed),
        "enabled_count": enabled_count,
        "errors": errors,
    }


def _check_language_tools(language: str | None) -> dict[str, Any]:
    if not language or not language.strip():
        return {"status": "info", "language": None, "tools": {}, "detail": "Perfil aún sin lenguaje configurado."}
    key = language.strip().lower()
    candidates = _LANGUAGE_TOOLCHAINS.get(key, ())
    if not candidates:
        return {
            "status": "info",
            "language": language,
            "tools": {},
            "detail": f"Sin sonda específica predefinida para '{language}'.",
        }
    found = {tool: shutil.which(tool) for tool in candidates}
    any_found = any(path is not None for path in found.values())
    return {
        "status": "pass" if any_found else "warn",
        "language": language,
        "tools": found,
    }


def run_doctor(
    db_path: Path,
    repo_root: Path,
    *,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Run Zero-MCP diagnostic strictly in read-only mode (0 WAL sidecars, 0 temp files)."""
    mcp_check = _check_mcp_config(repo_root)
    vault_check = _check_vault_native_access(repo_root)
    ctx7_check = _check_ctx7_cli()
    hooks_check = _check_hooks_json(repo_root)
    state_report = validate_state.validate_database(db_path)
    dag_report = validate_dag.validate_dag(db_path)

    # Statusline check without silent fallback when engine.db fails validation.
    if state_report["ok"]:
        sl_payload = statusline.build_status_payload(db_path, now=now)
        sl_check = {
            "status": "pass",
            "configured": sl_payload["configured"],
            "line": sl_payload["line"],
        }
    else:
        sl_payload = None
        sl_check = {
            "status": "fail",
            "configured": False,
            "line": None,
            "errors": list(state_report["errors"]),
        }

    lang_name = sl_payload["language"] if (sl_payload and sl_payload["configured"]) else None
    lang_check = _check_language_tools(lang_name)

    base_tools = {
        "uv": shutil.which("uv"),
        "git": shutil.which("git"),
    }

    checks = {
        "mcp_config": mcp_check,
        "vault_native": vault_check,
        "ctx7_cli": ctx7_check,
        "hooks": hooks_check,
        "database_state": {
            "status": "pass" if state_report["ok"] else "fail",
            "db_status": state_report["status"],
            "schema_version": state_report["schema_version"],
            "table_count": state_report["table_count"],
            "sidecars_present": state_report["sidecars_present"],
            "errors": state_report["errors"],
        },
        "database_dag": {
            "status": "pass" if dag_report["ok"] else "fail",
            "dag_status": dag_report["status"],
            "topic_count": dag_report["topic_count"],
            "active_topic_count": dag_report["active_topic_count"],
            "errors": dag_report["errors"],
        },
        "statusline": sl_check,
        "language_tools": lang_check,
        "base_tools": {
            "status": "pass" if all(base_tools.values()) else "warn",
            "binaries": base_tools,
        },
    }

    blocking_failures = [
        name for name, item in checks.items() if item.get("status") == "fail"
    ]
    ok = len(blocking_failures) == 0

    if not ok:
        next_cmd = "/doctor"
    elif sl_payload and not sl_payload["configured"]:
        next_cmd = "/agy-learning"
    else:
        next_cmd = (sl_payload or {}).get("next_command") or "/next"

    return {
        "ok": ok,
        "command": "doctor",
        "blocking_failures": blocking_failures,
        "checks": checks,
        "next_command": next_cmd,
    }


def run_roadmap(db_path: Path) -> dict[str, Any]:
    """Read Universal Tier Ladder (0-8), expansions, bosses, and quarantine read-only."""
    with closing(db.connect(db_path, readonly=True)) as conn:
        meta_row = conn.execute(
            "SELECT syllabus_ordered, current_topic_id FROM meta WHERE id = 1"
        ).fetchone()
        tier_rows = conn.execute(
            "SELECT tier, name, description FROM syllabus_tiers ORDER BY tier ASC"
        ).fetchall()
        topic_rows = conn.execute(
            """
            SELECT
                t.id, t.tier, t.order_index, t.title, t.depth,
                t.status AS topic_status, t.is_quarantined,
                p.status AS progress_status, p.score_percent
            FROM syllabus_topics AS t
            LEFT JOIN progress AS p ON p.topic_id = t.id
            ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
            """
        ).fetchall()
        exp_rows = conn.execute(
            """
            SELECT id, parent_topic_id, version, title, status
            FROM expansions
            ORDER BY parent_topic_id ASC, version ASC, id ASC
            """
        ).fetchall()
        boss_rows = conn.execute(
            """
            SELECT id, tier, title, status, score_percent
            FROM boss_fights
            ORDER BY tier ASC, id ASC
            """
        ).fetchall()

        now_dt = fsrs_engine.resolve_now(None)
        rec = progression_engine.recommend_next_from_conn(conn, now_dt)

    tiers_map: dict[int, dict[str, Any]] = {
        int(r["tier"]): {
            "tier": int(r["tier"]),
            "name": str(r["name"]),
            "description": str(r["description"]),
            "topics": [],
            "boss": None,
        }
        for r in tier_rows
    }

    quarantined: list[dict[str, Any]] = []
    for row in topic_rows:
        eff_status = (
            str(row["progress_status"])
            if row["progress_status"] is not None
            else str(row["topic_status"])
        )
        entry = {
            "id": str(row["id"]),
            "tier": int(row["tier"]),
            "order_index": int(row["order_index"]),
            "title": str(row["title"]),
            "status": eff_status,
            "score_percent": row["score_percent"],
        }
        if int(row["is_quarantined"]) == 1:
            quarantined.append(entry)
        else:
            t_idx = int(row["tier"])
            if t_idx not in tiers_map:
                tiers_map[t_idx] = {
                    "tier": t_idx,
                    "name": f"Tier {t_idx}",
                    "description": "",
                    "topics": [],
                    "boss": None,
                }
            tiers_map[t_idx]["topics"].append(entry)

    for b in boss_rows:
        t_idx = int(b["tier"])
        if t_idx in tiers_map:
            tiers_map[t_idx]["boss"] = dict(b)

    ordered_tiers = [tiers_map[k] for k in sorted(tiers_map.keys())]
    return {
        "ok": True,
        "command": "roadmap",
        "syllabus_ordered": bool(meta_row["syllabus_ordered"]) if meta_row else False,
        "current_topic_id": meta_row["current_topic_id"] if meta_row else None,
        "tiers": ordered_tiers,
        "expansions": [dict(r) for r in exp_rows],
        "quarantined": quarantined,
        "next_command": rec["command"],
    }


def _compute_study_streak(conn: sqlite3.Connection, now_dt: datetime) -> int:
    """Compute consecutive active study days ending today or yesterday."""
    dates: set[str] = set()
    for row in conn.execute("SELECT substr(reviewed_at, 1, 10) AS d FROM fsrs_review_history").fetchall():
        if row["d"]:
            dates.add(str(row["d"]))
    for row in conn.execute("SELECT substr(recorded_at, 1, 10) AS d FROM session_metrics").fetchall():
        if row["d"]:
            dates.add(str(row["d"]))
    meta_date = conn.execute("SELECT last_study_date FROM meta WHERE id = 1").fetchone()
    if meta_date is not None and meta_date["last_study_date"]:
        dates.add(str(meta_date["last_study_date"])[:10])

    if not dates:
        return 0

    today = now_dt.date()
    cursor = today if today.isoformat() in dates else (today - timedelta(days=1))
    streak = 0
    while cursor.isoformat() in dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def run_start_day(db_path: Path, *, now: datetime | str | None = None) -> dict[str, Any]:
    """Generate the daily summary read-only without mutating SQLite."""
    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    with closing(db.connect(db_path, readonly=True)) as conn:
        rec = progression_engine.recommend_next_from_conn(conn, now_dt)
        streak = _compute_study_streak(conn, now_dt)

    return {
        "ok": True,
        "command": "start-day",
        "now": rec["now"],
        "initialized": rec["initialized"],
        "profile": rec["profile"],
        "streak_days": streak,
        "current_topic": rec["current_topic"],
        "signals": rec["signals"],
        "recommendation": rec["recommendation"],
        "next_command": rec["command"],
    }


def run_pause(
    db_path: Path,
    *,
    reason: str | None = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Pause schedule via fsrs_engine and refresh recommended_next when persisting."""
    res = fsrs_engine.pause_schedule(db_path, reason=reason, now=now, dry_run=dry_run)
    if dry_run:
        return {
            "ok": True,
            "command": "pause",
            "dry_run": True,
            "persisted": False,
            "pause": res,
            "next_command": "/resume",
        }

    nxt = progression_engine.recommend_next(db_path, now=now, apply=True)
    return {
        "ok": True,
        "command": "pause",
        "dry_run": False,
        "persisted": True,
        "pause": res,
        "recommendation": nxt["recommendation"],
        "next_command": nxt["command"],
    }


def run_resume(
    db_path: Path,
    *,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Resume schedule via fsrs_engine, recompute scope, and refresh recommended_next."""
    res = fsrs_engine.resume_schedule(db_path, now=now, dry_run=dry_run)
    if dry_run:
        nxt_preview = progression_engine.recommend_next(db_path, now=now, apply=False)
        return {
            "ok": True,
            "command": "resume",
            "dry_run": True,
            "persisted": False,
            "resume": res,
            "next_command": nxt_preview["command"],
        }

    scope = progression_engine.recompute_scope(db_path, now=now, apply=True)
    nxt = progression_engine.recommend_next(db_path, now=now, apply=True)
    return {
        "ok": True,
        "command": "resume",
        "dry_run": False,
        "persisted": True,
        "resume": res,
        "scope": {
            "allowed_count": len(scope["allowed_concepts"]),
            "forbidden_count": len(scope["forbidden_concepts"]),
        },
        "recommendation": nxt["recommendation"],
        "next_command": nxt["command"],
    }


def run_metrics(db_path: Path) -> dict[str, Any]:
    """Aggregate session_metrics read-only and compare subagent avg/topic against <= 7."""
    with closing(db.connect(db_path, readonly=True)) as conn:
        rows = conn.execute(
            """
            SELECT command, topic_id, subagent_calls, tokens_in, tokens_out, duration_ms, mode
            FROM session_metrics
            ORDER BY id ASC
            """
        ).fetchall()
        rec = progression_engine.recommend_next_from_conn(conn, fsrs_engine.resolve_now(None))

    total_events = len(rows)
    total_subagent_calls = sum(int(r["subagent_calls"]) for r in rows)
    total_tokens_in = sum(int(r["tokens_in"]) for r in rows)
    total_tokens_out = sum(int(r["tokens_out"]) for r in rows)

    by_topic: dict[str, int] = {}
    by_command: dict[str, dict[str, int]] = {}
    for r in rows:
        cmd = str(r["command"])
        calls = int(r["subagent_calls"])
        entry = by_command.setdefault(cmd, {"runs": 0, "subagent_calls": 0})
        entry["runs"] += 1
        entry["subagent_calls"] += calls
        if r["topic_id"]:
            tid = str(r["topic_id"])
            by_topic[tid] = by_topic.get(tid, 0) + calls

    topics_tracked = len(by_topic)
    avg_subagents_per_topic = (
        round(sum(by_topic.values()) / topics_tracked, 2) if topics_tracked > 0 else 0.0
    )
    meets_target = avg_subagents_per_topic <= SUBAGENT_AVG_TARGET

    return {
        "ok": True,
        "command": "metrics",
        "total_events": total_events,
        "total_subagent_calls": total_subagent_calls,
        "total_tokens_in": total_tokens_in,
        "total_tokens_out": total_tokens_out,
        "topics_tracked": topics_tracked,
        "avg_subagents_per_topic": avg_subagents_per_topic,
        "target_max_subagents_per_topic": SUBAGENT_AVG_TARGET,
        "meets_target": meets_target,
        "by_topic": by_topic,
        "by_command": by_command,
        "next_command": rec["command"],
    }


def run_log_metric(db_path: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Atomically record telemetry in session_metrics via db.log_metric."""
    conn = db.connect(db_path, readonly=False)
    try:
        result = db.log_metric(
            conn,
            command=args.command,
            topic_id=args.topic_id,
            subagent_calls=args.subagent_calls,
            tokens_in=args.tokens_in,
            tokens_out=args.tokens_out,
            duration_ms=args.duration_ms,
            mode=args.mode,
            session_id=args.session_id,
            notes_json=args.notes_json,
        )
    finally:
        _checkpoint_and_close(conn)
    return {
        **result,
        "next_command": "/metrics",
    }


def run_init_profile(db_path: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Atomically initialize/update profile via db.set_profile (enforces ADR-014)."""
    updates: dict[str, Any] = {}
    if args.input is not None:
        updates.update(db._read_json_file(args.input))

    for field in (
        "student_name",
        "language",
        "language_version",
        "goal",
        "experience_level",
        "pace",
        "quota_mode",
        "context7_library_id",
        "initialized",
        "environment_json",
    ):
        val = getattr(args, field, None)
        if val is not None:
            updates[field] = val

    if getattr(args, "rpg_json", None) is not None:
        updates.pop("rpg_profile_json", None)
        updates["rpg_json"] = args.rpg_json

    conn = db.connect(db_path, readonly=False)
    try:
        result = db.set_profile(conn, updates)
    finally:
        _checkpoint_and_close(conn)

    nxt = progression_engine.recommend_next(db_path, now=args.now, apply=True)
    return {
        "ok": True,
        "command": "init-profile",
        "profile": result["profile"],
        "recommendation": nxt["recommendation"],
        "next_command": nxt["command"],
    }


def _format_spanish(result: dict[str, Any]) -> str:
    cmd = result.get("command") or result.get("command_name")
    next_cmd = str(result.get("next_command") or result.get("command") or "/next")

    if cmd == "doctor":
        checks = result["checks"]
        mcp = checks["mcp_config"]
        vault = checks["vault_native"]
        ctx7 = checks["ctx7_cli"]
        hooks = checks["hooks"]
        db_st = checks["database_state"]
        db_dg = checks["database_dag"]
        sl = checks["statusline"]
        status_label = "SALUDABLE" if result["ok"] else "CON FALLOS BLOQUEANTES"
        lines = [
            f"## Diagnóstico Zero-MCP (`/doctor`) — {status_label}",
            f"- **MCP Config:** `{mcp['status']}` ({mcp.get('detail', '')})",
            f"- **Bóveda nativa (`student/vault/`):** `{vault['status']}` ({vault['detail']})",
            f"- **CLI `ctx7`:** `{ctx7['status']}` — modo `{ctx7['mode']}` "
            f"(ctx7={bool(ctx7['binaries']['ctx7'])}, node={bool(ctx7['binaries']['node'])}, npx={bool(ctx7['binaries']['npx'])})",
            f"- **Hooks (`.agents/hooks.json`):** `{hooks['status']}` ({hooks['enabled_count']}/5 activos)",
            f"- **Estado SQLite:** `{db_st['status']}` (schema={db_st['schema_version']}, tablas={db_st['table_count']}, sidecars={db_st['sidecars_present']})",
            f"- **DAG Curricular:** `{db_dg['status']}` ({db_dg['dag_status']}, temas activos={db_dg['active_topic_count']})",
            f"- **Statusline:** `{sl['status']}` — `{sl['line']}`",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd == "roadmap":
        lines = [
            "## Mapa Curricular (Escalera de Tiers 0–8)",
            f"- **Temario ordenado:** `{'Sí' if result['syllabus_ordered'] else 'No'}`",
        ]
        if not result["tiers"]:
            lines.append("- Aún no hay temas registrados en el currículo.")
        for tier in result["tiers"]:
            boss_txt = f" | Boss: `{tier['boss']['status']}`" if tier["boss"] else ""
            lines.append(f"\n### Tier {tier['tier']} — {tier['name']}{boss_txt}")
            for topic in tier["topics"]:
                score_txt = f" ({topic['score_percent']:.0f}%)" if topic["score_percent"] is not None else ""
                lines.append(f"- `{topic['id']}` — {topic['title']} [`{topic['status']}`{score_txt}]")
        if result["expansions"]:
            lines.append("\n### Expansiones DLC")
            for exp in result["expansions"]:
                lines.append(f"- `{exp['id']}` (v{exp['version']}, padre `{exp['parent_topic_id']}`) — `{exp['status']}`")
        if result["quarantined"]:
            lines.append(f"\n### Cuarentena (`deferred_teaser`): {len(result['quarantined'])} tema(s)")
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd in ("next", "recommend-next"):
        rec = result["recommendation"]
        lines = [
            "## Siguiente Acción Recomendada (`/next`)",
            f"- **Prioridad:** `{rec['priority']}`",
            f"- **Comando:** `{rec['command']}`",
            f"- **Motivo:** {rec['reason']}",
        ]
        if rec.get("target_id"):
            lines.append(f"- **Objetivo:** `{rec['target_id']}`")
        return _with_next_step("\n".join(lines), rec["command"])

    if cmd == "start-day":
        prof = result["profile"]
        sig = result["signals"]
        lang = f"{prof.get('language') or 'Sin configurar'} {prof.get('language_version') or ''}".strip()
        lines = [
            "## Resumen Diario (`/start-day`)",
            f"- **Lenguaje:** `{lang}` | **Modo:** `{prof.get('quota_mode', 'eco')}`",
            f"- **Racha de estudio:** `{result['streak_days']}` día(s)",
            f"- **Warmups pendientes:** `{sig['warmup_count']}` (consolidaciones={sig['ready_consolidations_count']}, FSRS={sig['effective_due_fsrs_count']})",
            f"- **Ataques Bestiario vencidos:** `{sig['overdue_bestiary_count']}`",
            f"- **Pausa / Reintegración:** paused=`{sig['is_paused']}`, día=`{sig['reintegration_day']}`, tope=`{sig['daily_cap']}`",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd == "pause":
        p = result["pause"]
        mode_lbl = "Simulación (--dry-run)" if result["dry_run"] else "Aplicada"
        lines = [
            f"## Pausa del Curso — {mode_lbl}",
            f"- **Estado:** pausado desde `{p['paused_at']}` (ya pausado: `{p['already_paused']}`)",
            f"- **Motivo:** {p.get('reason') or 'No especificado'}",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd == "resume":
        r = result["resume"]
        reint = r["reintegration"]
        mode_lbl = "Simulación (--dry-run)" if result["dry_run"] else "Aplicada"
        lines = [
            f"## Reanudación del Curso — {mode_lbl}",
            f"- **Días en pausa:** `{r['paused_days']}`",
            f"- **Tarjetas FSRS desplazadas:** `{r['shifted_cards']}` | **Bestiario desplazado:** `{r['shifted_bestiary']}`",
            f"- **Rampa de reintegración:** día `{reint['reintegration_day']}` (tope diario=`{reint['daily_cap']}`)",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd == "metrics":
        verdict = "DENTRO DE META" if result["meets_target"] else "POR ENCIMA DE META"
        lines = [
            f"## Métricas de Eficiencia (`/metrics`) — {verdict}",
            f"- **Eventos registrados:** `{result['total_events']}`",
            f"- **Llamadas a subagentes totales:** `{result['total_subagent_calls']}`",
            f"- **Promedio subagentes/tema:** `{result['avg_subagents_per_topic']}` (meta `<= {result['target_max_subagents_per_topic']}`)",
            f"- **Tokens totales:** entrada=`{result['total_tokens_in']}`, salida=`{result['total_tokens_out']}`",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd == "log-metric":
        lines = [
            "## Telemetría Registrada (`log-metric`)",
            f"- **ID de registro:** `{result['id']}` | **Timestamp:** `{result['recorded_at']}`",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    if cmd == "init-profile":
        prof = result["profile"]
        lines = [
            "## Perfil del Estudiante Actualizado (`init-profile`)",
            f"- **Estudiante:** `{prof.get('student_name')}` | **Inicializado:** `{bool(prof.get('initialized', 0))}`",
            f"- **Lenguaje:** `{prof.get('language')}` `{prof.get('language_version') or ''}` | **Modo:** `{prof.get('quota_mode')}`",
        ]
        return _with_next_step("\n".join(lines), next_cmd)

    return _with_next_step(json.dumps(result, ensure_ascii=False, sort_keys=True), next_cmd)


def _add_common_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    default_db: Any = argparse.SUPPRESS if suppress_defaults else db.DEFAULT_DB_PATH
    default_root: Any = argparse.SUPPRESS if suppress_defaults else REPO_ROOT
    default_now: Any = argparse.SUPPRESS if suppress_defaults else None
    default_bool: Any = argparse.SUPPRESS if suppress_defaults else False

    parser.add_argument("--db", type=Path, default=default_db, help="Path to SQLite state DB.")
    parser.add_argument("--repo-root", type=Path, default=default_root, help="Repository root path.")
    parser.add_argument("--now", default=default_now, help="Override UTC timestamp (ISO-8601).")
    parser.add_argument("--json", action="store_true", default=default_bool, help="Emit JSON output.")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for engine_cli.py."""
    parser = argparse.ArgumentParser(
        prog="engine_cli.py",
        description="Fast-Path deterministic CLI (0 subagents) for agy learning v2.0.0.",
    )
    _add_common_args(parser, suppress_defaults=False)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_doc = subparsers.add_parser("doctor", help="Run Zero-MCP environment and SQLite diagnostics.")
    _add_common_args(p_doc, suppress_defaults=True)

    p_road = subparsers.add_parser("roadmap", help="Display Universal Tier Ladder (0-8) and DLC status.")
    _add_common_args(p_road, suppress_defaults=True)

    p_next = subparsers.add_parser("next", help="Recommend next action via progression_engine.")
    _add_common_args(p_next, suppress_defaults=True)
    p_next.add_argument("--apply", action="store_true", help="Persist recommended_next_json in SQLite.")

    p_day = subparsers.add_parser("start-day", help="Display daily study summary.")
    _add_common_args(p_day, suppress_defaults=True)

    p_pause = subparsers.add_parser("pause", help="Pause schedule and freeze FSRS/Bestiary clocks.")
    _add_common_args(p_pause, suppress_defaults=True)
    p_pause.add_argument("--reason", default=None, help="Optional pause reason.")
    p_pause.add_argument("--dry-run", action="store_true", help="Simulate without mutating SQLite.")

    p_resume = subparsers.add_parser("resume", help="Resume schedule with 3-day reintegration ramp.")
    _add_common_args(p_resume, suppress_defaults=True)
    p_resume.add_argument("--dry-run", action="store_true", help="Simulate without mutating SQLite.")

    p_metrics = subparsers.add_parser("metrics", help="Report telemetry and subagent efficiency.")
    _add_common_args(p_metrics, suppress_defaults=True)

    p_log = subparsers.add_parser("log-metric", help="Record a telemetry row in session_metrics.")
    _add_common_args(p_log, suppress_defaults=True)
    p_log.add_argument("--command", required=True, help="Command name to log.")
    p_log.add_argument("--topic-id", dest="topic_id", default=None)
    p_log.add_argument("--subagent-calls", dest="subagent_calls", type=int, default=0)
    p_log.add_argument("--tokens-in", dest="tokens_in", type=int, default=0)
    p_log.add_argument("--tokens-out", dest="tokens_out", type=int, default=0)
    p_log.add_argument("--duration-ms", dest="duration_ms", type=int, default=0)
    p_log.add_argument("--mode", default=None)
    p_log.add_argument("--session-id", dest="session_id", default=None)
    p_log.add_argument("--notes-json", dest="notes_json", default="{}")

    p_init = subparsers.add_parser("init-profile", help="Initialize or update singleton student profile.")
    _add_common_args(p_init, suppress_defaults=True)
    p_init.add_argument("--input", type=Path, default=None, help="Optional JSON profile file.")
    p_init.add_argument("--student-name", dest="student_name", default=None)
    p_init.add_argument("--language", default=None)
    p_init.add_argument("--language-version", dest="language_version", default=None)
    p_init.add_argument("--goal", default=None)
    p_init.add_argument("--experience-level", dest="experience_level", default=None)
    p_init.add_argument("--pace", default=None)
    p_init.add_argument("--quota-mode", dest="quota_mode", default=None)
    p_init.add_argument("--context7-library-id", dest="context7_library_id", default=None)
    p_init.add_argument("--initialized", default=None, help="Boolean flag (true|false).")
    p_init.add_argument("--environment-json", dest="environment_json", default=None)
    p_init.add_argument("--rpg-json", dest="rpg_json", default=None)

    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for engine_cli.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        sub = args.subcommand
        if sub == "doctor":
            result = run_doctor(args.db, args.repo_root, now=args.now)
        elif sub == "roadmap":
            result = run_roadmap(args.db)
        elif sub == "next":
            res = progression_engine.recommend_next(args.db, now=args.now, apply=args.apply)
            result = {**res, "command_name": "next", "next_command": res["command"]}
        elif sub == "start-day":
            result = run_start_day(args.db, now=args.now)
        elif sub == "pause":
            result = run_pause(args.db, reason=args.reason, now=args.now, dry_run=args.dry_run)
        elif sub == "resume":
            result = run_resume(args.db, now=args.now, dry_run=args.dry_run)
        elif sub == "metrics":
            result = run_metrics(args.db)
        elif sub == "log-metric":
            result = run_log_metric(args.db, args)
        elif sub == "init-profile":
            result = run_init_profile(args.db, args)
        else:
            raise ValueError(f"Unsupported subcommand: {sub}")
    except (ValueError, FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        err = {
            "ok": False,
            "command": getattr(args, "subcommand", None),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if args.json:
            sys.stderr.write(json.dumps(err, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        sys.stdout.write(_format_spanish(result))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
