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
from datetime import datetime, timezone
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

            if chapters is not None:
                for idx, item in enumerate(chapters):
                    chapter_id = _require_non_empty_str(
                        item.get("id"), f"chapters[{idx}].id"
                    )
                    book_id = _require_non_empty_str(
                        item.get("book_id"), f"chapters[{idx}].book_id"
                    )
                    relative_path = _require_non_empty_str(
                        item.get("relative_path"), f"chapters[{idx}].relative_path"
                    )
                    stem = (
                        _require_non_empty_str(item.get("stem"), f"chapters[{idx}].stem")
                        if "stem" in item and item["stem"] is not None
                        else Path(relative_path).stem
                    )
                    sha256 = _optional_str(item.get("sha256"), f"chapters[{idx}].sha256")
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
                            stem = excluded.stem,
                            sha256 = excluded.sha256,
                            needs_llm_review = excluded.needs_llm_review,
                            formatted_at = excluded.formatted_at,
                            metadata_json = excluded.metadata_json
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
                    source_refs_json = normalize_json_text(
                        item.get("source_refs_json"),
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
                    source_ref = _optional_str(
                        item.get("source_ref"), f"subconcepts[{idx}].source_ref"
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
    }


def set_profile(
    conn: sqlite3.Connection,
    updates: dict[str, Any],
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

    now = utc_now_iso()
    with transaction(conn):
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
                now,
            ),
        )
        conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now,))
        updated_row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()

    return {
        "ok": True,
        "command": "set-profile",
        "profile": dict(updated_row) if updated_row is not None else {},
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
    now = utc_now_iso()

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
                now,
            ),
        )
        metric_id = int(cur.lastrowid)

    return {
        "ok": True,
        "command": "log-metric",
        "id": metric_id,
        "recorded_at": now,
    }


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


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for db.py."""
    parser = argparse.ArgumentParser(
        prog="db.py",
        description="SQLite + FTS5 state database access layer and CLI for agy learning v2.0.0.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_init = subparsers.add_parser(
        "init",
        help="Initialize a virgin SQLite database from schema_v2.sql.",
    )
    p_init.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Target SQLite database path.",
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing database file.",
    )
    p_init.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_export = subparsers.add_parser(
        "export-snapshot",
        help="Deterministically export all logical tables as JSON or Markdown.",
    )
    p_export.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Source SQLite database path.",
    )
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
    p_upsert.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Target SQLite database path.",
    )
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
    p_upsert.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and execute inside a transaction, then roll back without mutating the DB.",
    )
    p_upsert.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_profile = subparsers.add_parser(
        "set-profile",
        help="Validate and update the singleton student profile.",
    )
    p_profile.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Target SQLite database path.",
    )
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
    p_profile.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_metric = subparsers.add_parser(
        "log-metric",
        help="Record a telemetry entry in session_metrics.",
    )
    p_metric.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Target SQLite database path.",
    )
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
    p_metric.add_argument(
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
            sys.stdout.write(f"Exported {args.format} snapshot to {written}\n")
        else:
            sys.stdout.write(rendered)
        return 0

    if subcmd == "upsert-curriculum":
        _ensure_db_exists(args.db)
        payload = _read_json_file(args.input)
        with closing(connect(args.db, readonly=False)) as conn:
            result = upsert_curriculum(
                conn,
                payload,
                replace_syllabus=args.replace_syllabus,
                dry_run=args.dry_run,
            )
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

        with closing(connect(args.db, readonly=False)) as conn:
            result = set_profile(conn, updates)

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
        with closing(connect(args.db, readonly=False)) as conn:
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
            )
        if args.json:
            _emit_json(result)
        else:
            sys.stdout.write(
                f"Logged metric id={result['id']} for command '{args.command}'.\n"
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
