"""SQLite-only state integrity validator for agy learning v2.0.0.

Performs read-only structural, referential, singleton, enum, JSON payload,
FTS5 parity, and cross-table coherence checks against `.engine/state/engine.db`.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402

_JSON_COLUMN_SPECS: tuple[tuple[str, str, str, type[Any], bool], ...] = (
    # (table, pk_column, json_column, expected_root_type, nullable)
    ("meta", "id", "allowed_concepts_json", list, False),
    ("meta", "id", "forbidden_concepts_json", list, False),
    ("meta", "id", "recommended_next_json", dict, True),
    ("profile", "id", "environment_json", dict, False),
    ("profile", "id", "rpg_profile_json", dict, False),
    ("books", "id", "metadata_json", dict, False),
    ("chapters", "id", "metadata_json", dict, False),
    ("concepts", "id", "source_refs_json", list, False),
    ("syllabus_topics", "id", "metadata_json", dict, False),
    ("expansions", "id", "prerequisite_topic_ids_json", list, False),
    ("expansions", "id", "subconcepts_json", list, False),
    ("progress", "topic_id", "mastery_evidence_json", dict, False),
    ("practice_missions", "id", "metadata_json", dict, False),
    ("bestiary", "bug_id", "metadata_json", dict, False),
    ("boss_fights", "id", "metadata_json", dict, False),
    ("session_metrics", "id", "notes_json", dict, False),
)

_ENUM_SPECS: tuple[tuple[str, str, str, tuple[str, ...], bool], ...] = (
    # (table, pk_column, column, allowed_values, nullable)
    ("profile", "id", "experience_level", db.VALID_EXPERIENCE_LEVELS, True),
    ("profile", "id", "pace", db.VALID_PACES, True),
    ("profile", "id", "quota_mode", db.VALID_QUOTA_MODES, False),
    ("concepts", "id", "depth", db.VALID_DEPTHS, False),
    ("syllabus_topics", "id", "depth", db.VALID_DEPTHS, False),
    ("syllabus_topics", "id", "status", db.VALID_TOPIC_STATUSES, False),
    ("expansions", "id", "status", db.VALID_EXPANSION_STATUSES, False),
    ("progress", "topic_id", "status", db.VALID_TOPIC_STATUSES, False),
    ("progress", "topic_id", "emrn_grade", db.VALID_EMRN_GRADES, True),
    ("progress", "topic_id", "last_route", db.VALID_ROUTES, True),
    ("practice_missions", "id", "emrn_grade", db.VALID_EMRN_GRADES, True),
    ("fsrs_cards", "topic_id", "state", db.VALID_FSRS_STATES, False),
    ("fsrs_review_history", "id", "state_before", db.VALID_FSRS_STATES, False),
    ("fsrs_review_history", "id", "state_after", db.VALID_FSRS_STATES, False),
    ("debts", "id", "status", db.VALID_DEBT_STATUSES, False),
    ("bestiary", "bug_id", "status", db.VALID_BESTIARY_STATUSES, False),
    ("boss_fights", "id", "status", db.VALID_BOSS_STATUSES, False),
)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_singletons(
    conn: sqlite3.Connection,
    present_tables: set[str],
    errors: list[str],
) -> tuple[str | None, str | None]:
    """Validate singleton tables meta, profile, and pause_state.

    Returns `(schema_version, current_topic_id)` from `meta` if available.
    """
    schema_version: str | None = None
    current_topic_id: str | None = None

    if "meta" in present_tables:
        meta_rows = conn.execute("SELECT * FROM meta").fetchall()
        if len(meta_rows) != 1:
            errors.append(
                f"Singleton table 'meta' must contain exactly 1 row, found {len(meta_rows)}."
            )
        else:
            meta = meta_rows[0]
            if meta["id"] != 1:
                errors.append(
                    f"Singleton table 'meta' row must have id=1, found id={meta['id']!r}."
                )
            schema_version = (
                str(meta["schema_version"]) if meta["schema_version"] is not None else None
            )
            if schema_version != db.SCHEMA_VERSION:
                errors.append(
                    f"Invalid meta.schema_version: expected '{db.SCHEMA_VERSION}', "
                    f"found {schema_version!r}."
                )
            if meta["syllabus_ordered"] not in (0, 1):
                errors.append(
                    f"Invalid meta.syllabus_ordered: expected 0 or 1, "
                    f"found {meta['syllabus_ordered']!r}."
                )
            if meta["current_topic_id"] is not None:
                current_topic_id = str(meta["current_topic_id"])

    if "profile" in present_tables:
        profile_rows = conn.execute("SELECT * FROM profile").fetchall()
        if len(profile_rows) != 1:
            errors.append(
                f"Singleton table 'profile' must contain exactly 1 row, found {len(profile_rows)}."
            )
        else:
            profile = profile_rows[0]
            if profile["id"] != 1:
                errors.append(
                    f"Singleton table 'profile' row must have id=1, found id={profile['id']!r}."
                )
            initialized = profile["initialized"]
            if initialized not in (0, 1):
                errors.append(
                    f"Invalid profile.initialized: expected 0 or 1, found {initialized!r}."
                )
            elif initialized == 1:
                student_name = profile["student_name"]
                if not isinstance(student_name, str) or not student_name.strip():
                    errors.append(
                        "ADR-014 violation: profile.initialized is 1 but "
                        "profile.student_name is null or empty."
                    )

    if "pause_state" in present_tables:
        pause_rows = conn.execute("SELECT * FROM pause_state").fetchall()
        if len(pause_rows) != 1:
            errors.append(
                "Singleton table 'pause_state' must contain exactly 1 row, "
                f"found {len(pause_rows)}."
            )
        else:
            pause = pause_rows[0]
            if pause["id"] != 1:
                errors.append(
                    f"Singleton table 'pause_state' row must have id=1, found id={pause['id']!r}."
                )
            if pause["is_paused"] not in (0, 1):
                errors.append(
                    f"Invalid pause_state.is_paused: expected 0 or 1, found {pause['is_paused']!r}."
                )
            reint_active = pause["reintegration_active"]
            reint_day = pause["reintegration_day"]
            if reint_active not in (0, 1):
                errors.append(
                    "Invalid pause_state.reintegration_active: expected 0 or 1, "
                    f"found {reint_active!r}."
                )
            if reint_day is not None and (
                isinstance(reint_day, bool) or reint_day not in (1, 2, 3)
            ):
                errors.append(
                    "Invalid pause_state.reintegration_day: expected null or 1|2|3, "
                    f"found {reint_day!r}."
                )
            if reint_active == 1 and (
                isinstance(reint_day, bool) or reint_day not in (1, 2, 3)
            ):
                errors.append(
                    "Invalid pause_state: reintegration_active is 1 but "
                    f"reintegration_day is {reint_day!r} (expected 1, 2, or 3)."
                )

    return schema_version, current_topic_id


def _check_enums(
    conn: sqlite3.Connection,
    present_tables: set[str],
    errors: list[str],
) -> None:
    """Defensively verify all closed enum and bounded integer fields."""
    for table, pk_col, col, allowed, nullable in _ENUM_SPECS:
        if table not in present_tables:
            continue
        rows = conn.execute(f"SELECT {pk_col}, {col} FROM {table}").fetchall()
        for row in rows:
            val = row[col]
            if val is None:
                if not nullable:
                    errors.append(
                        f"Null value in non-nullable enum {table}.{col} "
                        f"({pk_col}={row[pk_col]!r}); expected one of {allowed}."
                    )
                continue
            if not isinstance(val, str) or val not in allowed:
                errors.append(
                    f"Invalid enum value in {table}.{col} ({pk_col}={row[pk_col]!r}): "
                    f"{val!r}; expected one of {allowed}."
                )

    if "fsrs_review_history" in present_tables:
        rows = conn.execute("SELECT id, rating FROM fsrs_review_history").fetchall()
        for row in rows:
            rating = row["rating"]
            if isinstance(rating, bool) or not isinstance(rating, int) or not (1 <= rating <= 4):
                errors.append(
                    f"Invalid fsrs_review_history.rating (id={row['id']!r}): "
                    f"{rating!r}; expected integer in 1..4."
                )

    if "syllabus_tiers" in present_tables:
        rows = conn.execute("SELECT tier FROM syllabus_tiers").fetchall()
        for row in rows:
            tier = row["tier"]
            if isinstance(tier, bool) or not isinstance(tier, int) or not (0 <= tier <= 8):
                errors.append(
                    f"Invalid syllabus_tiers.tier: {tier!r}; expected integer in 0..8."
                )

    if "syllabus_topics" in present_tables:
        rows = conn.execute(
            "SELECT id, tier, is_quarantined FROM syllabus_topics"
        ).fetchall()
        for row in rows:
            tier = row["tier"]
            if isinstance(tier, bool) or not isinstance(tier, int) or not (0 <= tier <= 8):
                errors.append(
                    f"Invalid syllabus_topics.tier (id={row['id']!r}): "
                    f"{tier!r}; expected integer in 0..8."
                )
            if row["is_quarantined"] not in (0, 1):
                errors.append(
                    f"Invalid syllabus_topics.is_quarantined (id={row['id']!r}): "
                    f"{row['is_quarantined']!r}; expected 0 or 1."
                )


def _check_json_columns(
    conn: sqlite3.Connection,
    present_tables: set[str],
    errors: list[str],
) -> None:
    """Validate syntax and expected root JSON type for all *_json columns."""
    for table, pk_col, col, expected_type, nullable in _JSON_COLUMN_SPECS:
        if table not in present_tables:
            continue
        rows = conn.execute(f"SELECT {pk_col}, {col} FROM {table}").fetchall()
        expected_name = expected_type.__name__
        for row in rows:
            raw = row[col]
            if raw is None:
                if not nullable:
                    errors.append(
                        f"Null value in non-nullable JSON column {table}.{col} "
                        f"({pk_col}={row[pk_col]!r})."
                    )
                continue
            if not isinstance(raw, str):
                errors.append(
                    f"Non-text value in JSON column {table}.{col} "
                    f"({pk_col}={row[pk_col]!r}): {type(raw).__name__}."
                )
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                errors.append(
                    f"Malformed JSON in {table}.{col} ({pk_col}={row[pk_col]!r}): {exc}."
                )
                continue
            if not isinstance(parsed, expected_type):
                errors.append(
                    f"Invalid JSON root type in {table}.{col} ({pk_col}={row[pk_col]!r}): "
                    f"expected {expected_name}, got {type(parsed).__name__}."
                )


def _check_fts_parity(
    conn: sqlite3.Connection,
    present_tables: set[str],
    errors: list[str],
) -> None:
    """Verify exact 1:1 concept ID parity between concepts and concepts_fts."""
    if "concepts" not in present_tables or "concepts_fts" not in present_tables:
        return

    concept_ids = [
        str(row["id"]) for row in conn.execute("SELECT id FROM concepts").fetchall()
    ]
    fts_ids = [
        str(row["concept_id"])
        for row in conn.execute("SELECT concept_id FROM concepts_fts").fetchall()
    ]

    concept_set = set(concept_ids)
    fts_counter = Counter(fts_ids)
    fts_set = set(fts_counter.keys())

    duplicates = sorted(cid for cid, count in fts_counter.items() if count > 1)
    if duplicates:
        errors.append(
            "FTS5 parity violation: duplicate concept_id(s) in concepts_fts: "
            + ", ".join(duplicates)
        )

    missing_in_fts = sorted(concept_set - fts_set)
    if missing_in_fts:
        errors.append(
            "FTS5 parity violation: concept(s) missing from concepts_fts: "
            + ", ".join(missing_in_fts)
        )

    orphaned_in_fts = sorted(fts_set - concept_set)
    if orphaned_in_fts:
        errors.append(
            "FTS5 parity violation: orphaned concept_id(s) in concepts_fts: "
            + ", ".join(orphaned_in_fts)
        )

    if len(concept_ids) != len(fts_ids) and not (
        duplicates or missing_in_fts or orphaned_in_fts
    ):
        errors.append(
            f"FTS5 parity violation: concepts count ({len(concept_ids)}) != "
            f"concepts_fts count ({len(fts_ids)})."
        )


def _check_cross_table_coherence(
    conn: sqlite3.Connection,
    present_tables: set[str],
    current_topic_id: str | None,
    errors: list[str],
) -> None:
    """Validate cross-table invariants across meta, syllabus_topics, and progress."""
    if "syllabus_topics" in present_tables:
        topic_rows = conn.execute(
            "SELECT id, depth, status, is_quarantined FROM syllabus_topics"
        ).fetchall()
        topic_ids = {str(row["id"]) for row in topic_rows}

        if current_topic_id is not None and current_topic_id not in topic_ids:
            errors.append(
                f"Coherence violation: meta.current_topic_id '{current_topic_id}' "
                "does not exist in syllabus_topics."
            )

        for row in topic_rows:
            tid = str(row["id"])
            depth = row["depth"]
            status = row["status"]
            is_q = row["is_quarantined"]

            if is_q == 1:
                if depth != "teaser" or status != "deferred_teaser":
                    errors.append(
                        f"Coherence violation in syllabus_topics (id={tid!r}): "
                        f"is_quarantined=1 requires depth='teaser' and "
                        f"status='deferred_teaser', found depth={depth!r}, status={status!r}."
                    )
            if status == "deferred_teaser" and is_q != 1:
                errors.append(
                    f"Coherence violation in syllabus_topics (id={tid!r}): "
                    f"status='deferred_teaser' requires is_quarantined=1, found {is_q!r}."
                )

    if "progress" in present_tables:
        prog_rows = conn.execute(
            "SELECT topic_id, score_percent, mastery_gate_threshold FROM progress"
        ).fetchall()
        for row in prog_rows:
            tid = str(row["topic_id"])
            score = row["score_percent"]
            if score is not None:
                if not _is_number(score) or not (0.0 <= float(score) <= 100.0):
                    errors.append(
                        f"Coherence violation in progress (topic_id={tid!r}): "
                        f"score_percent must be in [0, 100], found {score!r}."
                    )
            gate = row["mastery_gate_threshold"]
            if not _is_number(gate) or not (0.0 < float(gate) <= 1.0):
                errors.append(
                    f"Coherence violation in progress (topic_id={tid!r}): "
                    f"mastery_gate_threshold must be in (0, 1], found {gate!r}."
                )


def validate_database(db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, Any]:
    """Run all read-only integrity and state validation checks on a SQLite DB."""
    path = Path(db_path)
    errors: list[str] = []
    warnings: list[str] = []
    counts: dict[str, int] = {}
    schema_version: str | None = None
    table_count = 0

    if not path.is_file():
        return {
            "ok": False,
            "status": "missing",
            "db_path": str(path),
            "schema_version": None,
            "table_count": 0,
            "counts": {},
            "errors": [f"Database file not found: {path}"],
            "warnings": [],
            "sidecars_present": bool(db.get_sidecars(path)),
        }

    try:
        with closing(db.connect(path, readonly=True)) as conn:
            # Confirm the file is a readable SQLite database before running checks.
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()

            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            if len(integrity_rows) != 1 or str(integrity_rows[0][0]).lower() != "ok":
                for row in integrity_rows:
                    errors.append(f"SQLite integrity_check failed: {row[0]}")

            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            for row in fk_rows:
                errors.append(
                    f"Foreign key violation in table '{row[0]}' "
                    f"(rowid={row[1]}, parent='{row[2]}', fkid={row[3]})."
                )

            logical_tables = db.list_logical_tables(conn)
            table_count = len(logical_tables)
            present_set = set(logical_tables)
            expected_set = set(db.LOGICAL_TABLES)

            missing_tables = sorted(expected_set - present_set)
            extra_tables = sorted(present_set - expected_set)
            if missing_tables:
                errors.append(
                    "Missing required logical table(s): " + ", ".join(missing_tables)
                )
            if extra_tables:
                errors.append(
                    "Unexpected extra logical table(s): " + ", ".join(extra_tables)
                )

            ordered_tables = [t for t in db.LOGICAL_TABLES if t in present_set] + extra_tables
            for table_name in ordered_tables:
                row_count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
                counts[table_name] = int(row_count)

            schema_version, current_topic_id = _check_singletons(
                conn, present_set, errors
            )
            _check_enums(conn, present_set, errors)
            _check_json_columns(conn, present_set, errors)
            _check_fts_parity(conn, present_set, errors)
            _check_cross_table_coherence(conn, present_set, current_topic_id, errors)
    except (FileNotFoundError, sqlite3.DatabaseError, OSError) as exc:
        return {
            "ok": False,
            "status": "missing",
            "db_path": str(path),
            "schema_version": None,
            "table_count": 0,
            "counts": {},
            "errors": [
                f"Database file is unreadable or not a valid SQLite database "
                f"({type(exc).__name__}): {exc}"
            ],
            "warnings": [],
            "sidecars_present": bool(db.get_sidecars(path)),
        }

    sidecars_present = bool(db.get_sidecars(path))
    if sidecars_present:
        warnings.append(
            "SQLite WAL/SHM sidecar file(s) detected on disk alongside the database."
        )

    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": "pass" if ok else "fail",
        "db_path": str(path),
        "schema_version": schema_version,
        "table_count": table_count,
        "counts": counts,
        "errors": errors,
        "warnings": warnings,
        "sidecars_present": sidecars_present,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for validate_state.py."""
    parser = argparse.ArgumentParser(
        prog="validate_state.py",
        description="Read-only SQLite state integrity validator for agy learning v2.0.0.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=db.DEFAULT_DB_PATH,
        help="Path to the SQLite state database.",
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
    """CLI entry point returning exit code 0 (pass), 1 (fail), or 2 (missing)."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    report = validate_database(args.db)

    if args.json:
        sys.stdout.write(
            json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        )
    else:
        stream = sys.stderr if report["status"] == "missing" else sys.stdout
        stream.write(
            f"State validation: {report['status'].upper()} "
            f"(db={report['db_path']}, schema={report['schema_version']}, "
            f"tables={report['table_count']}, sidecars={report['sidecars_present']})\n"
        )
        for warn in report["warnings"]:
            stream.write(f"  WARN: {warn}\n")
        for err in report["errors"]:
            stream.write(f"  ERROR: {err}\n")

    if report["status"] == "pass":
        return 0
    if report["status"] == "missing":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
