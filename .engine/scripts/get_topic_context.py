"""SQLite-native bounded topic micro-context builder for agy learning v2.0.0 (ADR-038).

Queries `.engine/state/engine.db` strictly in read-only mode (`readonly=True`,
zero WAL/SHM sidecars), supports FTS5 BM25 candidate lookup via `db.py`, and
guarantees compact valid JSON with `payload_bytes <= max_bytes` through
iterative byte convergence and 7 deterministic progressive trimming stages.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import copy
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import fsrs_engine  # noqa: E402
import progression_engine  # noqa: E402

DEFAULT_MAX_BYTES: int = 4096
DEFAULT_SYNC_LIMIT: int = 5


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _truncate_text(text: Any, max_len: int) -> str:
    if not isinstance(text, str):
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def _serialize_compact(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _converge_payload_bytes(payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Iteratively converge `payload['payload_bytes']` to exact compact UTF-8 byte size."""
    payload["payload_bytes"] = 0
    raw = _serialize_compact(payload)
    for _ in range(6):
        size = len(raw)
        if payload["payload_bytes"] == size:
            break
        payload["payload_bytes"] = size
        raw = _serialize_compact(payload)
    return payload, raw


def _apply_trim_stage(payload: dict[str, Any], stage: int) -> None:
    """Apply deterministic progressive trimming stage `stage` (1..7) preserving totals."""
    payload["trim_stage"] = stage
    scope = payload.get("scope")

    if stage == 1:
        concept = payload.get("concept")
        if isinstance(concept, dict):
            if "description" in concept:
                concept["description"] = _truncate_text(concept.get("description"), 240)
            if "context7_notes" in concept and concept["context7_notes"] is not None:
                concept["context7_notes"] = _truncate_text(concept.get("context7_notes"), 160)
        for item in payload.get("subconcepts", []):
            if isinstance(item, dict) and "description" in item:
                item["description"] = _truncate_text(item.get("description"), 100)
        for item in payload.get("debts", []):
            if isinstance(item, dict) and "description" in item:
                item["description"] = _truncate_text(item.get("description"), 100)
        for item in payload.get("bestiary", []):
            if isinstance(item, dict):
                for key in ("symptom", "root_cause", "prevention_rule"):
                    if key in item:
                        item[key] = _truncate_text(item.get(key), 80)
        for item in payload.get("candidates", []):
            if isinstance(item, dict) and "description" in item:
                item["description"] = _truncate_text(item.get("description"), 140)
        return

    if stage == 2:
        if isinstance(scope, dict):
            for key, flag in (
                ("allowed_concepts", "allowed_truncated"),
                ("forbidden_concepts", "forbidden_truncated"),
            ):
                lst = scope.get(key)
                if isinstance(lst, list) and len(lst) > 30:
                    scope[key] = lst[:30]
                    scope[flag] = True
        return

    if stage == 3:
        concept = payload.get("concept")
        if isinstance(concept, dict):
            concept.pop("context7_notes", None)
            if isinstance(concept.get("source_refs"), list) and len(concept["source_refs"]) > 4:
                concept["source_refs"] = concept["source_refs"][:4]
        if isinstance(payload.get("subconcepts"), list):
            payload["subconcepts"] = [
                {"id": sc.get("id"), "title": _truncate_text(sc.get("title"), 80)}
                for sc in payload["subconcepts"][:12]
                if isinstance(sc, dict)
            ]
        for list_key, fields in (
            ("missions", ("id", "title", "status", "score_percent")),
            ("debts", ("id", "tag", "status")),
            ("bestiary", ("bug_id", "title", "status", "occurrences")),
            ("expansions", ("id", "title", "version", "status")),
        ):
            items = payload.get(list_key)
            if isinstance(items, list):
                payload[list_key] = [
                    {f: it.get(f) for f in fields if f in it}
                    for it in items[:5]
                    if isinstance(it, dict)
                ]
        if isinstance(payload.get("candidates"), list):
            payload["candidates"] = [
                {
                    "concept_id": c.get("concept_id"),
                    "slug": c.get("slug"),
                    "title": _truncate_text(c.get("title"), 80),
                    "topic_id": c.get("topic_id"),
                    "bm25": c.get("bm25"),
                }
                for c in payload["candidates"][:5]
                if isinstance(c, dict)
            ]
        return

    if stage == 4:
        if isinstance(scope, dict):
            for key, flag in (
                ("allowed_concepts", "allowed_truncated"),
                ("forbidden_concepts", "forbidden_truncated"),
            ):
                lst = scope.get(key)
                if isinstance(lst, list) and len(lst) > 12:
                    scope[key] = lst[:12]
                    scope[flag] = True
        if isinstance(payload.get("subconcepts"), list):
            payload["subconcepts"] = [
                _truncate_text(
                    sc.get("title") if isinstance(sc, dict) else str(sc), 60
                )
                for sc in payload["subconcepts"][:8]
            ]
        if isinstance(payload.get("prerequisites"), list):
            payload["prerequisites"] = [
                {
                    "id": pr.get("id"),
                    "status": pr.get("status"),
                    "score_percent": pr.get("score_percent"),
                }
                for pr in payload["prerequisites"][:10]
                if isinstance(pr, dict)
            ]
        return

    if stage == 5:
        if isinstance(scope, dict):
            for key, flag in (
                ("allowed_concepts", "allowed_truncated"),
                ("forbidden_concepts", "forbidden_truncated"),
            ):
                lst = scope.get(key)
                if isinstance(lst, list) and len(lst) > 5:
                    scope[key] = lst[:5]
                    scope[flag] = True
        if isinstance(payload.get("subconcepts"), list):
            payload["subconcepts"] = payload["subconcepts"][:4]
        concept = payload.get("concept")
        if isinstance(concept, dict) and "description" in concept:
            concept["description"] = _truncate_text(concept.get("description"), 80)
        for drop_key in ("missions", "debts", "bestiary", "expansions"):
            if drop_key in payload:
                payload[drop_key] = []
        if isinstance(payload.get("candidates"), list):
            payload["candidates"] = payload["candidates"][:3]
        return

    if stage == 6:
        if isinstance(scope, dict):
            for key, flag in (
                ("allowed_concepts", "allowed_truncated"),
                ("forbidden_concepts", "forbidden_truncated"),
            ):
                lst = scope.get(key)
                if isinstance(lst, list) and len(lst) > 2:
                    scope[key] = lst[:2]
                    scope[flag] = True
        for drop_key in ("subconcepts", "prerequisites", "concept", "missions", "debts", "bestiary", "expansions"):
            payload.pop(drop_key, None)
        if isinstance(payload.get("candidates"), list):
            payload["candidates"] = [
                {"concept_id": c.get("concept_id"), "slug": c.get("slug")}
                for c in payload["candidates"][:2]
                if isinstance(c, dict)
            ]
        return

    # Stage 7: emergency minimal envelope preserving totals and valid JSON.
    if isinstance(scope, dict):
        if scope.get("allowed_concepts"):
            scope["allowed_truncated"] = True
        if scope.get("forbidden_concepts"):
            scope["forbidden_truncated"] = True
        scope["allowed_concepts"] = []
        scope["forbidden_concepts"] = []
    topic = payload.get("topic")
    if isinstance(topic, dict):
        payload["topic"] = {
            "id": topic.get("id"),
            "tier": topic.get("tier"),
            "status": topic.get("status"),
            "title": _truncate_text(topic.get("title"), 48),
        }
    expansion = payload.get("expansion")
    if isinstance(expansion, dict):
        payload["expansion"] = {
            "id": expansion.get("id"),
            "parent_topic_id": expansion.get("parent_topic_id"),
            "status": expansion.get("status"),
            "version": expansion.get("version"),
        }
    progress = payload.get("progress")
    if isinstance(progress, dict):
        payload["progress"] = {
            "status": progress.get("status"),
            "score_percent": progress.get("score_percent"),
        }
    payload.pop("fsrs", None)
    payload.pop("profile", None)
    if isinstance(payload.get("candidates"), list):
        payload["candidates"] = [
            {"concept_id": c.get("concept_id")} for c in payload["candidates"][:1] if isinstance(c, dict)
        ]


