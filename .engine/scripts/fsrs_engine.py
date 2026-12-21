"""FSRS-6 spaced-repetition engine (SQLite-native) for agy learning v2.0.0.

Implements the complete FSRS-6 DSR model (Difficulty, Stability, Retrievability)
directly over `.engine/state/engine.db` using `db.py` helpers. Mutating commands
persist atomically by default and support `--dry-run` (read-only, zero WAL/SHM
sidecars). Query commands (`due`) always open SQLite in read-only mode.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402

# Default FSRS-6 21-parameter weight vector (w0..w20).
FSRS6_WEIGHTS: tuple[float, ...] = (
    0.212,    # w0:  S0(Again)
    1.2931,   # w1:  S0(Hard)
    2.3065,   # w2:  S0(Good)
    8.2956,   # w3:  S0(Easy)
    6.4133,   # w4:  D0 base
    0.8334,   # w5:  D0 exponent scale
    3.0194,   # w6:  D update delta scale
    0.001,    # w7:  D mean reversion weight
    1.8722,   # w8:  recall stability exp factor
    0.1666,   # w9:  recall stability power
    0.796,    # w10: recall retrievability factor
    1.4835,   # w11: forget stability base
    0.0614,   # w12: forget difficulty power
    0.2629,   # w13: forget stability power
    1.6483,   # w14: forget retrievability factor
    0.6014,   # w15: Hard penalty
    1.8729,   # w16: Easy bonus
    0.5425,   # w17: short-term stability scale
    0.0912,   # w18: short-term stability offset
    0.0658,   # w19: short-term stability decay power (FSRS-6)
    0.1542,   # w20: trainable forgetting-curve decay parameter (FSRS-6)
)

DEFAULT_DESIRED_RETENTION: float = 0.90
DEFAULT_IMPLICIT_WEIGHT: float = 0.35
DEFAULT_CONSOLIDATION_HOURS: float = 24.0
MIN_STABILITY: float = 0.01
MIN_DIFFICULTY: float = 1.0
MAX_DIFFICULTY: float = 10.0
MAX_INTERVAL_DAYS: float = 36500.0
REINTEGRATION_DAILY_CAPS: dict[int, int] = {1: 1, 2: 2, 3: 3}

RATING_LABELS: dict[int, str] = {
    1: "again",
    2: "hard",
    3: "good",
    4: "easy",
}


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp '{value}': {exc}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    """Format a datetime as UTC ISO-8601 without microseconds (`...Z`)."""
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return utc_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_now(now_str: str | None = None) -> datetime:
    """Resolve `--now` override or current UTC time."""
    if now_str is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    return parse_iso_utc(now_str)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def forgetting_factor(weights: Sequence[float] = FSRS6_WEIGHTS) -> float:
    """Return the FSRS-6 power-law forgetting factor calibrated at R(S, S) = 0.9."""
    decay = weights[20]
    return (0.9 ** (-1.0 / decay)) - 1.0


def retrievability(
    elapsed_days: float,
    stability: float,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> float:
    """Compute FSRS-6 retrievability R(t, S) in [0.0, 1.0]."""
    if stability <= 0.0:
        return 0.0
    t = max(0.0, float(elapsed_days))
    if t == 0.0:
        return 1.0
    decay = weights[20]
    factor = forgetting_factor(weights)
    r_val = (1.0 + factor * (t / stability)) ** (-decay)
    return _clamp(r_val, 0.0, 1.0)


def next_interval(
    stability: float,
    desired_retention: float = DEFAULT_DESIRED_RETENTION,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> float:
    """Compute scheduled review interval (in days) for target retention."""
    if not (0.0 < desired_retention < 1.0):
        raise ValueError(
            f"desired_retention must be in (0, 1), got {desired_retention!r}"
        )
    if stability <= 0.0:
        return MIN_STABILITY
    decay = weights[20]
    factor = forgetting_factor(weights)
    raw_interval = (stability / factor) * (
        (desired_retention ** (-1.0 / decay)) - 1.0
    )
    return _clamp(raw_interval, MIN_STABILITY, MAX_INTERVAL_DAYS)


def initial_stability(rating: int, weights: Sequence[float] = FSRS6_WEIGHTS) -> float:
    """Return initial FSRS-6 stability S0(G) for rating G in {1, 2, 3, 4}."""
    if rating not in (1, 2, 3, 4):
        raise ValueError(f"rating must be in 1..4, got {rating!r}")
    return max(MIN_STABILITY, float(weights[rating - 1]))


def initial_difficulty(rating: int, weights: Sequence[float] = FSRS6_WEIGHTS) -> float:
    """Return initial FSRS-6 difficulty D0(G) clamped to [1.0, 10.0]."""
    if rating not in (1, 2, 3, 4):
        raise ValueError(f"rating must be in 1..4, got {rating!r}")
    d0 = weights[4] - math.exp(weights[5] * (rating - 1)) + 1.0
    return _clamp(d0, MIN_DIFFICULTY, MAX_DIFFICULTY)


def next_difficulty(
    difficulty: float,
    rating: int,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> float:
    """Compute updated FSRS-6 difficulty D'(D, G) with damping and mean reversion."""
    if rating not in (1, 2, 3, 4):
        raise ValueError(f"rating must be in 1..4, got {rating!r}")
    base_d = _clamp(difficulty if difficulty > 0.0 else initial_difficulty(3, weights), MIN_DIFFICULTY, MAX_DIFFICULTY)
    delta_d = -weights[6] * (rating - 3)
    damped = base_d + delta_d * ((10.0 - base_d) / 9.0)
    d0_easy = initial_difficulty(4, weights)
    reverted = weights[7] * d0_easy + (1.0 - weights[7]) * damped
    return _clamp(reverted, MIN_DIFFICULTY, MAX_DIFFICULTY)


