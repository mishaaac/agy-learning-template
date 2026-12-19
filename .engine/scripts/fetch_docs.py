"""Official documentation fetcher with `ctx7` CLI and SQLite `docs_cache` (ADR-042).

Enforces command/Tier policy (`next-lesson`/`expand` mandatory; `create-practice`
Tiers 0-2 -> `reuse_chalkboard`; Tiers 3+ -> version-sensitive APIs), resolves
`profile.context7_library_id` once, truncates output to `--max-lines`, and caches
entries by SHA-256 in `docs_cache` with a 30-day TTL. Cache hits and policy skips
use `readonly=True` (zero WAL/SHM sidecars). Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import fsrs_engine  # noqa: E402

DEFAULT_MAX_LINES: int = 100
DEFAULT_TTL_DAYS: int = 30

_LIBRARY_ID_RE = re.compile(r"(/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)")

RunnerFn = Callable[[list[str]], tuple[int, str, str]]


def _checkpoint_and_close(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _default_runner(cmd: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def detect_ctx7_runner() -> tuple[str, list[str] | None]:
    """Detect `ctx7` direct binary or `npx` fallback cross-platform."""
    ctx7_bin = shutil.which("ctx7")
    if ctx7_bin:
        return "direct", [ctx7_bin]
    node_bin = shutil.which("node")
    npx_bin = shutil.which("npx")
    if node_bin and npx_bin:
        return "npx", [npx_bin, "--yes", "@upstash/context7-cli"]
    return "unavailable", None


def evaluate_docs_policy(
    command: str | None,
    tier: int | None,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Evaluate ADR-042 command/Tier documentation lookup policy."""
    clean_cmd = (command or "").strip().lstrip("/").lower()
    if clean_cmd in ("next-lesson", "expand"):
        return {
            "policy": "mandatory",
            "should_fetch": True,
            "reason": f"Command '{clean_cmd}' requires official docs check (ADR-042).",
        }
    if clean_cmd == "create-practice":
        if tier is not None and tier <= 2 and not force_refresh:
            return {
                "policy": "reuse_chalkboard",
                "should_fetch": False,
                "reason": (
                    f"Tier {tier} practice reuses the lesson chalkboard without new docs lookup "
                    "(pass --force-refresh to override)."
                ),
            }
        return {
            "policy": "version_sensitive_only",
            "should_fetch": True,
            "reason": "Tier 3+ practice queries official docs for version-sensitive APIs.",
        }
    return {
        "policy": "standard",
        "should_fetch": True,
        "reason": "Standard docs lookup with SQLite cache.",
    }


def compute_cache_key(library_id: str, query: str) -> str:
    """Compute deterministic SHA-256 cache key for `(library_id, query)`."""
    normalized = f"{library_id.strip().lower()}|{query.strip().lower()}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def truncate_useful_lines(raw_text: str, max_lines: int = DEFAULT_MAX_LINES) -> tuple[str, int, int, bool]:
    """Normalize line endings and truncate documentation output to `max_lines` useful lines."""
    if max_lines <= 0:
        raise ValueError(f"max_lines must be > 0, got {max_lines!r}.")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = [line.rstrip() for line in normalized.split("\n")]

    # Collapse redundant consecutive blank lines and trim outer empties.
    useful: list[str] = []
    prev_blank = True
    for line in raw_lines:
        is_blank = not line.strip()
        if is_blank:
            if not prev_blank:
                useful.append("")
            prev_blank = True
        else:
            useful.append(line)
            prev_blank = False
    while useful and not useful[-1].strip():
        useful.pop()

    original_count = len(useful)
    truncated = original_count > max_lines
    kept = useful[:max_lines]
    content = "\n".join(kept) + ("\n" if kept else "")
    return content, len(kept), original_count, truncated


def _resolve_library_via_ctx7(
    base_cmd: list[str],
    search_term: str,
    runner: RunnerFn,
) -> str | None:
    """Attempt one-time Context7 library ID resolution via ctx7 CLI."""
    candidates = [
        [*base_cmd, "library", search_term],
        [*base_cmd, "search", search_term],
    ]
    for cmd in candidates:
        rc, out, _ = runner(cmd)
        if rc == 0 and out:
            match = _LIBRARY_ID_RE.search(out)
            if match:
                return match.group(1)
    return None