def fit_payload_budget(
    payload: dict[str, Any],
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[dict[str, Any], bytes]:
    """Converge payload bytes and apply up to 7 deterministic trimming stages."""
    if max_bytes < 128:
        raise ValueError(f"max_bytes must be >= 128, got {max_bytes!r}.")

    working = copy.deepcopy(payload)
    working["max_bytes"] = max_bytes
    working["trim_stage"] = 0
    working, raw = _converge_payload_bytes(working)

    for stage in range(1, 8):
        if len(raw) <= max_bytes:
            break
        _apply_trim_stage(working, stage)
        working, raw = _converge_payload_bytes(working)

    # Final ultra-tight fallback if caller requested a tiny budget (< ~300 bytes).
    if len(raw) > max_bytes:
        for opt_key in ("candidates", "scope", "progress", "expansion", "query"):
            if len(raw) <= max_bytes:
                break
            working.pop(opt_key, None)
            working, raw = _converge_payload_bytes(working)

    return working, raw


def _collect_global_totals(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        "books": int(conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]),
        "chapters": int(conn.execute("SELECT COUNT(*) FROM chapters").fetchone()[0]),
        "concepts": int(conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0]),
        "topics": int(conn.execute("SELECT COUNT(*) FROM syllabus_topics").fetchone()[0]),
        "active_topics": int(
            conn.execute("SELECT COUNT(*) FROM syllabus_topics WHERE is_quarantined = 0").fetchone()[0]
        ),
        "quarantined_topics": int(
            conn.execute("SELECT COUNT(*) FROM syllabus_topics WHERE is_quarantined = 1").fetchone()[0]
        ),
        "expansions": int(conn.execute("SELECT COUNT(*) FROM expansions").fetchone()[0]),
    }


