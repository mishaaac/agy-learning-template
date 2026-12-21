"""SQLite + FTS5 state access layer and CLI for agy learning v2.0.0.

All database mutations for `.engine/state/engine.db` go through this module or
other deterministic CLI scripts importing it. Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

SCHEMA_VERSION = "2.0.0"

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / ".engine" / "state" / "engine.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema_v2.sql"

RELATIONAL_TABLES: tuple[str, ...] = (
    "meta",
    "profile",
    "books",
    "chapters",
    "concepts",
    "subconcepts",
    "syllabus_tiers",
    "syllabus_topics",
    "topic_prerequisites",
    "expansions",
    "progress",
    "practice_missions",
    "fsrs_cards",
    "fsrs_review_history",
    "debts",
    "bestiary",
    "glossary",
    "boss_fights",
    "pause_state",
    "docs_cache",
    "session_metrics",
)

FTS_TABLES: tuple[str, ...] = ("concepts_fts",)

LOGICAL_TABLES: tuple[str, ...] = RELATIONAL_TABLES + FTS_TABLES

FTS_SHADOW_SUFFIXES: tuple[str, ...] = (
    "_data",
    "_idx",
    "_content",
    "_docsize",
    "_config",
)

VALID_EXPERIENCE_LEVELS: tuple[str, ...] = ("absolute_beginner", "dev_new_language")
VALID_PACES: tuple[str, ...] = ("light", "steady", "intensive")
VALID_QUOTA_MODES: tuple[str, ...] = ("eco", "turbo")
VALID_DEPTHS: tuple[str, ...] = ("full", "teaser", "overview")
VALID_TOPIC_STATUSES: tuple[str, ...] = (
    "locked",
    "ready",
    "in_progress",
    "provisional",
    "consolidated",
    "decaying",
    "deferred_teaser",
)
VALID_EXPANSION_STATUSES: tuple[str, ...] = (
    "locked",
    "ready",
    "in_progress",
    "completed",
)
VALID_EMRN_GRADES: tuple[str, ...] = ("E", "M", "R", "N")
VALID_ROUTES: tuple[str, ...] = ("advance", "spiral", "surgical_review", "rescue")
VALID_FSRS_STATES: tuple[str, ...] = ("new", "learning", "review", "relearning")
VALID_DEBT_STATUSES: tuple[str, ...] = ("open", "resolved")
VALID_BESTIARY_STATUSES: tuple[str, ...] = ("active", "contained", "defeated")
VALID_BOSS_STATUSES: tuple[str, ...] = (
    "locked",
    "ready",
    "in_progress",
    "passed",
    "failed",
)
VALID_MISSION_STATUSES: tuple[str, ...] = (
    "pending",
    "in_progress",
    "submitted",
    "passed",
    "failed",
    "completed",
)
VALID_MISSION_TYPES: tuple[str, ...] = (
    "standard",
    "trace",
    "guided",
    "blackbox",
    "debug",
    "combo",
    "audit_ai",
    "boss",
    "dlc",
    "warmup",
)
DEFAULT_MASTERY_GATE: float = 0.90
_GATE_PASSED_STATUSES: frozenset[str] = frozenset({"provisional", "consolidated"})
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")

_CURRICULUM_TOP_KEYS: frozenset[str] = frozenset(
    {
        "books",
        "chapters",
        "concepts",
        "subconcepts",
        "syllabus_tiers",
        "syllabus_topics",
        "topic_prerequisites",
        "expansions",
        "meta",
    }
)

_CURRICULUM_META_KEYS: frozenset[str] = frozenset(
    {"syllabus_ordered", "last_ordered_at"}
)

_PROFILE_INPUT_KEYS: frozenset[str] = frozenset(
    {
        "student_name",
        "language",
        "language_version",
        "goal",
        "context7_library_id",
        "experience_level",
        "pace",
        "quota_mode",
        "initialized",
        "environment_json",
        "rpg_profile_json",
        "rpg_json",
    }
)

_TABLE_ORDER_BY: dict[str, str] = {
    "meta": "id ASC",
    "profile": "id ASC",
    "books": "id ASC",
    "chapters": "book_id ASC, relative_path ASC, id ASC",
    "concepts": "id ASC",
    "subconcepts": "concept_id ASC, sort_order ASC, id ASC",
    "syllabus_tiers": "tier ASC",
    "syllabus_topics": "tier ASC, order_index ASC, id ASC",
    "topic_prerequisites": "topic_id ASC, prerequisite_id ASC",
    "expansions": "parent_topic_id ASC, version ASC, id ASC",
    "progress": "topic_id ASC",
    "practice_missions": "topic_id ASC, id ASC",
    "fsrs_cards": "topic_id ASC",
    "fsrs_review_history": "id ASC",
    "debts": "id ASC",
    "bestiary": "bug_id ASC",
    "glossary": "term ASC",
    "boss_fights": "tier ASC, id ASC",
    "pause_state": "id ASC",
    "docs_cache": "cache_key ASC",
    "session_metrics": "id ASC",
    "concepts_fts": "concept_id ASC",
}

_FTS_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_SAVEPOINT_COUNTER = itertools.count(1)


class _DryRunRollback(Exception):
    """Internal sentinel used to roll back a validated dry-run transaction."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format without microseconds."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_iso_utc(value: str, *, field_name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid ISO-8601 {field_name}: {value!r}")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 {field_name} '{value}': {exc}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    """Format a datetime as UTC ISO-8601 without microseconds (`...Z`)."""
    utc_dt = (
        dt.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )
    return utc_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_now(now: datetime | str | None = None) -> tuple[datetime, str]:
    """Resolve an optional `--now` override or current UTC time."""
    if now is None:
        dt = datetime.now(timezone.utc).replace(microsecond=0)
    elif isinstance(now, datetime):
        dt = (
            now.replace(tzinfo=timezone.utc)
            if now.tzinfo is None
            else now.astimezone(timezone.utc)
        ).replace(microsecond=0)
    else:
        dt = parse_iso_utc(now, field_name="now").replace(microsecond=0)
    return dt, format_iso_utc(dt)


def parse_iso_date(value: str, *, field_name: str = "date") -> date:
    """Parse a strict YYYY-MM-DD calendar date (or leading date of an ISO timestamp)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid ISO date for '{field_name}': {value!r}")
    text = value.strip()
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                f"Invalid ISO date for '{field_name}' ('{value}'): {exc}"
            ) from exc
    dt = parse_iso_utc(text, field_name=field_name)
    return dt.date()