def short_term_stability(
    stability: float,
    rating: int,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> float:
    """Compute FSRS-6 same-day (short-term) stability transition using w17..w19."""
    s_base = max(MIN_STABILITY, stability)
    inc = math.exp(weights[17] * (rating - 3 + weights[18])) * (s_base ** (-weights[19]))
    if rating >= 3:
        inc = max(1.0, inc)
    return max(MIN_STABILITY, s_base * inc)


def recall_stability(
    difficulty: float,
    stability: float,
    r_val: float,
    rating: int,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> float:
    """Compute FSRS-6 post-recall stability S'_r(D, S, R, G) for G in {2, 3, 4}."""
    s_base = max(MIN_STABILITY, stability)
    d_base = _clamp(difficulty, MIN_DIFFICULTY, MAX_DIFFICULTY)
    r_clamped = _clamp(r_val, 0.0, 1.0)
    hard_penalty = weights[15] if rating == 2 else 1.0
    easy_bonus = weights[16] if rating == 4 else 1.0
    gain = (
        math.exp(weights[8])
        * (11.0 - d_base)
        * (s_base ** (-weights[9]))
        * (math.exp(weights[10] * (1.0 - r_clamped)) - 1.0)
        * hard_penalty
        * easy_bonus
    )
    return max(MIN_STABILITY, s_base * (1.0 + max(0.0, gain)))


def forget_stability(
    difficulty: float,
    stability: float,
    r_val: float,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> float:
    """Compute FSRS-6 post-lapse stability S'_f(D, S, R) for rating Again (1)."""
    s_base = max(MIN_STABILITY, stability)
    d_base = _clamp(difficulty, MIN_DIFFICULTY, MAX_DIFFICULTY)
    r_clamped = _clamp(r_val, 0.0, 1.0)
    s_new = (
        weights[11]
        * (d_base ** (-weights[12]))
        * (((s_base + 1.0) ** weights[13]) - 1.0)
        * math.exp(weights[14] * (1.0 - r_clamped))
    )
    s_cap = s_base / math.exp(weights[17] * weights[18])
    return max(MIN_STABILITY, min(s_new, s_cap))


def compute_fsrs6_transition(
    card: dict[str, Any] | None,
    rating: int,
    now_dt: datetime,
    *,
    desired_retention: float = DEFAULT_DESIRED_RETENTION,
    weights: Sequence[float] = FSRS6_WEIGHTS,
) -> dict[str, Any]:
    """Compute a complete FSRS-6 state transition without mutating storage."""
    if rating not in (1, 2, 3, 4):
        raise ValueError(f"rating must be an integer in 1..4, got {rating!r}")

    if card is None:
        state_before = "new"
        s_before = 0.0
        d_before = 0.0
        reps_before = 0
        lapses_before = 0
        last_review_at = None
        implicit_credit_count = 0
        card_html_preserved = 1
    else:
        state_before = str(card["state"])
        s_before = float(card["stability"])
        d_before = float(card["difficulty"])
        reps_before = int(card["reps"])
        lapses_before = int(card["lapses"])
        last_review_at = card["last_review_at"]
        implicit_credit_count = int(card.get("implicit_credit_count", 0))
        card_html_preserved = int(card.get("card_html_preserved", 1))

    if last_review_at:
        last_dt = parse_iso_utc(str(last_review_at))
        elapsed = max(0.0, (now_dt - last_dt).total_seconds() / 86400.0)
    else:
        elapsed = 0.0

    is_initial = (state_before == "new" and reps_before == 0) or s_before <= 0.0

    if is_initial:
        r_before = 1.0
        s_after = initial_stability(rating, weights)
        d_after = initial_difficulty(rating, weights)
        state_after = "learning" if rating == 1 else "review"
        lapses_after = lapses_before
    else:
        r_before = retrievability(elapsed, s_before, weights)
        d_after = next_difficulty(d_before, rating, weights)
        if elapsed < 1.0:
            s_after = short_term_stability(s_before, rating, weights)
        elif rating == 1:
            s_after = forget_stability(d_before, s_before, r_before, weights)
        else:
            s_after = recall_stability(d_before, s_before, r_before, rating, weights)

        if rating == 1:
            state_after = "relearning"
            lapses_after = lapses_before + 1
        else:
            state_after = "review"
            lapses_after = lapses_before

    raw_interval = next_interval(s_after, desired_retention, weights)
    if rating == 1:
        scheduled = round(_clamp(raw_interval, MIN_STABILITY, 1.0), 4)
    else:
        scheduled = round(_clamp(raw_interval, 1.0, MAX_INTERVAL_DAYS), 4)

    due_dt = now_dt + timedelta(days=scheduled)
    now_iso = format_iso_utc(now_dt)
    due_iso = format_iso_utc(due_dt)

    return {
        "state_before": state_before,
        "state_after": state_after,
        "stability_before": round(s_before, 6),
        "difficulty_before": round(d_before, 6),
        "retrievability_before": round(r_before, 6),
        "stability": round(s_after, 6),
        "difficulty": round(d_after, 6),
        "retrievability_at_due": round(retrievability(scheduled, s_after, weights), 6),
        "elapsed_days": round(elapsed, 6),
        "scheduled_days": scheduled,
        "reps": reps_before + 1,
        "lapses": lapses_after,
        "due_at": due_iso,
        "last_review_at": now_iso,
        "implicit_credit_count": implicit_credit_count,
        "card_html_preserved": card_html_preserved,
        "rating": rating,
        "rating_label": RATING_LABELS[rating],
        "updated_at": now_iso,
    }


def _retest_rating_and_verdict(correct: int, total: int) -> tuple[int, str]:
    """Map cold retest accuracy to FSRS-6 rating and verdict (ADR-024/ADR-027).

    Canonical 3-question mapping:
    - 3/3 -> (4, "strong")
    - 2/3 -> (3, "retained")
    - 1/3 -> (2, "fragile")
    - 0/3 -> (1, "lapsed")
    """
    if isinstance(correct, bool) or not isinstance(correct, int):
        raise ValueError(f"correct must be an integer, got {correct!r}")
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        raise ValueError(f"total must be a positive integer, got {total!r}")
    if not (0 <= correct <= total):
        raise ValueError(
            f"correct ({correct}) must be between 0 and total ({total})."
        )

    if total == 3:
        mapping = {
            3: (4, "strong"),
            2: (3, "retained"),
            1: (2, "fragile"),
            0: (1, "lapsed"),
        }
        return mapping[correct]

    ratio = correct / total
    if correct == total:
        return (4, "strong")
    if ratio >= (2.0 / 3.0):
        return (3, "retained")
    if ratio >= (1.0 / 3.0):
        return (2, "fragile")
    return (1, "lapsed")


def compute_reintegration_state(
    pause_row: dict[str, Any] | None,
    now_dt: datetime,
) -> dict[str, Any]:
    """Compute effective pause and 3-day reintegration ramp state at `now_dt`.

    Schedule:
    - Day 1 -> daily_cap = 1
    - Day 2 -> daily_cap = 2
    - Day 3 -> daily_cap = 3
    - Day 4+ -> inactive, daily_cap = None
    """
    if pause_row is None:
        return {
            "is_paused": False,
            "paused_at": None,
            "resumed_at": None,
            "reason": None,
            "reintegration_active": False,
            "reintegration_day": None,
            "daily_cap": None,
            "reintegration_started_at": None,
        }

    is_paused = bool(pause_row.get("is_paused", 0))
    raw_active = bool(pause_row.get("reintegration_active", 0))
    stored_day = pause_row.get("reintegration_day")
    started_at = pause_row.get("reintegration_started_at")

    if is_paused or not raw_active:
        return {
            "is_paused": is_paused,
            "paused_at": pause_row.get("paused_at"),
            "resumed_at": pause_row.get("resumed_at"),
            "reason": pause_row.get("reason"),
            "reintegration_active": False,
            "reintegration_day": None,
            "daily_cap": 0 if is_paused else None,
            "reintegration_started_at": started_at,
        }

    if started_at:
        started_dt = parse_iso_utc(str(started_at))
        elapsed_seconds = max(0.0, (now_dt - started_dt).total_seconds())
        computed_day = int(elapsed_seconds // 86400) + 1
    elif isinstance(stored_day, int) and not isinstance(stored_day, bool):
        computed_day = stored_day
    else:
        computed_day = 1

    if computed_day > 3:
        return {
            "is_paused": False,
            "paused_at": pause_row.get("paused_at"),
            "resumed_at": pause_row.get("resumed_at"),
            "reason": pause_row.get("reason"),
            "reintegration_active": False,
            "reintegration_day": None,
            "daily_cap": None,
            "reintegration_started_at": started_at,
        }

    effective_day = max(1, min(3, computed_day))
    return {
        "is_paused": False,
        "paused_at": pause_row.get("paused_at"),
        "resumed_at": pause_row.get("resumed_at"),
        "reason": pause_row.get("reason"),
        "reintegration_active": True,
        "reintegration_day": effective_day,
        "daily_cap": REINTEGRATION_DAILY_CAPS[effective_day],
        "reintegration_started_at": started_at,
    }


def _fetch_topic(conn: sqlite3.Connection, topic_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id, title, tier, status, is_quarantined FROM syllabus_topics WHERE id = ?",
        (topic_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Topic '{topic_id}' does not exist in syllabus_topics.")
    return dict(row)


def _fetch_pause_row(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM pause_state WHERE id = 1").fetchone()
    return dict(row) if row is not None else None


def _upsert_fsrs_card_and_history(
    conn: sqlite3.Connection,
    topic_id: str,
    transition: dict[str, Any],
    *,
    review_type: str,
    now_iso: str,
) -> int:
    conn.execute(
        """
        INSERT INTO fsrs_cards (
            topic_id, state, stability, difficulty, elapsed_days,
            scheduled_days, reps, lapses, due_at, last_review_at,
            implicit_credit_count, card_html_preserved, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(topic_id) DO UPDATE SET
            state = excluded.state,
            stability = excluded.stability,
            difficulty = excluded.difficulty,
            elapsed_days = excluded.elapsed_days,
            scheduled_days = excluded.scheduled_days,
            reps = excluded.reps,
            lapses = excluded.lapses,
            due_at = excluded.due_at,
            last_review_at = excluded.last_review_at,
            implicit_credit_count = fsrs_cards.implicit_credit_count,
            card_html_preserved = fsrs_cards.card_html_preserved,
            updated_at = excluded.updated_at
        """,
        (
            topic_id,
            transition["state_after"],
            transition["stability"],
            transition["difficulty"],
            transition["elapsed_days"],
            transition["scheduled_days"],
            transition["reps"],
            transition["lapses"],
            transition["due_at"],
            transition["last_review_at"],
            transition["implicit_credit_count"],
            transition["card_html_preserved"],
            transition["updated_at"],
        ),
    )
    cur = conn.execute(
        """
        INSERT INTO fsrs_review_history (
            topic_id, rating, state_before, state_after,
            stability, difficulty, elapsed_days, scheduled_days,
            review_type, reviewed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            topic_id,
            transition["rating"],
            transition["state_before"],
            transition["state_after"],
            transition["stability"],
            transition["difficulty"],
            transition["elapsed_days"],
            transition["scheduled_days"],
            review_type,
            now_iso,
        ),
    )
    activity_res = db.sync_study_activity_in_conn(conn, now_iso)
    if not activity_res["mutated"]:
        conn.execute(
            "UPDATE meta SET updated_at = ? WHERE id = 1",
            (now_iso,),
        )
    return int(cur.lastrowid)


def _checkpoint_and_close(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def review_topic(
    db_path: Path | str,
    topic_id: str,
    rating: int,
    *,
    now: datetime | str | None = None,
    review_type: str = "warmup",
    desired_retention: float = DEFAULT_DESIRED_RETENTION,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute an FSRS-6 review for `topic_id` (persists unless `dry_run=True`)."""
    now_dt = now if isinstance(now, datetime) else resolve_now(now)
    now_iso = format_iso_utc(now_dt)

    if dry_run:
        with closing(db.connect(db_path, readonly=True)) as conn:
            topic = _fetch_topic(conn, topic_id)
            row = conn.execute(
                "SELECT * FROM fsrs_cards WHERE topic_id = ?", (topic_id,)
            ).fetchone()
            existing = dict(row) if row is not None else None
            transition = compute_fsrs6_transition(
                existing, rating, now_dt, desired_retention=desired_retention
            )
        return {
            "ok": True,
            "command": "review",
            "topic_id": topic_id,
            "topic_title": topic["title"],
            "review_type": review_type,
            "dry_run": True,
            "persisted": False,
            "history_id": None,
            "card": transition,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            topic = _fetch_topic(conn, topic_id)
            row = conn.execute(
                "SELECT * FROM fsrs_cards WHERE topic_id = ?", (topic_id,)
            ).fetchone()
            existing = dict(row) if row is not None else None
            transition = compute_fsrs6_transition(
                existing, rating, now_dt, desired_retention=desired_retention
            )
            history_id = _upsert_fsrs_card_and_history(
                conn,
                topic_id,
                transition,
                review_type=review_type,
                now_iso=now_iso,
            )
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "review",
        "topic_id": topic_id,
        "topic_title": topic["title"],
        "review_type": review_type,
        "dry_run": False,
        "persisted": True,
        "history_id": history_id,
        "card": transition,
    }


def apply_implicit_credit(
    db_path: Path | str,
    topic_ids: Sequence[str],
    source_topic: str,
    *,
    weight: float = DEFAULT_IMPLICIT_WEIGHT,
    now: datetime | str | None = None,
    desired_retention: float = DEFAULT_DESIRED_RETENTION,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply FIRe fractional implicit repetition credit to prerequisite topics."""
    if not (0.0 < weight <= 1.0):
        raise ValueError(f"weight must be in (0.0, 1.0], got {weight!r}")

    now_dt = now if isinstance(now, datetime) else resolve_now(now)
    now_iso = format_iso_utc(now_dt)

    ordered_unique: list[str] = []
    seen: set[str] = set()
    for raw_id in topic_ids:
        tid = raw_id.strip()
        if tid and tid not in seen:
            seen.add(tid)
            ordered_unique.append(tid)

    def _compute_plan(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        _fetch_topic(conn, source_topic)
        updates: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for tid in ordered_unique:
            if tid == source_topic:
                skipped.append({"topic_id": tid, "reason": "matches_source_topic"})
                continue
            topic_row = conn.execute(
                "SELECT id, title FROM syllabus_topics WHERE id = ?", (tid,)
            ).fetchone()
            if topic_row is None:
                skipped.append({"topic_id": tid, "reason": "topic_not_found"})
                continue

            card_row = conn.execute(
                "SELECT * FROM fsrs_cards WHERE topic_id = ?", (tid,)
            ).fetchone()

            if card_row is None:
                base_s = initial_stability(3)
                new_s = round(max(MIN_STABILITY, base_s * weight), 6)
                new_d = round(initial_difficulty(3), 6)
                sched = round(_clamp(next_interval(new_s, desired_retention), 1.0, MAX_INTERVAL_DAYS), 4)
                due_iso = format_iso_utc(now_dt + timedelta(days=sched))
                updates.append(
                    {
                        "topic_id": tid,
                        "topic_title": str(topic_row["title"]),
                        "created": True,
                        "state_before": "new",
                        "state_after": "review",
                        "stability_before": 0.0,
                        "stability_after": new_s,
                        "difficulty": new_d,
                        "elapsed_days": 0.0,
                        "scheduled_days": sched,
                        "reps": 0,
                        "lapses": 0,
                        "due_at": due_iso,
                        "last_review_at": now_iso,
                        "implicit_credit_count": 1,
                        "card_html_preserved": 1,
                    }
                )
            else:
                card = dict(card_row)
                old_s = float(card["stability"])
                old_d = float(card["difficulty"]) or initial_difficulty(3)
                old_state = str(card["state"])
                old_due = card["due_at"]
                old_last = card["last_review_at"]
                old_count = int(card["implicit_credit_count"])
                preserved = int(card["card_html_preserved"])

                if old_last:
                    elapsed = max(0.0, (now_dt - parse_iso_utc(str(old_last))).total_seconds() / 86400.0)
                else:
                    elapsed = 0.0

                full_good = compute_fsrs6_transition(
                    card, 3, now_dt, desired_retention=desired_retention
                )
                delta_s = max(0.0, full_good["stability"] - old_s)
                if delta_s > 0.0:
                    new_s = old_s + weight * delta_s
                else:
                    new_s = max(MIN_STABILITY, old_s * (1.0 + weight * 0.15))
                new_s = round(new_s, 6)

                sched = round(_clamp(next_interval(new_s, desired_retention), 1.0, MAX_INTERVAL_DAYS), 4)
                candidate_due = now_dt + timedelta(days=sched)
                if old_due:
                    old_due_dt = parse_iso_utc(str(old_due))
                    if old_due_dt > candidate_due:
                        candidate_due = old_due_dt
                        sched = round(max(1.0, (candidate_due - now_dt).total_seconds() / 86400.0), 4)

                updates.append(
                    {
                        "topic_id": tid,
                        "topic_title": str(topic_row["title"]),
                        "created": False,
                        "state_before": old_state,
                        "state_after": "review" if old_state == "new" else old_state,
                        "stability_before": round(old_s, 6),
                        "stability_after": new_s,
                        "difficulty": round(old_d, 6),
                        "elapsed_days": round(elapsed, 6),
                        "scheduled_days": sched,
                        "reps": int(card["reps"]),
                        "lapses": int(card["lapses"]),
                        "due_at": format_iso_utc(candidate_due),
                        "last_review_at": now_iso,
                        "implicit_credit_count": old_count + 1,
                        "card_html_preserved": preserved,
                    }
                )
        return updates, skipped

    if dry_run:
        with closing(db.connect(db_path, readonly=True)) as conn:
            updates, skipped = _compute_plan(conn)
        return {
            "ok": True,
            "command": "implicit-credit",
            "source_topic": source_topic,
            "weight": weight,
            "dry_run": True,
            "persisted": False,
            "updated_count": len(updates),
            "updated_topics": updates,
            "skipped": skipped,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            updates, skipped = _compute_plan(conn)
            for item in updates:
                conn.execute(
                    """
                    INSERT INTO fsrs_cards (
                        topic_id, state, stability, difficulty, elapsed_days,
                        scheduled_days, reps, lapses, due_at, last_review_at,
                        implicit_credit_count, card_html_preserved, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(topic_id) DO UPDATE SET
                        state = excluded.state,
                        stability = excluded.stability,
                        difficulty = excluded.difficulty,
                        elapsed_days = excluded.elapsed_days,
                        scheduled_days = excluded.scheduled_days,
                        due_at = excluded.due_at,
                        last_review_at = excluded.last_review_at,
                        implicit_credit_count = excluded.implicit_credit_count,
                        card_html_preserved = fsrs_cards.card_html_preserved,
                        updated_at = excluded.updated_at
                    """,
                    (
                        item["topic_id"],
                        item["state_after"],
                        item["stability_after"],
                        item["difficulty"],
                        item["elapsed_days"],
                        item["scheduled_days"],
                        item["reps"],
                        item["lapses"],
                        item["due_at"],
                        item["last_review_at"],
                        item["implicit_credit_count"],
                        item["card_html_preserved"],
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO fsrs_review_history (
                        topic_id, rating, state_before, state_after,
                        stability, difficulty, elapsed_days, scheduled_days,
                        review_type, reviewed_at
                    ) VALUES (?, 3, ?, ?, ?, ?, ?, ?, 'implicit_credit', ?)
                    """,
                    (
                        item["topic_id"],
                        item["state_before"],
                        item["state_after"],
                        item["stability_after"],
                        item["difficulty"],
                        item["elapsed_days"],
                        item["scheduled_days"],
                        now_iso,
                    ),
                )
            if updates:
                conn.execute(
                    "UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,)
                )
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "implicit-credit",
        "source_topic": source_topic,
        "weight": weight,
        "dry_run": False,
        "persisted": True,
        "updated_count": len(updates),
        "updated_topics": updates,
        "skipped": skipped,
    }


def list_due(
    db_path: Path | str,
    *,
    now: datetime | str | None = None,
    consolidation_hours: float = DEFAULT_CONSOLIDATION_HOURS,
) -> dict[str, Any]:
    """List due FSRS cards and pending consolidations strictly in read-only mode."""
    now_dt = now if isinstance(now, datetime) else resolve_now(now)
    now_iso = format_iso_utc(now_dt)

    with closing(db.connect(db_path, readonly=True)) as conn:
        pause_row = _fetch_pause_row(conn)
        reint = compute_reintegration_state(pause_row, now_dt)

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
                c.reps,
                c.lapses,
                c.due_at,
                c.last_review_at,
                c.implicit_credit_count,
                c.card_html_preserved
            FROM fsrs_cards AS c
            JOIN syllabus_topics AS t ON t.id = c.topic_id
            WHERE c.due_at IS NOT NULL
              AND t.is_quarantined = 0
            ORDER BY c.due_at ASC, c.topic_id ASC
            """
        ).fetchall()

        all_due_cards: list[dict[str, Any]] = []
        for row in card_rows:
            due_dt = parse_iso_utc(str(row["due_at"]))
            if due_dt > now_dt:
                continue
            overdue_days = max(0.0, (now_dt - due_dt).total_seconds() / 86400.0)
            if row["last_review_at"]:
                elapsed = max(
                    0.0,
                    (now_dt - parse_iso_utc(str(row["last_review_at"]))).total_seconds() / 86400.0,
                )
            else:
                elapsed = overdue_days
            s_val = float(row["stability"])
            r_now = retrievability(elapsed, s_val) if s_val > 0.0 else 0.0
            all_due_cards.append(
                {
                    "kind": "fsrs_review",
                    "topic_id": str(row["topic_id"]),
                    "topic_title": str(row["topic_title"]),
                    "tier": int(row["tier"]),
                    "topic_status": str(row["topic_status"]),
                    "state": str(row["state"]),
                    "stability": round(s_val, 6),
                    "difficulty": round(float(row["difficulty"]), 6),
                    "retrievability": round(r_now, 6),
                    "overdue_days": round(overdue_days, 4),
                    "due_at": str(row["due_at"]),
                    "reps": int(row["reps"]),
                    "lapses": int(row["lapses"]),
                    "implicit_credit_count": int(row["implicit_credit_count"]),
                    "card_html_preserved": int(row["card_html_preserved"]),
                }
            )

        all_due_cards.sort(
            key=lambda item: (
                item["retrievability"],
                -item["overdue_days"],
                item["due_at"],
                item["topic_id"],
            )
        )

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

        pending_consolidations: list[dict[str, Any]] = []
        upcoming_consolidations: list[dict[str, Any]] = []
        for row in prov_rows:
            prov_at = row["provisional_at"]
            if not prov_at:
                continue
            prov_dt = parse_iso_utc(str(prov_at))
            elapsed_h = max(0.0, (now_dt - prov_dt).total_seconds() / 3600.0)
            entry = {
                "kind": "consolidation",
                "topic_id": str(row["topic_id"]),
                "topic_title": str(row["topic_title"]),
                "tier": int(row["tier"]),
                "score_percent": row["score_percent"],
                "provisional_at": str(prov_at),
                "elapsed_hours": round(elapsed_h, 2),
                "ready": elapsed_h >= consolidation_hours,
                "remaining_hours": round(max(0.0, consolidation_hours - elapsed_h), 2),
            }
            if elapsed_h >= consolidation_hours:
                pending_consolidations.append(entry)
            else:
                upcoming_consolidations.append(entry)

        pending_consolidations.sort(
            key=lambda item: (-item["elapsed_hours"], item["topic_id"])
        )

    daily_cap = reint["daily_cap"]
    if reint["is_paused"]:
        due_cards = []
        active_consolidations = []
    elif daily_cap is not None:
        due_cards = all_due_cards[:daily_cap]
        remaining_slots = max(0, daily_cap - len(pending_consolidations))
        active_consolidations = pending_consolidations[:daily_cap]
        due_cards = all_due_cards[:remaining_slots] if pending_consolidations else all_due_cards[:daily_cap]
    else:
        due_cards = list(all_due_cards)
        active_consolidations = list(pending_consolidations)

    # Combined priority queue: ready consolidations first, then due FSRS cards by retrievability.
    combined_items: list[dict[str, Any]] = list(active_consolidations) + list(due_cards)
    if not reint["is_paused"] and daily_cap is not None:
        combined_items = combined_items[:daily_cap]

    return {
        "ok": True,
        "command": "due",
        "now": now_iso,
        "is_paused": reint["is_paused"],
        "reintegration": reint,
        "daily_cap": daily_cap,
        "total_due_cards": len(all_due_cards),
        "total_pending_consolidations": len(pending_consolidations),
        "due_cards": due_cards,
        "pending_consolidations": active_consolidations,
        "upcoming_consolidations": upcoming_consolidations,
        "items": combined_items,
    }


def pause_schedule(
    db_path: Path | str,
    *,
    reason: str | None = None,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently freeze schedule state in `pause_state`."""
    now_dt = now if isinstance(now, datetime) else resolve_now(now)
    now_iso = format_iso_utc(now_dt)
    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None

    if dry_run:
        with closing(db.connect(db_path, readonly=True)) as conn:
            current = _fetch_pause_row(conn)
            if current is None:
                raise RuntimeError("Singleton table 'pause_state' is missing.")
            already_paused = bool(current["is_paused"])
            paused_at = str(current["paused_at"]) if already_paused and current["paused_at"] else now_iso
            eff_reason = clean_reason if clean_reason is not None else current["reason"]
        return {
            "ok": True,
            "command": "pause",
            "dry_run": True,
            "persisted": False,
            "already_paused": already_paused,
            "is_paused": True,
            "paused_at": paused_at,
            "reason": eff_reason,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            current = _fetch_pause_row(conn)
            if current is None:
                raise RuntimeError("Singleton table 'pause_state' is missing.")
            already_paused = bool(current["is_paused"])
            if already_paused:
                paused_at = str(current["paused_at"]) if current["paused_at"] else now_iso
                eff_reason = clean_reason if clean_reason is not None else current["reason"]
                if clean_reason is not None or not current["paused_at"]:
                    conn.execute(
                        """
                        UPDATE pause_state
                        SET paused_at = ?, reason = ?, updated_at = ?
                        WHERE id = 1
                        """,
                        (paused_at, eff_reason, now_iso),
                    )
                    conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            else:
                paused_at = now_iso
                eff_reason = clean_reason
                conn.execute(
                    """
                    UPDATE pause_state
                    SET
                        is_paused = 1,
                        paused_at = ?,
                        reason = ?,
                        reintegration_active = 0,
                        reintegration_day = NULL,
                        reintegration_started_at = NULL,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (paused_at, eff_reason, now_iso),
                )
                conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "pause",
        "dry_run": False,
        "persisted": True,
        "already_paused": already_paused,
        "is_paused": True,
        "paused_at": paused_at,
        "reason": eff_reason,
    }


def resume_schedule(
    db_path: Path | str,
    *,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Resume from pause, shifting FSRS/bestiary due timestamps and activating 3-day ramp."""
    now_dt = now if isinstance(now, datetime) else resolve_now(now)
    now_iso = format_iso_utc(now_dt)

    def _plan_resume(conn: sqlite3.Connection) -> dict[str, Any]:
        current = _fetch_pause_row(conn)
        if current is None:
            raise RuntimeError("Singleton table 'pause_state' is missing.")
        if not bool(current["is_paused"]):
            reint = compute_reintegration_state(current, now_dt)
            return {
                "was_paused": False,
                "paused_days": 0.0,
                "delta": timedelta(0),
                "card_shifts": [],
                "bestiary_shifts": [],
                "reintegration": reint,
            }

        paused_at_str = current.get("paused_at")
        paused_dt = parse_iso_utc(str(paused_at_str)) if paused_at_str else now_dt
        delta_seconds = max(0.0, (now_dt - paused_dt).total_seconds())
        delta = timedelta(seconds=delta_seconds)
        paused_days = round(delta_seconds / 86400.0, 4)

        card_shifts: list[dict[str, Any]] = []
        for row in conn.execute(
            "SELECT topic_id, due_at, last_review_at FROM fsrs_cards ORDER BY topic_id ASC"
        ).fetchall():
            old_due = row["due_at"]
            old_last = row["last_review_at"]
            if old_due is None and old_last is None:
                continue
            new_due = (
                format_iso_utc(parse_iso_utc(str(old_due)) + delta)
                if old_due is not None
                else None
            )
            new_last = (
                format_iso_utc(parse_iso_utc(str(old_last)) + delta)
                if old_last is not None
                else None
            )
            card_shifts.append(
                {
                    "topic_id": str(row["topic_id"]),
                    "old_due_at": old_due,
                    "new_due_at": new_due,
                    "old_last_review_at": old_last,
                    "new_last_review_at": new_last,
                }
            )

        bestiary_shifts: list[dict[str, Any]] = []
        for row in conn.execute(
            """
            SELECT bug_id, next_attack_at, last_seen_at
            FROM bestiary
            WHERE status != 'defeated'
            ORDER BY bug_id ASC
            """
        ).fetchall():
            old_next = row["next_attack_at"]
            old_seen = row["last_seen_at"]
            if old_next is None and old_seen is None:
                continue
            new_next = (
                format_iso_utc(parse_iso_utc(str(old_next)) + delta)
                if old_next is not None
                else None
            )
            new_seen = (
                format_iso_utc(parse_iso_utc(str(old_seen)) + delta)
                if old_seen is not None
                else None
            )
            bestiary_shifts.append(
                {
                    "bug_id": str(row["bug_id"]),
                    "old_next_attack_at": old_next,
                    "new_next_attack_at": new_next,
                    "old_last_seen_at": old_seen,
                    "new_last_seen_at": new_seen,
                }
            )

        reint = {
            "is_paused": False,
            "paused_at": paused_at_str,
            "resumed_at": now_iso,
            "reason": current.get("reason"),
            "reintegration_active": True,
            "reintegration_day": 1,
            "daily_cap": 1,
            "reintegration_started_at": now_iso,
        }
        return {
            "was_paused": True,
            "paused_days": paused_days,
            "delta": delta,
            "card_shifts": card_shifts,
            "bestiary_shifts": bestiary_shifts,
            "reintegration": reint,
        }

    if dry_run:
        with closing(db.connect(db_path, readonly=True)) as conn:
            plan = _plan_resume(conn)
        return {
            "ok": True,
            "command": "resume",
            "dry_run": True,
            "persisted": False,
            "was_paused": plan["was_paused"],
            "paused_days": plan["paused_days"],
            "shifted_cards": len(plan["card_shifts"]),
            "shifted_bestiary": len(plan["bestiary_shifts"]),
            "reintegration": plan["reintegration"],
            "ramp_schedule": {"1": 1, "2": 2, "3": 3, "4+": None},
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            plan = _plan_resume(conn)
            if plan["was_paused"]:
                for shift in plan["card_shifts"]:
                    conn.execute(
                        """
                        UPDATE fsrs_cards
                        SET due_at = ?, last_review_at = ?, updated_at = ?
                        WHERE topic_id = ?
                        """,
                        (
                            shift["new_due_at"],
                            shift["new_last_review_at"],
                            now_iso,
                            shift["topic_id"],
                        ),
                    )
                for shift in plan["bestiary_shifts"]:
                    conn.execute(
                        """
                        UPDATE bestiary
                        SET next_attack_at = ?, last_seen_at = ?, updated_at = ?
                        WHERE bug_id = ?
                        """,
                        (
                            shift["new_next_attack_at"],
                            shift["new_last_seen_at"],
                            now_iso,
                            shift["bug_id"],
                        ),
                    )
                conn.execute(
                    """
                    UPDATE pause_state
                    SET
                        is_paused = 0,
                        resumed_at = ?,
                        reintegration_active = 1,
                        reintegration_day = 1,
                        reintegration_started_at = ?,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso, now_iso, now_iso),
                )
                conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "resume",
        "dry_run": False,
        "persisted": plan["was_paused"],
        "was_paused": plan["was_paused"],
        "paused_days": plan["paused_days"],
        "shifted_cards": len(plan["card_shifts"]),
        "shifted_bestiary": len(plan["bestiary_shifts"]),
        "reintegration": plan["reintegration"],
        "ramp_schedule": {"1": 1, "2": 2, "3": 3, "4+": None},
    }


def retest_topic(
    db_path: Path | str,
    topic_id: str,
    correct: int,
    total: int,
    *,
    create_if_missing: bool = False,
    now: datetime | str | None = None,
    desired_retention: float = DEFAULT_DESIRED_RETENTION,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply a cold retest while preserving consolidated_at, card_version, and card_html_preserved=1."""
    rating, verdict = _retest_rating_and_verdict(correct, total)
    now_dt = now if isinstance(now, datetime) else resolve_now(now)
    now_iso = format_iso_utc(now_dt)

    def _inspect(conn: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any], str]:
        topic = _fetch_topic(conn, topic_id)
        card_row = conn.execute(
            "SELECT * FROM fsrs_cards WHERE topic_id = ?", (topic_id,)
        ).fetchone()
        if card_row is None and not create_if_missing:
            raise ValueError(
                f"No FSRS card exists for topic '{topic_id}'. Pass --create-if-missing to initialize one."
            )
        existing_card = dict(card_row) if card_row is not None else None
        transition = compute_fsrs6_transition(
            existing_card, rating, now_dt, desired_retention=desired_retention
        )
        # REQ-26B / ADR-037: always preserve card HTML flag = 1.
        transition["card_html_preserved"] = 1

        prog_row = conn.execute(
            "SELECT * FROM progress WHERE topic_id = ?", (topic_id,)
        ).fetchone()
        prog = dict(prog_row) if prog_row is not None else None

        current_status = str(prog["status"]) if prog is not None else str(topic["status"])
        new_status = current_status
        if rating == 1 and current_status == "consolidated":
            new_status = "decaying"
        elif rating >= 3 and current_status == "decaying":
            new_status = "consolidated"

        return topic, existing_card, prog, transition, new_status

    if dry_run:
        with closing(db.connect(db_path, readonly=True)) as conn:
            topic, _, prog, transition, new_status = _inspect(conn)
        return {
            "ok": True,
            "command": "retest",
            "topic_id": topic_id,
            "topic_title": topic["title"],
            "correct": correct,
            "total": total,
            "rating": rating,
            "verdict": verdict,
            "status_after": new_status,
            "consolidated_at_preserved": prog["consolidated_at"] if prog else None,
            "card_version_preserved": prog["card_version"] if prog else 1,
            "card_html_preserved": 1,
            "dry_run": True,
            "persisted": False,
            "history_id": None,
            "card": transition,
        }

    conn = db.connect(db_path, readonly=False)
    try:
        with db.transaction(conn):
            topic, _, prog, transition, new_status = _inspect(conn)
            history_id = _upsert_fsrs_card_and_history(
                conn,
                topic_id,
                transition,
                review_type="retest",
                now_iso=now_iso,
            )
            conn.execute(
                "UPDATE fsrs_cards SET card_html_preserved = 1 WHERE topic_id = ?",
                (topic_id,),
            )
            if prog is not None:
                # Preserve consolidated_at, card_version, and card_html_preserved = 1 intact (REQ-26B, ADR-037).
                conn.execute(
                    """
                    UPDATE progress
                    SET
                        status = ?,
                        card_html_preserved = 1,
                        updated_at = ?
                    WHERE topic_id = ?
                    """,
                    (new_status, now_iso, topic_id),
                )
            if new_status != str(topic["status"]):
                conn.execute(
                    "UPDATE syllabus_topics SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, now_iso, topic_id),
                )
            updated_prog = conn.execute(
                "SELECT consolidated_at, card_version, card_html_preserved FROM progress WHERE topic_id = ?",
                (topic_id,),
            ).fetchone()
    finally:
        _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "retest",
        "topic_id": topic_id,
        "topic_title": topic["title"],
        "correct": correct,
        "total": total,
        "rating": rating,
        "verdict": verdict,
        "status_after": new_status,
        "consolidated_at_preserved": updated_prog["consolidated_at"] if updated_prog else None,
        "card_version_preserved": int(updated_prog["card_version"]) if updated_prog else 1,
        "card_html_preserved": int(updated_prog["card_html_preserved"]) if updated_prog else 1,
        "dry_run": False,
        "persisted": True,
        "history_id": history_id,
        "card": transition,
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
        "--dry-run",
        action="store_true",
        default=default_bool,
        help="Simulate without mutating the database or leaving WAL/SHM sidecars.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for fsrs_engine.py."""
    parser = argparse.ArgumentParser(
        prog="fsrs_engine.py",
        description="FSRS-6 spaced-repetition engine (SQLite-native) for agy learning v2.0.0.",
    )
    _add_common_args(parser, suppress_defaults=False)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_review = subparsers.add_parser(
        "review",
        help="Record an FSRS-6 review for a topic (persists by default).",
    )
    _add_common_args(p_review, suppress_defaults=True)
    p_review.add_argument(
        "topic_id",
        nargs="?",
        default=None,
        help="Target topic ID.",
    )
    p_review.add_argument(
        "--topic-id",
        dest="topic_id_opt",
        default=None,
        help="Optional ADR-021 alias for target topic ID.",
    )
    p_review.add_argument(
        "--rating",
        type=int,
        choices=(1, 2, 3, 4),
        required=True,
        help="FSRS rating: 1=Again, 2=Hard, 3=Good, 4=Easy.",
    )
    p_review.add_argument(
        "--review-type",
        default="warmup",
        help="Review type label stored in fsrs_review_history.",
    )
    p_review.add_argument(
        "--desired-retention",
        type=float,
        default=DEFAULT_DESIRED_RETENTION,
        help="Target retention probability in (0, 1).",
    )

    p_implicit = subparsers.add_parser(
        "implicit-credit",
        help="Apply FIRe implicit repetition credit to lower/prerequisite topics.",
    )
    _add_common_args(p_implicit, suppress_defaults=True)
    p_implicit.add_argument(
        "--topics",
        required=True,
        help="Comma-separated list of target topic IDs.",
    )
    p_implicit.add_argument(
        "--source-topic",
        required=True,
        help="Higher-level source topic that triggered implicit credit.",
    )
    p_implicit.add_argument(
        "--weight",
        type=float,
        default=DEFAULT_IMPLICIT_WEIGHT,
        help="Fractional credit weight in (0, 1] (default: 0.35).",
    )

    p_due = subparsers.add_parser(
        "due",
        help="List due FSRS cards and pending consolidations (read-only).",
    )
    _add_common_args(p_due, suppress_defaults=True)

    p_pause = subparsers.add_parser(
        "pause",
        help="Idempotently pause the schedule in pause_state.",
    )
    _add_common_args(p_pause, suppress_defaults=True)
    p_pause.add_argument(
        "--reason",
        default=None,
        help="Optional human-readable pause reason.",
    )

    p_resume = subparsers.add_parser(
        "resume",
        help="Resume from pause, shift due dates, and activate 3-day reintegration ramp.",
    )
    _add_common_args(p_resume, suppress_defaults=True)

    p_retest = subparsers.add_parser(
        "retest",
        help="Apply a cold retest while preserving consolidated_at, card_version, and card HTML.",
    )
    _add_common_args(p_retest, suppress_defaults=True)
    p_retest.add_argument(
        "topic_id",
        nargs="?",
        default=None,
        help="Target topic ID.",
    )
    p_retest.add_argument(
        "--topic-id",
        dest="topic_id_opt",
        default=None,
        help="Optional alias for target topic ID.",
    )
    p_retest.add_argument(
        "--correct",
        type=int,
        required=True,
        help="Number of correct answers (0..total).",
    )
    p_retest.add_argument(
        "--total",
        type=int,
        required=True,
        help="Total retest questions (>= 1).",
    )
    p_retest.add_argument(
        "--create-if-missing",
        action="store_true",
        help="Initialize a new FSRS card if one does not exist yet.",
    )

    return parser


def _resolve_topic_arg(positional: str | None, option: str | None) -> str:
    if positional and option and positional != option:
        raise ValueError(
            f"Conflicting topic IDs provided: positional '{positional}' vs --topic-id '{option}'."
        )
    chosen = positional or option
    if not chosen or not chosen.strip():
        raise ValueError("A topic_id must be provided (positional or via --topic-id).")
    return chosen.strip()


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
    cmd = result.get("command")
    if cmd == "review":
        c = result["card"]
        mode = "dry-run" if result["dry_run"] else "saved"
        return (
            f"FSRS review ({mode}): topic={result['topic_id']} rating={c['rating']}({c['rating_label']}) "
            f"state={c['state_before']}->{c['state_after']} S={c['stability']:.2f}d D={c['difficulty']:.2f} "
            f"due={c['due_at']}\n"
        )
    if cmd == "implicit-credit":
        mode = "dry-run" if result["dry_run"] else "saved"
        return (
            f"FIRe implicit credit ({mode}): source={result['source_topic']} "
            f"weight={result['weight']} updated={result['updated_count']} skipped={len(result['skipped'])}\n"
        )
    if cmd == "due":
        return (
            f"FSRS due ({result['now']}): paused={result['is_paused']} "
            f"daily_cap={result['daily_cap']} due_cards={len(result['due_cards'])}/{result['total_due_cards']} "
            f"pending_consolidations={len(result['pending_consolidations'])}/{result['total_pending_consolidations']}\n"
        )
    if cmd == "pause":
        mode = "dry-run" if result["dry_run"] else "saved"
        return (
            f"Schedule pause ({mode}): is_paused={result['is_paused']} "
            f"paused_at={result['paused_at']} already_paused={result['already_paused']}\n"
        )
    if cmd == "resume":
        mode = "dry-run" if result["dry_run"] else "saved"
        reint = result["reintegration"]
        return (
            f"Schedule resume ({mode}): was_paused={result['was_paused']} "
            f"paused_days={result['paused_days']} shifted_cards={result['shifted_cards']} "
            f"shifted_bestiary={result['shifted_bestiary']} daily_cap={reint['daily_cap']}\n"
        )
    if cmd == "retest":
        mode = "dry-run" if result["dry_run"] else "saved"
        return (
            f"Cold retest ({mode}): topic={result['topic_id']} score={result['correct']}/{result['total']} "
            f"rating={result['rating']} verdict={result['verdict']} status={result['status_after']} "
            f"card_html_preserved={result['card_html_preserved']}\n"
        )
    return json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for fsrs_engine.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.subcommand == "review":
            tid = _resolve_topic_arg(args.topic_id, args.topic_id_opt)
            result = review_topic(
                args.db,
                tid,
                args.rating,
                now=args.now,
                review_type=args.review_type,
                desired_retention=args.desired_retention,
                dry_run=args.dry_run,
            )
        elif args.subcommand == "implicit-credit":
            topics = [part.strip() for part in args.topics.split(",") if part.strip()]
            result = apply_implicit_credit(
                args.db,
                topics,
                args.source_topic,
                weight=args.weight,
                now=args.now,
                dry_run=args.dry_run,
            )
        elif args.subcommand == "due":
            result = list_due(args.db, now=args.now)
        elif args.subcommand == "pause":
            result = pause_schedule(
                args.db,
                reason=args.reason,
                now=args.now,
                dry_run=args.dry_run,
            )
        elif args.subcommand == "resume":
            result = resume_schedule(
                args.db,
                now=args.now,
                dry_run=args.dry_run,
            )
        elif args.subcommand == "retest":
            tid = _resolve_topic_arg(args.topic_id, args.topic_id_opt)
            result = retest_topic(
                args.db,
                tid,
                args.correct,
                args.total,
                create_if_missing=args.create_if_missing,
                now=args.now,
                dry_run=args.dry_run,
            )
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
