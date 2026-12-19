"""SQLite-native single-line status bar for agy learning v2.0.0.

Strictly read-only (`readonly=True`): never creates `.engine/state/engine.db`
or WAL/SHM sidecars. Reuses `progression_engine.py` signals directly to avoid
duplicated warmup or bestiary logic. Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import fsrs_engine  # noqa: E402
import progression_engine  # noqa: E402

UNCONFIGURED_LINE = "Unconfigured | eco | Topic: none | Next: /agy-learning"


def _unconfigured_payload(reason: str) -> dict[str, Any]:
    return {
        "ok": True,
        "configured": False,
        "line": UNCONFIGURED_LINE,
        "language": None,
        "language_version": None,
        "quota_mode": "eco",
        "topic": None,
        "alerts": [],
        "next_command": "/agy-learning",
        "reason": reason,
        "signals": {},
    }


def build_status_payload(
    db_path: Path | str = db.DEFAULT_DB_PATH,
    *,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Read SQLite state strictly read-only and render the live statusline payload."""
    path = Path(db_path)
    if not path.is_file():
        return _unconfigured_payload("database_missing")

    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)

    try:
        with closing(db.connect(path, readonly=True)) as conn:
            summary = progression_engine.recommend_next_from_conn(conn, now_dt)
    except (FileNotFoundError, sqlite3.DatabaseError, OSError):
        return _unconfigured_payload("database_unreadable")

    if not summary["initialized"]:
        return _unconfigured_payload("profile_uninitialized")

    profile = summary["profile"]
    signals = summary["signals"]
    topic = summary["current_topic"]
    next_cmd = str(summary["command"])

    language = profile.get("language") or "Unknown"
    version = profile.get("language_version")
    lang_label = f"{language} {version}".strip() if version else str(language)
    quota_mode = str(profile.get("quota_mode") or "eco")

    if topic is None:
        topic_segment = "Topic: none"
    else:
        tid = str(topic["id"])
        threshold_pct = int(round(float(topic.get("threshold", 0.90)) * 100))
        score = topic.get("score_percent")
        score_str = f"{int(round(float(score)))}%" if score is not None else "0%"
        topic_segment = f"Topic: {tid} ({score_str}/{threshold_pct}%)"

    alerts: list[str] = []
    if signals.get("is_paused"):
        alerts.append("Paused")
    warmup_count = int(signals.get("warmup_count", 0))
    if warmup_count > 0:
        alerts.append(f"Warmup:{warmup_count}")
    bug_count = int(signals.get("overdue_bestiary_count", 0))
    if bug_count > 0:
        alerts.append(f"Bug:{bug_count}")
    dlc_list = signals.get("ready_expansions") or []
    if dlc_list:
        alerts.append(f"DLC:{len(dlc_list)}")
    boss_list = signals.get("ready_bosses") or []
    if boss_list:
        alerts.append(f"Boss:{boss_list[0]['id']}")
    if signals.get("fatigue_alert"):
        alerts.append("Fatigue")

    segments = [lang_label, quota_mode, topic_segment]
    if alerts:
        segments.append("Alerts: " + ", ".join(alerts))
    segments.append(f"Next: {next_cmd}")
    line = " | ".join(segments)

    return {
        "ok": True,
        "configured": True,
        "line": line,
        "language": language,
        "language_version": version,
        "quota_mode": quota_mode,
        "topic": topic,
        "alerts": alerts,
        "next_command": next_cmd,
        "reason": summary["reason"],
        "signals": signals,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for statusline.py."""
    parser = argparse.ArgumentParser(
        prog="statusline.py",
        description="Read-only single-line live status bar for agy learning v2.0.0.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=db.DEFAULT_DB_PATH,
        help="Path to the SQLite state database.",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="Override current UTC timestamp (ISO-8601).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for statusline.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    payload = build_status_payload(args.db, now=args.now)

    if args.json:
        sys.stdout.write(
            json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        )
    else:
        sys.stdout.write(payload["line"] + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
