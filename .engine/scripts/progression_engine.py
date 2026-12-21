"""Progression, mastery gates (>=90%), 4-route evaluation, and `/next` engine.

SQLite-native implementation for agy learning v2.0.0. All commands operate in
read-only preview mode by default (`readonly=True`, zero WAL/SHM sidecars) and
require `--apply` to persist atomically via `db.transaction(conn)` (ADR-012).
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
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

DEFAULT_CONSOLIDATION_HOURS: float = 24.0
BESTIARY_OVERDUE_DAYS: float = 7.0
DEFAULT_MASTERY_GATE: float = 0.90

STUDIED_STATUSES: frozenset[str] = frozenset({"provisional", "consolidated", "decaying"})
GATE_PASSED_STATUSES: frozenset[str] = frozenset({"provisional", "consolidated"})
ROUTE_TO_DB_ENUM: dict[str, str] = {
    "advance": "advance",
    "spiral": "spiral",
    "surgical": "surgical_review",
    "rescue": "rescue",
}

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _checkpoint_and_close(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _slugify(text: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", text.strip().lower()).strip("-")
    return cleaned or "item"


def _effective_topic_status(topic_status: str, progress_status: str | None) -> str:
    return progress_status if progress_status is not None else topic_status


def _deduplicate_overdue_bestiary(
    entries: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Cross-deduplicate bestiary entries by `{id, bug_id}` strictly on overdue items (ADR-028).

    Entries with `is_overdue != True` are excluded before deduplication so non-overdue
    records never inflate counts and never shadow actually overdue aliases.
    """
    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for entry in entries:
        if entry.get("is_overdue") is not True:
            continue

        keys: set[str] = set()
        for field in ("id", "bug_id"):
            val = entry.get(field)
            if isinstance(val, str) and val.strip():
                keys.add(val.strip())

        meta = entry.get("metadata")
        if isinstance(meta, dict):
            for field in ("id", "bug_id"):
                val = meta.get(field)
                if isinstance(val, str) and val.strip():
                    keys.add(val.strip())

        if keys and (keys & seen_keys):
            continue

        seen_keys.update(keys)
        deduped.append(entry)

    return deduped


def _collect_warmup_signals(
    conn: sqlite3.Connection,
    now_dt: datetime,
    *,
    consolidation_hours: float = DEFAULT_CONSOLIDATION_HOURS,
    bestiary_overdue_days: float = BESTIARY_OVERDUE_DAYS,
) -> dict[str, Any]:
    """Collect warmup, cold consolidation, and deduplicated overdue bestiary signals."""
    pause_row_raw = conn.execute("SELECT * FROM pause_state WHERE id = 1").fetchone()
    pause_row = dict(pause_row_raw) if pause_row_raw is not None else None
    reint = fsrs_engine.compute_reintegration_state(pause_row, now_dt)

    # 1. Due FSRS cards
    card_rows = conn.execute(
        """
        SELECT
            c.topic_id,
            t.title AS topic_title,
            t.tier,
            t.status AS topic_status,
            c.state,
            c.stability,
            c.difficulty,
            c.due_at,
            c.last_review_at,
            c.reps,
            c.lapses
        FROM fsrs_cards AS c
        JOIN syllabus_topics AS t ON t.id = c.topic_id
        WHERE c.due_at IS NOT NULL
          AND t.is_quarantined = 0
        ORDER BY c.due_at ASC, c.topic_id ASC
        """
    ).fetchall()

    due_fsrs: list[dict[str, Any]] = []
    for row in card_rows:
        due_dt = fsrs_engine.parse_iso_utc(str(row["due_at"]))
        if due_dt > now_dt:
            continue
        overdue_days = max(0.0, (now_dt - due_dt).total_seconds() / 86400.0)
        if row["last_review_at"]:
            elapsed = max(
                0.0,
                (now_dt - fsrs_engine.parse_iso_utc(str(row["last_review_at"]))).total_seconds()
                / 86400.0,
            )
        else:
            elapsed = overdue_days
        s_val = float(row["stability"])
        r_now = fsrs_engine.retrievability(elapsed, s_val) if s_val > 0.0 else 0.0
        due_fsrs.append(
            {
                "topic_id": str(row["topic_id"]),
                "topic_title": str(row["topic_title"]),
                "tier": int(row["tier"]),
                "state": str(row["state"]),
                "retrievability": round(r_now, 6),
                "overdue_days": round(overdue_days, 4),
                "due_at": str(row["due_at"]),
            }
        )
    due_fsrs.sort(
        key=lambda item: (item["retrievability"], -item["overdue_days"], item["topic_id"])
    )

    # 2. Pending cold consolidations (>= DEFAULT_CONSOLIDATION_HOURS since provisional_at)
    prov_rows = conn.execute(
        """
        SELECT
            p.topic_id,
            t.title AS topic_title,
            t.tier,
            p.score_percent,
            p.provisional_at
        FROM progress AS p
        JOIN syllabus_topics AS t ON t.id = p.topic_id
        WHERE p.status = 'provisional'
          AND t.is_quarantined = 0
        ORDER BY p.provisional_at ASC, p.topic_id ASC
        """
    ).fetchall()

    ready_consolidations: list[dict[str, Any]] = []
    waiting_consolidations: list[dict[str, Any]] = []
    for row in prov_rows:
        prov_at = row["provisional_at"]
        if not prov_at:
            continue
        prov_dt = fsrs_engine.parse_iso_utc(str(prov_at))
        elapsed_h = max(0.0, (now_dt - prov_dt).total_seconds() / 3600.0)
        entry = {
            "topic_id": str(row["topic_id"]),
            "topic_title": str(row["topic_title"]),
            "tier": int(row["tier"]),
            "score_percent": row["score_percent"],
            "provisional_at": str(prov_at),
            "elapsed_hours": round(elapsed_h, 2),
            "remaining_hours": round(max(0.0, consolidation_hours - elapsed_h), 2),
        }
        if elapsed_h >= consolidation_hours:
            ready_consolidations.append(entry)
        else:
            waiting_consolidations.append(entry)
    ready_consolidations.sort(key=lambda item: (-item["elapsed_hours"], item["topic_id"]))

    # 3. Overdue Bestiary bugs (ADR-028 cross-deduplication exclusively on is_overdue == True)
    bestiary_rows = conn.execute(
        """
        SELECT
            bug_id, topic_id, title, category, status,
            occurrences, last_seen_at, next_attack_at,
            attack_count, metadata_json, created_at
        FROM bestiary
        WHERE status != 'defeated'
        ORDER BY bug_id ASC
        """
    ).fetchall()

    evaluated_bestiary: list[dict[str, Any]] = []
    for row in bestiary_rows:
        meta = _parse_json_safe(row["metadata_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        bug_id = str(row["bug_id"])
        alias_id = meta.get("id")
        entry_id = alias_id.strip() if isinstance(alias_id, str) and alias_id.strip() else bug_id

        is_overdue = False
        days_overdue = 0.0
        if row["next_attack_at"]:
            attack_dt = fsrs_engine.parse_iso_utc(str(row["next_attack_at"]))
            diff_days = (now_dt - attack_dt).total_seconds() / 86400.0
            if diff_days >= 0.0:
                is_overdue = True
                days_overdue = diff_days
        else:
            anchor = row["last_seen_at"] or row["created_at"]
            if anchor:
                anchor_dt = fsrs_engine.parse_iso_utc(str(anchor))
                age_days = (now_dt - anchor_dt).total_seconds() / 86400.0
                if age_days >= bestiary_overdue_days:
                    is_overdue = True
                    days_overdue = age_days - bestiary_overdue_days

        evaluated_bestiary.append(
            {
                "id": entry_id,
                "bug_id": bug_id,
                "topic_id": row["topic_id"],
                "title": str(row["title"]),
                "category": str(row["category"]),
                "status": str(row["status"]),
                "occurrences": int(row["occurrences"]),
                "is_overdue": is_overdue,
                "days_overdue": round(max(0.0, days_overdue), 4),
                "metadata": meta,
            }
        )

    overdue_bestiary = _deduplicate_overdue_bestiary(evaluated_bestiary)
    overdue_bestiary.sort(key=lambda item: (-item["days_overdue"], item["bug_id"]))
    clean_overdue_bestiary = [
        {k: v for k, v in item.items() if k != "metadata"} for item in overdue_bestiary
    ]

    daily_cap = reint["daily_cap"]
    if reint["is_paused"]:
        effective_due_fsrs = []
        effective_consolidations = []
    elif daily_cap is not None:
        effective_consolidations = ready_consolidations[:daily_cap]
        remaining_slots = max(0, daily_cap - len(effective_consolidations))
        effective_due_fsrs = due_fsrs[:remaining_slots]
    else:
        effective_consolidations = list(ready_consolidations)
        effective_due_fsrs = list(due_fsrs)

    return {
        "pause_state": reint,
        "daily_cap": daily_cap,
        "consolidation_hours": consolidation_hours,
        "bestiary_overdue_days": bestiary_overdue_days,
        "due_fsrs": due_fsrs,
        "effective_due_fsrs": effective_due_fsrs,
        "due_fsrs_count": len(due_fsrs),
        "effective_due_fsrs_count": len(effective_due_fsrs),
        "ready_consolidations": ready_consolidations,
        "effective_consolidations": effective_consolidations,
        "ready_consolidations_count": len(ready_consolidations),
        "waiting_consolidations": waiting_consolidations,
        "active_bestiary_count": len(evaluated_bestiary),
        "overdue_bestiary": clean_overdue_bestiary,
        "overdue_bestiary_count": len(clean_overdue_bestiary),
    }


def _compute_scope_from_conn(conn: sqlite3.Connection) -> dict[str, Any]:
    meta_row = conn.execute(
        "SELECT current_topic_id FROM meta WHERE id = 1"
    ).fetchone()
    current_topic_id = (
        str(meta_row["current_topic_id"])
        if meta_row is not None and meta_row["current_topic_id"] is not None
        else None
    )

    rows = conn.execute(
        """
        SELECT
            t.id,
            t.concept_id,
            t.tier,
            t.order_index,
            t.title,
            t.depth,
            t.status AS topic_status,
            t.is_quarantined,
            p.status AS progress_status
        FROM syllabus_topics AS t
        LEFT JOIN progress AS p ON p.topic_id = t.id
        ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
        """
    ).fetchall()

    allowed_concepts: list[str] = []
    allowed_set: set[str] = set()
    allowed_topics: list[str] = []

    raw_forbidden_concepts: list[str] = []
    forbidden_topics: list[str] = []
    active_in_progress_topics: list[str] = []

    for row in rows:
        tid = str(row["id"])
        cid = str(row["concept_id"]) if row["concept_id"] is not None else tid
        is_q = int(row["is_quarantined"]) == 1
        eff_status = _effective_topic_status(
            str(row["topic_status"]),
            str(row["progress_status"]) if row["progress_status"] is not None else None,
        )

        if is_q or eff_status == "deferred_teaser":
            forbidden_topics.append(tid)
            raw_forbidden_concepts.append(cid)
            continue

        if eff_status in STUDIED_STATUSES:
            allowed_topics.append(tid)
            if cid not in allowed_set:
                allowed_set.add(cid)
                allowed_concepts.append(cid)
        elif eff_status == "in_progress" or (current_topic_id is not None and tid == current_topic_id):
            active_in_progress_topics.append(tid)
        else:
            # locked or unstudied higher ready topics remain above the ceiling
            forbidden_topics.append(tid)
            raw_forbidden_concepts.append(cid)

    forbidden_concepts: list[str] = []
    seen_forbidden: set[str] = set()
    for cid in raw_forbidden_concepts:
        if cid not in allowed_set and cid not in seen_forbidden:
            seen_forbidden.add(cid)
            forbidden_concepts.append(cid)

    return {
        "current_topic_id": current_topic_id,
        "allowed_concepts": allowed_concepts,
        "forbidden_concepts": forbidden_concepts,
        "allowed_topics": allowed_topics,
        "forbidden_topics": forbidden_topics,
        "in_progress_topics": active_in_progress_topics,
    }


def recompute_scope(
    db_path: Path | str,
    *,
    now: datetime | str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Recompute allowed_concepts and forbidden_concepts (preview unless `apply=True`)."""
    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    now_iso = fsrs_engine.format_iso_utc(now_dt)

    if not apply:
        with closing(db.connect(db_path, readonly=True)) as conn:
            scope = _compute_scope_from_conn(conn)
        return {
            "ok": True,
            "command": "recompute-scope",
            "applied": False,
            "dry_run": True,
            **scope,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            scope = _compute_scope_from_conn(conn)
            conn.execute(
                """
                UPDATE meta
                SET
                    allowed_concepts_json = ?,
                    forbidden_concepts_json = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    json.dumps(scope["allowed_concepts"], ensure_ascii=False),
                    json.dumps(scope["forbidden_concepts"], ensure_ascii=False),
                    now_iso,
                ),
            )
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "recompute-scope",
        "applied": True,
        "dry_run": False,
        **scope,
    }