def _require_float(
    value: Any,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{field_name}' must be a number.")
    num = float(value)
    if min_value is not None and num < min_value:
        raise ValueError(f"Field '{field_name}' must be >= {min_value}, got {num}.")
    if max_value is not None and num > max_value:
        raise ValueError(f"Field '{field_name}' must be <= {max_value}, got {num}.")
    return num


def _normalize_json_object(
    value: Any,
    *,
    field_name: str = "metadata_json",
) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON string for '{field_name}': {exc}") from exc
    else:
        parsed = value
    if not isinstance(parsed, dict):
        raise ValueError(
            f"Field '{field_name}' must be a JSON object, got {type(parsed).__name__}."
        )
    return dict(parsed)


def _slugify(text: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", text.strip().lower()).strip("-")
    return cleaned or "item"


def _is_clear_sentinel(value: str | None) -> bool:
    return isinstance(value, str) and value.strip().lower() in ("none", "null")


def _checkpoint_and_close(conn: sqlite3.Connection) -> None:
    """Truncate WAL journal and close a writable SQLite connection cleanly."""
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def parse_bool(value: Any, *, field_name: str = "value") -> bool:
    """Parse a strict boolean value from bool, 0/1 int, or boolean string."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes"):
            return True
        if normalized in ("false", "0", "no"):
            return False
    raise ValueError(f"Invalid boolean value for '{field_name}': {value!r}")


def normalize_json_text(
    value: Any,
    *,
    default: str = "{}",
    field_name: str = "json",
) -> str:
    """Validate and serialize a JSON string or Python object deterministically."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON string for '{field_name}': {exc}") from exc
        return json.dumps(parsed, ensure_ascii=False, sort_keys=True)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except TypeError as exc:
        raise ValueError(f"Value for '{field_name}' is not JSON-serializable: {exc}") from exc


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Field '{field_name}' must be a non-empty string.")
    return value.strip()


def _optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Field '{field_name}' must be a string or null.")
    return value


def _require_int(
    value: Any,
    field_name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Field '{field_name}' must be an integer.")
    if min_value is not None and value < min_value:
        raise ValueError(f"Field '{field_name}' must be >= {min_value}, got {value}.")
    if max_value is not None and value > max_value:
        raise ValueError(f"Field '{field_name}' must be <= {max_value}, got {value}.")
    return value


def _validate_enum(
    value: str | None,
    allowed: tuple[str, ...],
    field_name: str,
    *,
    nullable: bool = False,
) -> str | None:
    if value is None:
        if nullable:
            return None
        raise ValueError(f"Field '{field_name}' cannot be null; expected one of {allowed}.")
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(
            f"Invalid value for '{field_name}': {value!r}; expected one of {allowed}."
        )
    return value


def atomic_write_text(path: Path | str, content: str) -> Path:
    """Atomically write UTF-8 LF text via a temp file in the same directory."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(normalized_content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def sidecar_paths(db_path: Path | str) -> tuple[Path, Path]:
    """Return the expected SQLite WAL and SHM sidecar paths for a database."""
    base = str(Path(db_path))
    return Path(f"{base}-wal"), Path(f"{base}-shm")


def get_sidecars(db_path: Path | str) -> list[Path]:
    """Return any existing WAL/SHM sidecar files for a database."""
    return [sidecar for sidecar in sidecar_paths(db_path) if sidecar.exists()]


def _sqlite_readonly_uri(db_path: Path) -> str:
    """Build a platform-safe SQLite read-only URI for an existing database.

    When no WAL/SHM sidecars are present on disk, appends `immutable=1` so
    opening a WAL-mode database read-only never creates lingering `-wal`/`-shm`
    files. When sidecars exist (an active writer has WAL frames), uses plain
    `?mode=ro` so live WAL state remains visible.
    """
    resolved = db_path.resolve()
    wal_path, shm_path = sidecar_paths(resolved)
    if not wal_path.exists() and not shm_path.exists():
        return f"{resolved.as_uri()}?mode=ro&immutable=1"
    return f"{resolved.as_uri()}?mode=ro"


def connect(
    db_path: Path | str = DEFAULT_DB_PATH,
    readonly: bool = False,
) -> sqlite3.Connection:
    """Open a configured SQLite connection with foreign keys and busy timeout.

    In write mode, enables WAL journal mode. In read-only mode, verifies that
    the file already exists (raising FileNotFoundError without creating an empty
    file) and opens via `?mode=ro` without creating WAL/SHM sidecars.
    """
    path = Path(db_path)
    if readonly:
        if not path.is_file():
            raise FileNotFoundError(f"Database file not found: {path}")
        conn = sqlite3.connect(
            _sqlite_readonly_uri(path),
            uri=True,
            isolation_level=None,
        )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), isolation_level=None)

    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if readonly:
            conn.execute("PRAGMA query_only = ON")
        else:
            conn.execute("PRAGMA journal_mode = WAL")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Provide an ACID transaction using BEGIN IMMEDIATE or nested SAVEPOINT."""
    if conn.in_transaction:
        savepoint_name = f"sp_{next(_SAVEPOINT_COUNTER)}"
        conn.execute(f"SAVEPOINT {savepoint_name}")
        try:
            yield conn
            conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
        except BaseException:
            if conn.in_transaction:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def list_logical_tables(conn: sqlite3.Connection) -> list[str]:
    """Return logical tables in the database, excluding internal and FTS shadow tables."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name ASC"
    ).fetchall()
    shadow_names = {
        f"{fts_table}{suffix}"
        for fts_table in FTS_TABLES
        for suffix in FTS_SHADOW_SUFFIXES
    }
    tables: list[str] = []
    for row in rows:
        name = str(row["name"])
        if name.startswith("sqlite_") or name in shadow_names:
            continue
        tables.append(name)
    return tables


def rebuild_fts(conn: sqlite3.Connection) -> int:
    """Rebuild concepts_fts deterministically from concepts and subconcepts."""
    with transaction(conn):
        conn.execute("DELETE FROM concepts_fts")
        subconcept_rows = conn.execute(
            """
            SELECT concept_id, title, description
            FROM subconcepts
            ORDER BY concept_id ASC, sort_order ASC, id ASC
            """
        ).fetchall()

        subconcepts_by_concept: dict[str, list[str]] = {}
        for row in subconcept_rows:
            cid = str(row["concept_id"])
            parts = [str(row["title"] or "").strip(), str(row["description"] or "").strip()]
            joined = " ".join(part for part in parts if part)
            if joined:
                subconcepts_by_concept.setdefault(cid, []).append(joined)

        concept_rows = conn.execute(
            """
            SELECT id, slug, title, description
            FROM concepts
            ORDER BY id ASC
            """
        ).fetchall()

        to_insert: list[tuple[str, str, str, str, str]] = []
        for row in concept_rows:
            cid = str(row["id"])
            sub_text = "\n".join(subconcepts_by_concept.get(cid, []))
            to_insert.append(
                (
                    cid,
                    str(row["slug"]),
                    str(row["title"]),
                    str(row["description"] or ""),
                    sub_text,
                )
            )

        if to_insert:
            conn.executemany(
                """
                INSERT INTO concepts_fts (
                    concept_id, slug, title, description, subconcepts_text
                ) VALUES (?, ?, ?, ?, ?)
                """,
                to_insert,
            )
    return len(to_insert)


def _sanitize_fts_tokens(query: str) -> list[str]:
    """Extract unicode61-safe tokens from a user query, preserving unique order."""
    if not isinstance(query, str) or not query.strip():
        return []
    raw_tokens = _FTS_TOKEN_RE.findall(query)
    seen: set[str] = set()
    tokens: list[str] = []
    for token in raw_tokens:
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            tokens.append(token)
    return tokens


def search_concepts_fts(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Search concepts_fts safely using sanitized tokens with AND -> OR fallback."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []

    tokens = _sanitize_fts_tokens(query)
    if not tokens:
        return []

    quoted_tokens = [f'"{tok}"' for tok in tokens]
    sql = """
        SELECT
            c.id AS concept_id,
            c.slug,
            c.title,
            c.description,
            c.depth,
            c.status,
            c.source_book_id,
            bm25(concepts_fts) AS bm25_score
        FROM concepts_fts
        JOIN concepts AS c ON c.id = concepts_fts.concept_id
        WHERE concepts_fts MATCH ?
        ORDER BY bm25(concepts_fts) ASC, c.id ASC
        LIMIT ?
    """

    match_mode = "and"
    and_expr = " AND ".join(quoted_tokens)
    rows = conn.execute(sql, (and_expr, limit)).fetchall()

    if not rows and len(quoted_tokens) > 1:
        match_mode = "or"
        or_expr = " OR ".join(quoted_tokens)
        rows = conn.execute(sql, (or_expr, limit)).fetchall()

    return [
        {
            "concept_id": str(row["concept_id"]),
            "slug": str(row["slug"]),
            "title": str(row["title"]),
            "description": str(row["description"]),
            "depth": str(row["depth"]),
            "status": str(row["status"]),
            "source_book_id": row["source_book_id"],
            "bm25": float(row["bm25_score"]),
            "match_mode": match_mode,
        }
        for row in rows
    ]


def _check_foreign_keys(conn: sqlite3.Connection) -> None:
    """Verify all immediate and deferred foreign key constraints in-transaction."""
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if not violations:
        return
    details = [
        f"table={row[0]} rowid={row[1]} parent={row[2]} fkid={row[3]}"
        for row in violations
    ]
    raise sqlite3.IntegrityError(
        "Foreign key constraint violation(s): " + "; ".join(details)
    )


def init_db(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize a virgin SQLite database from schema_v2.sql with zero sidecars."""
    target = Path(db_path)
    if target.exists() and not force:
        raise FileExistsError(
            f"Database already exists at '{target}'. Pass --force to overwrite."
        )

    if not SCHEMA_PATH.is_file():
        raise FileNotFoundError(f"Schema file not found: {SCHEMA_PATH}")

    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")

    if force:
        for candidate in (target, *sidecar_paths(target)):
            if candidate.exists():
                candidate.unlink()

    now = utc_now_iso()
    logical_tables: list[str] = []

    with closing(connect(target, readonly=False)) as conn:
        conn.executescript(schema_sql)
        conn.execute("PRAGMA foreign_keys = ON")

        with transaction(conn):
            conn.execute(
                """
                INSERT INTO meta (
                    id, schema_version, syllabus_ordered, last_ordered_at,
                    current_topic_id, allowed_concepts_json,
                    forbidden_concepts_json, recommended_next_json,
                    last_study_date, created_at, updated_at
                ) VALUES (1, ?, 0, NULL, NULL, '[]', '[]', '{}', NULL, ?, ?)
                """,
                (SCHEMA_VERSION, now, now),
            )
            conn.execute(
                """
                INSERT INTO profile (
                    id, initialized, student_name, language, language_version,
                    goal, context7_library_id, experience_level, pace,
                    quota_mode, environment_json, rpg_profile_json,
                    created_at, updated_at
                ) VALUES (1, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'eco', '{}', '{}', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO pause_state (
                    id, is_paused, paused_at, resumed_at, reason,
                    reintegration_active, reintegration_day,
                    reintegration_started_at, updated_at
                ) VALUES (1, 0, NULL, NULL, NULL, 0, NULL, NULL, ?)
                """,
                (now,),
            )

        logical_tables = list_logical_tables(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    remaining_sidecars = get_sidecars(target)
    if remaining_sidecars:
        raise RuntimeError(
            "Unexpected SQLite sidecars remained after init checkpoint/close: "
            + ", ".join(str(p) for p in remaining_sidecars)
        )

    return {
        "ok": True,
        "command": "init",
        "db_path": str(target),
        "schema_version": SCHEMA_VERSION,
        "table_count": len(logical_tables),
        "tables": logical_tables,
        "singletons_seeded": ["meta", "profile", "pause_state"],
        "sidecars_present": False,
    }


def export_snapshot(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Read all logical tables deterministically from a read-only connection."""
    with closing(connect(db_path, readonly=True)) as conn:
        tables_data: dict[str, list[dict[str, Any]]] = {}
        table_counts: dict[str, int] = {}

        for table_name in LOGICAL_TABLES:
            order_by = _TABLE_ORDER_BY[table_name]
            if table_name == "concepts_fts":
                rows = conn.execute(
                    f"""
                    SELECT concept_id, slug, title, description, subconcepts_text
                    FROM concepts_fts
                    ORDER BY {order_by}
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM {table_name} ORDER BY {order_by}"
                ).fetchall()
            records = [dict(row) for row in rows]
            tables_data[table_name] = records
            table_counts[table_name] = len(records)

        schema_version = SCHEMA_VERSION
        if tables_data["meta"]:
            schema_version = str(tables_data["meta"][0].get("schema_version", SCHEMA_VERSION))

    return {
        "schema_version": schema_version,
        "table_count": len(LOGICAL_TABLES),
        "table_counts": table_counts,
        "tables": tables_data,
    }


def _md_escape(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("|", "\\|").replace("\n", "<br>")


def render_snapshot_markdown(snapshot: dict[str, Any]) -> str:
    """Render a deterministic human-readable Markdown summary of a DB snapshot."""
    tables = snapshot.get("tables", {})
    table_counts = snapshot.get("table_counts", {})
    meta_rows = tables.get("meta", [])
    profile_rows = tables.get("profile", [])
    pause_rows = tables.get("pause_state", [])

    meta = meta_rows[0] if meta_rows else {}
    profile = profile_rows[0] if profile_rows else {}
    pause = pause_rows[0] if pause_rows else {}

    lines: list[str] = [
        "# Engine Database Snapshot",
        "",
        "## Overview",
        "",
        f"- **Schema Version:** `{snapshot.get('schema_version', SCHEMA_VERSION)}`",
        f"- **Logical Tables:** `{snapshot.get('table_count', len(LOGICAL_TABLES))}`",
        f"- **Profile Initialized:** `{bool(profile.get('initialized', 0))}`",
        f"- **Student Name:** `{profile.get('student_name') or ''}`",
        f"- **Language:** `{profile.get('language') or ''}`",
        f"- **Quota Mode:** `{profile.get('quota_mode') or 'eco'}`",
        f"- **Syllabus Ordered:** `{bool(meta.get('syllabus_ordered', 0))}`",
        f"- **Current Topic ID:** `{meta.get('current_topic_id') or ''}`",
        f"- **Paused:** `{bool(pause.get('is_paused', 0))}`",
        "",
        "## Table Row Counts",
        "",
        "| Table | Rows |",
        "| :--- | ---: |",
    ]

    for table_name in LOGICAL_TABLES:
        lines.append(f"| `{table_name}` | {table_counts.get(table_name, 0)} |")

    lines.append("")

    for table_name in LOGICAL_TABLES:
        rows = tables.get(table_name, [])
        if not rows:
            continue
        columns = list(rows[0].keys())
        lines.append(f"## Table: `{table_name}` ({len(rows)})")
        lines.append("")
        lines.append("| " + " | ".join(columns) + " |")
        lines.append("| " + " | ".join(":---" for _ in columns) + " |")
        for row in rows:
            cells = [_md_escape(row.get(col)) for col in columns]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    return "\n".join(lines).rstrip("\n") + "\n"


def _expect_dict_list(payload: dict[str, Any], key: str) -> list[dict[str, Any]] | None:
    if key not in payload:
        return None
    raw = payload[key]
    if not isinstance(raw, list):
        raise ValueError(f"Staging key '{key}' must be a JSON array.")
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Staging key '{key}[{idx}]' must be a JSON object.")
    return raw


def upsert_curriculum(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    replace_syllabus: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically upsert curriculum staging entities and rebuild concepts_fts.

    Uses INSERT ... ON CONFLICT(...) DO UPDATE (never INSERT OR REPLACE) so
    existing student rows in `progress` and `fsrs_cards` are preserved on
    re-upsert of retained topics.
    """
    if not isinstance(payload, dict):
        raise ValueError("Curriculum staging payload must be a JSON object.")

    unknown_keys = sorted(set(payload.keys()) - _CURRICULUM_TOP_KEYS)
    if unknown_keys:
        raise ValueError(
            "Unknown top-level key(s) in curriculum payload: " + ", ".join(unknown_keys)
        )

    books = _expect_dict_list(payload, "books")
    chapters = _expect_dict_list(payload, "chapters")
    concepts = _expect_dict_list(payload, "concepts")
    subconcepts = _expect_dict_list(payload, "subconcepts")
    syllabus_tiers = _expect_dict_list(payload, "syllabus_tiers")
    syllabus_topics = _expect_dict_list(payload, "syllabus_topics")
    topic_prerequisites = _expect_dict_list(payload, "topic_prerequisites")
    expansions = _expect_dict_list(payload, "expansions")

    meta_updates = payload.get("meta")
    if "meta" in payload:
        if not isinstance(meta_updates, dict):
            raise ValueError("Staging key 'meta' must be a JSON object.")
        unknown_meta = sorted(set(meta_updates.keys()) - _CURRICULUM_META_KEYS)
        if unknown_meta:
            raise ValueError(
                "Unknown key(s) in staging 'meta': " + ", ".join(unknown_meta)
            )

    now = utc_now_iso()
    counts: dict[str, int] = {
        "books": 0,
        "chapters": 0,
        "concepts": 0,
        "subconcepts": 0,
        "syllabus_tiers": 0,
        "syllabus_topics": 0,
        "expansions": 0,
        "topic_prerequisites": 0,
        "fts_indexed": 0,
    }
    removed: dict[str, int] = {
        "syllabus_topics": 0,
        "expansions": 0,
        "syllabus_tiers": 0,
        "topic_prerequisites": 0,
    }

    try:
        with transaction(conn):
            meta_exists = conn.execute("SELECT 1 FROM meta WHERE id = 1").fetchone()
            if meta_exists is None:
                raise RuntimeError(
                    "Database singleton 'meta' is missing. Run 'db.py init' first."
                )

            if books is not None:
                for idx, item in enumerate(books):
                    book_id = _require_non_empty_str(item.get("id"), f"books[{idx}].id")
                    title = _require_non_empty_str(item.get("title"), f"books[{idx}].title")
                    author = _optional_str(item.get("author"), f"books[{idx}].author")
                    raw_dir = _optional_str(item.get("raw_dir"), f"books[{idx}].raw_dir")
                    formatted_dir = _optional_str(
                        item.get("formatted_dir"), f"books[{idx}].formatted_dir"
                    )
                    has_added_at = "added_at" in item and item["added_at"] is not None
                    added_at = (
                        _require_non_empty_str(item.get("added_at"), f"books[{idx}].added_at")
                        if has_added_at
                        else now
                    )
                    metadata_json = normalize_json_text(
                        item.get("metadata_json"),
                        default="{}",
                        field_name=f"books[{idx}].metadata_json",
                    )
                    conn.execute(
                        """
                        INSERT INTO books (
                            id, title, author, raw_dir, formatted_dir, added_at, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            title = excluded.title,
                            author = excluded.author,
                            raw_dir = excluded.raw_dir,
                            formatted_dir = excluded.formatted_dir,
                            added_at = CASE WHEN ? THEN excluded.added_at ELSE books.added_at END,
                            metadata_json = excluded.metadata_json
                        """,
                        (
                            book_id,
                            title,
                            author,
                            raw_dir,
                            formatted_dir,
                            added_at,
                            metadata_json,
                            1 if has_added_at else 0,
                        ),
                    )
                    counts["books"] += 1

            chapter_id_aliases: dict[str, str] = {}
            remapped_concept_chapters: dict[str, str] = {}

            if chapters is not None:
                for idx, item in enumerate(chapters):
                    raw_chapter_id = _require_non_empty_str(
                        item.get("id"), f"chapters[{idx}].id"
                    )
                    book_id = _require_non_empty_str(
                        item.get("book_id"), f"chapters[{idx}].book_id"
                    )
                    relative_path = _require_non_empty_str(
                        item.get("relative_path"), f"chapters[{idx}].relative_path"
                    )
                    existing_chapter = conn.execute(
                        "SELECT id FROM chapters WHERE book_id = ? AND relative_path = ?",
                        (book_id, relative_path),
                    ).fetchone()
                    chapter_id = (
                        str(existing_chapter["id"])
                        if existing_chapter is not None
                        else raw_chapter_id
                    )
                    if chapter_id != raw_chapter_id:
                        chapter_id_aliases[raw_chapter_id] = chapter_id

                    stem = (
                        _require_non_empty_str(item.get("stem"), f"chapters[{idx}].stem")
                        if "stem" in item and item["stem"] is not None
                        else Path(relative_path).stem
                    )
                    sha256 = _optional_str(item.get("sha256"), f"chapters[{idx}].sha256")
                    has_needs_llm_review = (
                        "needs_llm_review" in item
                        and item["needs_llm_review"] is not None
                    )
                    needs_llm_review = (
                        1
                        if parse_bool(
                            item.get("needs_llm_review", False),
                            field_name=f"chapters[{idx}].needs_llm_review",
                        )
                        else 0
                    )
                    formatted_at = _optional_str(
                        item.get("formatted_at"), f"chapters[{idx}].formatted_at"
                    )
                    has_metadata_json = (
                        "metadata_json" in item and item["metadata_json"] is not None
                    )
                    metadata_json = normalize_json_text(
                        item.get("metadata_json"),
                        default="{}",
                        field_name=f"chapters[{idx}].metadata_json",
                    )
                    conn.execute(
                        """
                        INSERT INTO chapters (
                            id, book_id, relative_path, stem, sha256,
                            needs_llm_review, formatted_at, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            book_id = excluded.book_id,
                            relative_path = excluded.relative_path,
                            stem = COALESCE(excluded.stem, chapters.stem),
                            sha256 = COALESCE(excluded.sha256, chapters.sha256),
                            needs_llm_review = CASE
                                WHEN ? = 1 THEN excluded.needs_llm_review
                                ELSE chapters.needs_llm_review
                            END,
                            formatted_at = COALESCE(excluded.formatted_at, chapters.formatted_at),
                            metadata_json = CASE
                                WHEN ? = 1 THEN excluded.metadata_json
                                ELSE chapters.metadata_json
                            END
                        """,
                        (
                            chapter_id,
                            book_id,
                            relative_path,
                            stem,
                            sha256,
                            needs_llm_review,
                            formatted_at,
                            metadata_json,
                            1 if has_needs_llm_review else 0,
                            1 if has_metadata_json else 0,
                        ),
                    )
                    counts["chapters"] += 1

            if concepts is not None:
                for idx, item in enumerate(concepts):
                    concept_id = _require_non_empty_str(
                        item.get("id"), f"concepts[{idx}].id"
                    )
                    slug = _require_non_empty_str(item.get("slug"), f"concepts[{idx}].slug")
                    title = _require_non_empty_str(
                        item.get("title"), f"concepts[{idx}].title"
                    )
                    description = _optional_str(
                        item.get("description", ""), f"concepts[{idx}].description"
                    )
                    if description is None:
                        description = ""
                    depth = _validate_enum(
                        item.get("depth", "full"),
                        VALID_DEPTHS,
                        f"concepts[{idx}].depth",
                    )
                    status = _require_non_empty_str(
                        item.get("status", "active"), f"concepts[{idx}].status"
                    )
                    source_book_id = _optional_str(
                        item.get("source_book_id"), f"concepts[{idx}].source_book_id"
                    )
                    raw_concept_chapter_id = _optional_str(
                        item.get("chapter_id"), f"concepts[{idx}].chapter_id"
                    )
                    resolved_concept_chapter_id = (
                        chapter_id_aliases.get(
                            raw_concept_chapter_id, raw_concept_chapter_id
                        )
                        if raw_concept_chapter_id is not None
                        else None
                    )
                    if (
                        raw_concept_chapter_id is not None
                        and resolved_concept_chapter_id is not None
                        and resolved_concept_chapter_id != raw_concept_chapter_id
                    ):
                        remapped_concept_chapters[concept_id] = (
                            resolved_concept_chapter_id
                        )

                    raw_source_refs = item.get("source_refs_json")
                    if raw_source_refs is None:
                        parsed_refs: Any = []
                    elif isinstance(raw_source_refs, str):
                        parsed_refs = json.loads(
                            normalize_json_text(
                                raw_source_refs,
                                default="[]",
                                field_name=f"concepts[{idx}].source_refs_json",
                            )
                        )
                    elif isinstance(raw_source_refs, list):
                        parsed_refs = list(raw_source_refs)
                    else:
                        parsed_refs = raw_source_refs

                    if isinstance(parsed_refs, list):
                        remapped_refs: list[Any] = []
                        for ref in parsed_refs:
                            mapped_ref = (
                                chapter_id_aliases[ref]
                                if isinstance(ref, str) and ref in chapter_id_aliases
                                else ref
                            )
                            if mapped_ref not in remapped_refs:
                                remapped_refs.append(mapped_ref)
                        if (
                            resolved_concept_chapter_id is not None
                            and resolved_concept_chapter_id not in remapped_refs
                        ):
                            remapped_refs.append(resolved_concept_chapter_id)
                        source_refs_json = normalize_json_text(
                            remapped_refs,
                            default="[]",
                            field_name=f"concepts[{idx}].source_refs_json",
                        )
                    else:
                        source_refs_json = normalize_json_text(
                            parsed_refs,
                            default="[]",
                            field_name=f"concepts[{idx}].source_refs_json",
                        )
                    context7_notes = _optional_str(
                        item.get("context7_notes"), f"concepts[{idx}].context7_notes"
                    )
                    created_at = (
                        _require_non_empty_str(
                            item.get("created_at"), f"concepts[{idx}].created_at"
                        )
                        if "created_at" in item and item["created_at"] is not None
                        else now
                    )
                    updated_at = (
                        _require_non_empty_str(
                            item.get("updated_at"), f"concepts[{idx}].updated_at"
                        )
                        if "updated_at" in item and item["updated_at"] is not None
                        else now
                    )
                    conn.execute(
                        """
                        INSERT INTO concepts (
                            id, slug, title, description, depth, status,
                            source_book_id, source_refs_json, context7_notes,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            slug = excluded.slug,
                            title = excluded.title,
                            description = excluded.description,
                            depth = excluded.depth,
                            status = excluded.status,
                            source_book_id = excluded.source_book_id,
                            source_refs_json = excluded.source_refs_json,
                            context7_notes = excluded.context7_notes,
                            updated_at = excluded.updated_at
                        """,
                        (
                            concept_id,
                            slug,
                            title,
                            description,
                            depth,
                            status,
                            source_book_id,
                            source_refs_json,
                            context7_notes,
                            created_at,
                            updated_at,
                        ),
                    )
                    counts["concepts"] += 1

            if subconcepts is not None:
                for idx, item in enumerate(subconcepts):
                    sub_id = _require_non_empty_str(
                        item.get("id"), f"subconcepts[{idx}].id"
                    )
                    concept_id = _require_non_empty_str(
                        item.get("concept_id"), f"subconcepts[{idx}].concept_id"
                    )
                    title = _require_non_empty_str(
                        item.get("title"), f"subconcepts[{idx}].title"
                    )
                    description = _optional_str(
                        item.get("description", ""), f"subconcepts[{idx}].description"
                    )
                    if description is None:
                        description = ""
                    source_book_id = _optional_str(
                        item.get("source_book_id"), f"subconcepts[{idx}].source_book_id"
                    )
                    raw_source_ref = _optional_str(
                        item.get("source_ref"), f"subconcepts[{idx}].source_ref"
                    )
                    source_ref = (
                        chapter_id_aliases.get(raw_source_ref, raw_source_ref)
                        if raw_source_ref is not None
                        else None
                    )
                    sort_order = _require_int(
                        item.get("sort_order", 0),
                        f"subconcepts[{idx}].sort_order",
                    )
                    conn.execute(
                        """
                        INSERT INTO subconcepts (
                            id, concept_id, title, description,
                            source_book_id, source_ref, sort_order
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            concept_id = excluded.concept_id,
                            title = excluded.title,
                            description = excluded.description,
                            source_book_id = excluded.source_book_id,
                            source_ref = excluded.source_ref,
                            sort_order = excluded.sort_order
                        """,
                        (
                            sub_id,
                            concept_id,
                            title,
                            description,
                            source_book_id,
                            source_ref,
                            sort_order,
                        ),
                    )
                    counts["subconcepts"] += 1

            staged_tiers: list[int] = []
            if syllabus_tiers is not None:
                for idx, item in enumerate(syllabus_tiers):
                    tier = _require_int(
                        item.get("tier"),
                        f"syllabus_tiers[{idx}].tier",
                        min_value=0,
                        max_value=8,
                    )
                    name = _require_non_empty_str(
                        item.get("name"), f"syllabus_tiers[{idx}].name"
                    )
                    description = _optional_str(
                        item.get("description", ""), f"syllabus_tiers[{idx}].description"
                    )
                    if description is None:
                        description = ""
                    conn.execute(
                        """
                        INSERT INTO syllabus_tiers (tier, name, description)
                        VALUES (?, ?, ?)
                        ON CONFLICT(tier) DO UPDATE SET
                            name = excluded.name,
                            description = excluded.description
                        """,
                        (tier, name, description),
                    )
                    staged_tiers.append(tier)
                    counts["syllabus_tiers"] += 1

            staged_topic_ids: list[str] = []
            if syllabus_topics is not None:
                for idx, item in enumerate(syllabus_topics):
                    topic_id = _require_non_empty_str(
                        item.get("id"), f"syllabus_topics[{idx}].id"
                    )
                    concept_id = _optional_str(
                        item.get("concept_id"), f"syllabus_topics[{idx}].concept_id"
                    )
                    tier = _require_int(
                        item.get("tier"),
                        f"syllabus_topics[{idx}].tier",
                        min_value=0,
                        max_value=8,
                    )
                    order_index = _require_int(
                        item.get("order_index", 0),
                        f"syllabus_topics[{idx}].order_index",
                    )
                    title = _require_non_empty_str(
                        item.get("title"), f"syllabus_topics[{idx}].title"
                    )
                    depth = _validate_enum(
                        item.get("depth", "full"),
                        VALID_DEPTHS,
                        f"syllabus_topics[{idx}].depth",
                    )
                    has_status = "status" in item and item["status"] is not None
                    status = _validate_enum(
                        item.get("status", "locked") if has_status else "locked",
                        VALID_TOPIC_STATUSES,
                        f"syllabus_topics[{idx}].status",
                    )
                    has_quarantined = (
                        "is_quarantined" in item and item["is_quarantined"] is not None
                    )
                    is_quarantined = (
                        1
                        if parse_bool(
                            item.get("is_quarantined", False),
                            field_name=f"syllabus_topics[{idx}].is_quarantined",
                        )
                        else 0
                    )
                    parent_expansion_id = _optional_str(
                        item.get("parent_expansion_id"),
                        f"syllabus_topics[{idx}].parent_expansion_id",
                    )
                    metadata_json = normalize_json_text(
                        item.get("metadata_json"),
                        default="{}",
                        field_name=f"syllabus_topics[{idx}].metadata_json",
                    )
                    created_at = (
                        _require_non_empty_str(
                            item.get("created_at"), f"syllabus_topics[{idx}].created_at"
                        )
                        if "created_at" in item and item["created_at"] is not None
                        else now
                    )
                    updated_at = (
                        _require_non_empty_str(
                            item.get("updated_at"), f"syllabus_topics[{idx}].updated_at"
                        )
                        if "updated_at" in item and item["updated_at"] is not None
                        else now
                    )
                    conn.execute(
                        """
                        INSERT INTO syllabus_topics (
                            id, concept_id, tier, order_index, title, depth,
                            status, is_quarantined, parent_expansion_id,
                            metadata_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            concept_id = excluded.concept_id,
                            tier = excluded.tier,
                            order_index = excluded.order_index,
                            title = excluded.title,
                            depth = excluded.depth,
                            status = CASE WHEN ? THEN excluded.status ELSE syllabus_topics.status END,
                            is_quarantined = CASE
                                WHEN ? THEN excluded.is_quarantined
                                ELSE syllabus_topics.is_quarantined
                            END,
                            parent_expansion_id = excluded.parent_expansion_id,
                            metadata_json = excluded.metadata_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            topic_id,
                            concept_id,
                            tier,
                            order_index,
                            title,
                            depth,
                            status,
                            is_quarantined,
                            parent_expansion_id,
                            metadata_json,
                            created_at,
                            updated_at,
                            1 if has_status else 0,
                            1 if has_quarantined else 0,
                        ),
                    )
                    staged_topic_ids.append(topic_id)
                    counts["syllabus_topics"] += 1

            staged_expansion_ids: list[str] = []
            if expansions is not None:
                for idx, item in enumerate(expansions):
                    exp_id = _require_non_empty_str(
                        item.get("id"), f"expansions[{idx}].id"
                    )
                    parent_topic_id = _require_non_empty_str(
                        item.get("parent_topic_id"),
                        f"expansions[{idx}].parent_topic_id",
                    )
                    version = _require_int(
                        item.get("version", 1),
                        f"expansions[{idx}].version",
                        min_value=1,
                    )
                    title = _require_non_empty_str(
                        item.get("title"), f"expansions[{idx}].title"
                    )
                    source_book_id = _optional_str(
                        item.get("source_book_id"), f"expansions[{idx}].source_book_id"
                    )
                    has_status = "status" in item and item["status"] is not None
                    status = _validate_enum(
                        item.get("status", "locked") if has_status else "locked",
                        VALID_EXPANSION_STATUSES,
                        f"expansions[{idx}].status",
                    )
                    prerequisite_topic_ids_json = normalize_json_text(
                        item.get("prerequisite_topic_ids_json"),
                        default="[]",
                        field_name=f"expansions[{idx}].prerequisite_topic_ids_json",
                    )
                    subconcepts_json = normalize_json_text(
                        item.get("subconcepts_json"),
                        default="[]",
                        field_name=f"expansions[{idx}].subconcepts_json",
                    )
                    created_at = (
                        _require_non_empty_str(
                            item.get("created_at"), f"expansions[{idx}].created_at"
                        )
                        if "created_at" in item and item["created_at"] is not None
                        else now
                    )
                    completed_at = _optional_str(
                        item.get("completed_at"), f"expansions[{idx}].completed_at"
                    )
                    updated_at = (
                        _require_non_empty_str(
                            item.get("updated_at"), f"expansions[{idx}].updated_at"
                        )
                        if "updated_at" in item and item["updated_at"] is not None
                        else now
                    )
                    conn.execute(
                        """
                        INSERT INTO expansions (
                            id, parent_topic_id, version, title, source_book_id,
                            status, prerequisite_topic_ids_json, subconcepts_json,
                            created_at, completed_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            parent_topic_id = excluded.parent_topic_id,
                            version = excluded.version,
                            title = excluded.title,
                            source_book_id = excluded.source_book_id,
                            status = CASE WHEN ? THEN excluded.status ELSE expansions.status END,
                            prerequisite_topic_ids_json = excluded.prerequisite_topic_ids_json,
                            subconcepts_json = excluded.subconcepts_json,
                            completed_at = excluded.completed_at,
                            updated_at = excluded.updated_at
                        """,
                        (
                            exp_id,
                            parent_topic_id,
                            version,
                            title,
                            source_book_id,
                            status,
                            prerequisite_topic_ids_json,
                            subconcepts_json,
                            created_at,
                            completed_at,
                            updated_at,
                            1 if has_status else 0,
                        ),
                    )
                    staged_expansion_ids.append(exp_id)
                    counts["expansions"] += 1

            if replace_syllabus:
                cur = conn.execute("DELETE FROM topic_prerequisites")
                removed["topic_prerequisites"] += cur.rowcount

                if expansions is not None:
                    if staged_expansion_ids:
                        placeholders = ",".join("?" for _ in staged_expansion_ids)
                        cur = conn.execute(
                            f"DELETE FROM expansions WHERE id NOT IN ({placeholders})",
                            staged_expansion_ids,
                        )
                    else:
                        cur = conn.execute("DELETE FROM expansions")
                    removed["expansions"] += cur.rowcount

                if syllabus_topics is not None:
                    if staged_topic_ids:
                        placeholders = ",".join("?" for _ in staged_topic_ids)
                        conn.execute(
                            f"""
                            UPDATE meta
                            SET current_topic_id = NULL
                            WHERE id = 1
                              AND current_topic_id IS NOT NULL
                              AND current_topic_id NOT IN ({placeholders})
                            """,
                            staged_topic_ids,
                        )
                        cur = conn.execute(
                            f"DELETE FROM syllabus_topics WHERE id NOT IN ({placeholders})",
                            staged_topic_ids,
                        )
                    else:
                        conn.execute(
                            "UPDATE meta SET current_topic_id = NULL WHERE id = 1"
                        )
                        cur = conn.execute("DELETE FROM syllabus_topics")
                    removed["syllabus_topics"] += cur.rowcount

                if syllabus_tiers is not None:
                    if staged_tiers:
                        placeholders = ",".join("?" for _ in staged_tiers)
                        cur = conn.execute(
                            f"DELETE FROM syllabus_tiers WHERE tier NOT IN ({placeholders})",
                            staged_tiers,
                        )
                    else:
                        cur = conn.execute("DELETE FROM syllabus_tiers")
                    removed["syllabus_tiers"] += cur.rowcount

            if topic_prerequisites is not None:
                parsed_edges: list[tuple[str, str]] = []
                affected_topic_ids: set[str] = set(staged_topic_ids)
                for idx, item in enumerate(topic_prerequisites):
                    topic_id = _require_non_empty_str(
                        item.get("topic_id"),
                        f"topic_prerequisites[{idx}].topic_id",
                    )
                    prerequisite_id = _require_non_empty_str(
                        item.get("prerequisite_id"),
                        f"topic_prerequisites[{idx}].prerequisite_id",
                    )
                    parsed_edges.append((topic_id, prerequisite_id))
                    affected_topic_ids.add(topic_id)

                if not replace_syllabus and affected_topic_ids:
                    ordered_affected = sorted(affected_topic_ids)
                    placeholders = ",".join("?" for _ in ordered_affected)
                    cur = conn.execute(
                        f"DELETE FROM topic_prerequisites WHERE topic_id IN ({placeholders})",
                        ordered_affected,
                    )
                    removed["topic_prerequisites"] += cur.rowcount

                for topic_id, prerequisite_id in parsed_edges:
                    conn.execute(
                        """
                        INSERT INTO topic_prerequisites (topic_id, prerequisite_id)
                        VALUES (?, ?)
                        ON CONFLICT(topic_id, prerequisite_id) DO NOTHING
                        """,
                        (topic_id, prerequisite_id),
                    )
                    counts["topic_prerequisites"] += 1

            if meta_updates is not None:
                meta_set_clauses: list[str] = []
                meta_params: list[Any] = []
                if "syllabus_ordered" in meta_updates:
                    ordered_flag = (
                        1
                        if parse_bool(
                            meta_updates["syllabus_ordered"],
                            field_name="meta.syllabus_ordered",
                        )
                        else 0
                    )
                    meta_set_clauses.append("syllabus_ordered = ?")
                    meta_params.append(ordered_flag)
                if "last_ordered_at" in meta_updates:
                    meta_set_clauses.append("last_ordered_at = ?")
                    meta_params.append(
                        _optional_str(
                            meta_updates["last_ordered_at"], "meta.last_ordered_at"
                        )
                    )
                meta_set_clauses.append("updated_at = ?")
                meta_params.append(now)
                conn.execute(
                    f"UPDATE meta SET {', '.join(meta_set_clauses)} WHERE id = 1",
                    meta_params,
                )
            else:
                conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now,))

            counts["fts_indexed"] = rebuild_fts(conn)
            _check_foreign_keys(conn)

            if dry_run:
                raise _DryRunRollback()
    except _DryRunRollback:
        pass

    return {
        "ok": True,
        "command": "upsert-curriculum",
        "dry_run": dry_run,
        "committed": not dry_run,
        "replace_syllabus": replace_syllabus,
        "counts": counts,
        "removed": removed,
        "chapter_id_aliases": chapter_id_aliases,
        "remapped_concept_chapters": remapped_concept_chapters,
    }


def set_profile(
    conn: sqlite3.Connection,
    updates: dict[str, Any],
    *,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate and atomically update the singleton profile and meta.updated_at."""
    if not isinstance(updates, dict):
        raise ValueError("Profile updates must be a mapping.")

    unknown_keys = sorted(set(updates.keys()) - _PROFILE_INPUT_KEYS)
    if unknown_keys:
        raise ValueError(
            "Unknown profile field(s): " + ", ".join(unknown_keys)
        )

    if "rpg_json" in updates and "rpg_profile_json" in updates:
        raise ValueError(
            "Provide either 'rpg_json' or 'rpg_profile_json', not both."
        )

    normalized: dict[str, Any] = dict(updates)
    if "rpg_json" in normalized:
        normalized["rpg_profile_json"] = normalized.pop("rpg_json")

    _, now_iso = resolve_now(now)
    row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError(
            "Database singleton 'profile' is missing. Run 'db.py init' first."
        )
    current = dict(row)

    student_name = current["student_name"]
    if "student_name" in normalized:
        raw_name = _optional_str(normalized["student_name"], "student_name")
        student_name = raw_name.strip() if raw_name is not None else None
        if student_name == "":
            student_name = None

    language = current["language"]
    if "language" in normalized:
        language = _optional_str(normalized["language"], "language")

    language_version = current["language_version"]
    if "language_version" in normalized:
        language_version = _optional_str(
            normalized["language_version"], "language_version"
        )

    goal = current["goal"]
    if "goal" in normalized:
        goal = _optional_str(normalized["goal"], "goal")

    context7_library_id = current["context7_library_id"]
    if "context7_library_id" in normalized:
        context7_library_id = _optional_str(
            normalized["context7_library_id"], "context7_library_id"
        )

    experience_level = current["experience_level"]
    if "experience_level" in normalized:
        experience_level = _validate_enum(
            normalized["experience_level"],
            VALID_EXPERIENCE_LEVELS,
            "experience_level",
            nullable=True,
        )

    pace = current["pace"]
    if "pace" in normalized:
        pace = _validate_enum(
            normalized["pace"],
            VALID_PACES,
            "pace",
            nullable=True,
        )

    quota_mode = current["quota_mode"]
    if "quota_mode" in normalized:
        quota_mode = _validate_enum(
            normalized["quota_mode"],
            VALID_QUOTA_MODES,
            "quota_mode",
            nullable=False,
        )

    initialized = bool(current["initialized"])
    if "initialized" in normalized:
        initialized = parse_bool(normalized["initialized"], field_name="initialized")

    if initialized and (student_name is None or not student_name.strip()):
        raise ValueError(
            "student_name must be a non-empty string when initialized is true (ADR-014)."
        )

    environment_json = current["environment_json"]
    if "environment_json" in normalized:
        environment_json = normalize_json_text(
            normalized["environment_json"],
            default="{}",
            field_name="environment_json",
        )

    rpg_profile_json = current["rpg_profile_json"]
    if "rpg_profile_json" in normalized:
        rpg_profile_json = normalize_json_text(
            normalized["rpg_profile_json"],
            default="{}",
            field_name="rpg_profile_json",
        )

    planned_profile = {
        "id": 1,
        "initialized": 1 if initialized else 0,
        "student_name": student_name,
        "language": language,
        "language_version": language_version,
        "goal": goal,
        "context7_library_id": context7_library_id,
        "experience_level": experience_level,
        "pace": pace,
        "quota_mode": quota_mode,
        "environment_json": environment_json,
        "rpg_profile_json": rpg_profile_json,
        "created_at": current["created_at"],
        "updated_at": now_iso,
    }

    if not dry_run:
        with transaction(conn):
            conn.execute(
                """
                UPDATE profile
                SET
                    initialized = ?,
                    student_name = ?,
                    language = ?,
                    language_version = ?,
                    goal = ?,
                    context7_library_id = ?,
                    experience_level = ?,
                    pace = ?,
                    quota_mode = ?,
                    environment_json = ?,
                    rpg_profile_json = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    1 if initialized else 0,
                    student_name,
                    language,
                    language_version,
                    goal,
                    context7_library_id,
                    experience_level,
                    pace,
                    quota_mode,
                    environment_json,
                    rpg_profile_json,
                    now_iso,
                ),
            )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            _check_foreign_keys(conn)
            updated_row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
            planned_profile = dict(updated_row) if updated_row is not None else planned_profile

    return {
        "ok": True,
        "command": "set-profile",
        "dry_run": dry_run,
        "committed": not dry_run,
        "profile": planned_profile,
    }


def log_metric(
    conn: sqlite3.Connection,
    *,
    command: str,
    topic_id: str | None = None,
    subagent_calls: int = 0,
    tokens_in: int = 0,
    tokens_out: int = 0,
    duration_ms: int = 0,
    mode: str | None = None,
    session_id: str | None = None,
    notes_json: Any = "{}",
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate and atomically insert a telemetry row into session_metrics."""
    clean_command = _require_non_empty_str(command, "command")
    clean_topic_id = _optional_str(topic_id, "topic_id")
    clean_mode = _optional_str(mode, "mode")
    clean_session_id = _optional_str(session_id, "session_id")
    clean_subagent_calls = _require_int(
        subagent_calls, "subagent_calls", min_value=0
    )
    clean_tokens_in = _require_int(tokens_in, "tokens_in", min_value=0)
    clean_tokens_out = _require_int(tokens_out, "tokens_out", min_value=0)
    clean_duration_ms = _require_int(duration_ms, "duration_ms", min_value=0)
    clean_notes_json = normalize_json_text(
        notes_json, default="{}", field_name="notes_json"
    )
    _, now_iso = resolve_now(now)

    metric_id: int | None = None
    if not dry_run:
        with transaction(conn):
            cur = conn.execute(
                """
                INSERT INTO session_metrics (
                    session_id, command, topic_id, subagent_calls,
                    tokens_in, tokens_out, duration_ms, mode,
                    notes_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_session_id,
                    clean_command,
                    clean_topic_id,
                    clean_subagent_calls,
                    clean_tokens_in,
                    clean_tokens_out,
                    clean_duration_ms,
                    clean_mode,
                    clean_notes_json,
                    now_iso,
                ),
            )
            metric_id = int(cur.lastrowid)

    return {
        "ok": True,
        "command": "log-metric",
        "dry_run": dry_run,
        "committed": not dry_run,
        "id": metric_id,
        "recorded_at": now_iso,
    }


def _evaluate_tier_boss_requirements(
    conn: sqlite3.Connection,
    tier: int,
) -> dict[str, Any]:
    """Evaluate Tier `<tier>` Boss mastery gate requirements directly from SQLite."""
    tier_row = conn.execute(
        "SELECT tier, name, description FROM syllabus_tiers WHERE tier = ?",
        (tier,),
    ).fetchone()
    if tier_row is None:
        return {
            "passed": False,
            "tier": tier,
            "tier_name": None,
            "reasons": [f"Tier {tier} does not exist in syllabus_tiers."],
            "blocking_topics": [],
        }

    topic_rows = conn.execute(
        """
        SELECT
            t.id,
            t.title,
            t.status AS topic_status,
            p.status AS progress_status,
            p.score_percent,
            COALESCE(p.mastery_gate_threshold, ?) AS threshold
        FROM syllabus_topics AS t
        LEFT JOIN progress AS p ON p.topic_id = t.id
        WHERE t.tier = ?
          AND t.is_quarantined = 0
          AND t.depth = 'full'
        ORDER BY t.order_index ASC, t.id ASC
        """,
        (DEFAULT_MASTERY_GATE, tier),
    ).fetchall()

    if not topic_rows:
        return {
            "passed": False,
            "tier": tier,
            "tier_name": str(tier_row["name"]),
            "reasons": [f"No active core topics exist in Tier {tier}."],
            "blocking_topics": [],
        }

    blocking_topics: list[str] = []
    reasons: list[str] = []
    for row in topic_rows:
        tid = str(row["id"])
        eff_status = (
            str(row["progress_status"])
            if row["progress_status"] is not None
            else str(row["topic_status"])
        )
        req_score = round(float(row["threshold"]) * 100.0, 4)
        score = float(row["score_percent"]) if row["score_percent"] is not None else None
        status_ok = eff_status in _GATE_PASSED_STATUSES
        score_ok = score is not None and score >= req_score
        if not (status_ok and score_ok):
            blocking_topics.append(tid)
            parts: list[str] = []
            if not status_ok:
                parts.append(
                    f"status is '{eff_status}' (expected 'provisional' or 'consolidated')"
                )
            if not score_ok:
                parts.append(
                    f"score_percent is {score!r} (required >= {req_score})"
                )
            reasons.append(f"Topic '{tid}': " + "; ".join(parts))

    return {
        "passed": len(blocking_topics) == 0,
        "tier": tier,
        "tier_name": str(tier_row["name"]),
        "reasons": reasons,
        "blocking_topics": blocking_topics,
    }


def set_current_topic(
    conn: sqlite3.Connection,
    *,
    topic_id: str | None = None,
    clear: bool = False,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate and atomically update `meta.current_topic_id` (or clear it to NULL)."""
    _, now_iso = resolve_now(now)
    is_sentinel_clear = _is_clear_sentinel(topic_id)
    if clear and topic_id is not None and not is_sentinel_clear:
        raise ValueError("Cannot specify both '--topic' and '--clear'.")
    if not clear and topic_id is None:
        raise ValueError("Specify '--topic <topic_id>' or '--clear'.")

    meta_row = conn.execute("SELECT current_topic_id FROM meta WHERE id = 1").fetchone()
    if meta_row is None:
        raise RuntimeError(
            "Database singleton 'meta' is missing. Run 'db.py init' first."
        )
    previous_topic_id = (
        str(meta_row["current_topic_id"])
        if meta_row["current_topic_id"] is not None
        else None
    )

    topic_info: dict[str, Any] | None = None
    if clear or is_sentinel_clear:
        new_topic_id: str | None = None
    else:
        clean_tid = _require_non_empty_str(topic_id, "topic_id")
        topic_row = conn.execute(
            """
            SELECT id, title, tier, status, is_quarantined
            FROM syllabus_topics
            WHERE id = ?
            """,
            (clean_tid,),
        ).fetchone()
        if topic_row is None:
            raise ValueError(
                f"Topic '{clean_tid}' does not exist in syllabus_topics."
            )
        if int(topic_row["is_quarantined"]) == 1:
            raise ValueError(
                f"Topic '{clean_tid}' is quarantined (is_quarantined=1) "
                "and cannot be selected as current_topic_id."
            )
        new_topic_id = str(topic_row["id"])
        topic_info = {
            "id": new_topic_id,
            "title": str(topic_row["title"]),
            "tier": int(topic_row["tier"]),
            "status": str(topic_row["status"]),
        }

    changed = previous_topic_id != new_topic_id
    if not dry_run:
        with transaction(conn):
            conn.execute(
                "UPDATE meta SET current_topic_id = ?, updated_at = ? WHERE id = 1",
                (new_topic_id, now_iso),
            )
            _check_foreign_keys(conn)

    return {
        "ok": True,
        "command": "set-current-topic",
        "dry_run": dry_run,
        "committed": not dry_run,
        "changed": changed,
        "previous_topic_id": previous_topic_id,
        "current_topic_id": new_topic_id,
        "topic": topic_info,
        "updated_at": now_iso,
    }


def record_theory(
    conn: sqlite3.Connection,
    *,
    topic_id: str | None = None,
    expansion_id: str | None = None,
    theory_completed: bool = True,
    understanding_check_passed: bool = True,
    score_percent: float | None = None,
    attempts_count: int | None = None,
    increment_attempts: bool = False,
    set_current: bool | None = None,
    evidence_json: Any = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Persist theory completion and understanding check for a topic or DLC expansion.

    For base topics: updates `progress.theory_completed` and
    `progress.understanding_check_passed`, transitions `ready -> in_progress`
    without ever downgrading `provisional`/`consolidated`, and optionally sets
    `meta.current_topic_id`.
    For DLC expansions (`--expansion`): enforces delta theory threshold
    (`score >= 90`) to transition `expansions.status` from `ready` to
    `in_progress` without ever touching or downgrading the parent topic (ADR-018).
    """
    _, now_iso = resolve_now(now)
    if topic_id is None and expansion_id is None:
        raise ValueError("Specify '--topic <topic_id>' or '--expansion <expansion_id>'.")
    if attempts_count is not None and increment_attempts:
        raise ValueError("Cannot specify both '--attempts' and '--increment-attempts'.")

    theory_bool = parse_bool(theory_completed, field_name="theory_completed")
    check_bool = parse_bool(
        understanding_check_passed, field_name="understanding_check_passed"
    )
    clean_score: float | None = (
        _require_float(score_percent, "score_percent", min_value=0.0, max_value=100.0)
        if score_percent is not None
        else None
    )
    extra_evidence = (
        _normalize_json_object(evidence_json, field_name="evidence_json")
        if evidence_json is not None
        else {}
    )

    meta_row = conn.execute("SELECT current_topic_id FROM meta WHERE id = 1").fetchone()
    if meta_row is None:
        raise RuntimeError(
            "Database singleton 'meta' is missing. Run 'db.py init' first."
        )
    prev_current = (
        str(meta_row["current_topic_id"])
        if meta_row["current_topic_id"] is not None
        else None
    )

    # DLC Expansion mode (ADR-018: never degrade parent topic or its mastery card)
    if expansion_id is not None:
        clean_exp_id = _require_non_empty_str(expansion_id, "expansion_id")
        exp_row = conn.execute(
            "SELECT * FROM expansions WHERE id = ?",
            (clean_exp_id,),
        ).fetchone()
        if exp_row is None:
            raise ValueError(
                f"Expansion '{clean_exp_id}' does not exist in expansions."
            )

        parent_topic_id = str(exp_row["parent_topic_id"])
        if topic_id is not None:
            clean_tid = _require_non_empty_str(topic_id, "topic_id")
            if clean_tid != parent_topic_id:
                raise ValueError(
                    f"Topic '{clean_tid}' does not match expansion '{clean_exp_id}' "
                    f"parent_topic_id '{parent_topic_id}'."
                )

        parent_row = conn.execute(
            """
            SELECT t.id, t.status AS topic_status, t.is_quarantined, p.status AS progress_status
            FROM syllabus_topics AS t
            LEFT JOIN progress AS p ON p.topic_id = t.id
            WHERE t.id = ?
            """,
            (parent_topic_id,),
        ).fetchone()
        if parent_row is None:
            raise ValueError(
                f"Parent topic '{parent_topic_id}' for expansion '{clean_exp_id}' does not exist."
            )
        parent_status = (
            str(parent_row["progress_status"])
            if parent_row["progress_status"] is not None
            else str(parent_row["topic_status"])
        )

        status_before = str(exp_row["status"])
        if status_before == "locked":
            raise ValueError(
                f"Expansion '{clean_exp_id}' is locked and cannot start theory progression."
            )

        required_score = round(DEFAULT_MASTERY_GATE * 100.0, 4)
        if clean_score is None:
            raise ValueError(
                f"--score is required for record-theory --expansion '{clean_exp_id}' "
                f"(delta theory gate requires >= {required_score:.2f}%)."
            )
        if clean_score < required_score and check_bool:
            raise ValueError(
                f"Cannot mark understanding_check_passed=True for expansion '{clean_exp_id}' "
                f"when score {clean_score:.2f}% is below {required_score:.2f}%."
            )

        delta_passed = bool(theory_bool and check_bool and clean_score >= required_score)
        if status_before == "completed":
            status_after = "completed"
        elif status_before == "ready" and delta_passed:
            status_after = "in_progress"
        else:
            status_after = status_before

        should_set_current = False if set_current is None else bool(set_current)
        if should_set_current and int(parent_row["is_quarantined"]) == 1:
            raise ValueError(
                f"Parent topic '{parent_topic_id}' is quarantined and cannot be set as current_topic_id."
            )
        next_current = parent_topic_id if should_set_current else prev_current

        if not dry_run:
            with transaction(conn):
                conn.execute(
                    "UPDATE expansions SET status = ?, updated_at = ? WHERE id = ?",
                    (status_after, now_iso, clean_exp_id),
                )
                if should_set_current:
                    conn.execute(
                        "UPDATE meta SET current_topic_id = ?, updated_at = ? WHERE id = 1",
                        (parent_topic_id, now_iso),
                    )
                else:
                    conn.execute(
                        "UPDATE meta SET updated_at = ? WHERE id = 1",
                        (now_iso,),
                    )
                _check_foreign_keys(conn)

        return {
            "ok": True,
            "command": "record-theory",
            "mode": "expansion",
            "dry_run": dry_run,
            "committed": not dry_run,
            "expansion_id": clean_exp_id,
            "parent_topic_id": parent_topic_id,
            "parent_topic_preserved": True,
            "parent_status": parent_status,
            "status_before": status_before,
            "status_after": status_after,
            "transitioned": status_before != status_after,
            "delta_passed": delta_passed,
            "theory_completed": theory_bool,
            "understanding_check_passed": check_bool,
            "score_percent": clean_score,
            "required_score": required_score,
            "current_topic_id": next_current,
            "updated_at": now_iso,
        }

    # Base topic mode
    clean_tid = _require_non_empty_str(topic_id, "topic_id")
    topic_row = conn.execute(
        "SELECT id, title, tier, status, is_quarantined FROM syllabus_topics WHERE id = ?",
        (clean_tid,),
    ).fetchone()
    if topic_row is None:
        raise ValueError(f"Topic '{clean_tid}' does not exist in syllabus_topics.")
    if int(topic_row["is_quarantined"]) == 1:
        raise ValueError(
            f"Topic '{clean_tid}' is quarantined (is_quarantined=1) and cannot record theory."
        )

    prog_row = conn.execute(
        "SELECT * FROM progress WHERE topic_id = ?",
        (clean_tid,),
    ).fetchone()
    status_before = (
        str(prog_row["status"])
        if prog_row is not None
        else str(topic_row["status"])
    )
    if status_before in ("locked", "deferred_teaser"):
        raise ValueError(
            f"Topic '{clean_tid}' has status '{status_before}' and must be unlocked before recording theory."
        )

    threshold = (
        float(prog_row["mastery_gate_threshold"])
        if prog_row is not None
        else DEFAULT_MASTERY_GATE
    )
    required_score = round(threshold * 100.0, 4)
    if clean_score is not None and clean_score < required_score and check_bool:
        raise ValueError(
            f"Cannot mark understanding_check_passed=True for topic '{clean_tid}' "
            f"when score {clean_score:.2f}% is below threshold ({required_score:.2f}%)."
        )

    status_after = "in_progress" if status_before == "ready" else status_before

    prev_attempts = int(prog_row["attempts_count"]) if prog_row is not None else 0
    if attempts_count is not None:
        new_attempts = _require_int(attempts_count, "attempts_count", min_value=0)
    elif increment_attempts:
        new_attempts = prev_attempts + 1
    else:
        new_attempts = prev_attempts

    existing_score = (
        float(prog_row["score_percent"])
        if prog_row is not None and prog_row["score_percent"] is not None
        else None
    )
    if status_before in _GATE_PASSED_STATUSES:
        # Never overwrite or downgrade an established mastery score.
        new_score = existing_score
    elif clean_score is not None:
        new_score = clean_score
    else:
        new_score = existing_score

    existing_evidence = (
        _normalize_json_object(
            prog_row["mastery_evidence_json"], field_name="mastery_evidence_json"
        )
        if prog_row is not None
        else {}
    )
    theory_evidence: dict[str, Any] = {
        "theory_completed": theory_bool,
        "understanding_check_passed": check_bool,
        "recorded_at": now_iso,
    }
    if clean_score is not None:
        theory_evidence["score_percent"] = clean_score
    if extra_evidence:
        theory_evidence.update(extra_evidence)
    existing_evidence["theory"] = theory_evidence
    evidence_serialized = normalize_json_text(
        existing_evidence, default="{}", field_name="mastery_evidence_json"
    )

    should_set_current = True if set_current is None else bool(set_current)
    next_current = clean_tid if should_set_current else prev_current

    if not dry_run:
        with transaction(conn):
            conn.execute(
                "UPDATE syllabus_topics SET status = ?, updated_at = ? WHERE id = ?",
                (status_after, now_iso, clean_tid),
            )
            conn.execute(
                """
                INSERT INTO progress (
                    topic_id, status, score_percent, mastery_gate_threshold,
                    theory_completed, understanding_check_passed, attempts_count,
                    card_html_preserved, mastery_evidence_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(topic_id) DO UPDATE SET
                    status = excluded.status,
                    score_percent = excluded.score_percent,
                    theory_completed = excluded.theory_completed,
                    understanding_check_passed = excluded.understanding_check_passed,
                    attempts_count = excluded.attempts_count,
                    mastery_evidence_json = excluded.mastery_evidence_json,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_tid,
                    status_after,
                    new_score,
                    threshold,
                    1 if theory_bool else 0,
                    1 if check_bool else 0,
                    new_attempts,
                    evidence_serialized,
                    now_iso,
                ),
            )
            if should_set_current:
                conn.execute(
                    "UPDATE meta SET current_topic_id = ?, updated_at = ? WHERE id = 1",
                    (clean_tid, now_iso),
                )
            else:
                conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            _check_foreign_keys(conn)

    return {
        "ok": True,
        "command": "record-theory",
        "mode": "topic",
        "dry_run": dry_run,
        "committed": not dry_run,
        "topic_id": clean_tid,
        "status_before": status_before,
        "status_after": status_after,
        "transitioned": status_before != status_after,
        "theory_completed": theory_bool,
        "understanding_check_passed": check_bool,
        "score_percent": new_score,
        "theory_score_percent": clean_score,
        "attempts_count": new_attempts,
        "current_topic_id": next_current,
        "updated_at": now_iso,
    }


def upsert_missions(
    conn: sqlite3.Connection,
    items: Sequence[dict[str, Any]],
    *,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically insert or update one or more `practice_missions` rows."""
    if not items:
        raise ValueError("At least one practice mission item is required.")

    _, now_iso = resolve_now(now)
    meta_exists = conn.execute("SELECT 1 FROM meta WHERE id = 1").fetchone()
    if meta_exists is None:
        raise RuntimeError(
            "Database singleton 'meta' is missing. Run 'db.py init' first."
        )

    known_topics = {
        str(r["id"]) for r in conn.execute("SELECT id FROM syllabus_topics").fetchall()
    }
    known_expansions = {
        str(r["id"]) for r in conn.execute("SELECT id FROM expansions").fetchall()
    }
    existing_by_id: dict[str, dict[str, Any]] = {
        str(r["id"]): dict(r)
        for r in conn.execute("SELECT * FROM practice_missions").fetchall()
    }
    existing_by_natural: dict[tuple[str, str], str] = {
        (str(row["topic_id"]), str(row["slug"])): mid
        for mid, row in existing_by_id.items()
    }

    prepared: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            raise ValueError(f"missions[{idx}] must be a JSON object.")

        prefix = f"missions[{idx}]"
        raw_id = raw_item.get("id")
        if raw_id is None and "mission_id" in raw_item:
            raw_id = raw_item.get("mission_id")
        raw_topic = raw_item.get("topic_id")
        if raw_topic is None and "topic" in raw_item:
            raw_topic = raw_item.get("topic")
        raw_slug = raw_item.get("slug")

        existing: dict[str, Any] | None = None
        if raw_id is not None:
            mission_id = _require_non_empty_str(raw_id, f"{prefix}.id")
            existing = existing_by_id.get(mission_id)
        else:
            if raw_topic is None or raw_slug is None:
                raise ValueError(
                    f"{prefix}: specify 'id' (or 'mission_id') or natural key ('topic_id' + 'slug')."
                )
            nat_topic = _require_non_empty_str(raw_topic, f"{prefix}.topic_id")
            nat_slug = _require_non_empty_str(raw_slug, f"{prefix}.slug")
            matched_id = existing_by_natural.get((nat_topic, nat_slug))
            if matched_id is not None:
                mission_id = matched_id
                existing = existing_by_id[matched_id]
            else:
                mission_id = f"{nat_topic}:{nat_slug}"

        if raw_topic is not None:
            topic_id = _require_non_empty_str(raw_topic, f"{prefix}.topic_id")
        elif existing is not None:
            topic_id = str(existing["topic_id"])
        else:
            raise ValueError(f"{prefix}.topic_id is required when inserting a new mission.")

        if topic_id not in known_topics:
            raise ValueError(
                f"{prefix}.topic_id '{topic_id}' does not exist in syllabus_topics."
            )

        has_exp = "expansion_id" in raw_item or "expansion" in raw_item
        raw_exp = (
            raw_item["expansion_id"]
            if "expansion_id" in raw_item
            else raw_item.get("expansion")
        )
        if has_exp:
            if raw_exp is None or _is_clear_sentinel(raw_exp):
                expansion_id: str | None = None
            else:
                expansion_id = _require_non_empty_str(raw_exp, f"{prefix}.expansion_id")
                if expansion_id not in known_expansions:
                    raise ValueError(
                        f"{prefix}.expansion_id '{expansion_id}' does not exist in expansions."
                    )
        else:
            expansion_id = existing["expansion_id"] if existing is not None else None

        if "mission_type" in raw_item and raw_item["mission_type"] is not None:
            mission_type = _validate_enum(
                raw_item["mission_type"],
                VALID_MISSION_TYPES,
                f"{prefix}.mission_type",
            )
            assert mission_type is not None
        else:
            mission_type = (
                str(existing["mission_type"]) if existing is not None else "standard"
            )

        if "title" in raw_item and raw_item["title"] is not None:
            title = _require_non_empty_str(raw_item["title"], f"{prefix}.title")
        elif existing is not None:
            title = str(existing["title"])
        else:
            raise ValueError(f"{prefix}.title is required when inserting a new mission.")

        if raw_slug is not None:
            slug = _require_non_empty_str(raw_slug, f"{prefix}.slug")
        elif existing is not None:
            slug = str(existing["slug"])
        else:
            slug = _slugify(title)

        if "path" in raw_item:
            path_val = (
                None
                if raw_item["path"] is None or _is_clear_sentinel(raw_item["path"])
                else _require_non_empty_str(raw_item["path"], f"{prefix}.path")
            )
        else:
            path_val = existing["path"] if existing is not None else None

        if "status" in raw_item and raw_item["status"] is not None:
            status = _validate_enum(
                raw_item["status"],
                VALID_MISSION_STATUSES,
                f"{prefix}.status",
            )
            assert status is not None
        else:
            status = str(existing["status"]) if existing is not None else "pending"

        if "emrn_grade" in raw_item:
            raw_grade = raw_item["emrn_grade"]
            if raw_grade is None or _is_clear_sentinel(raw_grade):
                emrn_grade: str | None = None
            else:
                emrn_grade = _validate_enum(
                    raw_grade,
                    VALID_EMRN_GRADES,
                    f"{prefix}.emrn_grade",
                    nullable=True,
                )
        else:
            emrn_grade = existing["emrn_grade"] if existing is not None else None

        if "score_percent" in raw_item or "score" in raw_item:
            raw_score = (
                raw_item["score_percent"]
                if "score_percent" in raw_item
                else raw_item.get("score")
            )
            score_percent: float | None = (
                None
                if raw_score is None
                else _require_float(
                    raw_score,
                    f"{prefix}.score_percent",
                    min_value=0.0,
                    max_value=100.0,
                )
            )
        else:
            score_percent = existing["score_percent"] if existing is not None else None

        inc_attempts = parse_bool(
            raw_item.get("increment_attempts", False),
            field_name=f"{prefix}.increment_attempts",
        )
        has_attempts = (
            ("attempts_count" in raw_item and raw_item["attempts_count"] is not None)
            or ("attempts" in raw_item and raw_item["attempts"] is not None)
        )
        if inc_attempts and has_attempts:
            raise ValueError(
                f"{prefix}: cannot specify both 'attempts_count' and 'increment_attempts'."
            )
        prev_attempts = int(existing["attempts_count"]) if existing is not None else 0
        if has_attempts:
            raw_att = (
                raw_item["attempts_count"]
                if "attempts_count" in raw_item and raw_item["attempts_count"] is not None
                else raw_item["attempts"]
            )
            attempts_count = _require_int(
                raw_att, f"{prefix}.attempts_count", min_value=0
            )
        elif inc_attempts:
            attempts_count = prev_attempts + 1
        else:
            attempts_count = prev_attempts

        if "hints_used" in raw_item and raw_item["hints_used"] is not None:
            hints_used = _require_int(
                raw_item["hints_used"], f"{prefix}.hints_used", min_value=0
            )
        else:
            hints_used = int(existing["hints_used"]) if existing is not None else 0

        if "completed_at" in raw_item:
            raw_comp = raw_item["completed_at"]
            if raw_comp is None or _is_clear_sentinel(raw_comp):
                completed_at: str | None = None
            else:
                completed_at = format_iso_utc(
                    parse_iso_utc(raw_comp, field_name=f"{prefix}.completed_at")
                )
        else:
            existing_comp = existing["completed_at"] if existing is not None else None
            if status in ("passed", "completed"):
                completed_at = existing_comp or now_iso
            else:
                completed_at = existing_comp

        if "metadata_json" in raw_item and raw_item["metadata_json"] is not None:
            meta_obj = _normalize_json_object(
                raw_item["metadata_json"], field_name=f"{prefix}.metadata_json"
            )
            metadata_json = normalize_json_text(
                meta_obj, default="{}", field_name=f"{prefix}.metadata_json"
            )
        elif existing is not None:
            metadata_json = str(existing["metadata_json"])
        else:
            metadata_json = "{}"

        record = {
            "id": mission_id,
            "topic_id": topic_id,
            "expansion_id": expansion_id,
            "mission_type": mission_type,
            "title": title,
            "slug": slug,
            "path": path_val,
            "status": status,
            "emrn_grade": emrn_grade,
            "score_percent": score_percent,
            "attempts_count": attempts_count,
            "hints_used": hints_used,
            "completed_at": completed_at,
            "metadata_json": metadata_json,
            "_action": "updated" if existing is not None else "inserted",
        }
        existing_by_id[mission_id] = record
        existing_by_natural[(topic_id, slug)] = mission_id
        prepared.append(record)

    if not dry_run:
        with transaction(conn):
            for rec in prepared:
                conn.execute(
                    """
                    INSERT INTO practice_missions (
                        id, topic_id, expansion_id, mission_type, title, slug,
                        path, status, emrn_grade, score_percent, attempts_count,
                        hints_used, completed_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        topic_id = excluded.topic_id,
                        expansion_id = excluded.expansion_id,
                        mission_type = excluded.mission_type,
                        title = excluded.title,
                        slug = excluded.slug,
                        path = excluded.path,
                        status = excluded.status,
                        emrn_grade = excluded.emrn_grade,
                        score_percent = excluded.score_percent,
                        attempts_count = excluded.attempts_count,
                        hints_used = excluded.hints_used,
                        completed_at = excluded.completed_at,
                        metadata_json = excluded.metadata_json
                    """,
                    (
                        rec["id"],
                        rec["topic_id"],
                        rec["expansion_id"],
                        rec["mission_type"],
                        rec["title"],
                        rec["slug"],
                        rec["path"],
                        rec["status"],
                        rec["emrn_grade"],
                        rec["score_percent"],
                        rec["attempts_count"],
                        rec["hints_used"],
                        rec["completed_at"],
                        rec["metadata_json"],
                    ),
                )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            _check_foreign_keys(conn)

    public_records = [
        {k: v for k, v in rec.items() if not k.startswith("_")}
        | {"action": rec["_action"]}
        for rec in prepared
    ]
    result: dict[str, Any] = {
        "ok": True,
        "command": "upsert-mission",
        "dry_run": dry_run,
        "committed": not dry_run,
        "count": len(public_records),
        "missions": public_records,
        "updated_at": now_iso,
    }
    if len(public_records) == 1:
        result["mission"] = public_records[0]
    return result


def upsert_bestiary(
    conn: sqlite3.Connection,
    *,
    bug_id: str,
    topic_id: str | None = None,
    topic_specified: bool = False,
    title: str | None = None,
    category: str | None = None,
    symptom: str | None = None,
    root_cause: str | None = None,
    prevention_rule: str | None = None,
    status: str | None = None,
    occurrences: int | None = None,
    increment_occurrences: bool = False,
    last_seen_at: str | None = None,
    next_attack_at: str | None = None,
    next_attack_specified: bool = False,
    attack_count: int | None = None,
    record_attack: bool = False,
    last_attacked_at: str | None = None,
    defeated_at: str | None = None,
    defeated_specified: bool = False,
    metadata_json: Any = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically insert or update an entry in `bestiary` matching `schema_v2.sql`."""
    _, now_iso = resolve_now(now)
    clean_bug_id = _require_non_empty_str(bug_id, "bug_id")

    if occurrences is not None and increment_occurrences:
        raise ValueError(
            "Cannot specify both '--occurrences' and '--increment-occurrences'."
        )
    if attack_count is not None and record_attack:
        raise ValueError(
            "Cannot specify both '--attack-count' and '--record-attack'."
        )

    meta_exists = conn.execute("SELECT 1 FROM meta WHERE id = 1").fetchone()
    if meta_exists is None:
        raise RuntimeError(
            "Database singleton 'meta' is missing. Run 'db.py init' first."
        )

    existing_row = conn.execute(
        "SELECT * FROM bestiary WHERE bug_id = ?",
        (clean_bug_id,),
    ).fetchone()
    existing = dict(existing_row) if existing_row is not None else None

    if topic_specified or topic_id is not None:
        if topic_id is None or _is_clear_sentinel(topic_id):
            resolved_topic_id: str | None = None
        else:
            resolved_topic_id = _require_non_empty_str(topic_id, "topic_id")
            topic_exists = conn.execute(
                "SELECT 1 FROM syllabus_topics WHERE id = ?",
                (resolved_topic_id,),
            ).fetchone()
            if topic_exists is None:
                raise ValueError(
                    f"Topic '{resolved_topic_id}' does not exist in syllabus_topics."
                )
    else:
        resolved_topic_id = existing["topic_id"] if existing is not None else None

    if title is not None:
        resolved_title = _require_non_empty_str(title, "title")
    elif existing is not None:
        resolved_title = str(existing["title"])
    else:
        raise ValueError("Field 'title' is required when inserting a new bestiary entry.")

    resolved_category = (
        _require_non_empty_str(category, "category")
        if category is not None
        else (str(existing["category"]) if existing is not None else "general")
    )
    resolved_symptom = (
        _optional_str(symptom, "symptom") or ""
        if symptom is not None
        else (str(existing["symptom"]) if existing is not None else "")
    )
    resolved_root_cause = (
        _optional_str(root_cause, "root_cause") or ""
        if root_cause is not None
        else (str(existing["root_cause"]) if existing is not None else "")
    )
    resolved_prevention = (
        _optional_str(prevention_rule, "prevention_rule") or ""
        if prevention_rule is not None
        else (str(existing["prevention_rule"]) if existing is not None else "")
    )

    if status is not None:
        resolved_status = _validate_enum(status, VALID_BESTIARY_STATUSES, "status")
        assert resolved_status is not None
    else:
        resolved_status = str(existing["status"]) if existing is not None else "active"

    if occurrences is not None:
        resolved_occurrences = _require_int(occurrences, "occurrences", min_value=0)
    elif increment_occurrences:
        resolved_occurrences = (int(existing["occurrences"]) + 1) if existing is not None else 1
    else:
        resolved_occurrences = int(existing["occurrences"]) if existing is not None else 1

    if last_seen_at is not None:
        resolved_last_seen = (
            None
            if _is_clear_sentinel(last_seen_at)
            else format_iso_utc(parse_iso_utc(last_seen_at, field_name="last_seen_at"))
        )
    elif existing is None or increment_occurrences or record_attack:
        resolved_last_seen = now_iso
    else:
        resolved_last_seen = existing["last_seen_at"]

    if next_attack_specified or next_attack_at is not None:
        if next_attack_at is None or _is_clear_sentinel(next_attack_at):
            resolved_next_attack: str | None = None
        else:
            resolved_next_attack = format_iso_utc(
                parse_iso_utc(next_attack_at, field_name="next_attack_at")
            )
    elif resolved_status == "defeated":
        resolved_next_attack = None
    else:
        resolved_next_attack = existing["next_attack_at"] if existing is not None else None

    if attack_count is not None:
        resolved_attack_count = _require_int(attack_count, "attack_count", min_value=0)
    elif record_attack:
        resolved_attack_count = (int(existing["attack_count"]) + 1) if existing is not None else 1
    else:
        resolved_attack_count = int(existing["attack_count"]) if existing is not None else 0

    if defeated_specified or defeated_at is not None:
        if defeated_at is None or _is_clear_sentinel(defeated_at):
            resolved_defeated_at: str | None = None
        else:
            resolved_defeated_at = format_iso_utc(
                parse_iso_utc(defeated_at, field_name="defeated_at")
            )
    elif resolved_status == "defeated":
        existing_def = existing["defeated_at"] if existing is not None else None
        resolved_defeated_at = existing_def or now_iso
    else:
        resolved_defeated_at = None

    meta_obj = (
        _normalize_json_object(existing["metadata_json"], field_name="metadata_json")
        if existing is not None
        else {}
    )
    if metadata_json is not None:
        meta_obj.update(
            _normalize_json_object(metadata_json, field_name="metadata_json")
        )
    if last_attacked_at is not None:
        if _is_clear_sentinel(last_attacked_at):
            meta_obj.pop("last_attacked_at", None)
        else:
            meta_obj["last_attacked_at"] = format_iso_utc(
                parse_iso_utc(last_attacked_at, field_name="last_attacked_at")
            )
    elif record_attack:
        meta_obj["last_attacked_at"] = now_iso

    serialized_meta = normalize_json_text(
        meta_obj, default="{}", field_name="metadata_json"
    )
    created_at = str(existing["created_at"]) if existing is not None else now_iso

    if not dry_run:
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO bestiary (
                    bug_id, topic_id, title, category, symptom, root_cause,
                    prevention_rule, status, occurrences, last_seen_at,
                    next_attack_at, attack_count, defeated_at, metadata_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bug_id) DO UPDATE SET
                    topic_id = excluded.topic_id,
                    title = excluded.title,
                    category = excluded.category,
                    symptom = excluded.symptom,
                    root_cause = excluded.root_cause,
                    prevention_rule = excluded.prevention_rule,
                    status = excluded.status,
                    occurrences = excluded.occurrences,
                    last_seen_at = excluded.last_seen_at,
                    next_attack_at = excluded.next_attack_at,
                    attack_count = excluded.attack_count,
                    defeated_at = excluded.defeated_at,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_bug_id,
                    resolved_topic_id,
                    resolved_title,
                    resolved_category,
                    resolved_symptom,
                    resolved_root_cause,
                    resolved_prevention,
                    resolved_status,
                    resolved_occurrences,
                    resolved_last_seen,
                    resolved_next_attack,
                    resolved_attack_count,
                    resolved_defeated_at,
                    serialized_meta,
                    created_at,
                    now_iso,
                ),
            )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            _check_foreign_keys(conn)

    entry = {
        "bug_id": clean_bug_id,
        "topic_id": resolved_topic_id,
        "title": resolved_title,
        "category": resolved_category,
        "symptom": resolved_symptom,
        "root_cause": resolved_root_cause,
        "prevention_rule": resolved_prevention,
        "status": resolved_status,
        "occurrences": resolved_occurrences,
        "last_seen_at": resolved_last_seen,
        "next_attack_at": resolved_next_attack,
        "attack_count": resolved_attack_count,
        "defeated_at": resolved_defeated_at,
        "last_attacked_at": meta_obj.get("last_attacked_at"),
        "metadata_json": serialized_meta,
        "created_at": created_at,
        "updated_at": now_iso,
    }
    return {
        "ok": True,
        "command": "upsert-bestiary",
        "action": "updated" if existing is not None else "inserted",
        "dry_run": dry_run,
        "committed": not dry_run,
        "entry": entry,
    }


def upsert_glossary(
    conn: sqlite3.Connection,
    items: Sequence[dict[str, Any]],
    *,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically insert or update one or more unique terms in `glossary`."""
    if not items:
        raise ValueError("At least one glossary term is required.")

    _, now_iso = resolve_now(now)
    meta_exists = conn.execute("SELECT 1 FROM meta WHERE id = 1").fetchone()
    if meta_exists is None:
        raise RuntimeError(
            "Database singleton 'meta' is missing. Run 'db.py init' first."
        )

    known_topics = {
        str(r["id"]) for r in conn.execute("SELECT id FROM syllabus_topics").fetchall()
    }
    existing_by_term: dict[str, dict[str, Any]] = {
        str(r["term"]): dict(r)
        for r in conn.execute("SELECT * FROM glossary").fetchall()
    }
    id_to_term: dict[str, str] = {
        str(row["id"]): term
        for term, row in existing_by_term.items()
        if row["id"] is not None
    }

    prepared: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            raise ValueError(f"glossary[{idx}] must be a JSON object.")

        prefix = f"glossary[{idx}]"
        term = _require_non_empty_str(raw_item.get("term"), f"{prefix}.term")
        existing = existing_by_term.get(term)

        if "definition" in raw_item and raw_item["definition"] is not None:
            definition = _require_non_empty_str(
                raw_item["definition"], f"{prefix}.definition"
            )
        elif existing is not None:
            definition = str(existing["definition"])
        else:
            raise ValueError(
                f"{prefix}.definition is required when inserting a new glossary term."
            )

        if "id" in raw_item:
            raw_id = raw_item["id"]
            if raw_id is None or _is_clear_sentinel(raw_id):
                term_id: str | None = None
            else:
                term_id = _require_non_empty_str(raw_id, f"{prefix}.id")
        else:
            term_id = existing["id"] if existing is not None else None

        if term_id is not None:
            owner = id_to_term.get(term_id)
            if owner is not None and owner != term:
                raise ValueError(
                    f"{prefix}.id '{term_id}' is already assigned to glossary term '{owner}'."
                )

        has_topic = "topic_id" in raw_item or "topic" in raw_item
        raw_topic = (
            raw_item["topic_id"]
            if "topic_id" in raw_item
            else raw_item.get("topic")
        )
        if has_topic:
            if raw_topic is None or _is_clear_sentinel(raw_topic):
                topic_id: str | None = None
            else:
                topic_id = _require_non_empty_str(raw_topic, f"{prefix}.topic_id")
                if topic_id not in known_topics:
                    raise ValueError(
                        f"{prefix}.topic_id '{topic_id}' does not exist in syllabus_topics."
                    )
        else:
            topic_id = existing["topic_id"] if existing is not None else None

        if "example" in raw_item:
            raw_ex = raw_item["example"]
            example: str | None = (
                None
                if raw_ex is None or _is_clear_sentinel(raw_ex)
                else _optional_str(raw_ex, f"{prefix}.example")
            )
        else:
            example = existing["example"] if existing is not None else None

        if "category" in raw_item:
            raw_cat = raw_item["category"]
            category: str | None = (
                None
                if raw_cat is None or _is_clear_sentinel(raw_cat)
                else _optional_str(raw_cat, f"{prefix}.category")
            )
        else:
            category = existing["category"] if existing is not None else None

        created_at = str(existing["created_at"]) if existing is not None else now_iso

        # Maintain in-memory uniqueness map across batch items.
        if existing is not None and existing.get("id") is not None:
            old_id = str(existing["id"])
            if id_to_term.get(old_id) == term and old_id != term_id:
                id_to_term.pop(old_id, None)
        if term_id is not None:
            id_to_term[term_id] = term

        record = {
            "term": term,
            "id": term_id,
            "topic_id": topic_id,
            "definition": definition,
            "example": example,
            "category": category,
            "created_at": created_at,
            "updated_at": now_iso,
            "_action": "updated" if existing is not None else "inserted",
        }
        existing_by_term[term] = record
        prepared.append(record)

    if not dry_run:
        with transaction(conn):
            for rec in prepared:
                conn.execute(
                    """
                    INSERT INTO glossary (
                        term, id, topic_id, definition, example, category,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(term) DO UPDATE SET
                        id = excluded.id,
                        topic_id = excluded.topic_id,
                        definition = excluded.definition,
                        example = excluded.example,
                        category = excluded.category,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rec["term"],
                        rec["id"],
                        rec["topic_id"],
                        rec["definition"],
                        rec["example"],
                        rec["category"],
                        rec["created_at"],
                        rec["updated_at"],
                    ),
                )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            _check_foreign_keys(conn)

    public_entries = [
        {k: v for k, v in rec.items() if not k.startswith("_")}
        | {"action": rec["_action"]}
        for rec in prepared
    ]
    result: dict[str, Any] = {
        "ok": True,
        "command": "upsert-glossary",
        "dry_run": dry_run,
        "committed": not dry_run,
        "count": len(public_entries),
        "terms": public_entries,
        "updated_at": now_iso,
    }
    if len(public_entries) == 1:
        result["entry"] = public_entries[0]
    return result


def upsert_boss_fight(
    conn: sqlite3.Connection,
    *,
    tier: int,
    boss_id: str | None = None,
    title: str | None = None,
    slug: str | None = None,
    project_path: str | None = None,
    status: str | None = None,
    score_percent: float | None = None,
    defense_passed: bool | None = None,
    attempts_count: int | None = None,
    increment_attempts: bool = False,
    card_version: int | None = None,
    passed_at: str | None = None,
    metadata_json: Any = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically insert or update `boss_fights` with strict gate enforcement for `passed`."""
    _, now_iso = resolve_now(now)
    clean_tier = _require_int(tier, "tier", min_value=0, max_value=8)

    if attempts_count is not None and increment_attempts:
        raise ValueError(
            "Cannot specify both '--attempts' and '--increment-attempts'."
        )

    meta_exists = conn.execute("SELECT 1 FROM meta WHERE id = 1").fetchone()
    if meta_exists is None:
        raise RuntimeError(
            "Database singleton 'meta' is missing. Run 'db.py init' first."
        )

    tier_row = conn.execute(
        "SELECT tier, name FROM syllabus_tiers WHERE tier = ?",
        (clean_tier,),
    ).fetchone()
    if tier_row is None:
        raise ValueError(
            f"Tier {clean_tier} does not exist in syllabus_tiers."
        )

    resolved_id = (
        _require_non_empty_str(boss_id, "id")
        if boss_id is not None
        else f"tier-{clean_tier}"
    )

    existing_row = conn.execute(
        "SELECT * FROM boss_fights WHERE id = ?",
        (resolved_id,),
    ).fetchone()
    existing = dict(existing_row) if existing_row is not None else None

    if existing is not None and int(existing["tier"]) != clean_tier:
        raise ValueError(
            f"Boss fight '{resolved_id}' already belongs to tier {existing['tier']}, "
            f"cannot reassign to tier {clean_tier}."
        )

    if title is not None:
        resolved_title = _require_non_empty_str(title, "title")
    elif existing is not None:
        resolved_title = str(existing["title"])
    else:
        resolved_title = f"Tier {clean_tier} Boss: {tier_row['name']}"

    if status is not None:
        resolved_status = _validate_enum(status, VALID_BOSS_STATUSES, "status")
        assert resolved_status is not None
    else:
        resolved_status = str(existing["status"]) if existing is not None else "locked"

    if score_percent is not None:
        resolved_score: float | None = _require_float(
            score_percent, "score_percent", min_value=0.0, max_value=100.0
        )
    else:
        resolved_score = (
            float(existing["score_percent"])
            if existing is not None and existing["score_percent"] is not None
            else None
        )

    prev_attempts = int(existing["attempts_count"]) if existing is not None else 0
    if attempts_count is not None:
        resolved_attempts = _require_int(attempts_count, "attempts_count", min_value=0)
    elif increment_attempts:
        resolved_attempts = prev_attempts + 1
    else:
        resolved_attempts = prev_attempts

    if card_version is not None:
        resolved_card_version = _require_int(card_version, "card_version", min_value=1)
    else:
        resolved_card_version = int(existing["card_version"]) if existing is not None else 1

    meta_obj = (
        _normalize_json_object(existing["metadata_json"], field_name="metadata_json")
        if existing is not None
        else {}
    )
    if metadata_json is not None:
        meta_obj.update(
            _normalize_json_object(metadata_json, field_name="metadata_json")
        )
    if slug is not None:
        if _is_clear_sentinel(slug):
            meta_obj.pop("slug", None)
        else:
            meta_obj["slug"] = _require_non_empty_str(slug, "slug")
    if project_path is not None:
        if _is_clear_sentinel(project_path):
            meta_obj.pop("project_path", None)
        else:
            meta_obj["project_path"] = _require_non_empty_str(
                project_path, "project_path"
            )
    if defense_passed is not None:
        meta_obj["defense_passed"] = parse_bool(
            defense_passed, field_name="defense_passed"
        )

    effective_defense = meta_obj.get("defense_passed") is True

    # Strict gate enforcement: never permit marking a Boss Fight as 'passed' without requirements.
    if resolved_status == "passed":
        gate_errors: list[str] = []
        tier_gate = _evaluate_tier_boss_requirements(conn, clean_tier)
        if not tier_gate["passed"]:
            gate_errors.extend(tier_gate["reasons"])
        required_score = round(DEFAULT_MASTERY_GATE * 100.0, 4)
        if resolved_score is None or resolved_score < required_score:
            gate_errors.append(
                f"Boss fight score_percent is {resolved_score!r} (required >= {required_score:.2f}%)."
            )
        if not effective_defense:
            gate_errors.append(
                "Boss fight defense_passed is not true (pass '--defense-passed' after passing defense)."
            )
        if gate_errors:
            raise ValueError(
                f"Boss fight '{resolved_id}' cannot be marked 'passed' without meeting mastery gates: "
                + "; ".join(gate_errors)
            )

    if passed_at is not None:
        resolved_passed_at: str | None = (
            None
            if _is_clear_sentinel(passed_at)
            else format_iso_utc(parse_iso_utc(passed_at, field_name="passed_at"))
        )
    elif resolved_status == "passed":
        existing_passed = existing["passed_at"] if existing is not None else None
        resolved_passed_at = existing_passed or now_iso
    else:
        resolved_passed_at = existing["passed_at"] if existing is not None else None

    serialized_meta = normalize_json_text(
        meta_obj, default="{}", field_name="metadata_json"
    )

    if not dry_run:
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO boss_fights (
                    id, tier, title, status, score_percent, attempts_count,
                    card_version, passed_at, metadata_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    status = excluded.status,
                    score_percent = excluded.score_percent,
                    attempts_count = excluded.attempts_count,
                    card_version = excluded.card_version,
                    passed_at = excluded.passed_at,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    resolved_id,
                    clean_tier,
                    resolved_title,
                    resolved_status,
                    resolved_score,
                    resolved_attempts,
                    resolved_card_version,
                    resolved_passed_at,
                    serialized_meta,
                    now_iso,
                ),
            )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            _check_foreign_keys(conn)

    boss_record = {
        "id": resolved_id,
        "tier": clean_tier,
        "title": resolved_title,
        "status": resolved_status,
        "score_percent": resolved_score,
        "attempts_count": resolved_attempts,
        "card_version": resolved_card_version,
        "passed_at": resolved_passed_at,
        "slug": meta_obj.get("slug"),
        "project_path": meta_obj.get("project_path"),
        "defense_passed": meta_obj.get("defense_passed"),
        "metadata_json": serialized_meta,
        "updated_at": now_iso,
    }
    return {
        "ok": True,
        "command": "upsert-boss-fight",
        "action": "updated" if existing is not None else "inserted",
        "dry_run": dry_run,
        "committed": not dry_run,
        "boss_fight": boss_record,
    }


def _plan_study_activity(
    conn: sqlite3.Connection,
    *,
    activity_date: str | None = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any], str | None, str | None, str | None]:
    """Compute idempotent study activity state transition (ADR-028 / ADR-062).

    Uses `rpg_profile.last_study_date` as the authoritative source for previously
    counted study days, falling back to `meta.last_study_date` only when
    `rpg_profile.last_study_date` is absent or blank.
    """
    now_dt, now_iso = resolve_now(now)
    today_date = (
        parse_iso_date(activity_date, field_name="date")
        if activity_date is not None
        else now_dt.date()
    )
    today_str = today_date.isoformat()

    meta_row = conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()
    profile_row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
    pause_row = conn.execute("SELECT * FROM pause_state WHERE id = 1").fetchone()
    if meta_row is None or profile_row is None or pause_row is None:
        raise RuntimeError(
            "Database singletons ('meta', 'profile', 'pause_state') are missing. Run 'db.py init' first."
        )

    is_paused = int(pause_row["is_paused"]) == 1
    rpg = _normalize_json_object(
        profile_row["rpg_profile_json"], field_name="rpg_profile_json"
    )

    raw_prev_rpg = rpg.get("last_study_date")
    raw_prev_meta = meta_row["last_study_date"]
    if isinstance(raw_prev_rpg, str) and raw_prev_rpg.strip():
        prev_source: Any = raw_prev_rpg
    else:
        prev_source = raw_prev_meta

    prev_date: date | None = None
    prev_date_str: str | None = None
    if isinstance(prev_source, str) and prev_source.strip():
        prev_date = parse_iso_date(prev_source, field_name="last_study_date")
        prev_date_str = prev_date.isoformat()

    prev_streak = max(0, int(rpg.get("streak_days") or 0))
    prev_best = max(prev_streak, int(rpg.get("best_streak_days") or 0))
    prev_total = max(0, int(rpg.get("total_study_days") or (1 if prev_date_str else 0)))

    if is_paused:
        return (
            {
                "ok": True,
                "command": "record-study-activity",
                "dry_run": dry_run,
                "committed": False,
                "mutated": False,
                "skipped_reason": "paused",
                "is_paused": True,
                "date": today_str,
                "previous_last_study_date": prev_date_str,
                "last_study_date": prev_date_str,
                "previous_streak_days": prev_streak,
                "streak_days": prev_streak,
                "best_streak_days": prev_best,
                "total_study_days": prev_total,
                "updated_at": str(meta_row["updated_at"]),
            },
            None,
            None,
            None,
        )

    if prev_date is not None and today_date < prev_date:
        return (
            {
                "ok": True,
                "command": "record-study-activity",
                "dry_run": dry_run,
                "committed": False,
                "mutated": False,
                "skipped_reason": "date_before_last_study_date",
                "is_paused": False,
                "date": today_str,
                "previous_last_study_date": prev_date_str,
                "last_study_date": prev_date_str,
                "previous_streak_days": prev_streak,
                "streak_days": prev_streak,
                "best_streak_days": prev_best,
                "total_study_days": prev_total,
                "updated_at": str(meta_row["updated_at"]),
            },
            None,
            None,
            None,
        )

    if prev_date is not None and today_date == prev_date:
        meta_synced = str(raw_prev_meta or "")[:10] == today_str
        rpg_synced = (
            str(raw_prev_rpg or "")[:10] == today_str
            and int(rpg.get("streak_days") or 0) >= 1
            and int(rpg.get("total_study_days") or 0) >= 1
        )
        if meta_synced and rpg_synced:
            return (
                {
                    "ok": True,
                    "command": "record-study-activity",
                    "dry_run": dry_run,
                    "committed": False,
                    "mutated": False,
                    "skipped_reason": "already_recorded_today",
                    "is_paused": False,
                    "date": today_str,
                    "previous_last_study_date": prev_date_str,
                    "last_study_date": today_str,
                    "previous_streak_days": prev_streak,
                    "streak_days": prev_streak,
                    "best_streak_days": prev_best,
                    "total_study_days": prev_total,
                    "updated_at": str(meta_row["updated_at"]),
                },
                None,
                None,
                None,
            )
        # First-time sync for today when meta.last_study_date was set earlier without rpg streak.
        new_streak = max(1, prev_streak)
        new_best = max(prev_best, new_streak)
        new_total = max(1, prev_total)
    elif prev_date is None:
        new_streak = 1
        new_best = max(prev_best, 1)
        new_total = prev_total + 1
    else:
        delta_days = (today_date - prev_date).days
        if delta_days == 1:
            new_streak = max(1, prev_streak) + 1
        else:
            new_streak = 1
        new_best = max(prev_best, new_streak)
        new_total = prev_total + 1

    rpg["streak_days"] = new_streak
    rpg["best_streak_days"] = new_best
    rpg["total_study_days"] = new_total
    rpg["last_study_date"] = today_str
    serialized_rpg = normalize_json_text(
        rpg, default="{}", field_name="rpg_profile_json"
    )

    return (
        {
            "ok": True,
            "command": "record-study-activity",
            "dry_run": dry_run,
            "committed": not dry_run,
            "mutated": True,
            "skipped_reason": None,
            "is_paused": False,
            "date": today_str,
            "previous_last_study_date": prev_date_str,
            "last_study_date": today_str,
            "previous_streak_days": prev_streak,
            "streak_days": new_streak,
            "best_streak_days": new_best,
            "total_study_days": new_total,
            "updated_at": now_iso,
        },
        today_str,
        now_iso,
        serialized_rpg,
    )


def sync_study_activity_in_conn(
    conn: sqlite3.Connection,
    now_iso: datetime | str | None = None,
    *,
    activity_date: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synchronize `meta.last_study_date` and `profile.rpg_profile_json` within caller's transaction.

    Shared idempotent helper (ADR-028 / ADR-062) reused by `record_study_activity`,
    `progression_engine.check_gate`, and `fsrs_engine._persist_review_in_tx`.
    """
    result, today_str, resolved_now_iso, serialized_rpg = _plan_study_activity(
        conn,
        activity_date=activity_date,
        now=now_iso,
        dry_run=dry_run,
    )
    if result["mutated"] and not dry_run:
        assert today_str is not None and resolved_now_iso is not None and serialized_rpg is not None
        conn.execute(
            "UPDATE meta SET last_study_date = ?, updated_at = ? WHERE id = 1",
            (today_str, resolved_now_iso),
        )
        conn.execute(
            "UPDATE profile SET rpg_profile_json = ?, updated_at = ? WHERE id = 1",
            (serialized_rpg, resolved_now_iso),
        )
    return result


def record_study_activity(
    conn: sqlite3.Connection,
    *,
    activity_date: str | None = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently record study activity and update `last_study_date` + `streak_days` (ADR-028).

    Never mutates state when `pause_state.is_paused = 1`, when `today < prev_date`,
    or when the same calendar date was already recorded.
    """
    plan, _, _, _ = _plan_study_activity(
        conn,
        activity_date=activity_date,
        now=now,
        dry_run=dry_run,
    )
    if dry_run or not plan["mutated"]:
        return plan

    with transaction(conn):
        result = sync_study_activity_in_conn(
            conn,
            now,
            activity_date=activity_date,
            dry_run=False,
        )
        _check_foreign_keys(conn)
    return result


def _ensure_db_exists(db_path: Path) -> None:
    if not db_path.is_file():
        raise FileNotFoundError(
            f"Database file not found: '{db_path}'. Run 'db.py init' first."
        )


def _read_json_file(path: Path | str) -> dict[str, Any]:
    input_path = Path(path)
    if not input_path.is_file():
        raise FileNotFoundError(f"Input JSON file not found: {input_path}")
    raw = input_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse JSON file '{input_path}': {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"JSON file '{input_path}' must contain a top-level object.")
    return parsed


def _read_json_items_file(
    path: Path | str,
    *,
    wrapper_keys: tuple[str, ...],
) -> list[dict[str, Any]]:
    input_path = Path(path)
    if not input_path.is_file():
        raise FileNotFoundError(f"Input JSON file not found: {input_path}")
    raw = input_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse JSON file '{input_path}': {exc}") from exc

    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in wrapper_keys:
            if key in parsed:
                val = parsed[key]
                if not isinstance(val, list):
                    raise ValueError(
                        f"Key '{key}' in '{input_path}' must be a JSON array."
                    )
                return val
        return [parsed]
    raise ValueError(
        f"JSON file '{input_path}' must contain a JSON object or array."
    )


def _add_common_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    default_db: Any = argparse.SUPPRESS if suppress_defaults else DEFAULT_DB_PATH
    default_now: Any = argparse.SUPPRESS if suppress_defaults else None
    default_bool: Any = argparse.SUPPRESS if suppress_defaults else False

    parser.add_argument(
        "--db",
        type=Path,
        default=default_db,
        help="Path to the SQLite state database.",
    )
    parser.add_argument(
        "--now",
        default=default_now,
        help="Override current UTC timestamp (ISO-8601).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=default_bool,
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=default_bool,
        help="Validate and simulate without mutating the SQLite database or creating sidecars.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for db.py."""
    parser = argparse.ArgumentParser(
        prog="db.py",
        description="SQLite + FTS5 state database access layer and CLI for agy learning v2.0.0.",
    )
    _add_common_args(parser, suppress_defaults=False)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_init = subparsers.add_parser(
        "init",
        help="Initialize a virgin SQLite database from schema_v2.sql.",
    )
    _add_common_args(p_init, suppress_defaults=True)
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing database file.",
    )

    p_export = subparsers.add_parser(
        "export-snapshot",
        help="Deterministically export all logical tables as JSON or Markdown.",
    )
    _add_common_args(p_export, suppress_defaults=True)
    p_export.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Snapshot output format.",
    )
    p_export.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output file path written atomically.",
    )

    p_upsert = subparsers.add_parser(
        "upsert-curriculum",
        help="Atomically upsert curriculum entities from a JSON staging file.",
    )
    _add_common_args(p_upsert, suppress_defaults=True)
    p_upsert.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Path to the curriculum staging JSON file.",
    )
    p_upsert.add_argument(
        "--replace-syllabus",
        action="store_true",
        help="Replace syllabus topics, prerequisites, expansions, and tiers not present in staging.",
    )

    p_profile = subparsers.add_parser(
        "set-profile",
        help="Validate and update the singleton student profile.",
    )
    _add_common_args(p_profile, suppress_defaults=True)
    p_profile.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Optional JSON file containing profile updates.",
    )
    p_profile.add_argument("--student-name", dest="student_name", default=None)
    p_profile.add_argument("--language", dest="language", default=None)
    p_profile.add_argument("--language-version", dest="language_version", default=None)
    p_profile.add_argument("--goal", dest="goal", default=None)
    p_profile.add_argument("--experience-level", dest="experience_level", default=None)
    p_profile.add_argument("--pace", dest="pace", default=None)
    p_profile.add_argument("--quota-mode", dest="quota_mode", default=None)
    p_profile.add_argument(
        "--context7-library-id", dest="context7_library_id", default=None
    )
    p_profile.add_argument(
        "--initialized",
        dest="initialized",
        default=None,
        help="Boolean flag (true|false).",
    )
    p_profile.add_argument("--environment-json", dest="environment_json", default=None)
    p_profile.add_argument("--rpg-json", dest="rpg_json", default=None)

    p_metric = subparsers.add_parser(
        "log-metric",
        help="Record a telemetry entry in session_metrics.",
    )
    _add_common_args(p_metric, suppress_defaults=True)
    p_metric.add_argument(
        "--command",
        required=True,
        help="Command name to log (non-empty string).",
    )
    p_metric.add_argument("--topic-id", dest="topic_id", default=None)
    p_metric.add_argument(
        "--subagent-calls", dest="subagent_calls", type=int, default=0
    )
    p_metric.add_argument("--tokens-in", dest="tokens_in", type=int, default=0)
    p_metric.add_argument("--tokens-out", dest="tokens_out", type=int, default=0)
    p_metric.add_argument("--duration-ms", dest="duration_ms", type=int, default=0)
    p_metric.add_argument("--mode", dest="mode", default=None)
    p_metric.add_argument("--session-id", dest="session_id", default=None)
    p_metric.add_argument("--notes-json", dest="notes_json", default="{}")

    p_cur = subparsers.add_parser(
        "set-current-topic",
        help="Set or clear `meta.current_topic_id` with existence and quarantine checks.",
    )
    _add_common_args(p_cur, suppress_defaults=True)
    p_cur.add_argument(
        "--topic",
        dest="topic_id",
        default=None,
        help="Active topic ID in syllabus_topics, or 'none' to clear.",
    )
    p_cur.add_argument(
        "--clear",
        action="store_true",
        help="Clear meta.current_topic_id to NULL.",
    )

    p_theory = subparsers.add_parser(
        "record-theory",
        help="Persist theory completion and understanding check for a topic or DLC expansion.",
    )
    _add_common_args(p_theory, suppress_defaults=True)
    p_theory.add_argument("--topic", dest="topic_id", default=None, help="Topic ID.")
    p_theory.add_argument(
        "--expansion",
        dest="expansion_id",
        default=None,
        help="DLC expansion ID (transitions ready -> in_progress at score >= 90 without downgrading parent).",
    )
    p_theory.add_argument(
        "--theory-completed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether theory phase is completed.",
    )
    p_theory.add_argument(
        "--understanding-check-passed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether the conceptual understanding exam passed.",
    )
    p_theory.add_argument(
        "--score",
        type=float,
        default=None,
        help="Theory exam score percentage in [0, 100].",
    )
    p_theory.add_argument(
        "--attempts",
        dest="attempts_count",
        type=int,
        default=None,
        help="Explicit attempts_count value (>= 0).",
    )
    p_theory.add_argument(
        "--increment-attempts",
        action="store_true",
        help="Increment progress.attempts_count by 1.",
    )
    p_theory.add_argument(
        "--set-current",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Update meta.current_topic_id (defaults to true for topics, false for expansions).",
    )
    p_theory.add_argument(
        "--evidence-json",
        dest="evidence_json",
        default=None,
        help="Optional JSON object merged into progress.mastery_evidence_json['theory'].",
    )

    p_mission = subparsers.add_parser(
        "upsert-mission",
        help="Atomically insert or update practice_missions rows (single flags or JSON batch --file).",
    )
    _add_common_args(p_mission, suppress_defaults=True)
    p_mission.add_argument(
        "--file",
        dest="input_file",
        type=Path,
        default=None,
        help="JSON file containing a mission object, array, or {'missions': [...]}.",
    )
    p_mission.add_argument(
        "--id",
        "--mission-id",
        dest="mission_id",
        default=None,
        help="Mission primary key ID (optional if natural key --topic + --slug is supplied).",
    )
    p_mission.add_argument("--topic", dest="topic_id", default=None, help="Topic ID FK.")
    p_mission.add_argument(
        "--expansion",
        dest="expansion_id",
        default=None,
        help="Optional expansion ID FK, or 'none' to clear.",
    )
    p_mission.add_argument(
        "--mission-type",
        dest="mission_type",
        choices=VALID_MISSION_TYPES,
        default=None,
        help="Closed mission type enum.",
    )
    p_mission.add_argument("--title", default=None, help="Mission title.")
    p_mission.add_argument("--slug", default=None, help="Mission slug.")
    p_mission.add_argument("--path", default=None, help="Workspace path to the mission directory/file.")
    p_mission.add_argument(
        "--status",
        choices=VALID_MISSION_STATUSES,
        default=None,
        help="Closed mission status enum.",
    )
    p_mission.add_argument(
        "--emrn-grade",
        dest="emrn_grade",
        choices=(*VALID_EMRN_GRADES, "none"),
        default=None,
        help="EMRN rubric grade (E, M, R, N) or 'none' to clear.",
    )
    p_mission.add_argument("--score", type=float, default=None, help="Score percentage in [0, 100].")
    p_mission.add_argument(
        "--attempts",
        dest="attempts_count",
        type=int,
        default=None,
        help="Explicit attempts_count value (>= 0).",
    )
    p_mission.add_argument(
        "--increment-attempts",
        action="store_true",
        help="Increment attempts_count by 1.",
    )
    p_mission.add_argument("--hints-used", dest="hints_used", type=int, default=None)
    p_mission.add_argument(
        "--completed-at",
        dest="completed_at",
        default=None,
        help="ISO-8601 completion timestamp or 'none' to clear.",
    )
    p_mission.add_argument("--metadata-json", dest="metadata_json", default=None)

    p_best = subparsers.add_parser(
        "upsert-bestiary",
        help="Atomically insert or update a recurring bug entry in bestiary.",
    )
    _add_common_args(p_best, suppress_defaults=True)
    p_best.add_argument("--bug-id", dest="bug_id", required=True, help="Unique bug_id primary key.")
    p_best.add_argument(
        "--topic",
        dest="topic_id",
        default=None,
        help="Optional topic_id FK, or 'none' to clear.",
    )
    p_best.add_argument("--title", default=None, help="Short descriptive title of the bug.")
    p_best.add_argument("--category", default=None, help="Bug category (default: general).")
    p_best.add_argument("--symptom", default=None, help="Observable symptom.")
    p_best.add_argument("--root-cause", dest="root_cause", default=None, help="Root cause.")
    p_best.add_argument("--prevention-rule", dest="prevention_rule", default=None, help="Prevention rule.")
    p_best.add_argument(
        "--status",
        choices=VALID_BESTIARY_STATUSES,
        default=None,
        help="Closed bestiary status (active, contained, defeated).",
    )
    p_best.add_argument("--occurrences", type=int, default=None, help="Explicit occurrence count (>= 0).")
    p_best.add_argument(
        "--increment-occurrences",
        action="store_true",
        help="Increment occurrences by 1 and refresh last_seen_at.",
    )
    p_best.add_argument("--last-seen-at", dest="last_seen_at", default=None, help="ISO-8601 last_seen_at.")
    p_best.add_argument(
        "--next-attack-at",
        dest="next_attack_at",
        default=None,
        help="ISO-8601 next_attack_at or 'none' to clear.",
    )
    p_best.add_argument("--attack-count", dest="attack_count", type=int, default=None)
    p_best.add_argument(
        "--record-attack",
        action="store_true",
        help="Increment attack_count by 1 and record last_attacked_at in metadata_json.",
    )
    p_best.add_argument(
        "--last-attacked-at",
        dest="last_attacked_at",
        default=None,
        help="ISO-8601 timestamp stored in metadata_json['last_attacked_at'] (or 'none' to clear).",
    )
    p_best.add_argument(
        "--defeated-at",
        dest="defeated_at",
        default=None,
        help="ISO-8601 defeated_at or 'none' to clear.",
    )
    p_best.add_argument("--metadata-json", dest="metadata_json", default=None)

    p_gloss = subparsers.add_parser(
        "upsert-glossary",
        help="Atomically insert or update glossary terms (single flags or JSON batch --file).",
    )
    _add_common_args(p_gloss, suppress_defaults=True)
    p_gloss.add_argument(
        "--file",
        dest="input_file",
        type=Path,
        default=None,
        help="JSON file containing a term object, array, or {'glossary'|'terms': [...]}.",
    )
    p_gloss.add_argument("--term", default=None, help="Unique glossary term primary key.")
    p_gloss.add_argument("--definition", default=None, help="Concise definition.")
    p_gloss.add_argument("--id", dest="term_id", default=None, help="Optional unique glossary ID.")
    p_gloss.add_argument("--topic", dest="topic_id", default=None, help="Optional topic_id FK or 'none'.")
    p_gloss.add_argument("--example", default=None, help="Optional usage example.")
    p_gloss.add_argument("--category", default=None, help="Optional category tag.")

    p_boss = subparsers.add_parser(
        "upsert-boss-fight",
        help="Atomically insert or update boss_fights with strict mastery gate checks for 'passed'.",
    )
    _add_common_args(p_boss, suppress_defaults=True)
    p_boss.add_argument("--tier", type=int, required=True, help="Syllabus tier index (0..8).")
    p_boss.add_argument("--id", dest="boss_id", default=None, help="Optional boss_fights ID (default: tier-<N>).")
    p_boss.add_argument("--title", default=None, help="Boss fight title.")
    p_boss.add_argument("--slug", default=None, help="Boss project slug stored in metadata_json.")
    p_boss.add_argument(
        "--project-path",
        dest="project_path",
        default=None,
        help="Workspace project path stored in metadata_json.",
    )
    p_boss.add_argument(
        "--status",
        choices=VALID_BOSS_STATUSES,
        default=None,
        help="Closed boss status (locked, ready, in_progress, passed, failed).",
    )
    p_boss.add_argument("--score", type=float, default=None, help="Boss score percentage in [0, 100].")
    p_boss.add_argument(
        "--defense-passed",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Whether the Boss Fight conceptual defense passed (required for --status passed).",
    )
    p_boss.add_argument(
        "--attempts",
        dest="attempts_count",
        type=int,
        default=None,
        help="Explicit attempts_count value (>= 0).",
    )
    p_boss.add_argument(
        "--increment-attempts",
        action="store_true",
        help="Increment attempts_count by 1.",
    )
    p_boss.add_argument("--card-version", dest="card_version", type=int, default=None)
    p_boss.add_argument("--passed-at", dest="passed_at", default=None, help="ISO-8601 passed_at timestamp.")
    p_boss.add_argument("--metadata-json", dest="metadata_json", default=None)

    p_act = subparsers.add_parser(
        "record-study-activity",
        help="Idempotently update meta.last_study_date and profile.rpg_profile_json streak_days (ADR-028).",
    )
    _add_common_args(p_act, suppress_defaults=True)
    p_act.add_argument(
        "--date",
        dest="activity_date",
        default=None,
        help="Optional calendar date YYYY-MM-DD (defaults to UTC date from --now).",
    )

    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _emit_json(payload: dict[str, Any], *, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    target.write(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def _run_subcommand(args: argparse.Namespace) -> int:
    subcmd = args.subcommand

    if subcmd == "init":
        result = init_db(args.db, force=args.force)
        if args.json:
            _emit_json(result)
        else:
            sys.stdout.write(
                f"Initialized database at {result['db_path']} "
                f"(schema v{result['schema_version']}, {result['table_count']} logical tables).\n"
            )
        return 0

    if subcmd == "export-snapshot":
        snapshot = export_snapshot(args.db)
        if args.format == "json":
            rendered = json.dumps(snapshot, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        else:
            rendered = render_snapshot_markdown(snapshot)

        if args.output is not None:
            written = atomic_write_text(args.output, rendered)
            if args.json:
                _emit_json(
                    {
                        "ok": True,
                        "command": "export-snapshot",
                        "format": args.format,
                        "output": str(written),
                        "bytes": len(rendered.encode("utf-8")),
                    }
                )
            else:
                sys.stdout.write(f"Exported {args.format} snapshot to {written}\n")
        else:
            sys.stdout.write(rendered)
        return 0

    if subcmd == "upsert-curriculum":
        _ensure_db_exists(args.db)
        payload = _read_json_file(args.input)
        conn = connect(args.db, readonly=False)
        try:
            result = upsert_curriculum(
                conn,
                payload,
                replace_syllabus=args.replace_syllabus,
                dry_run=args.dry_run,
            )
        finally:
            _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            sys.stdout.write(
                f"Curriculum upsert ({mode_label}): "
                f"topics={result['counts']['syllabus_topics']}, "
                f"concepts={result['counts']['concepts']}, "
                f"fts_indexed={result['counts']['fts_indexed']}.\n"
            )
        return 0

    if subcmd == "set-profile":
        _ensure_db_exists(args.db)
        updates: dict[str, Any] = {}
        if args.input is not None:
            updates.update(_read_json_file(args.input))

        cli_fields = (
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
        )
        for field in cli_fields:
            val = getattr(args, field)
            if val is not None:
                updates[field] = val
        if args.rpg_json is not None:
            updates.pop("rpg_profile_json", None)
            updates["rpg_json"] = args.rpg_json

        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = set_profile(conn, updates, now=args.now, dry_run=True)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = set_profile(conn, updates, now=args.now, dry_run=False)
            finally:
                _checkpoint_and_close(conn)

        if args.json:
            _emit_json(result)
        else:
            profile = result["profile"]
            sys.stdout.write(
                f"Updated profile (initialized={bool(profile.get('initialized', 0))}, "
                f"student_name={profile.get('student_name')!r}, "
                f"quota_mode={profile.get('quota_mode')!r}).\n"
            )
        return 0

    if subcmd == "log-metric":
        _ensure_db_exists(args.db)
        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = log_metric(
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
                    now=args.now,
                    dry_run=True,
                )
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = log_metric(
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
                    now=args.now,
                    dry_run=False,
                )
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            sys.stdout.write(
                f"Logged metric id={result['id']} for command '{args.command}'.\n"
            )
        return 0

    if subcmd == "set-current-topic":
        _ensure_db_exists(args.db)
        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = set_current_topic(
                    conn,
                    topic_id=args.topic_id,
                    clear=args.clear,
                    now=args.now,
                    dry_run=True,
                )
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = set_current_topic(
                    conn,
                    topic_id=args.topic_id,
                    clear=args.clear,
                    now=args.now,
                    dry_run=False,
                )
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            sys.stdout.write(
                f"Current topic ({mode_label}): "
                f"{result['previous_topic_id']!r} -> {result['current_topic_id']!r}\n"
            )
        return 0

    if subcmd == "record-theory":
        _ensure_db_exists(args.db)
        kwargs = {
            "topic_id": args.topic_id,
            "expansion_id": args.expansion_id,
            "theory_completed": args.theory_completed,
            "understanding_check_passed": args.understanding_check_passed,
            "score_percent": args.score,
            "attempts_count": args.attempts_count,
            "increment_attempts": args.increment_attempts,
            "set_current": args.set_current,
            "evidence_json": args.evidence_json,
            "now": args.now,
        }
        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = record_theory(conn, **kwargs, dry_run=True)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = record_theory(conn, **kwargs, dry_run=False)
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            target = result.get("expansion_id") or result.get("topic_id")
            sys.stdout.write(
                f"Theory recorded ({mode_label}) [{result['mode']}:{target}]: "
                f"{result['status_before']} -> {result['status_after']} "
                f"(theory={result['theory_completed']}, check={result['understanding_check_passed']}).\n"
            )
        return 0

    if subcmd == "upsert-mission":
        _ensure_db_exists(args.db)
        has_single = any(
            getattr(args, attr) is not None
            for attr in (
                "mission_id",
                "topic_id",
                "expansion_id",
                "mission_type",
                "title",
                "slug",
                "path",
                "status",
                "emrn_grade",
                "score",
                "attempts_count",
                "hints_used",
                "completed_at",
                "metadata_json",
            )
        ) or bool(args.increment_attempts)
        if args.input_file is not None and has_single:
            raise ValueError(
                "Cannot combine '--file' with individual mission flags."
            )
        if args.input_file is not None:
            items = _read_json_items_file(args.input_file, wrapper_keys=("missions",))
        elif has_single:
            single: dict[str, Any] = {}
            if args.mission_id is not None:
                single["id"] = args.mission_id
            if args.topic_id is not None:
                single["topic_id"] = args.topic_id
            if args.expansion_id is not None:
                single["expansion_id"] = args.expansion_id
            if args.mission_type is not None:
                single["mission_type"] = args.mission_type
            if args.title is not None:
                single["title"] = args.title
            if args.slug is not None:
                single["slug"] = args.slug
            if args.path is not None:
                single["path"] = args.path
            if args.status is not None:
                single["status"] = args.status
            if args.emrn_grade is not None:
                single["emrn_grade"] = args.emrn_grade
            if args.score is not None:
                single["score_percent"] = args.score
            if args.attempts_count is not None:
                single["attempts_count"] = args.attempts_count
            if args.increment_attempts:
                single["increment_attempts"] = True
            if args.hints_used is not None:
                single["hints_used"] = args.hints_used
            if args.completed_at is not None:
                single["completed_at"] = args.completed_at
            if args.metadata_json is not None:
                single["metadata_json"] = args.metadata_json
            items = [single]
        else:
            raise ValueError(
                "Specify '--file <json>' or individual mission flags (e.g. '--id', '--topic', '--title')."
            )

        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = upsert_missions(conn, items, now=args.now, dry_run=True)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = upsert_missions(conn, items, now=args.now, dry_run=False)
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            sys.stdout.write(
                f"Practice mission upsert ({mode_label}): {result['count']} mission(s).\n"
            )
        return 0

    if subcmd == "upsert-bestiary":
        _ensure_db_exists(args.db)
        kwargs = {
            "bug_id": args.bug_id,
            "topic_id": args.topic_id,
            "topic_specified": args.topic_id is not None,
            "title": args.title,
            "category": args.category,
            "symptom": args.symptom,
            "root_cause": args.root_cause,
            "prevention_rule": args.prevention_rule,
            "status": args.status,
            "occurrences": args.occurrences,
            "increment_occurrences": args.increment_occurrences,
            "last_seen_at": args.last_seen_at,
            "next_attack_at": args.next_attack_at,
            "next_attack_specified": args.next_attack_at is not None,
            "attack_count": args.attack_count,
            "record_attack": args.record_attack,
            "last_attacked_at": args.last_attacked_at,
            "defeated_at": args.defeated_at,
            "defeated_specified": args.defeated_at is not None,
            "metadata_json": args.metadata_json,
            "now": args.now,
        }
        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = upsert_bestiary(conn, **kwargs, dry_run=True)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = upsert_bestiary(conn, **kwargs, dry_run=False)
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            entry = result["entry"]
            sys.stdout.write(
                f"Bestiary {result['action']} ({mode_label}): "
                f"{entry['bug_id']} [{entry['status']}] occurrences={entry['occurrences']}.\n"
            )
        return 0

    if subcmd == "upsert-glossary":
        _ensure_db_exists(args.db)
        has_single = any(
            getattr(args, attr) is not None
            for attr in ("term", "definition", "term_id", "topic_id", "example", "category")
        )
        if args.input_file is not None and has_single:
            raise ValueError(
                "Cannot combine '--file' with individual glossary flags."
            )
        if args.input_file is not None:
            items = _read_json_items_file(
                args.input_file, wrapper_keys=("glossary", "terms")
            )
        elif has_single:
            single_g: dict[str, Any] = {}
            if args.term is not None:
                single_g["term"] = args.term
            if args.definition is not None:
                single_g["definition"] = args.definition
            if args.term_id is not None:
                single_g["id"] = args.term_id
            if args.topic_id is not None:
                single_g["topic_id"] = args.topic_id
            if args.example is not None:
                single_g["example"] = args.example
            if args.category is not None:
                single_g["category"] = args.category
            items = [single_g]
        else:
            raise ValueError(
                "Specify '--file <json>' or '--term <term> --definition <text>'."
            )

        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = upsert_glossary(conn, items, now=args.now, dry_run=True)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = upsert_glossary(conn, items, now=args.now, dry_run=False)
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            sys.stdout.write(
                f"Glossary upsert ({mode_label}): {result['count']} term(s).\n"
            )
        return 0

    if subcmd == "upsert-boss-fight":
        _ensure_db_exists(args.db)
        kwargs = {
            "tier": args.tier,
            "boss_id": args.boss_id,
            "title": args.title,
            "slug": args.slug,
            "project_path": args.project_path,
            "status": args.status,
            "score_percent": args.score,
            "defense_passed": args.defense_passed,
            "attempts_count": args.attempts_count,
            "increment_attempts": args.increment_attempts,
            "card_version": args.card_version,
            "passed_at": args.passed_at,
            "metadata_json": args.metadata_json,
            "now": args.now,
        }
        if args.dry_run:
            with closing(connect(args.db, readonly=True)) as conn:
                result = upsert_boss_fight(conn, **kwargs, dry_run=True)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = upsert_boss_fight(conn, **kwargs, dry_run=False)
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else "committed"
            boss = result["boss_fight"]
            sys.stdout.write(
                f"Boss fight {result['action']} ({mode_label}): "
                f"{boss['id']} (tier={boss['tier']}) [{boss['status']}].\n"
            )
        return 0

    if subcmd == "record-study-activity":
        _ensure_db_exists(args.db)
        with closing(connect(args.db, readonly=True)) as ro_conn:
            preview = record_study_activity(
                ro_conn,
                activity_date=args.activity_date,
                now=args.now,
                dry_run=True,
            )
        if args.dry_run or not preview["mutated"]:
            result = dict(preview)
            result["dry_run"] = bool(args.dry_run)
        else:
            conn = connect(args.db, readonly=False)
            try:
                result = record_study_activity(
                    conn,
                    activity_date=args.activity_date,
                    now=args.now,
                    dry_run=False,
                )
            finally:
                _checkpoint_and_close(conn)
        if args.json:
            _emit_json(result)
        else:
            mode_label = "dry-run" if result["dry_run"] else ("committed" if result["committed"] else "skipped")
            sys.stdout.write(
                f"Study activity ({mode_label}): date={result['date']} "
                f"streak={result['streak_days']} (reason={result['skipped_reason']}).\n"
            )
        return 0

    raise ValueError(f"Unsupported subcommand: {subcmd}")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    want_json = bool(getattr(args, "json", False))

    try:
        return _run_subcommand(args)
    except (ValueError, FileNotFoundError, FileExistsError, RuntimeError, sqlite3.Error) as exc:
        if want_json:
            _emit_json(
                {
                    "ok": False,
                    "command": getattr(args, "subcommand", None),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                stream=sys.stderr,
            )
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
