"""Isolated unit and CLI tests for `.engine/scripts/fsrs_engine.py` (FSRS-6).

All tests run strictly inside `tempfile.TemporaryDirectory()` closing SQLite
connections explicitly before teardown with zero WAL/SHM sidecars (ADR-040).
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import build_sample_curriculum_payload, create_temp_db, run_script

import db
import fsrs_engine
import validate_state


class TestFsrsEngine(unittest.TestCase):
    """Comprehensive tests for FSRS-6 DSR transitions, FIRe credit, pause/resume, and retest."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "fsrs.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_review_dry_run_leaves_db_unmutated_and_zero_sidecars(self) -> None:
        proc = run_script(
            "fsrs_engine.py",
            [
                "review",
                "t0_vars",
                "--rating",
                "3",
                "--now",
                "2026-12-01T10:00:00Z",
                "--dry-run",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["dry_run"])
        self.assertFalse(data["persisted"])
        self.assertEqual(data["card"]["state_after"], "review")
        self.assertGreater(data["card"]["stability"], 2.0)
        self.assertEqual(db.get_sidecars(self.db_path), [])

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM fsrs_cards").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM fsrs_review_history").fetchone()[0], 0)

    def test_review_persists_dsr_progression_and_supports_topic_id_flag(self) -> None:
        # First review via positional topic_id
        p1 = run_script(
            "fsrs_engine.py",
            [
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-01T10:00:00Z",
                "--json",
                "review",
                "t0_vars",
                "--rating",
                "3",
            ],
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        d1 = json.loads(p1.stdout)
        self.assertTrue(d1["persisted"])
        self.assertEqual(d1["card"]["reps"], 1)
        self.assertEqual(d1["card"]["state_after"], "review")

        # Second review 3 days later with Easy -> stability increases, difficulty bounded [1, 10]
        p2 = run_script(
            "fsrs_engine.py",
            [
                "review",
                "--topic-id",
                "t0_vars",
                "--rating",
                "4",
                "--now",
                "2026-12-04T10:00:00Z",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        d2 = json.loads(p2.stdout)
        self.assertEqual(d2["card"]["reps"], 2)
        self.assertGreater(d2["card"]["stability"], d1["card"]["stability"])
        self.assertGreaterEqual(d2["card"]["difficulty"], 1.0)
        self.assertLessEqual(d2["card"]["difficulty"], 10.0)

        # Lapse review (Again = 1) transitions to relearning and increments lapses
        p3 = run_script(
            "fsrs_engine.py",
            [
                "review",
                "t0_vars",
                "--rating",
                "1",
                "--now",
                "2026-12-20T10:00:00Z",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        d3 = json.loads(p3.stdout)
        self.assertEqual(d3["card"]["state_after"], "relearning")
        self.assertEqual(d3["card"]["lapses"], 1)
        self.assertLess(d3["card"]["stability"], d2["card"]["stability"])
        self.assertEqual(db.get_sidecars(self.db_path), [])
        self.assertTrue(validate_state.validate_database(self.db_path)["ok"])

    def test_implicit_credit_increments_counter_and_extends_stability(self) -> None:
        fsrs_engine.review_topic(self.db_path, "t0_vars", 3, now="2026-12-01T10:00:00Z")
        fsrs_engine.review_topic(self.db_path, "t0_funcs", 2, now="2026-12-01T10:00:00Z")

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            s_before = conn.execute(
                "SELECT stability FROM fsrs_cards WHERE topic_id = 't0_vars'"
            ).fetchone()[0]

        proc = run_script(
            "fsrs_engine.py",
            [
                "implicit-credit",
                "--topics",
                "t0_vars,t0_funcs,t1_ctrl",
                "--source-topic",
                "t1_ctrl",
                "--weight",
                "0.35",
                "--now",
                "2026-12-04T10:00:00Z",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["updated_count"], 2)
        self.assertEqual(len(res["skipped"]), 1)
        self.assertEqual(res["skipped"][0]["topic_id"], "t1_ctrl")

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            row = dict(
                conn.execute(
                    "SELECT stability, implicit_credit_count FROM fsrs_cards WHERE topic_id = 't0_vars'"
                ).fetchone()
            )
        self.assertEqual(row["implicit_credit_count"], 1)
        self.assertGreater(row["stability"], s_before)
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_pause_idempotent_resume_shifts_dates_and_enforces_three_day_ramp(self) -> None:
        for tid in ("t0_vars", "t0_funcs", "t1_ctrl", "t2_own"):
            fsrs_engine.review_topic(self.db_path, tid, 2, now="2026-12-01T10:00:00Z")

        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute(
                    """
                    INSERT INTO bestiary (
                        bug_id, topic_id, title, status, last_seen_at, next_attack_at,
                        created_at, updated_at
                    ) VALUES (
                        'bug_1', 't0_vars', 'Shadowed binding', 'active',
                        '2026-12-02T10:00:00Z', '2026-12-08T10:00:00Z',
                        '2026-12-02T10:00:00Z', '2026-12-02T10:00:00Z'
                    )
                    """
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # First pause + second idempotent pause
        p1 = json.loads(
            run_script(
                "fsrs_engine.py",
                ["pause", "--reason", "Vacation", "--now", "2026-12-05T10:00:00Z", "--db", str(self.db_path), "--json"],
            ).stdout
        )
        p2 = json.loads(
            run_script(
                "fsrs_engine.py",
                ["pause", "--now", "2026-12-07T10:00:00Z", "--db", str(self.db_path), "--json"],
            ).stdout
        )
        self.assertFalse(p1["already_paused"])
        self.assertTrue(p2["already_paused"])
        self.assertEqual(p2["paused_at"], "2026-12-05T10:00:00Z")

        # While paused, due reports is_paused=True and returns 0 active items
        due_paused = json.loads(
            run_script(
                "fsrs_engine.py",
                ["due", "--now", "2026-12-10T10:00:00Z", "--db", str(self.db_path), "--json"],
            ).stdout
        )
        self.assertTrue(due_paused["is_paused"])
        self.assertEqual(due_paused["due_cards"], [])

        # Resume after 10 days -> shifts 4 cards & 1 bestiary entry by +10 days
        res = json.loads(
            run_script(
                "fsrs_engine.py",
                ["resume", "--now", "2026-12-15T10:00:00Z", "--db", str(self.db_path), "--json"],
            ).stdout
        )
        self.assertTrue(res["was_paused"])
        self.assertAlmostEqual(res["paused_days"], 10.0, places=2)
        self.assertEqual(res["shifted_cards"], 4)
        self.assertEqual(res["shifted_bestiary"], 1)
        self.assertEqual(res["reintegration"]["daily_cap"], 1)

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            shifted_attack = conn.execute(
                "SELECT next_attack_at FROM bestiary WHERE bug_id = 'bug_1'"
            ).fetchone()[0]
        self.assertEqual(shifted_attack, "2026-12-18T10:00:00Z")

        # Mark all 4 cards overdue to verify 3-day ramp caps: day 1 -> 1, day 2 -> 2, day 3 -> 3, day 4 -> None (all 4)
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE fsrs_cards SET due_at = '2026-12-14T00:00:00Z'")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        for day_offset, expected_cap, expected_count in (
            (0, 1, 1),
            (1, 2, 2),
            (2, 3, 3),
            (3, None, 4),
        ):
            ts = f"2026-12-{15 + day_offset}T12:00:00Z"
            due_out = json.loads(
                run_script(
                    "fsrs_engine.py",
                    ["due", "--now", ts, "--db", str(self.db_path), "--json"],
                ).stdout
            )
            self.assertEqual(due_out["daily_cap"], expected_cap)
            self.assertEqual(len(due_out["due_cards"]), expected_count)
            self.assertEqual(due_out["total_due_cards"], 4)
            self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_retest_mapping_and_preservation_of_card_invariants(self) -> None:
        self.assertEqual(fsrs_engine._retest_rating_and_verdict(3, 3)[0], 4)
        self.assertEqual(fsrs_engine._retest_rating_and_verdict(2, 3)[0], 3)
        self.assertEqual(fsrs_engine._retest_rating_and_verdict(1, 3)[0], 2)
        self.assertEqual(fsrs_engine._retest_rating_and_verdict(0, 3)[0], 1)

        # Without --create-if-missing on missing card -> error
        proc_miss = run_script(
            "fsrs_engine.py",
            ["retest", "t0_vars", "--correct", "3", "--total", "3", "--db", str(self.db_path), "--json"],
        )
        self.assertNotEqual(proc_miss.returncode, 0)

        # With --create-if-missing succeeds and initializes card
        proc_create = run_script(
            "fsrs_engine.py",
            [
                "retest",
                "t0_vars",
                "--correct",
                "3",
                "--total",
                "3",
                "--create-if-missing",
                "--now",
                "2026-12-01T10:00:00Z",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(proc_create.returncode, 0, proc_create.stderr)
        self.assertEqual(json.loads(proc_create.stdout)["rating"], 4)

        # Seed consolidated progress with card_version=3 and consolidated_at
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE syllabus_topics SET status = 'consolidated' WHERE id = 't0_vars'")
                conn.execute(
                    """
                    INSERT INTO progress (
                        topic_id, status, score_percent, card_version, card_html_preserved,
                        provisional_at, consolidated_at, updated_at
                    ) VALUES (
                        't0_vars', 'consolidated', 96.0, 3, 1,
                        '2026-12-01T10:00:00Z', '2026-12-03T10:00:00Z', '2026-12-03T10:00:00Z'
                    )
                    """
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # 0/3 retest -> decaying status, yet consolidated_at, card_version, card_html_preserved=1 stay intact!
        proc_lapse = run_script(
            "fsrs_engine.py",
            [
                "retest",
                "t0_vars",
                "--correct",
                "0",
                "--total",
                "3",
                "--now",
                "2026-12-12T10:00:00Z",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(proc_lapse.returncode, 0, proc_lapse.stderr)
        lapse_data = json.loads(proc_lapse.stdout)
        self.assertEqual(lapse_data["rating"], 1)
        self.assertEqual(lapse_data["status_after"], "decaying")
        self.assertEqual(lapse_data["consolidated_at_preserved"], "2026-12-03T10:00:00Z")
        self.assertEqual(lapse_data["card_version_preserved"], 3)
        self.assertEqual(lapse_data["card_html_preserved"], 1)

        # 2/3 retest restores consolidated status while keeping original consolidated_at and card_version
        proc_recover = run_script(
            "fsrs_engine.py",
            [
                "retest",
                "t0_vars",
                "--correct",
                "2",
                "--total",
                "3",
                "--now",
                "2026-12-14T10:00:00Z",
                "--db",
                str(self.db_path),
                "--json",
            ],
        )
        self.assertEqual(proc_recover.returncode, 0, proc_recover.stderr)
        rec_data = json.loads(proc_recover.stdout)
        self.assertEqual(rec_data["rating"], 3)
        self.assertEqual(rec_data["status_after"], "consolidated")
        self.assertEqual(rec_data["consolidated_at_preserved"], "2026-12-03T10:00:00Z")
        self.assertEqual(rec_data["card_version_preserved"], 3)
        self.assertEqual(rec_data["card_html_preserved"], 1)
        self.assertEqual(db.get_sidecars(self.db_path), [])
        self.assertTrue(validate_state.validate_database(self.db_path)["ok"])


if __name__ == "__main__":
    unittest.main()
