"""Isolated unit and CLI tests for `.engine/scripts/progression_engine.py`.

Covers `recompute-scope`, `check-gate` (4 modes), `evaluate-route` (4 routes,
fatigue detector, FK-safe spiral debt), and `recommend-next` including ADR-028
bestiary deduplication strictly over `is_overdue == True`.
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
import progression_engine
import validate_state


class TestProgressionEngine(unittest.TestCase):
    """Comprehensive tests for mastery gates, scope recompute, 4 routes, and `/next`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "prog.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(
                conn,
                {
                    "initialized": True,
                    "student_name": "Grace Hopper",
                    "language": "Rust",
                    "language_version": "1.84",
                    "quota_mode": "eco",
                },
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_recompute_scope_preview_readonly_vs_apply(self) -> None:
        # Preview without --apply must not mutate meta and leaves 0 sidecars
        p_prev = run_script(
            "progression_engine.py",
            ["recompute-scope", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(p_prev.returncode, 0, p_prev.stderr)
        prev = json.loads(p_prev.stdout)
        self.assertFalse(prev["applied"])
        self.assertEqual(prev["allowed_concepts"], [])
        self.assertIn("c_async_teaser", prev["forbidden_concepts"])
        self.assertEqual(db.get_sidecars(self.db_path), [])

        # Promote t0_vars then apply recompute-scope
        progression_engine.check_gate(
            self.db_path, mode="day0", topic_id="t0_vars", score=95.0, now="2026-12-01T10:00:00Z", apply=True
        )
        p_app = run_script(
            "progression_engine.py",
            ["recompute-scope", "--apply", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(p_app.returncode, 0, p_app.stderr)
        app = json.loads(p_app.stdout)
        self.assertTrue(app["applied"])
        self.assertEqual(app["allowed_concepts"], ["c_vars"])
        self.assertNotIn("c_vars", app["forbidden_concepts"])
        self.assertIn("c_ctrl", app["forbidden_concepts"])
        self.assertIn("c_async_teaser", app["forbidden_concepts"])

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            meta = dict(conn.execute("SELECT allowed_concepts_json, forbidden_concepts_json FROM meta WHERE id = 1").fetchone())
        self.assertEqual(json.loads(meta["allowed_concepts_json"]), ["c_vars"])
        self.assertIn("c_async_teaser", json.loads(meta["forbidden_concepts_json"]))
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_check_gate_all_four_modes(self) -> None:
        # 1. day0 rejects < 90% and --no-defense-passed / --no-battery-complete
        for extra in (["--score", "88"], ["--score", "95", "--no-defense-passed"], ["--score", "95", "--no-battery-complete"]):
            res = json.loads(
                run_script(
                    "progression_engine.py",
                    ["check-gate", "--mode", "day0", "--topic", "t0_vars", *extra, "--db", str(self.db_path), "--json"],
                ).stdout
            )
            self.assertFalse(res["passed"])

        # day0 passes with --apply -> provisional and unlocks t0_funcs
        g0 = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "check-gate",
                    "--mode",
                    "day0",
                    "--topic",
                    "t0_vars",
                    "--score",
                    "95",
                    "--battery-complete",
                    "--defense-passed",
                    "--now",
                    "2026-12-01T10:00:00Z",
                    "--apply",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertTrue(g0["passed"] and g0["applied"])
        self.assertEqual(g0["status_after"], "provisional")
        self.assertIn("t0_funcs", g0["unlocked"]["unlocked_topics"])

        # 2. consolidate rejects < 24h, passes >= 24h
        c_early = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "check-gate",
                    "--mode",
                    "consolidate",
                    "--topic",
                    "t0_vars",
                    "--score",
                    "96",
                    "--now",
                    "2026-12-02T04:00:00Z",
                    "--apply",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertFalse(c_early["passed"])

        c_ok = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "check-gate",
                    "--mode",
                    "consolidate",
                    "--topic",
                    "t0_vars",
                    "--score",
                    "96",
                    "--now",
                    "2026-12-02T11:00:00Z",
                    "--apply",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertTrue(c_ok["passed"] and c_ok["applied"])
        self.assertEqual(c_ok["status_after"], "consolidated")
        self.assertEqual(c_ok["consolidated_at"], "2026-12-02T11:00:00Z")

        # 3. boss requires ALL core topics in Tier 0 >= 90%
        b_fail = json.loads(
            run_script(
                "progression_engine.py",
                ["check-gate", "--mode", "boss", "--tier", "0", "--db", str(self.db_path), "--json"],
            ).stdout
        )
        self.assertFalse(b_fail["passed"])

        progression_engine.check_gate(
            self.db_path, mode="day0", topic_id="t0_funcs", score=92.0, now="2026-12-02T12:00:00Z", apply=True
        )
        b_ok = json.loads(
            run_script(
                "progression_engine.py",
                ["check-gate", "--mode", "boss", "--tier", "0", "--apply", "--db", str(self.db_path), "--json"],
            ).stdout
        )
        self.assertTrue(b_ok["passed"] and b_ok["applied"])
        self.assertEqual(b_ok["boss_id"], "tier-0")
        self.assertEqual(b_ok["status_after"], "ready")

        # 4. expansion completes DLC without degrading parent topic or its Card (ADR-018)
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE syllabus_topics SET status = 'consolidated' WHERE id = 't2_own'")
                conn.execute(
                    """
                    INSERT INTO progress (
                        topic_id, status, score_percent, card_version, card_html_preserved,
                        provisional_at, consolidated_at, updated_at
                    ) VALUES (
                        't2_own', 'consolidated', 95.0, 2, 1,
                        '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z'
                    )
                    """
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        exp_ok = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "check-gate",
                    "--mode",
                    "expansion",
                    "--expansion",
                    "exp_own_v1",
                    "--score",
                    "94",
                    "--defense-passed",
                    "--apply",
                    "--now",
                    "2026-12-05T10:00:00Z",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertTrue(exp_ok["passed"] and exp_ok["applied"])
        self.assertEqual(exp_ok["status_after"], "completed")
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            parent = dict(
                conn.execute(
                    "SELECT status, consolidated_at, card_version, card_html_preserved FROM progress WHERE topic_id = 't2_own'"
                ).fetchone()
            )
        self.assertEqual(parent["status"], "consolidated")
        self.assertEqual(parent["consolidated_at"], "2026-12-02T00:00:00Z")
        self.assertEqual(parent["card_version"], 2)
        self.assertEqual(parent["card_html_preserved"], 1)
        self.assertTrue(validate_state.validate_database(self.db_path)["ok"])

    def test_evaluate_route_four_routes_fatigue_and_fk_safe_spiral_debt(self) -> None:
        # Advance
        r_adv = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "evaluate-route",
                    "--topic",
                    "t0_vars",
                    "--emrn-grade",
                    "E",
                    "--tests-passed-ratio",
                    "1.0",
                    "--defense-interview-passed",
                    "--hidden-edge-cases-passed",
                    "--core-logic-passed",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertEqual(r_adv["route"], "advance")
        self.assertFalse(r_adv["fatigue"]["detected"])

        # Spiral with valid topic -> links topic_id & concept_id in debts
        r_spi_valid = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "evaluate-route",
                    "--topic",
                    "t0_vars",
                    "--emrn-grade",
                    "M",
                    "--tests-passed-ratio",
                    "0.92",
                    "--no-hidden-edge-cases-passed",
                    "--debt-tag",
                    "overflow-edge",
                    "--apply",
                    "--now",
                    "2026-12-03T10:00:00Z",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertEqual(r_spi_valid["route"], "spiral")
        self.assertEqual(r_spi_valid["debt_record"]["topic_id"], "t0_vars")
        self.assertEqual(r_spi_valid["debt_record"]["concept_id"], "c_vars")

        # Spiral with nonexistent topic -> FK-safe NULL topic_id & concept_id (ADR-037)
        r_spi_orphan = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "evaluate-route",
                    "--topic",
                    "nonexistent_topic_xyz",
                    "--emrn-grade",
                    "M",
                    "--tests-passed-ratio",
                    "0.86",
                    "--low-confidence",
                    "--debt-tag",
                    "unlinked-concept",
                    "--apply",
                    "--now",
                    "2026-12-03T10:05:00Z",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertEqual(r_spi_orphan["route"], "spiral")
        self.assertIsNone(r_spi_orphan["debt_record"]["topic_id"])
        self.assertIsNone(r_spi_orphan["debt_record"]["concept_id"])

        # Surgical persists db_route = 'surgical_review' matching schema CHECK constraint
        r_surg = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "evaluate-route",
                    "--topic",
                    "t0_funcs",
                    "--emrn-grade",
                    "R",
                    "--tests-passed-ratio",
                    "0.72",
                    "--no-core-logic-passed",
                    "--illusion-of-competence-flags",
                    "1",
                    "--apply",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertEqual(r_surg["route"], "surgical")
        self.assertEqual(r_surg["db_route"], "surgical_review")
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            stored_route = conn.execute(
                "SELECT last_route FROM progress WHERE topic_id = 't0_funcs'"
            ).fetchone()[0]
        self.assertEqual(stored_route, "surgical_review")

        # Rescue + non-punitive fatigue detector (REQ-26A)
        r_resc = json.loads(
            run_script(
                "progression_engine.py",
                [
                    "evaluate-route",
                    "--topic",
                    "t1_ctrl",
                    "--emrn-grade",
                    "N",
                    "--tests-passed-ratio",
                    "0.20",
                    "--root-prerequisite-failed",
                    "--hints-used",
                    "4",
                    "--failed-attempts",
                    "5",
                    "--repeated-error-streak",
                    "4",
                    "--same-bug-burst",
                    "3",
                    "--impulsive-edits",
                    "3",
                    "--db",
                    str(self.db_path),
                    "--json",
                ],
            ).stdout
        )
        self.assertEqual(r_resc["route"], "rescue")
        self.assertTrue(r_resc["fatigue"]["detected"])
        self.assertEqual(r_resc["fatigue"]["severity"], "high")
        self.assertFalse(r_resc["fatigue"]["punitive_penalty"])
        self.assertTrue(validate_state.validate_database(self.db_path)["ok"])
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_collect_warmup_signals_deduplicates_bestiary_by_bug_id(self) -> None:
        """ADR-028: deduplicate bestiary by `{id, bug_id}` strictly on `is_overdue == True`."""
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                # 1. Non-overdue entry sharing alias 'shared-alias' MUST NOT suppress overdue entries
                conn.execute(
                    """
                    INSERT INTO bestiary (
                        bug_id, topic_id, title, status, last_seen_at, next_attack_at,
                        metadata_json, created_at, updated_at
                    ) VALUES (
                        'BUG-NOT-DUE', 't0_vars', 'Fresh entry', 'active',
                        '2026-12-19T00:00:00Z', '2026-12-27T00:00:00Z',
                        '{"id": "shared-alias"}', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z'
                    )
                    """
                )
                # 2. First overdue entry carrying alias 'shared-alias'
                conn.execute(
                    """
                    INSERT INTO bestiary (
                        bug_id, topic_id, title, status, last_seen_at, next_attack_at,
                        metadata_json, created_at, updated_at
                    ) VALUES (
                        'BUG-DUE-A', 't0_vars', 'Overdue A', 'active',
                        '2026-12-01T00:00:00Z', '2026-12-10T00:00:00Z',
                        '{"id": "shared-alias"}', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
                    )
                    """
                )
                # 3. Duplicate overdue entry matching same alias -> collapses with BUG-DUE-A
                conn.execute(
                    """
                    INSERT INTO bestiary (
                        bug_id, topic_id, title, status, last_seen_at, next_attack_at,
                        metadata_json, created_at, updated_at
                    ) VALUES (
                        'BUG-DUE-B', 't0_vars', 'Overdue B dup', 'active',
                        '2026-12-01T00:00:00Z', '2026-12-11T00:00:00Z',
                        '{"id": "shared-alias"}', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
                    )
                    """
                )
                # 4. Distinct overdue entry via 7+ day fallback (next_attack_at NULL)
                conn.execute(
                    """
                    INSERT INTO bestiary (
                        bug_id, topic_id, title, status, last_seen_at, next_attack_at,
                        metadata_json, created_at, updated_at
                    ) VALUES (
                        'BUG-AGED', 't0_funcs', 'Aged 7d+', 'active',
                        '2026-12-05T00:00:00Z', NULL,
                        '{}', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z'
                    )
                    """
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        now_dt = fsrs_engine.parse_iso_utc("2026-12-20T10:00:00Z")
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            signals = progression_engine._collect_warmup_signals(conn, now_dt)

        self.assertEqual(signals["active_bestiary_count"], 4)
        self.assertEqual(signals["overdue_bestiary_count"], 2)
        overdue_ids = {item["bug_id"] for item in signals["overdue_bestiary"]}
        self.assertEqual(len(overdue_ids), 2)
        self.assertIn("BUG-AGED", overdue_ids)
        self.assertNotIn("BUG-NOT-DUE", overdue_ids)

        # recommend-next persists recommended_next_json on --apply
        p_next = run_script(
            "progression_engine.py",
            ["recommend-next", "--now", "2026-12-20T10:00:00Z", "--apply", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(p_next.returncode, 0, p_next.stderr)
        nxt = json.loads(p_next.stdout)
        self.assertEqual(nxt["command"], "/warmup")
        self.assertEqual(nxt["signals"]["overdue_bestiary_count"], 2)
        self.assertEqual(db.get_sidecars(self.db_path), [])


if __name__ == "__main__":
    unittest.main()