def _unlock_ready_dependents(conn: sqlite3.Connection, now_iso: str) -> dict[str, list[str]]:
    """Unlock locked active topics and expansions whose prerequisites passed the gate."""
    topic_rows = conn.execute(
        """
        SELECT t.id, t.status AS topic_status, t.is_quarantined, p.status AS prog_status
        FROM syllabus_topics AS t
        LEFT JOIN progress AS p ON p.topic_id = t.id
        ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
        """
    ).fetchall()

    status_by_id: dict[str, str] = {}
    locked_active: list[str] = []
    for row in topic_rows:
        tid = str(row["id"])
        eff = _effective_topic_status(
            str(row["topic_status"]),
            str(row["prog_status"]) if row["prog_status"] is not None else None,
        )
        status_by_id[tid] = eff
        if int(row["is_quarantined"]) == 0 and eff == "locked":
            locked_active.append(tid)

    prereqs_by_topic: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT topic_id, prerequisite_id FROM topic_prerequisites"
    ).fetchall():
        prereqs_by_topic.setdefault(str(row["topic_id"]), []).append(str(row["prerequisite_id"]))

    unlocked_topics: list[str] = []
    for tid in locked_active:
        prereqs = prereqs_by_topic.get(tid, [])
        if prereqs and all(status_by_id.get(pid) in GATE_PASSED_STATUSES for pid in prereqs):
            conn.execute(
                "UPDATE syllabus_topics SET status = 'ready', updated_at = ? WHERE id = ?",
                (now_iso, tid),
            )
            conn.execute(
                "UPDATE progress SET status = 'ready', updated_at = ? WHERE topic_id = ? AND status = 'locked'",
                (now_iso, tid),
            )
            unlocked_topics.append(tid)

    unlocked_expansions: list[str] = []
    for row in conn.execute(
        """
        SELECT id, parent_topic_id, status, prerequisite_topic_ids_json
        FROM expansions
        WHERE status = 'locked'
        ORDER BY id ASC
        """
    ).fetchall():
        exp_id = str(row["id"])
        parent_id = str(row["parent_topic_id"])
        prereq_ids = _parse_json_safe(row["prerequisite_topic_ids_json"], [])
        if not isinstance(prereq_ids, list):
            prereq_ids = []
        req_ids = [parent_id] + [str(x) for x in prereq_ids if isinstance(x, str)]
        if all(status_by_id.get(rid) in GATE_PASSED_STATUSES for rid in req_ids):
            conn.execute(
                "UPDATE expansions SET status = 'ready', updated_at = ? WHERE id = ?",
                (now_iso, exp_id),
            )
            unlocked_expansions.append(exp_id)

    return {
        "unlocked_topics": unlocked_topics,
        "unlocked_expansions": unlocked_expansions,
    }