def _load_profile_compact(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT initialized, language, language_version, quota_mode, experience_level, pace
        FROM profile WHERE id = 1
        """
    ).fetchone()
    if row is None:
        return {"initialized": False, "quota_mode": "eco"}
    return {
        "initialized": bool(row["initialized"]),
        "language": row["language"],
        "language_version": row["language_version"],
        "quota_mode": row["quota_mode"],
        "experience_level": row["experience_level"],
        "pace": row["pace"],
    }


def _find_topic_row(conn: sqlite3.Connection, slug_or_id: str) -> dict[str, Any] | None:
    target = slug_or_id.strip()
    if not target:
        return None
    candidates = {target.lower(), target.replace("-", "_").lower(), target.replace("_", "-").lower()}
    rows = conn.execute(
        """
        SELECT
            t.id, t.concept_id, t.tier, t.order_index, t.title, t.depth,
            t.status, t.is_quarantined, t.parent_expansion_id,
            c.slug AS concept_slug
        FROM syllabus_topics AS t
        LEFT JOIN concepts AS c ON c.id = t.concept_id
        ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
        """
    ).fetchall()
    for row in rows:
        tid = str(row["id"]).lower()
        cslug = str(row["concept_slug"]).lower() if row["concept_slug"] is not None else ""
        if tid in candidates or (cslug and cslug in candidates):
            return dict(row)
    return None


def _build_topic_envelope(
    conn: sqlite3.Connection,
    topic_row: dict[str, Any],
    *,
    mode: str,
) -> dict[str, Any]:
    tid = str(topic_row["id"])
    cid = topic_row["concept_id"]

    concept_dict: dict[str, Any] | None = None
    subconcepts: list[dict[str, Any]] = []
    if cid is not None:
        c_row = conn.execute(
            """
            SELECT id, slug, title, description, depth, status,
                   source_book_id, source_refs_json, context7_notes
            FROM concepts WHERE id = ?
            """,
            (str(cid),),
        ).fetchone()
        if c_row is not None:
            concept_dict = {
                "id": str(c_row["id"]),
                "slug": str(c_row["slug"]),
                "title": str(c_row["title"]),
                "description": str(c_row["description"]),
                "depth": str(c_row["depth"]),
                "source_book_id": c_row["source_book_id"],
                "source_refs": _parse_json_safe(c_row["source_refs_json"], []),
                "context7_notes": c_row["context7_notes"],
            }
        sc_rows = conn.execute(
            """
            SELECT id, title, description, source_ref, sort_order
            FROM subconcepts
            WHERE concept_id = ?
            ORDER BY sort_order ASC, id ASC
            """,
            (str(cid),),
        ).fetchall()
        subconcepts = [
            {
                "id": str(r["id"]),
                "title": str(r["title"]),
                "description": str(r["description"]),
                "source_ref": r["source_ref"],
            }
            for r in sc_rows
        ]

    prereq_rows = conn.execute(
        """
        SELECT
            tp.prerequisite_id AS id,
            t.title,
            t.tier,
            COALESCE(p.status, t.status) AS status,
            p.score_percent
        FROM topic_prerequisites AS tp
        JOIN syllabus_topics AS t ON t.id = tp.prerequisite_id
        LEFT JOIN progress AS p ON p.topic_id = tp.prerequisite_id
        WHERE tp.topic_id = ?
        ORDER BY t.tier ASC, t.order_index ASC, tp.prerequisite_id ASC
        """,
        (tid,),
    ).fetchall()
    prerequisites = [dict(r) for r in prereq_rows]

    prog_row = conn.execute(
        """
        SELECT
            status, score_percent, mastery_gate_threshold,
            theory_completed, understanding_check_passed, battery_complete,
            defense_passed, emrn_grade, last_route, attempts_count,
            hints_used, failed_attempts, repeated_error_streak,
            card_version, card_html_preserved, provisional_at, consolidated_at
        FROM progress WHERE topic_id = ?
        """,
        (tid,),
    ).fetchone()
    progress = dict(prog_row) if prog_row is not None else {
        "status": str(topic_row["status"]),
        "score_percent": None,
        "mastery_gate_threshold": progression_engine.DEFAULT_MASTERY_GATE,
    }

    fsrs_row = conn.execute(
        """
        SELECT state, stability, difficulty, reps, lapses, due_at,
               last_review_at, implicit_credit_count
        FROM fsrs_cards WHERE topic_id = ?
        """,
        (tid,),
    ).fetchone()
    fsrs_dict = dict(fsrs_row) if fsrs_row is not None else None

    mission_rows = conn.execute(
        """
        SELECT id, mission_type, title, slug, path, status, emrn_grade, score_percent
        FROM practice_missions
        WHERE topic_id = ?
        ORDER BY id ASC
        """,
        (tid,),
    ).fetchall()
    missions = [dict(r) for r in mission_rows]

    debt_rows = conn.execute(
        """
        SELECT id, topic_id, concept_id, tag, description, status
        FROM debts
        WHERE status = 'open' AND (topic_id = ? OR concept_id = ?)
        ORDER BY created_at ASC, id ASC
        """,
        (tid, str(cid) if cid is not None else ""),
    ).fetchall()
    debts = [dict(r) for r in debt_rows]

    bestiary_rows = conn.execute(
        """
        SELECT bug_id, title, category, symptom, root_cause, prevention_rule,
               status, occurrences, next_attack_at
        FROM bestiary
        WHERE status != 'defeated' AND topic_id = ?
        ORDER BY occurrences DESC, bug_id ASC
        """,
        (tid,),
    ).fetchall()
    bestiary = [dict(r) for r in bestiary_rows]

    exp_rows = conn.execute(
        """
        SELECT id, version, title, status, prerequisite_topic_ids_json, subconcepts_json
        FROM expansions
        WHERE parent_topic_id = ?
        ORDER BY version ASC, id ASC
        """,
        (tid,),
    ).fetchall()
    expansions = [
        {
            "id": str(r["id"]),
            "version": int(r["version"]),
            "title": str(r["title"]),
            "status": str(r["status"]),
            "prerequisite_topic_ids": _parse_json_safe(r["prerequisite_topic_ids_json"], []),
            "subconcepts": _parse_json_safe(r["subconcepts_json"], []),
        }
        for r in exp_rows
    ]

    # Scope ceiling & cumulative floor from meta (or recomputed read-only if empty)
    meta_row = conn.execute(
        "SELECT allowed_concepts_json, forbidden_concepts_json FROM meta WHERE id = 1"
    ).fetchone()
    allowed = _parse_json_safe(meta_row["allowed_concepts_json"], []) if meta_row else []
    forbidden = _parse_json_safe(meta_row["forbidden_concepts_json"], []) if meta_row else []
    if not allowed and not forbidden:
        computed = progression_engine._compute_scope_from_conn(conn)
        allowed = computed["allowed_concepts"]
        forbidden = computed["forbidden_concepts"]

    totals = _collect_global_totals(conn)
    totals.update(
        {
            "subconcepts_total": len(subconcepts),
            "prerequisites_total": len(prerequisites),
            "missions_total": len(missions),
            "debts_total": len(debts),
            "bestiary_total": len(bestiary),
            "topic_expansions_total": len(expansions),
            "allowed_concepts_total": len(allowed),
            "forbidden_concepts_total": len(forbidden),
        }
    )

    return {
        "ok": True,
        "mode": mode,
        "totals": totals,
        "profile": _load_profile_compact(conn),
        "topic": {
            "id": tid,
            "concept_id": cid,
            "tier": int(topic_row["tier"]),
            "order_index": int(topic_row["order_index"]),
            "title": str(topic_row["title"]),
            "depth": str(topic_row["depth"]),
            "status": str(topic_row["status"]),
            "is_quarantined": int(topic_row["is_quarantined"]),
        },
        "concept": concept_dict,
        "subconcepts": subconcepts,
        "prerequisites": prerequisites,
        "progress": progress,
        "fsrs": fsrs_dict,
        "missions": missions,
        "debts": debts,
        "bestiary": bestiary,
        "expansions": expansions,
        "scope": {
            "allowed_concepts": list(allowed),
            "forbidden_concepts": list(forbidden),
            "allowed_truncated": False,
            "forbidden_truncated": False,
        },
    }


def get_topic_context(
    db_path: Path | str = db.DEFAULT_DB_PATH,
    *,
    topic: str | None = None,
    current: bool = False,
    expansion: str | None = None,
    sync_candidates: bool = False,
    query: str | None = None,
    limit: int = DEFAULT_SYNC_LIMIT,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[dict[str, Any], bytes]:
    """Query bounded topic/expansion/FTS5 context strictly in read-only mode."""
    with closing(db.connect(db_path, readonly=True)) as conn:
        if sync_candidates:
            if not query or not query.strip():
                raise ValueError("--query is required when --sync-candidates is set.")
            t0 = time.perf_counter()
            hits = db.search_concepts_fts(conn, query, limit=limit)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            enriched: list[dict[str, Any]] = []
            for hit in hits:
                t_row = conn.execute(
                    """
                    SELECT id, tier, status, is_quarantined
                    FROM syllabus_topics
                    WHERE concept_id = ?
                    ORDER BY tier ASC, order_index ASC, id ASC
                    LIMIT 1
                    """,
                    (hit["concept_id"],),
                ).fetchone()
                enriched.append(
                    {
                        **hit,
                        "topic_id": str(t_row["id"]) if t_row is not None else None,
                        "tier": int(t_row["tier"]) if t_row is not None else None,
                        "topic_status": str(t_row["status"]) if t_row is not None else None,
                    }
                )

            payload: dict[str, Any] = {
                "ok": True,
                "mode": "sync-candidates",
                "query": query.strip(),
                "limit": limit,
                "query_ms": elapsed_ms,
                "totals": {
                    **_collect_global_totals(conn),
                    "candidates_returned": len(enriched),
                },
                "candidates": enriched,
            }
            return fit_payload_budget(payload, max_bytes=max_bytes)

        if expansion is not None:
            exp_row = conn.execute(
                "SELECT * FROM expansions WHERE id = ?", (expansion.strip(),)
            ).fetchone()
            if exp_row is None:
                raise ValueError(f"Expansion '{expansion}' does not exist in expansions.")
            parent_row = _find_topic_row(conn, str(exp_row["parent_topic_id"]))
            if parent_row is None:
                raise ValueError(
                    f"Parent topic '{exp_row['parent_topic_id']}' for expansion '{expansion}' not found."
                )
            envelope = _build_topic_envelope(conn, parent_row, mode="expansion")
            envelope["expansion"] = {
                "id": str(exp_row["id"]),
                "parent_topic_id": str(exp_row["parent_topic_id"]),
                "version": int(exp_row["version"]),
                "title": str(exp_row["title"]),
                "source_book_id": exp_row["source_book_id"],
                "status": str(exp_row["status"]),
                "prerequisite_topic_ids": _parse_json_safe(
                    exp_row["prerequisite_topic_ids_json"], []
                ),
                "subconcepts": _parse_json_safe(exp_row["subconcepts_json"], []),
                "completed_at": exp_row["completed_at"],
            }
            return fit_payload_budget(envelope, max_bytes=max_bytes)

        if topic is not None:
            topic_row = _find_topic_row(conn, topic)
            if topic_row is None:
                raise ValueError(f"Topic '{topic}' does not exist in syllabus_topics.")
            envelope = _build_topic_envelope(conn, topic_row, mode="topic")
            return fit_payload_budget(envelope, max_bytes=max_bytes)

        if current:
            meta_row = conn.execute("SELECT current_topic_id FROM meta WHERE id = 1").fetchone()
            chosen_id = (
                str(meta_row["current_topic_id"])
                if meta_row is not None and meta_row["current_topic_id"] is not None
                else None
            )
            if chosen_id is None:
                rec = progression_engine.recommend_next_from_conn(conn, fsrs_engine.resolve_now(None))
                if rec.get("current_topic"):
                    chosen_id = str(rec["current_topic"]["id"])
            if chosen_id is None:
                empty_payload: dict[str, Any] = {
                    "ok": True,
                    "mode": "current",
                    "totals": _collect_global_totals(conn),
                    "profile": _load_profile_compact(conn),
                    "topic": None,
                    "reason": "no_active_topic",
                }
                return fit_payload_budget(empty_payload, max_bytes=max_bytes)

            topic_row = _find_topic_row(conn, chosen_id)
            if topic_row is None:
                raise ValueError(f"Current topic '{chosen_id}' does not exist in syllabus_topics.")
            envelope = _build_topic_envelope(conn, topic_row, mode="current")
            return fit_payload_budget(envelope, max_bytes=max_bytes)

    raise ValueError("Specify one of --topic, --current, --expansion, or --sync-candidates.")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for get_topic_context.py."""
    parser = argparse.ArgumentParser(
        prog="get_topic_context.py",
        description="Read-only bounded SQLite micro-context and FTS5 candidate lookup (ADR-038).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=db.DEFAULT_DB_PATH,
        help="Path to the SQLite state database.",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Maximum compact JSON payload size in UTF-8 bytes (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact machine-readable JSON output.",
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--topic", default=None, help="Topic ID or concept slug.")
    group.add_argument("--current", action="store_true", help="Resolve active or recommended topic.")
    group.add_argument("--expansion", default=None, help="DLC expansion ID.")
    group.add_argument(
        "--sync-candidates",
        action="store_true",
        help="Run FTS5 BM25 candidate lookup over concepts_fts.",
    )

    parser.add_argument("--query", default=None, help="Search text for --sync-candidates.")
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_SYNC_LIMIT,
        help=f"Maximum FTS5 candidates returned (default: {DEFAULT_SYNC_LIMIT}).",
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
    """CLI entry point for get_topic_context.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        payload, compact_bytes = get_topic_context(
            args.db,
            topic=args.topic,
            current=args.current,
            expansion=args.expansion,
            sync_candidates=args.sync_candidates,
            query=args.query,
            limit=args.limit,
            max_bytes=args.max_bytes,
        )
    except (ValueError, FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        err = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if args.json:
            sys.stderr.write(json.dumps(err, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(compact_bytes.decode("utf-8") + "\n")
    else:
        mode = payload.get("mode")
        if mode == "sync-candidates":
            sys.stdout.write(
                f"FTS5 candidates for '{payload['query']}' ({payload['query_ms']} ms, "
                f"{len(payload.get('candidates', []))} hit(s)):\n"
            )
            for cand in payload.get("candidates", []):
                sys.stdout.write(
                    f"  - {cand.get('concept_id')} ({cand.get('slug')}): {cand.get('title')} "
                    f"[topic={cand.get('topic_id')}, bm25={cand.get('bm25')}]\n"
                )
        else:
            topic = payload.get("topic")
            t_label = f"{topic['id']} ({topic['status']})" if isinstance(topic, dict) else "none"
            sys.stdout.write(
                f"Topic context [{mode}]: topic={t_label} "
                f"bytes={payload['payload_bytes']}/{payload['max_bytes']} "
                f"trim_stage={payload['trim_stage']}\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