def _run_ctx7_docs(
    runner_mode: str,
    base_cmd: list[str],
    library_id: str,
    query: str,
    runner: RunnerFn,
) -> tuple[int, str, str]:
    rc, out, err = runner([*base_cmd, "docs", library_id, query])
    if rc != 0 and runner_mode == "npx" and "@upstash/context7-cli" in base_cmd:
        fallback_cmd = [base_cmd[0], "ctx7", "docs", library_id, query]
        rc2, out2, err2 = runner(fallback_cmd)
        if rc2 == 0:
            return rc2, out2, err2
    return rc, out, err


def fetch_docs(
    db_path: Path | str = db.DEFAULT_DB_PATH,
    *,
    query: str,
    library: str | None = None,
    command: str | None = None,
    tier: int | None = None,
    max_lines: int = DEFAULT_MAX_LINES,
    ttl_days: int = DEFAULT_TTL_DAYS,
    force_refresh: bool = False,
    offline: bool = False,
    now: datetime | str | None = None,
    runner: RunnerFn | None = None,
) -> dict[str, Any]:
    """Fetch official docs via SQLite `docs_cache` or `ctx7` CLI under ADR-042 policy."""
    if not query or not query.strip():
        raise ValueError("--query must be a non-empty string.")
    if ttl_days <= 0:
        raise ValueError(f"--ttl-days must be > 0, got {ttl_days!r}.")
    if max_lines <= 0:
        raise ValueError(f"--max-lines must be > 0, got {max_lines!r}.")

    started = time.perf_counter()
    clean_query = query.strip()
    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    now_iso = fsrs_engine.format_iso_utc(now_dt)

    policy_info = evaluate_docs_policy(command, tier, force_refresh=force_refresh)
    if not policy_info["should_fetch"]:
        return {
            "ok": True,
            "policy": policy_info["policy"],
            "reason": policy_info["reason"],
            "source": "policy_skip",
            "cache_hit": False,
            "library_id": library,
            "query": clean_query,
            "line_count": 0,
            "truncated": False,
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "content": "",
        }

    path = Path(db_path)
    profile_library_id: str | None = None
    profile_language: str | None = None
    cached_row: dict[str, Any] | None = None

    # 1. Read-only lookup of profile library ID and docs_cache (0 sidecars)
    with closing(db.connect(path, readonly=True)) as conn:
        prof_row = conn.execute(
            "SELECT language, context7_library_id FROM profile WHERE id = 1"
        ).fetchone()
        if prof_row is not None:
            profile_language = prof_row["language"]
            profile_library_id = prof_row["context7_library_id"]

        resolved_library = (library.strip() if library and library.strip() else None) or (
            str(profile_library_id).strip() if profile_library_id else None
        )

        cache_key: str | None = None
        if resolved_library:
            cache_key = compute_cache_key(resolved_library, clean_query)
            row = conn.execute(
                "SELECT * FROM docs_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
            if row is not None:
                cached_row = dict(row)

    # 2. Serve valid SQLite cache hit directly in read-only mode (0 ms / offline safe)
    if cached_row is not None and not force_refresh:
        expires_dt = fsrs_engine.parse_iso_utc(str(cached_row["expires_at"]))
        if expires_dt > now_dt:
            content, kept_lines, orig_lines, was_trunc = truncate_useful_lines(
                str(cached_row["content"]), max_lines=max_lines
            )
            return {
                "ok": True,
                "policy": policy_info["policy"],
                "source": "cache",
                "cache_hit": True,
                "cache_key": str(cached_row["cache_key"]),
                "library_id": str(cached_row["library_id"]),
                "query": clean_query,
                "line_count": kept_lines,
                "original_line_count": orig_lines,
                "truncated": was_trunc,
                "fetched_at": str(cached_row["fetched_at"]),
                "expires_at": str(cached_row["expires_at"]),
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
                "content": content,
            }

    if offline:
        return {
            "ok": False,
            "policy": policy_info["policy"],
            "source": "offline",
            "cache_hit": False,
            "library_id": resolved_library,
            "query": clean_query,
            "error": (
                "Cache miss or expired TTL in --offline mode."
                if cached_row is not None
                else "No cached documentation entry found in --offline mode."
            ),
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "content": "",
        }

    # 3. Execute ctx7 CLI (or injected test runner)
    if runner is not None:
        runner_mode = "injected"
        base_cmd = ["ctx7"]
        exec_runner = runner
    else:
        runner_mode, base_cmd = detect_ctx7_runner()
        if base_cmd is None:
            return {
                "ok": False,
                "policy": policy_info["policy"],
                "source": "unavailable",
                "cache_hit": False,
                "library_id": resolved_library,
                "query": clean_query,
                "error": "Neither 'ctx7' nor 'node'+'npx' were found in PATH.",
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
                "content": "",
            }
        exec_runner = _default_runner

    should_persist_profile_lib = False
    if not resolved_library:
        search_hint = profile_language or clean_query.split()[0]
        resolved_library = _resolve_library_via_ctx7(base_cmd, search_hint, exec_runner)
        if not resolved_library:
            return {
                "ok": False,
                "policy": policy_info["policy"],
                "source": runner_mode,
                "cache_hit": False,
                "library_id": None,
                "query": clean_query,
                "error": f"Unable to resolve Context7 library ID for '{search_hint}'. Pass --library explicitly.",
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
                "content": "",
            }
        should_persist_profile_lib = True
    elif not profile_library_id and resolved_library.startswith("/"):
        should_persist_profile_lib = True

    rc, stdout_text, stderr_text = _run_ctx7_docs(
        runner_mode, base_cmd, resolved_library, clean_query, exec_runner
    )
    if rc != 0:
        return {
            "ok": False,
            "policy": policy_info["policy"],
            "source": runner_mode,
            "cache_hit": False,
            "library_id": resolved_library,
            "query": clean_query,
            "error": f"ctx7 CLI failed (exit={rc}): {stderr_text.strip() or stdout_text.strip()}",
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "content": "",
        }

    content, kept_lines, orig_lines, was_trunc = truncate_useful_lines(
        stdout_text, max_lines=max_lines
    )
    cache_key = compute_cache_key(resolved_library, clean_query)
    expires_iso = fsrs_engine.format_iso_utc(now_dt + timedelta(days=ttl_days))

    # 4. Persist atomically to docs_cache (and profile.context7_library_id once if missing)
    conn = db.connect(path, readonly=False)
    try:
        with db.transaction(conn):
            conn.execute(
                """
                INSERT INTO docs_cache (
                    cache_key, library_id, query, content,
                    line_count, fetched_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    library_id = excluded.library_id,
                    query = excluded.query,
                    content = excluded.content,
                    line_count = excluded.line_count,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at
                """,
                (
                    cache_key,
                    resolved_library,
                    clean_query,
                    content,
                    kept_lines,
                    now_iso,
                    expires_iso,
                ),
            )
            if should_persist_profile_lib:
                conn.execute(
                    """
                    UPDATE profile
                    SET context7_library_id = ?, updated_at = ?
                    WHERE id = 1 AND (context7_library_id IS NULL OR trim(context7_library_id) = '')
                    """,
                    (resolved_library, now_iso),
                )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "policy": policy_info["policy"],
        "source": runner_mode,
        "cache_hit": False,
        "cache_key": cache_key,
        "library_id": resolved_library,
        "profile_library_persisted": should_persist_profile_lib,
        "query": clean_query,
        "line_count": kept_lines,
        "original_line_count": orig_lines,
        "truncated": was_trunc,
        "fetched_at": now_iso,
        "expires_at": expires_iso,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
        "content": content,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for fetch_docs.py."""
    parser = argparse.ArgumentParser(
        prog="fetch_docs.py",
        description="Official docs fetcher via ctx7 CLI with SQLite docs_cache (ADR-042).",
    )
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH, help="SQLite DB path.")
    parser.add_argument("--now", default=None, help="Override UTC timestamp (ISO-8601).")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--library", default=None, help="Context7 library ID (e.g. /python/cpython).")
    parser.add_argument("--query", required=True, help="Documentation topic/API query.")
    parser.add_argument("--command", default=None, help="Calling skill command (next-lesson, create-practice, expand).")
    parser.add_argument("--tier", type=int, default=None, help="Active syllabus tier (0..8).")
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES, help="Max useful output lines.")
    parser.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS, help="Cache TTL in days (default: 30).")
    parser.add_argument("--force-refresh", action="store_true", help="Bypass cache and reuse_chalkboard policy.")
    parser.add_argument("--offline", action="store_true", help="Serve only from SQLite docs_cache without calling ctx7.")
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for fetch_docs.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        result = fetch_docs(
            args.db,
            query=args.query,
            library=args.library,
            command=args.command,
            tier=args.tier,
            max_lines=args.max_lines,
            ttl_days=args.ttl_days,
            force_refresh=args.force_refresh,
            offline=args.offline,
            now=args.now,
        )
    except (ValueError, FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        err = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if args.json:
            sys.stderr.write(json.dumps(err, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        if result["ok"]:
            sys.stdout.write(
                f"Docs [{result['source']} | policy={result['policy']} | "
                f"lines={result['line_count']}]:\n{result['content']}"
            )
        else:
            sys.stderr.write(f"Docs fetch failed: {result.get('error', 'unknown error')}\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