def evaluate_boss_gate(
    conn: sqlite3.Connection,
    tier: int,
) -> dict[str, Any]:
    """Evaluate Tier `<tier>` Boss gate readiness from an open connection."""
    if isinstance(tier, bool) or not isinstance(tier, int) or not (0 <= tier <= 8):
        raise ValueError(f"tier must be an integer in 0..8, got {tier!r}")

    tier_row = conn.execute(
        "SELECT tier, name, description FROM syllabus_tiers WHERE tier = ?",
        (tier,),
    ).fetchone()
    if tier_row is None:
        return {
            "passed": False,
            "tier": tier,
            "tier_name": None,
            "boss_id": f"tier-{tier}",
            "eligible_topics": [],
            "blocking_topics": [],
            "reasons": [f"Tier {tier} is not registered in syllabus_tiers."],
            "existing_boss": None,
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

    boss_id = f"tier-{tier}"
    boss_row = conn.execute(
        "SELECT * FROM boss_fights WHERE id = ?", (boss_id,)
    ).fetchone()
    existing_boss = dict(boss_row) if boss_row is not None else None

    if not topic_rows:
        return {
            "passed": False,
            "tier": tier,
            "tier_name": str(tier_row["name"]),
            "boss_id": boss_id,
            "eligible_topics": [],
            "blocking_topics": [],
            "reasons": [f"No active core topics exist in Tier {tier}."],
            "existing_boss": existing_boss,
        }

    eligible_topics: list[dict[str, Any]] = []
    blocking_topics: list[dict[str, Any]] = []
    reasons: list[str] = []

    for row in topic_rows:
        tid = str(row["id"])
        eff_status = _effective_topic_status(
            str(row["topic_status"]),
            str(row["progress_status"]) if row["progress_status"] is not None else None,
        )
        threshold = float(row["threshold"])
        required_score = round(threshold * 100.0, 4)
        score = float(row["score_percent"]) if row["score_percent"] is not None else None

        item = {
            "topic_id": tid,
            "title": str(row["title"]),
            "status": eff_status,
            "score_percent": score,
            "required_score": required_score,
        }
        status_ok = eff_status in GATE_PASSED_STATUSES
        score_ok = score is not None and score >= required_score
        if status_ok and score_ok:
            eligible_topics.append(item)
        else:
            block_reasons: list[str] = []
            if not status_ok:
                block_reasons.append(
                    f"status is '{eff_status}' (expected 'provisional' or 'consolidated')"
                )
            if not score_ok:
                block_reasons.append(
                    f"score_percent is {score!r} (required >= {required_score})"
                )
            item["reasons"] = block_reasons
            blocking_topics.append(item)
            reasons.append(f"Topic '{tid}': " + "; ".join(block_reasons))

    passed = len(blocking_topics) == 0
    return {
        "passed": passed,
        "tier": tier,
        "tier_name": str(tier_row["name"]),
        "boss_id": boss_id,
        "eligible_topics": eligible_topics,
        "blocking_topics": blocking_topics,
        "reasons": reasons,
        "existing_boss": existing_boss,
    }


def _validate_score(score: float | None, mode: str) -> float:
    if score is None:
        raise ValueError(f"--score is required for check-gate --mode {mode}.")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError(f"Invalid score: {score!r}")
    val = float(score)
    if not (0.0 <= val <= 100.0):
        raise ValueError(f"score must be in [0, 100], got {val!r}")
    return val


def check_gate(
    db_path: Path | str,
    *,
    mode: str,
    topic_id: str | None = None,
    score: float | None = None,
    battery_complete: bool = True,
    defense_passed: bool = True,
    tier: int | None = None,
    expansion_id: str | None = None,
    now: datetime | str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Evaluate (and with `apply=True`, persist) mastery gates in 4 modes."""
    if mode not in ("day0", "consolidate", "boss", "expansion"):
        raise ValueError(f"Unsupported check-gate mode: {mode!r}")

    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    now_iso = fsrs_engine.format_iso_utc(now_dt)

    def _eval(conn: sqlite3.Connection) -> dict[str, Any]:
        if mode == "day0":
            if not topic_id:
                raise ValueError("--topic is required for check-gate --mode day0.")
            val_score = _validate_score(score, "day0")
            topic_row = conn.execute(
                "SELECT * FROM syllabus_topics WHERE id = ?", (topic_id,)
            ).fetchone()
            if topic_row is None:
                raise ValueError(f"Topic '{topic_id}' does not exist in syllabus_topics.")
            prog_row = conn.execute(
                "SELECT * FROM progress WHERE topic_id = ?", (topic_id,)
            ).fetchone()
            threshold = (
                float(prog_row["mastery_gate_threshold"])
                if prog_row is not None
                else DEFAULT_MASTERY_GATE
            )
            required_score = round(threshold * 100.0, 4)
            reasons: list[str] = []
            if int(topic_row["is_quarantined"]) == 1:
                reasons.append(f"Topic '{topic_id}' is quarantined as a deferred teaser.")
            if val_score < required_score:
                reasons.append(
                    f"Score {val_score:.2f}% is below the mastery gate threshold ({required_score:.2f}%)."
                )
            if not battery_complete:
                reasons.append("Practice battery is not complete (--no-battery-complete).")
            if not defense_passed:
                reasons.append("Conceptual defense interview was not passed (--no-defense-passed).")

            current_status = _effective_topic_status(
                str(topic_row["status"]),
                str(prog_row["status"]) if prog_row is not None else None,
            )
            passed = len(reasons) == 0
            target_status = (
                "consolidated"
                if current_status == "consolidated"
                else ("provisional" if passed else current_status)
            )
            return {
                "mode": "day0",
                "topic_id": topic_id,
                "score_percent": val_score,
                "required_score": required_score,
                "battery_complete": battery_complete,
                "defense_passed": defense_passed,
                "status_before": current_status,
                "status_after": target_status,
                "passed": passed,
                "reasons": reasons,
                "existing_progress": dict(prog_row) if prog_row is not None else None,
            }

        if mode == "consolidate":
            if not topic_id:
                raise ValueError("--topic is required for check-gate --mode consolidate.")
            val_score = _validate_score(score, "consolidate")
            topic_row = conn.execute(
                "SELECT * FROM syllabus_topics WHERE id = ?", (topic_id,)
            ).fetchone()
            if topic_row is None:
                raise ValueError(f"Topic '{topic_id}' does not exist in syllabus_topics.")
            prog_row = conn.execute(
                "SELECT * FROM progress WHERE topic_id = ?", (topic_id,)
            ).fetchone()
            threshold = (
                float(prog_row["mastery_gate_threshold"])
                if prog_row is not None
                else DEFAULT_MASTERY_GATE
            )
            required_score = round(threshold * 100.0, 4)
            current_status = _effective_topic_status(
                str(topic_row["status"]),
                str(prog_row["status"]) if prog_row is not None else None,
            )

            reasons = []
            elapsed_hours: float | None = None
            remaining_hours: float | None = None

            if int(topic_row["is_quarantined"]) == 1:
                reasons.append(f"Topic '{topic_id}' is quarantined.")
            if current_status not in ("provisional", "consolidated"):
                reasons.append(
                    f"Topic '{topic_id}' must be 'provisional' before consolidation (current: '{current_status}')."
                )

            prov_at = prog_row["provisional_at"] if prog_row is not None else None
            if current_status == "provisional":
                if not prov_at:
                    reasons.append(
                        f"Topic '{topic_id}' is missing provisional_at timestamp for 24h cold check."
                    )
                else:
                    prov_dt = fsrs_engine.parse_iso_utc(str(prov_at))
                    elapsed_hours = round(
                        (now_dt - prov_dt).total_seconds() / 3600.0, 2
                    )
                    remaining_hours = round(
                        max(0.0, DEFAULT_CONSOLIDATION_HOURS - elapsed_hours), 2
                    )
                    if elapsed_hours < DEFAULT_CONSOLIDATION_HOURS:
                        reasons.append(
                            f"Cold consolidation requires >= {DEFAULT_CONSOLIDATION_HOURS:.1f}h "
                            f"since provisional_at (elapsed: {elapsed_hours:.2f}h, "
                            f"remaining: {remaining_hours:.2f}h)."
                        )

            if val_score < required_score:
                reasons.append(
                    f"Score {val_score:.2f}% is below the mastery gate threshold ({required_score:.2f}%)."
                )
            if not defense_passed:
                reasons.append("Conceptual defense interview was not passed (--no-defense-passed).")

            passed = len(reasons) == 0
            return {
                "mode": "consolidate",
                "topic_id": topic_id,
                "score_percent": val_score,
                "required_score": required_score,
                "defense_passed": defense_passed,
                "provisional_at": prov_at,
                "elapsed_hours": elapsed_hours,
                "remaining_hours": remaining_hours,
                "required_hours": DEFAULT_CONSOLIDATION_HOURS,
                "status_before": current_status,
                "status_after": "consolidated" if passed else current_status,
                "passed": passed,
                "reasons": reasons,
                "existing_progress": dict(prog_row) if prog_row is not None else None,
            }

        if mode == "boss":
            if tier is None:
                raise ValueError("--tier is required for check-gate --mode boss.")
            boss_eval = evaluate_boss_gate(conn, tier)
            existing = boss_eval["existing_boss"]
            status_before = str(existing["status"]) if existing is not None else "locked"
            if boss_eval["passed"]:
                status_after = "passed" if status_before == "passed" else "ready"
            else:
                status_after = status_before
            return {
                "mode": "boss",
                "tier": boss_eval["tier"],
                "tier_name": boss_eval["tier_name"],
                "boss_id": boss_eval["boss_id"],
                "status_before": status_before,
                "status_after": status_after,
                "passed": boss_eval["passed"],
                "eligible_topics": boss_eval["eligible_topics"],
                "blocking_topics": boss_eval["blocking_topics"],
                "reasons": boss_eval["reasons"],
            }

        # mode == "expansion"
        if not expansion_id:
            raise ValueError("--expansion is required for check-gate --mode expansion.")
        val_score = _validate_score(score, "expansion")
        exp_row = conn.execute(
            "SELECT * FROM expansions WHERE id = ?", (expansion_id,)
        ).fetchone()
        if exp_row is None:
            raise ValueError(f"Expansion '{expansion_id}' does not exist in expansions.")

        parent_topic_id = str(exp_row["parent_topic_id"])
        parent_row = conn.execute(
            "SELECT id, status FROM syllabus_topics WHERE id = ?", (parent_topic_id,)
        ).fetchone()
        parent_prog = conn.execute(
            "SELECT status, consolidated_at, card_version, card_html_preserved FROM progress WHERE topic_id = ?",
            (parent_topic_id,),
        ).fetchone()

        required_score = round(DEFAULT_MASTERY_GATE * 100.0, 4)
        reasons = []
        if val_score < required_score:
            reasons.append(
                f"Score {val_score:.2f}% is below the expansion mastery gate ({required_score:.2f}%)."
            )
        if not defense_passed:
            reasons.append("Conceptual defense interview was not passed (--no-defense-passed).")

        passed = len(reasons) == 0
        return {
            "mode": "expansion",
            "expansion_id": expansion_id,
            "parent_topic_id": parent_topic_id,
            "score_percent": val_score,
            "required_score": required_score,
            "defense_passed": defense_passed,
            "status_before": str(exp_row["status"]),
            "status_after": "completed" if passed else str(exp_row["status"]),
            "passed": passed,
            "parent_topic_preserved": True,
            "parent_status": str(parent_row["status"]) if parent_row else None,
            "parent_consolidated_at": parent_prog["consolidated_at"] if parent_prog else None,
            "parent_card_version": int(parent_prog["card_version"]) if parent_prog else None,
            "reasons": reasons,
        }

    if not apply:
        with closing(db.connect(db_path, readonly=True)) as conn:
            result = _eval(conn)
        result.pop("existing_progress", None)
        return {
            "ok": True,
            "command": "check-gate",
            "applied": False,
            "dry_run": True,
            **result,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            result = _eval(conn)
            existing_prog = result.pop("existing_progress", None)
            unlocked: dict[str, list[str]] = {
                "unlocked_topics": [],
                "unlocked_expansions": [],
            }

            if result["passed"]:
                if mode == "day0":
                    assert topic_id is not None
                    new_status = result["status_after"]
                    prov_at = (
                        existing_prog["provisional_at"]
                        if existing_prog and existing_prog.get("provisional_at")
                        else now_iso
                    )
                    conn.execute(
                        "UPDATE syllabus_topics SET status = ?, updated_at = ? WHERE id = ?",
                        (new_status, now_iso, topic_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO progress (
                            topic_id, status, score_percent, battery_complete,
                            defense_passed, provisional_at, card_html_preserved, updated_at
                        ) VALUES (?, ?, ?, 1, 1, ?, 1, ?)
                        ON CONFLICT(topic_id) DO UPDATE SET
                            status = excluded.status,
                            score_percent = excluded.score_percent,
                            battery_complete = 1,
                            defense_passed = 1,
                            provisional_at = COALESCE(progress.provisional_at, excluded.provisional_at),
                            updated_at = excluded.updated_at
                        """,
                        (topic_id, new_status, result["score_percent"], prov_at, now_iso),
                    )
                    unlocked = _unlock_ready_dependents(conn, now_iso)
                    activity_res = db.sync_study_activity_in_conn(conn, now_iso)
                    if not activity_res["mutated"]:
                        conn.execute(
                            "UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,)
                        )
                    result["provisional_at"] = prov_at

                elif mode == "consolidate":
                    assert topic_id is not None
                    existing_cons = (
                        existing_prog.get("consolidated_at") if existing_prog else None
                    )
                    cons_at = existing_cons or now_iso
                    conn.execute(
                        "UPDATE syllabus_topics SET status = 'consolidated', updated_at = ? WHERE id = ?",
                        (now_iso, topic_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO progress (
                            topic_id, status, score_percent, defense_passed,
                            consolidated_at, card_html_preserved, updated_at
                        ) VALUES (?, 'consolidated', ?, 1, ?, 1, ?)
                        ON CONFLICT(topic_id) DO UPDATE SET
                            status = 'consolidated',
                            score_percent = excluded.score_percent,
                            defense_passed = 1,
                            consolidated_at = COALESCE(progress.consolidated_at, excluded.consolidated_at),
                            card_html_preserved = 1,
                            updated_at = excluded.updated_at
                        """,
                        (topic_id, result["score_percent"], cons_at, now_iso),
                    )
                    unlocked = _unlock_ready_dependents(conn, now_iso)
                    activity_res = db.sync_study_activity_in_conn(conn, now_iso)
                    if not activity_res["mutated"]:
                        conn.execute(
                            "UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,)
                        )
                    result["consolidated_at"] = cons_at

                elif mode == "boss":
                    boss_id = result["boss_id"]
                    boss_title = f"Tier {result['tier']} Boss: {result['tier_name']}"
                    new_boss_status = result["status_after"]
                    conn.execute(
                        """
                        INSERT INTO boss_fights (
                            id, tier, title, status, updated_at
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            title = excluded.title,
                            status = CASE
                                WHEN boss_fights.status = 'passed' THEN 'passed'
                                ELSE excluded.status
                            END,
                            updated_at = excluded.updated_at
                        """,
                        (boss_id, result["tier"], boss_title, new_boss_status, now_iso),
                    )
                    conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))

                elif mode == "expansion":
                    assert expansion_id is not None
                    # ADR-018: close DLC expansion without degrading parent topic or its Card.
                    conn.execute(
                        """
                        UPDATE expansions
                        SET
                            status = 'completed',
                            completed_at = COALESCE(completed_at, ?),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, now_iso, expansion_id),
                    )
                    activity_res = db.sync_study_activity_in_conn(conn, now_iso)
                    if not activity_res["mutated"]:
                        conn.execute(
                            "UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,)
                        )
                    result["completed_at"] = now_iso

            result["unlocked"] = unlocked
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "check-gate",
        "applied": bool(result["passed"]),
        "dry_run": False,
        **result,
    }


def detect_fatigue(
    *,
    hints_used: int = 0,
    failed_attempts: int = 0,
    repeated_error_streak: int = 0,
    same_bug_burst: int = 0,
    impulsive_edits: int = 0,
) -> dict[str, Any]:
    """Detect behavioral study fatigue without punitive timers (REQ-26A)."""
    signals: list[str] = []
    if repeated_error_streak >= 3:
        signals.append("repeated_error_streak")
    if same_bug_burst >= 3:
        signals.append("same_bug_burst")
    if impulsive_edits >= 3:
        signals.append("impulsive_edits")
    if failed_attempts >= 4:
        signals.append("high_failed_attempts")
    if hints_used >= 4:
        signals.append("high_hints_used")

    detected = (
        len(signals) >= 2
        or repeated_error_streak >= 4
        or same_bug_burst >= 4
        or impulsive_edits >= 4
        or failed_attempts >= 5
    )
    if len(signals) >= 3 or repeated_error_streak >= 4 or failed_attempts >= 5:
        severity = "high"
    elif detected:
        severity = "moderate"
    else:
        severity = "none"

    return {
        "detected": detected,
        "severity": severity,
        "signals": signals,
        "punitive_penalty": False,
        "suggestion": (
            "Non-punitive break recommended (run /pause or step away for 10-15 minutes)."
            if detected
            else None
        ),
    }


def classify_route(
    *,
    emrn_grade: str | None = None,
    tests_passed_ratio: float = 1.0,
    defense_interview_passed: bool = True,
    hidden_edge_cases_passed: bool = True,
    core_logic_passed: bool = True,
    low_confidence: bool = False,
    root_prerequisite_failed: bool = False,
    hints_used: int = 0,
    illusion_of_competence_flags: int = 0,
    failed_attempts: int = 0,
    repeated_error_streak: int = 0,
    same_bug_burst: int = 0,
    impulsive_edits: int = 0,
    debt_tag: str | None = None,
) -> dict[str, Any]:
    """Pure deterministic 4-route classifier (`advance`, `spiral`, `surgical`, `rescue`)."""
    if emrn_grade is not None and emrn_grade not in db.VALID_EMRN_GRADES:
        raise ValueError(
            f"Invalid emrn_grade {emrn_grade!r}; expected one of {db.VALID_EMRN_GRADES}."
        )
    if not (0.0 <= tests_passed_ratio <= 1.0):
        raise ValueError(
            f"tests_passed_ratio must be in [0.0, 1.0], got {tests_passed_ratio!r}."
        )
    for name, val in (
        ("hints_used", hints_used),
        ("illusion_of_competence_flags", illusion_of_competence_flags),
        ("failed_attempts", failed_attempts),
        ("repeated_error_streak", repeated_error_streak),
        ("same_bug_burst", same_bug_burst),
        ("impulsive_edits", impulsive_edits),
    ):
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be a non-negative integer, got {val!r}.")

    fatigue = detect_fatigue(
        hints_used=hints_used,
        failed_attempts=failed_attempts,
        repeated_error_streak=repeated_error_streak,
        same_bug_burst=same_bug_burst,
        impulsive_edits=impulsive_edits,
    )

    reasons: list[str] = []
    clean_debt_tag = debt_tag.strip() if isinstance(debt_tag, str) and debt_tag.strip() else None

    # 1. Rescue route: structural foundation / root prerequisite collapse
    if (
        root_prerequisite_failed
        or emrn_grade == "N"
        or (not core_logic_passed and tests_passed_ratio < 0.50)
        or (illusion_of_competence_flags >= 2 and not defense_interview_passed)
        or (failed_attempts >= 5 and tests_passed_ratio < 0.60)
    ):
        route = "rescue"
        if root_prerequisite_failed:
            reasons.append("Root prerequisite failure detected.")
        if emrn_grade == "N":
            reasons.append("EMRN grade 'N' requires scaffolded rescue.")
        if not core_logic_passed and tests_passed_ratio < 0.50:
            reasons.append("Core logic failed with test pass ratio < 50%.")
        if illusion_of_competence_flags >= 2 and not defense_interview_passed:
            reasons.append("Repeated illusion-of-competence flags with failed defense.")
        if failed_attempts >= 5 and tests_passed_ratio < 0.60:
            reasons.append("High failure count (>= 5) with low test pass ratio (< 60%).")
        recommended_action = "Return to root prerequisite with guided rescue scaffolding."

    # 2. Surgical route: targeted remediation of broken core logic, defense, or competence gap
    elif (
        not core_logic_passed
        or not defense_interview_passed
        or illusion_of_competence_flags >= 1
        or tests_passed_ratio < 0.80
        or (emrn_grade == "R" and tests_passed_ratio < 0.90)
    ):
        route = "surgical"
        if not core_logic_passed:
            reasons.append("Core logic checks did not pass.")
        if not defense_interview_passed:
            reasons.append("Conceptual defense interview did not pass.")
        if illusion_of_competence_flags >= 1:
            reasons.append("Illusion-of-competence signal flagged during defense.")
        if tests_passed_ratio < 0.80:
            reasons.append(f"Tests passed ratio ({tests_passed_ratio:.2f}) is below 0.80.")
        if emrn_grade == "R" and tests_passed_ratio < 0.90:
            reasons.append("EMRN grade 'R' below 90% requires surgical review.")
        recommended_action = "Perform targeted surgical remediation before advancing."

    # 3. Spiral route: solid core & defense, minor edge/confidence/hint debt logged for spiral revisit
    elif (
        not hidden_edge_cases_passed
        or low_confidence
        or tests_passed_ratio < 0.90
        or hints_used >= 2
        or clean_debt_tag is not None
        or emrn_grade == "R"
    ):
        route = "spiral"
        if not hidden_edge_cases_passed:
            reasons.append("Hidden edge cases failed while core logic passed.")
        if low_confidence:
            reasons.append("Student reported low confidence.")
        if tests_passed_ratio < 0.90:
            reasons.append(f"Tests passed ratio ({tests_passed_ratio:.2f}) in [0.80, 0.90).")
        if hints_used >= 2:
            reasons.append(f"Used {hints_used} hints; log spiral reinforcement debt.")
        if clean_debt_tag is not None:
            reasons.append(f"Explicit spiral debt tag provided: '{clean_debt_tag}'.")
        if emrn_grade == "R":
            reasons.append("EMRN grade 'R' logged for spiral revisit.")
        recommended_action = "Log conceptual debt for spiral reinforcement in upcoming combo/warmup."

    # 4. Advance route: >= 90% mastery with solid core, edge cases, and conceptual defense
    else:
        route = "advance"
        reasons.append("Core logic, hidden edge cases, and defense passed with >= 90% ratio.")
        recommended_action = "Proceed to Day-0 mastery gate and next topic."

    return {
        "route": route,
        "db_route": ROUTE_TO_DB_ENUM[route],
        "reasons": reasons,
        "recommended_action": recommended_action,
        "fatigue": fatigue,
        "debt_tag": clean_debt_tag,
    }


def evaluate_route(
    db_path: Path | str,
    *,
    topic_id: str | None = None,
    emrn_grade: str | None = None,
    tests_passed_ratio: float = 1.0,
    defense_interview_passed: bool = True,
    hidden_edge_cases_passed: bool = True,
    core_logic_passed: bool = True,
    low_confidence: bool = False,
    root_prerequisite_failed: bool = False,
    hints_used: int = 0,
    illusion_of_competence_flags: int = 0,
    failed_attempts: int = 0,
    repeated_error_streak: int = 0,
    same_bug_burst: int = 0,
    impulsive_edits: int = 0,
    debt_tag: str | None = None,
    now: datetime | str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Evaluate 4-route progression and fatigue; optionally persist progress and FK-safe spiral debt."""
    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    now_iso = fsrs_engine.format_iso_utc(now_dt)

    decision = classify_route(
        emrn_grade=emrn_grade,
        tests_passed_ratio=tests_passed_ratio,
        defense_interview_passed=defense_interview_passed,
        hidden_edge_cases_passed=hidden_edge_cases_passed,
        core_logic_passed=core_logic_passed,
        low_confidence=low_confidence,
        root_prerequisite_failed=root_prerequisite_failed,
        hints_used=hints_used,
        illusion_of_competence_flags=illusion_of_competence_flags,
        failed_attempts=failed_attempts,
        repeated_error_streak=repeated_error_streak,
        same_bug_burst=same_bug_burst,
        impulsive_edits=impulsive_edits,
        debt_tag=debt_tag,
    )

    def _resolve_fk_links(conn: sqlite3.Connection) -> tuple[str | None, str | None, str | None]:
        """Resolve topic_id and concept_id only when parent rows exist (ADR-037 FK safety)."""
        if not topic_id:
            return None, None, None
        t_row = conn.execute(
            "SELECT id, concept_id, status FROM syllabus_topics WHERE id = ?",
            (topic_id,),
        ).fetchone()
        if t_row is None:
            return None, None, None
        resolved_tid = str(t_row["id"])
        resolved_status = str(t_row["status"])
        cid = t_row["concept_id"]
        if cid is not None:
            c_exists = conn.execute(
                "SELECT id FROM concepts WHERE id = ?", (str(cid),)
            ).fetchone()
            resolved_cid = str(c_exists["id"]) if c_exists is not None else None
        else:
            resolved_cid = None
        return resolved_tid, resolved_cid, resolved_status

    def _build_debt_record(
        resolved_tid: str | None,
        resolved_cid: str | None,
        existing_ids: set[str],
    ) -> dict[str, Any]:
        tag = decision["debt_tag"] or (
            f"spiral:{topic_id}" if topic_id else "spiral:general"
        )
        desc = "; ".join(decision["reasons"]) or "Spiral reinforcement debt."
        seed = f"{resolved_tid or topic_id or 'none'}|{tag}|{now_iso}"
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
        base_id = f"debt-{_slugify(tag)[:24]}-{digest}"
        debt_id = base_id
        suffix = 1
        while debt_id in existing_ids:
            debt_id = f"{base_id}-{suffix}"
            suffix += 1
        return {
            "id": debt_id,
            "topic_id": resolved_tid,
            "concept_id": resolved_cid,
            "tag": tag,
            "description": desc,
            "status": "open",
            "created_at": now_iso,
        }

    if not apply:
        with closing(db.connect(db_path, readonly=True)) as conn:
            resolved_tid, resolved_cid, _ = _resolve_fk_links(conn)
            existing_ids = {
                str(r["id"]) for r in conn.execute("SELECT id FROM debts").fetchall()
            }
            planned_debt = (
                _build_debt_record(resolved_tid, resolved_cid, existing_ids)
                if decision["route"] == "spiral"
                else None
            )
        return {
            "ok": True,
            "command": "evaluate-route",
            "applied": False,
            "dry_run": True,
            "topic_id": topic_id,
            "resolved_topic_id": resolved_tid,
            "resolved_concept_id": resolved_cid,
            "emrn_grade": emrn_grade,
            "tests_passed_ratio": tests_passed_ratio,
            **decision,
            "debt_record": planned_debt,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            resolved_tid, resolved_cid, topic_status = _resolve_fk_links(conn)
            existing_ids = {
                str(r["id"]) for r in conn.execute("SELECT id FROM debts").fetchall()
            }
            inserted_debt: dict[str, Any] | None = None

            if decision["route"] == "spiral":
                inserted_debt = _build_debt_record(resolved_tid, resolved_cid, existing_ids)
                conn.execute(
                    """
                    INSERT INTO debts (
                        id, topic_id, concept_id, tag, description,
                        status, created_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, 'open', ?, NULL)
                    """,
                    (
                        inserted_debt["id"],
                        inserted_debt["topic_id"],
                        inserted_debt["concept_id"],
                        inserted_debt["tag"],
                        inserted_debt["description"],
                        inserted_debt["created_at"],
                    ),
                )

            if resolved_tid is not None:
                assert topic_status is not None
                conn.execute(
                    """
                    INSERT INTO progress (
                        topic_id, status, emrn_grade, last_route,
                        hints_used, failed_attempts, repeated_error_streak,
                        card_html_preserved, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(topic_id) DO UPDATE SET
                        emrn_grade = COALESCE(excluded.emrn_grade, progress.emrn_grade),
                        last_route = excluded.last_route,
                        hints_used = excluded.hints_used,
                        failed_attempts = excluded.failed_attempts,
                        repeated_error_streak = excluded.repeated_error_streak,
                        updated_at = excluded.updated_at
                    """,
                    (
                        resolved_tid,
                        topic_status,
                        emrn_grade,
                        decision["db_route"],
                        hints_used,
                        failed_attempts,
                        repeated_error_streak,
                        now_iso,
                    ),
                )
            conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "evaluate-route",
        "applied": True,
        "dry_run": False,
        "topic_id": topic_id,
        "resolved_topic_id": resolved_tid,
        "resolved_concept_id": resolved_cid,
        "emrn_grade": emrn_grade,
        "tests_passed_ratio": tests_passed_ratio,
        **decision,
        "debt_record": inserted_debt,
    }


def recommend_next_from_conn(
    conn: sqlite3.Connection,
    now_dt: datetime,
) -> dict[str, Any]:
    """Compute the deterministic `/next` recommendation and live status signals."""
    now_iso = fsrs_engine.format_iso_utc(now_dt)
    meta_row = conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()
    profile_row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()

    meta = dict(meta_row) if meta_row is not None else {}
    profile = dict(profile_row) if profile_row is not None else {}
    initialized = bool(profile.get("initialized", 0))
    syllabus_ordered = bool(meta.get("syllabus_ordered", 0))
    current_topic_id = (
        str(meta["current_topic_id"]) if meta.get("current_topic_id") is not None else None
    )

    warmup = _collect_warmup_signals(conn, now_dt)
    pause_state = warmup["pause_state"]

    # Counts & curriculum rows
    books_count = int(conn.execute("SELECT COUNT(*) FROM books").fetchone()[0])
    concepts_count = int(conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0])
    topics_rows = conn.execute(
        """
        SELECT
            t.id, t.title, t.tier, t.order_index, t.status AS topic_status,
            t.is_quarantined,
            p.status AS progress_status,
            p.score_percent,
            COALESCE(p.mastery_gate_threshold, ?) AS threshold,
            COALESCE(p.theory_completed, 0) AS theory_completed,
            COALESCE(p.hints_used, 0) AS hints_used,
            COALESCE(p.failed_attempts, 0) AS failed_attempts,
            COALESCE(p.repeated_error_streak, 0) AS repeated_error_streak
        FROM syllabus_topics AS t
        LEFT JOIN progress AS p ON p.topic_id = t.id
        WHERE t.is_quarantined = 0
        ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
        """,
        (DEFAULT_MASTERY_GATE,),
    ).fetchall()

    active_topics = [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "tier": int(r["tier"]),
            "order_index": int(r["order_index"]),
            "status": _effective_topic_status(
                str(r["topic_status"]),
                str(r["progress_status"]) if r["progress_status"] is not None else None,
            ),
            "score_percent": float(r["score_percent"]) if r["score_percent"] is not None else None,
            "threshold": float(r["threshold"]),
            "theory_completed": int(r["theory_completed"]),
            "hints_used": int(r["hints_used"]),
            "failed_attempts": int(r["failed_attempts"]),
            "repeated_error_streak": int(r["repeated_error_streak"]),
        }
        for r in topics_rows
    ]
    topics_by_id = {t["id"]: t for t in active_topics}

    boss_rows = conn.execute(
        """
        SELECT id, tier, title, status
        FROM boss_fights
        WHERE status IN ('ready', 'in_progress')
        ORDER BY tier ASC, id ASC
        """
    ).fetchall()
    ready_bosses = [dict(r) for r in boss_rows]

    exp_rows = conn.execute(
        """
        SELECT id, parent_topic_id, version, title, status
        FROM expansions
        WHERE status IN ('ready', 'in_progress')
        ORDER BY parent_topic_id ASC, version ASC, id ASC
        """
    ).fetchall()
    ready_expansions = [dict(r) for r in exp_rows]

    open_debts_count = int(
        conn.execute("SELECT COUNT(*) FROM debts WHERE status = 'open'").fetchone()[0]
    )

    in_progress_topics = [t for t in active_topics if t["status"] == "in_progress"]
    decaying_topics = [t for t in active_topics if t["status"] == "decaying"]
    ready_topics = [t for t in active_topics if t["status"] == "ready"]
    studied_count = sum(1 for t in active_topics if t["status"] in STUDIED_STATUSES)

    # Current topic resolution for status reporting & fatigue check
    focus_topic: dict[str, Any] | None = None
    if current_topic_id and current_topic_id in topics_by_id:
        focus_topic = topics_by_id[current_topic_id]
    elif in_progress_topics:
        focus_topic = in_progress_topics[0]
    elif ready_topics:
        focus_topic = ready_topics[0]

    fatigue_alert = False
    if focus_topic is not None:
        fat = detect_fatigue(
            hints_used=focus_topic["hints_used"],
            failed_attempts=focus_topic["failed_attempts"],
            repeated_error_streak=focus_topic["repeated_error_streak"],
        )
        fatigue_alert = fat["detected"]

    # Deterministic priority tree (REQ-21)
    command = "/status"
    priority = "idle"
    target_id: str | None = None
    reason = "Review current course status."

    if not initialized:
        command = "/agy-learning"
        priority = "onboarding"
        reason = "Student profile is not initialized yet."
    elif pause_state["is_paused"]:
        command = "/resume"
        priority = "paused"
        reason = "Course is currently paused; resume with 3-day reintegration ramp."
    elif len(active_topics) == 0 or not syllabus_ordered:
        if books_count == 0 and concepts_count == 0 and len(active_topics) == 0:
            command = "/ingest-books"
            priority = "curriculum_setup"
            reason = "No books or curriculum concepts have been ingested yet."
        else:
            command = "/order"
            priority = "curriculum_setup"
            reason = "Syllabus DAG is not yet ordered."
    elif (
        len(warmup["effective_consolidations"]) > 0
        or warmup["effective_due_fsrs_count"] > 0
        or warmup["overdue_bestiary_count"] > 0
    ):
        command = "/warmup"
        priority = "warmup"
        parts: list[str] = []
        if warmup["effective_consolidations"]:
            target_id = warmup["effective_consolidations"][0]["topic_id"]
            parts.append(f"{len(warmup['effective_consolidations'])} consolidation(s) ready")
        if warmup["effective_due_fsrs_count"] > 0:
            if target_id is None:
                target_id = warmup["effective_due_fsrs"][0]["topic_id"]
            parts.append(f"{warmup['effective_due_fsrs_count']} FSRS card(s) due")
        if warmup["overdue_bestiary_count"] > 0:
            if target_id is None:
                target_id = warmup["overdue_bestiary"][0]["bug_id"]
            parts.append(f"{warmup['overdue_bestiary_count']} overdue bestiary bug(s)")
        reason = "Warmup required: " + ", ".join(parts) + "."
    elif ready_bosses:
        command = "/boss-fight"
        priority = "boss_fight"
        target_id = str(ready_bosses[0]["id"])
        reason = f"Tier {ready_bosses[0]['tier']} Boss Fight '{target_id}' is ready."
    elif ready_expansions:
        command = "/expand"
        priority = "dlc_expansion"
        target_id = str(ready_expansions[0]["id"])
        reason = f"DLC expansion '{target_id}' is unlocked and ready."
    elif focus_topic is not None and focus_topic["status"] == "in_progress":
        target_id = focus_topic["id"]
        if focus_topic["theory_completed"] == 0:
            command = "/next-lesson"
            priority = "active_lesson"
            reason = f"Continue active lesson for '{target_id}'."
        else:
            pending_mission = conn.execute(
                """
                SELECT id FROM practice_missions
                WHERE topic_id = ? AND status IN ('pending', 'in_progress', 'submitted')
                ORDER BY id ASC
                LIMIT 1
                """,
                (target_id,),
            ).fetchone()
            if pending_mission is not None:
                command = "/review"
                priority = "active_practice_review"
                reason = f"Submit and review active practice for '{target_id}'."
            else:
                command = "/create-practice"
                priority = "create_practice"
                reason = f"Theory complete for '{target_id}'; generate practice mission."
    elif decaying_topics:
        command = "/warmup"
        priority = "decaying_recovery"
        target_id = decaying_topics[0]["id"]
        reason = f"Recover decaying topic '{target_id}' via cold warmup."
    elif open_debts_count > 0 and studied_count >= 2:
        command = "/combo-practice"
        priority = "debt_remediation"
        reason = f"{open_debts_count} open spiral debt(s) ready for integrative combo practice."
    elif ready_topics:
        command = "/next-lesson"
        priority = "next_topic"
        target_id = ready_topics[0]["id"]
        reason = f"Start next unlocked topic '{target_id}'."
    elif warmup["waiting_consolidations"]:
        if studied_count >= 2:
            command = "/combo-practice"
            priority = "consolidation_wait_combo"
            reason = "Provisional topics awaiting 24h cold window; practice cumulative combo."
        else:
            command = "/status"
            priority = "awaiting_consolidation"
            target_id = warmup["waiting_consolidations"][0]["topic_id"]
            rem = warmup["waiting_consolidations"][0]["remaining_hours"]
            reason = f"Topic '{target_id}' awaiting cold consolidation ({rem:.1f}h remaining)."
    else:
        command = "/showcase"
        priority = "completed"
        reason = "All active syllabus topics are consolidated."

    recommendation = {
        "command": command,
        "priority": priority,
        "target_id": target_id,
        "reason": reason,
        "computed_at": now_iso,
    }

    return {
        "now": now_iso,
        "initialized": initialized,
        "profile": {
            "student_name": profile.get("student_name"),
            "language": profile.get("language"),
            "language_version": profile.get("language_version"),
            "quota_mode": profile.get("quota_mode") or "eco",
        },
        "current_topic": focus_topic,
        "recommendation": recommendation,
        "command": command,
        "priority": priority,
        "target_id": target_id,
        "reason": reason,
        "signals": {
            "is_paused": pause_state["is_paused"],
            "reintegration_active": pause_state["reintegration_active"],
            "reintegration_day": pause_state["reintegration_day"],
            "daily_cap": warmup["daily_cap"],
            "warmup_count": len(warmup["effective_consolidations"]) + warmup["effective_due_fsrs_count"],
            "ready_consolidations_count": warmup["ready_consolidations_count"],
            "due_fsrs_count": warmup["due_fsrs_count"],
            "effective_due_fsrs_count": warmup["effective_due_fsrs_count"],
            "overdue_bestiary_count": warmup["overdue_bestiary_count"],
            "overdue_bestiary": warmup["overdue_bestiary"],
            "ready_bosses": ready_bosses,
            "ready_expansions": ready_expansions,
            "open_debts_count": open_debts_count,
            "fatigue_alert": fatigue_alert,
            "active_topic_count": len(active_topics),
            "syllabus_ordered": syllabus_ordered,
        },
    }


def recommend_next(
    db_path: Path | str,
    *,
    now: datetime | str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Recommend next `/command` (read-only preview unless `apply=True`)."""
    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    now_iso = fsrs_engine.format_iso_utc(now_dt)

    if not apply:
        with closing(db.connect(db_path, readonly=True)) as conn:
            result = recommend_next_from_conn(conn, now_dt)
        return {
            "ok": True,
            "command_name": "recommend-next",
            "applied": False,
            "dry_run": True,
            **result,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            result = recommend_next_from_conn(conn, now_dt)
            conn.execute(
                """
                UPDATE meta
                SET recommended_next_json = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    json.dumps(result["recommendation"], ensure_ascii=False, sort_keys=True),
                    now_iso,
                ),
            )
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command_name": "recommend-next",
        "applied": True,
        "dry_run": False,
        **result,
    }


def _add_common_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    default_db: Any = argparse.SUPPRESS if suppress_defaults else db.DEFAULT_DB_PATH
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
        "--apply",
        action="store_true",
        default=default_bool,
        help="Persist mutations atomically to SQLite (default is read-only preview).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for progression_engine.py."""
    parser = argparse.ArgumentParser(
        prog="progression_engine.py",
        description="Progression, mastery gates (>=90%), 4-route evaluation, and /next engine.",
    )
    _add_common_args(parser, suppress_defaults=False)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_scope = subparsers.add_parser(
        "recompute-scope",
        help="Recompute allowed_concepts and forbidden_concepts from topic progress.",
    )
    _add_common_args(p_scope, suppress_defaults=True)

    p_gate = subparsers.add_parser(
        "check-gate",
        help="Evaluate (or apply) mastery gates across day0, consolidate, boss, and expansion modes.",
    )
    _add_common_args(p_gate, suppress_defaults=True)
    p_gate.add_argument(
        "--mode",
        choices=("day0", "consolidate", "boss", "expansion"),
        required=True,
        help="Gate evaluation mode.",
    )
    p_gate.add_argument("--topic", dest="topic_id", default=None, help="Topic ID (day0/consolidate).")
    p_gate.add_argument("--score", type=float, default=None, help="Score percentage in [0, 100].")
    p_gate.add_argument(
        "--battery-complete",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether the full practice battery is complete (day0).",
    )
    p_gate.add_argument(
        "--defense-passed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether the conceptual defense interview passed.",
    )
    p_gate.add_argument("--tier", type=int, default=None, help="Tier index 0..8 (boss mode).")
    p_gate.add_argument("--expansion", dest="expansion_id", default=None, help="Expansion ID (expansion mode).")

    p_route = subparsers.add_parser(
        "evaluate-route",
        help="Classify 4-route progression (advance, spiral, surgical, rescue) + fatigue.",
    )
    _add_common_args(p_route, suppress_defaults=True)
    p_route.add_argument("--topic", dest="topic_id", default=None, help="Topic ID being evaluated.")
    p_route.add_argument(
        "--emrn-grade",
        choices=db.VALID_EMRN_GRADES,
        default=None,
        help="EMRN rubric grade (E, M, R, N).",
    )
    p_route.add_argument(
        "--tests-passed-ratio",
        type=float,
        default=1.0,
        help="Fraction of tests passed in [0.0, 1.0].",
    )
    p_route.add_argument(
        "--defense-interview-passed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether conceptual defense interview passed.",
    )
    p_route.add_argument(
        "--hidden-edge-cases-passed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether hidden edge-case tests passed.",
    )
    p_route.add_argument(
        "--core-logic-passed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether core logic tests passed.",
    )
    p_route.add_argument(
        "--low-confidence",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether student signaled low confidence.",
    )
    p_route.add_argument(
        "--root-prerequisite-failed",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether a root prerequisite concept failed.",
    )
    p_route.add_argument("--hints-used", type=int, default=0, help="Count of hints used.")
    p_route.add_argument(
        "--illusion-of-competence-flags",
        type=int,
        default=0,
        help="Count of illusion-of-competence flags.",
    )
    p_route.add_argument("--failed-attempts", type=int, default=0, help="Count of failed attempts.")
    p_route.add_argument(
        "--repeated-error-streak",
        type=int,
        default=0,
        help="Consecutive repeated error streak count.",
    )
    p_route.add_argument("--same-bug-burst", type=int, default=0, help="Repeated same-bug burst count.")
    p_route.add_argument("--impulsive-edits", type=int, default=0, help="Impulsive rapid edits count.")
    p_route.add_argument("--debt-tag", default=None, help="Optional conceptual debt tag for spiral route.")

    p_next = subparsers.add_parser(
        "recommend-next",
        help="Run deterministic /next priority decision tree.",
    )
    _add_common_args(p_next, suppress_defaults=True)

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


def _format_human(result: dict[str, Any]) -> str:
    cmd = result.get("command_name") or result.get("command")
    mode_tag = "applied" if result.get("applied") else "preview"
    if cmd == "recompute-scope":
        return (
            f"Scope recompute ({mode_tag}): allowed={len(result['allowed_concepts'])} "
            f"forbidden={len(result['forbidden_concepts'])}\n"
        )
    if cmd == "check-gate":
        status = "PASS" if result["passed"] else "FAIL"
        return (
            f"Gate [{result['mode']}] {status} ({mode_tag}): "
            f"{result.get('status_before')} -> {result.get('status_after')}\n"
        )
    if cmd == "evaluate-route":
        fat = result["fatigue"]
        return (
            f"Route ({mode_tag}): {result['route']} (db={result['db_route']}) "
            f"fatigue={fat['severity']} action={result['recommended_action']}\n"
        )
    if cmd == "recommend-next":
        return (
            f"Next ({mode_tag}): {result['command']} [{result['priority']}] — {result['reason']}\n"
        )
    return json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for progression_engine.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.subcommand == "recompute-scope":
            result = recompute_scope(args.db, now=args.now, apply=args.apply)
        elif args.subcommand == "check-gate":
            result = check_gate(
                args.db,
                mode=args.mode,
                topic_id=args.topic_id,
                score=args.score,
                battery_complete=args.battery_complete,
                defense_passed=args.defense_passed,
                tier=args.tier,
                expansion_id=args.expansion_id,
                now=args.now,
                apply=args.apply,
            )
        elif args.subcommand == "evaluate-route":
            result = evaluate_route(
                args.db,
                topic_id=args.topic_id,
                emrn_grade=args.emrn_grade,
                tests_passed_ratio=args.tests_passed_ratio,
                defense_interview_passed=args.defense_interview_passed,
                hidden_edge_cases_passed=args.hidden_edge_cases_passed,
                core_logic_passed=args.core_logic_passed,
                low_confidence=args.low_confidence,
                root_prerequisite_failed=args.root_prerequisite_failed,
                hints_used=args.hints_used,
                illusion_of_competence_flags=args.illusion_of_competence_flags,
                failed_attempts=args.failed_attempts,
                repeated_error_streak=args.repeated_error_streak,
                same_bug_burst=args.same_bug_burst,
                impulsive_edits=args.impulsive_edits,
                debt_tag=args.debt_tag,
                now=args.now,
                apply=args.apply,
            )
        elif args.subcommand == "recommend-next":
            result = recommend_next(args.db, now=args.now, apply=args.apply)
        else:
            raise ValueError(f"Unsupported subcommand: {args.subcommand}")
    except (ValueError, FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        if args.json:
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

    if args.json:
        _emit_json(result)
    else:
        sys.stdout.write(_format_human(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
