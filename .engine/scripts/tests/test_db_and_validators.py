"""Comprehensive isolated unit and CLI tests for Phase R1 scripts.

Covers `db.py`, `validate_state.py`, and `validate_dag.py` exclusively inside
`tempfile.TemporaryDirectory()` without reading or mutating the host repository
state (ADR-040). Standard library only (Python 3.10+).
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import (
    build_large_curriculum_payload,
    build_sample_curriculum_payload,
    create_temp_db,
    run_script,
)

import db
import validate_dag
import validate_state


class _TempDbTestCase(unittest.TestCase):
    """Base test case managing an isolated TemporaryDirectory per test method."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_json(self, filename: str, payload: dict[str, object]) -> Path:
        path = self.tmp_dir / filename
        db.atomic_write_text(
            path, json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        )
        return path


class TestDbInitAndConnections(_TempDbTestCase):
    """Tests for virgin DB initialization, read-only guards, and ACID transactions."""

    def test_init_creates_22_tables_singletons_and_zero_sidecars(self) -> None:
        db_path = self.tmp_dir / "virgin.db"
        proc = run_script("db.py", ["init", "--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)

        self.assertTrue(data["ok"])
        self.assertEqual(data["schema_version"], "2.0.0")
        self.assertEqual(data["table_count"], 22)
        self.assertEqual(set(data["tables"]), set(db.LOGICAL_TABLES))
        self.assertFalse(data["sidecars_present"])
        self.assertEqual(db.get_sidecars(db_path), [])

        with closing(db.connect(db_path, readonly=True)) as conn:
            self.assertEqual(set(db.list_logical_tables(conn)), set(db.LOGICAL_TABLES))
            meta = dict(conn.execute("SELECT * FROM meta WHERE id = 1").fetchone())
            profile = dict(conn.execute("SELECT * FROM profile WHERE id = 1").fetchone())
            pause = dict(conn.execute("SELECT * FROM pause_state WHERE id = 1").fetchone())

            self.assertEqual(meta["schema_version"], "2.0.0")
            self.assertEqual(meta["syllabus_ordered"], 0)
            self.assertEqual(profile["initialized"], 0)
            self.assertEqual(profile["quota_mode"], "eco")
            self.assertIsNone(profile["student_name"])
            self.assertEqual(pause["is_paused"], 0)
            self.assertEqual(pause["reintegration_active"], 0)

            for tbl in set(db.LOGICAL_TABLES) - {"meta", "profile", "pause_state"}:
                cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                self.assertEqual(cnt, 0, f"Expected virgin empty table '{tbl}'")

        self.assertEqual(db.get_sidecars(db_path), [])

    def test_init_rejects_overwrite_without_force_and_accepts_force(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "overwrite.db")

        res_reject = run_script("db.py", ["init", "--db", str(db_path), "--json"])
        self.assertNotEqual(res_reject.returncode, 0)
        err_payload = json.loads(res_reject.stderr)
        self.assertFalse(err_payload["ok"])
        self.assertEqual(err_payload["error_type"], "FileExistsError")

        res_force = run_script("db.py", ["init", "--db", str(db_path), "--force", "--json"])
        self.assertEqual(res_force.returncode, 0, res_force.stderr)
        ok_payload = json.loads(res_force.stdout)
        self.assertTrue(ok_payload["ok"])
        self.assertEqual(db.get_sidecars(db_path), [])

    def test_readonly_missing_db_raises_without_creating_file(self) -> None:
        missing = self.tmp_dir / "missing.db"
        with self.assertRaises(FileNotFoundError):
            db.connect(missing, readonly=True)
        self.assertFalse(missing.exists())
        self.assertEqual(db.get_sidecars(missing), [])

    def test_readonly_existing_db_no_sidecars_and_blocks_writes(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "ro_guard.db")
        with closing(db.connect(db_path, readonly=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("UPDATE meta SET syllabus_ordered = 1 WHERE id = 1")
        self.assertEqual(db.get_sidecars(db_path), [])

    def test_transaction_commit_nested_savepoint_and_deferred_fk_rollback(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "tx.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            # Outer commit + nested savepoint partial rollback
            with db.transaction(conn):
                conn.execute(
                    "INSERT INTO syllabus_tiers (tier, name, description) VALUES (0, ?, ?)",
                    ("Foundations", "Tier 0"),
                )
                with self.assertRaises(RuntimeError):
                    with db.transaction(conn):
                        conn.execute(
                            "INSERT INTO syllabus_tiers (tier, name, description) VALUES (1, ?, ?)",
                            ("Rolled Back Tier", "Should not persist"),
                        )
                        raise RuntimeError("Abort inner savepoint")

            tiers = [
                r["tier"]
                for r in conn.execute("SELECT tier FROM syllabus_tiers ORDER BY tier").fetchall()
            ]
            self.assertEqual(tiers, [0])

            # Deferred FK violation detected at COMMIT must roll back cleanly
            with self.assertRaises(sqlite3.IntegrityError):
                with db.transaction(conn):
                    conn.execute(
                        """
                        INSERT INTO syllabus_topics (
                            id, tier, order_index, title, depth, status,
                            parent_expansion_id, created_at, updated_at
                        ) VALUES (?, 0, 1, ?, 'full', 'locked', ?, ?, ?)
                        """,
                        (
                            "t_broken",
                            "Broken Deferred Topic",
                            "nonexistent_expansion",
                            "2026-12-19T14:00:00Z",
                            "2026-12-19T14:00:00Z",
                        ),
                    )
            self.assertFalse(conn.in_transaction)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM syllabus_topics").fetchone()[0],
                0,
            )


class TestUpsertCurriculumAndScale(_TempDbTestCase):
    """Tests for transactional curriculum upsert, 150+ topic scale, and rollbacks."""

    def test_dry_run_simulates_without_mutating_and_catches_deferred_fk(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "dry_run.db")
        staging_file = self.write_json("sample.json", build_sample_curriculum_payload())

        proc = run_script(
            "db.py",
            ["upsert-curriculum", "--db", str(db_path), "--input", str(staging_file), "--dry-run", "--json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["dry_run"])
        self.assertFalse(data["committed"])
        self.assertEqual(data["counts"]["syllabus_topics"], 6)
        self.assertEqual(data["counts"]["fts_indexed"], 6)

        with closing(db.connect(db_path, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM syllabus_topics").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM concepts_fts").fetchone()[0], 0)

        # Invalid deferred FK must fail even under --dry-run
        bad_deferred = self.write_json(
            "bad_deferred.json",
            {
                "syllabus_tiers": [{"tier": 0, "name": "Foundations"}],
                "syllabus_topics": [
                    {
                        "id": "t_dangling",
                        "tier": 0,
                        "title": "Dangling Expansion Ref",
                        "parent_expansion_id": "exp_does_not_exist",
                    }
                ],
            },
        )
        proc_bad = run_script(
            "db.py",
            ["upsert-curriculum", "--db", str(db_path), "--input", str(bad_deferred), "--dry-run", "--json"],
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertFalse(json.loads(proc_bad.stderr)["ok"])

    def test_large_curriculum_160_topics_acid_and_validators_pass(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "large_160.db")
        payload = build_large_curriculum_payload(topic_count=160, book_count=5)
        staging_file = self.write_json("large_160.json", payload)

        proc_up = run_script(
            "db.py",
            ["upsert-curriculum", "--db", str(db_path), "--input", str(staging_file), "--json"],
        )
        self.assertEqual(proc_up.returncode, 0, proc_up.stderr)
        up_data = json.loads(proc_up.stdout)
        self.assertTrue(up_data["committed"])
        self.assertEqual(up_data["counts"]["books"], 5)
        self.assertEqual(up_data["counts"]["syllabus_topics"], 160)
        self.assertEqual(up_data["counts"]["concepts"], len(payload["concepts"]))
        self.assertEqual(up_data["counts"]["fts_indexed"], len(payload["concepts"]))

        proc_state = run_script("validate_state.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc_state.returncode, 0, proc_state.stdout)
        state_report = json.loads(proc_state.stdout)
        self.assertTrue(state_report["ok"])
        self.assertEqual(state_report["status"], "pass")
        self.assertEqual(state_report["counts"]["syllabus_topics"], 160)

        proc_dag = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc_dag.returncode, 0, proc_dag.stdout)
        dag_report = json.loads(proc_dag.stdout)
        self.assertTrue(dag_report["ok"])
        self.assertEqual(dag_report["status"], "valid")
        self.assertEqual(dag_report["tiers_present"], list(range(9)))
        self.assertGreaterEqual(len(dag_report["topological_order"]), 150)
        self.assertEqual(
            len(dag_report["topological_order"]),
            dag_report["active_topic_count"],
        )
        self.assertEqual(dag_report["cycles"], [])

    def test_reupsert_preserves_progress_fsrs_cards_and_omitted_status(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "preserve.db")
        staging_file = self.write_json("initial.json", build_sample_curriculum_payload())
        self.assertEqual(
            run_script(
                "db.py", ["upsert-curriculum", "--db", str(db_path), "--input", str(staging_file)]
            ).returncode,
            0,
        )

        with closing(db.connect(db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute(
                    "UPDATE syllabus_topics SET status = 'provisional' WHERE id = 't0_vars'"
                )
                conn.execute(
                    """
                    INSERT INTO progress (
                        topic_id, status, score_percent, theory_completed,
                        emrn_grade, attempts_count, updated_at
                    ) VALUES ('t0_vars', 'provisional', 96.5, 1, 'E', 2, '2026-12-19T14:10:00Z')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO fsrs_cards (
                        topic_id, state, stability, difficulty, reps, updated_at
                    ) VALUES ('t0_vars', 'review', 4.2, 3.8, 3, '2026-12-19T14:10:00Z')
                    """
                )

        # Re-upsert omitting status and is_quarantined: must NOT fire ON DELETE CASCADE
        update_file = self.write_json(
            "reupsert.json",
            {
                "syllabus_topics": [
                    {
                        "id": "t0_vars",
                        "concept_id": "c_vars",
                        "tier": 0,
                        "order_index": 1,
                        "title": "Variables and Mutability (Updated)",
                        "depth": "full",
                    },
                    {
                        "id": "t3_async_teaser",
                        "concept_id": "c_async_teaser",
                        "tier": 3,
                        "order_index": 2,
                        "title": "Async Await Preview (Updated)",
                        "depth": "teaser",
                    },
                ]
            },
        )
        proc_re = run_script(
            "db.py",
            ["upsert-curriculum", "--db", str(db_path), "--input", str(update_file), "--json"],
        )
        self.assertEqual(proc_re.returncode, 0, proc_re.stderr)

        with closing(db.connect(db_path, readonly=True)) as conn:
            t0 = dict(
                conn.execute(
                    "SELECT title, status, is_quarantined FROM syllabus_topics WHERE id = 't0_vars'"
                ).fetchone()
            )
            tq = dict(
                conn.execute(
                    "SELECT title, status, is_quarantined FROM syllabus_topics WHERE id = 't3_async_teaser'"
                ).fetchone()
            )
            prog = dict(
                conn.execute(
                    "SELECT status, score_percent, emrn_grade FROM progress WHERE topic_id = 't0_vars'"
                ).fetchone()
            )
            card = dict(
                conn.execute(
                    "SELECT state, reps, stability FROM fsrs_cards WHERE topic_id = 't0_vars'"
                ).fetchone()
            )

            self.assertEqual(t0["title"], "Variables and Mutability (Updated)")
            self.assertEqual(t0["status"], "provisional")
            self.assertEqual(t0["is_quarantined"], 0)
            self.assertEqual(tq["status"], "deferred_teaser")
            self.assertEqual(tq["is_quarantined"], 1)
            self.assertEqual(prog["status"], "provisional")
            self.assertEqual(prog["score_percent"], 96.5)
            self.assertEqual(prog["emrn_grade"], "E")
            self.assertEqual(card["state"], "review")
            self.assertEqual(card["reps"], 3)

    def test_replace_syllabus_prunes_removed_topics_preserving_retained_progress(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "replace.db")
        initial_file = self.write_json("initial.json", build_sample_curriculum_payload())
        self.assertEqual(
            run_script(
                "db.py", ["upsert-curriculum", "--db", str(db_path), "--input", str(initial_file)]
            ).returncode,
            0,
        )

        with closing(db.connect(db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute(
                    "UPDATE meta SET current_topic_id = 't3_traits' WHERE id = 1"
                )
                conn.execute(
                    """
                    INSERT INTO progress (topic_id, status, score_percent, updated_at)
                    VALUES ('t0_vars', 'consolidated', 98.0, '2026-12-19T14:12:00Z')
                    """
                )

        trimmed = self.write_json(
            "trimmed.json",
            {
                "syllabus_tiers": [
                    {"tier": 0, "name": "Foundations"},
                    {"tier": 1, "name": "Control Flow"},
                ],
                "syllabus_topics": [
                    {
                        "id": "t0_vars",
                        "concept_id": "c_vars",
                        "tier": 0,
                        "order_index": 1,
                        "title": "Variables Kept",
                        "depth": "full",
                    },
                    {
                        "id": "t1_ctrl",
                        "concept_id": "c_ctrl",
                        "tier": 1,
                        "order_index": 1,
                        "title": "Control Flow Kept",
                        "depth": "full",
                    },
                ],
                "expansions": [],
                "topic_prerequisites": [
                    {"topic_id": "t1_ctrl", "prerequisite_id": "t0_vars"}
                ],
            },
        )
        proc = run_script(
            "db.py",
            [
                "upsert-curriculum",
                "--db",
                str(db_path),
                "--input",
                str(trimmed),
                "--replace-syllabus",
                "--json",
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["removed"]["syllabus_topics"], 4)

        with closing(db.connect(db_path, readonly=True)) as conn:
            ids = [
                r["id"]
                for r in conn.execute("SELECT id FROM syllabus_topics ORDER BY id").fetchall()
            ]
            self.assertEqual(ids, ["t0_vars", "t1_ctrl"])
            self.assertIsNone(
                conn.execute("SELECT current_topic_id FROM meta WHERE id = 1").fetchone()[0]
            )
            score = conn.execute(
                "SELECT score_percent FROM progress WHERE topic_id = 't0_vars'"
            ).fetchone()[0]
            self.assertEqual(score, 98.0)

        self.assertEqual(validate_state.validate_database(db_path)["status"], "pass")
        self.assertEqual(validate_dag.validate_dag(db_path)["status"], "valid")

    def test_acid_rollback_on_invalid_enum_self_loop_and_missing_fk(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "rollback.db")
        initial_file = self.write_json("initial.json", build_sample_curriculum_payload())
        self.assertEqual(
            run_script(
                "db.py", ["upsert-curriculum", "--db", str(db_path), "--input", str(initial_file)]
            ).returncode,
            0,
        )
        before_snapshot = db.export_snapshot(db_path)

        bad_payloads = [
            (
                "bad_enum.json",
                {
                    "syllabus_topics": [
                        {"id": "t_new_ok", "tier": 0, "title": "Valid First"},
                        {"id": "t_bad_depth", "tier": 0, "title": "Bad", "depth": "unsupported"},
                    ]
                },
            ),
            (
                "bad_self_loop.json",
                {
                    "syllabus_topics": [{"id": "t_loop_added", "tier": 0, "title": "Loop Node"}],
                    "topic_prerequisites": [
                        {"topic_id": "t_loop_added", "prerequisite_id": "t_loop_added"}
                    ],
                },
            ),
            (
                "bad_fk.json",
                {
                    "syllabus_topics": [{"id": "t_fk_added", "tier": 0, "title": "FK Node"}],
                    "topic_prerequisites": [
                        {"topic_id": "t_fk_added", "prerequisite_id": "t_nonexistent_parent"}
                    ],
                },
            ),
        ]

        for filename, bad_payload in bad_payloads:
            bad_file = self.write_json(filename, bad_payload)
            proc = run_script(
                "db.py",
                ["upsert-curriculum", "--db", str(db_path), "--input", str(bad_file), "--json"],
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected failure for {filename}")
            err = json.loads(proc.stderr)
            self.assertFalse(err["ok"])
            self.assertEqual(db.export_snapshot(db_path), before_snapshot)


class TestFts5Search(_TempDbTestCase):
    """Tests for concepts_fts BM25 search, AND -> OR fallback, and query sanitization."""

    def setUp(self) -> None:
        super().setUp()
        self.db_path = create_temp_db(self.tmp_dir, "fts.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())

    def test_fts5_exact_and_match_on_title_description_and_subconcepts(self) -> None:
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            title_hits = db.search_concepts_fts(conn, "ownership borrowing", limit=5)
            self.assertEqual(len(title_hits), 1)
            self.assertEqual(title_hits[0]["concept_id"], "c_own")
            self.assertEqual(title_hits[0]["match_mode"], "and")
            self.assertIsInstance(title_hits[0]["bm25"], float)

            sub_hits = db.search_concepts_fts(conn, "lifetime elision", limit=5)
            self.assertEqual(len(sub_hits), 1)
            self.assertEqual(sub_hits[0]["concept_id"], "c_own")
            self.assertEqual(sub_hits[0]["match_mode"], "and")

            desc_hits = db.search_concepts_fts(conn, "static dispatch", limit=5)
            self.assertEqual(len(desc_hits), 1)
            self.assertEqual(desc_hits[0]["concept_id"], "c_traits")

    def test_fts5_fallback_and_to_or_ordered_by_bm25(self) -> None:
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            hits = db.search_concepts_fts(conn, "ownership borrowing zzznonexistentterm", limit=5)
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0]["concept_id"], "c_own")
            self.assertEqual(hits[0]["match_mode"], "or")
            scores = [item["bm25"] for item in hits]
            self.assertEqual(scores, sorted(scores))

    def test_fts5_sanitizes_special_chars_and_operators(self) -> None:
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            # Pure operator/punctuation query must not raise OperationalError
            hits_noise = db.search_concepts_fts(conn, '"foo:bar* (NOT OR)"', limit=5)
            self.assertIsInstance(hits_noise, list)

            hits_mixed = db.search_concepts_fts(
                conn, 'OR NOT (shadowing*) : -immutable? ^NEAR/2', limit=5
            )
            self.assertGreaterEqual(len(hits_mixed), 1)
            self.assertEqual(hits_mixed[0]["concept_id"], "c_vars")

            self.assertEqual(db.search_concepts_fts(conn, '   "*:()-"   ', limit=5), [])


class TestProfileMetricsAndSnapshot(_TempDbTestCase):
    """Tests for set-profile, log-metric, and deterministic export-snapshot."""

    def test_set_profile_enforces_adr014_and_enums_and_updates_meta(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "profile.db")

        # Reject initialized=true without student_name (ADR-014)
        res_adr = run_script(
            "db.py",
            ["set-profile", "--db", str(db_path), "--initialized", "true", "--json"],
        )
        self.assertNotEqual(res_adr.returncode, 0)
        self.assertFalse(json.loads(res_adr.stderr)["ok"])

        # Reject invalid enums
        for flag, bad_val in (
            ("--experience-level", "expert_invalid"),
            ("--pace", "hyper"),
            ("--quota-mode", "unlimited"),
        ):
            res_bad = run_script(
                "db.py", ["set-profile", "--db", str(db_path), flag, bad_val, "--json"]
            )
            self.assertNotEqual(res_bad.returncode, 0, f"Expected failure for {flag}={bad_val}")

        # Valid update combining --input JSON + CLI overrides
        with closing(db.connect(db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE meta SET updated_at = '2020-01-01T00:00:00Z' WHERE id = 1")

        profile_file = self.write_json(
            "profile_in.json",
            {
                "language": "Rust",
                "language_version": "1.84",
                "goal": "Production systems mastery",
                "pace": "steady",
                "quota_mode": "eco",
            },
        )
        res_ok = run_script(
            "db.py",
            [
                "set-profile",
                "--db",
                str(db_path),
                "--input",
                str(profile_file),
                "--student-name",
                "Grace Hopper",
                "--experience-level",
                "dev_new_language",
                "--quota-mode",
                "turbo",
                "--context7-library-id",
                "/rust-lang/book",
                "--initialized",
                "true",
                "--environment-json",
                '{"os": "windows11", "shell": "powershell"}',
                "--rpg-json",
                '{"class": "systems_engineer", "level": 1}',
                "--json",
            ],
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        payload = json.loads(res_ok.stdout)
        self.assertTrue(payload["ok"])
        prof = payload["profile"]
        self.assertEqual(prof["initialized"], 1)
        self.assertEqual(prof["student_name"], "Grace Hopper")
        self.assertEqual(prof["language"], "Rust")
        self.assertEqual(prof["quota_mode"], "turbo")

        with closing(db.connect(db_path, readonly=True)) as conn:
            meta_updated = conn.execute("SELECT updated_at FROM meta WHERE id = 1").fetchone()[0]
            self.assertEqual(meta_updated, prof["updated_at"])
            self.assertNotEqual(meta_updated, "2020-01-01T00:00:00Z")

    def test_log_metric_validates_inputs_and_returns_inserted_id(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "metrics.db")

        res_blank = run_script(
            "db.py", ["log-metric", "--db", str(db_path), "--command", "   ", "--json"]
        )
        self.assertNotEqual(res_blank.returncode, 0)

        for flag in ("--subagent-calls", "--tokens-in", "--tokens-out", "--duration-ms"):
            res_neg = run_script(
                "db.py",
                ["log-metric", "--db", str(db_path), "--command", "/status", flag, "-1", "--json"],
            )
            self.assertNotEqual(res_neg.returncode, 0, f"Expected failure for {flag}=-1")

        res_ok = run_script(
            "db.py",
            [
                "log-metric",
                "--db",
                str(db_path),
                "--command",
                "/next-lesson",
                "--topic-id",
                "t0_vars",
                "--subagent-calls",
                "1",
                "--tokens-in",
                "1500",
                "--tokens-out",
                "600",
                "--duration-ms",
                "910",
                "--mode",
                "eco",
                "--session-id",
                "sess_r1_3",
                "--notes-json",
                '{"phase": "R1.3"}',
                "--json",
            ],
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        data = json.loads(res_ok.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["id"], 1)

        with closing(db.connect(db_path, readonly=True)) as conn:
            row = dict(conn.execute("SELECT * FROM session_metrics WHERE id = 1").fetchone())
            self.assertEqual(row["command"], "/next-lesson")
            self.assertEqual(row["tokens_in"], 1500)
            self.assertEqual(row["duration_ms"], 910)

    def test_export_snapshot_deterministic_json_and_markdown_lf_no_bom_no_sidecars(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "snapshot.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(conn, {"student_name": "Ada", "initialized": True, "language": "Rust"})
            db.log_metric(conn, command="/status", duration_ms=12)

        snap_json_1 = self.tmp_dir / "snap1.json"
        snap_json_2 = self.tmp_dir / "snap2.json"
        snap_md = self.tmp_dir / "snap.md"

        r1 = run_script(
            "db.py",
            ["export-snapshot", "--db", str(db_path), "--format", "json", "--output", str(snap_json_1)],
        )
        r2 = run_script(
            "db.py",
            ["export-snapshot", "--db", str(db_path), "--format", "json", "--output", str(snap_json_2)],
        )
        rm = run_script(
            "db.py",
            ["export-snapshot", "--db", str(db_path), "--format", "markdown", "--output", str(snap_md)],
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(rm.returncode, 0, rm.stderr)

        b1 = snap_json_1.read_bytes()
        b2 = snap_json_2.read_bytes()
        bmd = snap_md.read_bytes()
        self.assertEqual(b1, b2)

        for raw in (b1, bmd):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r", raw)

        parsed = json.loads(b1.decode("utf-8"))
        self.assertEqual(parsed["table_count"], 22)
        self.assertEqual(list(parsed.keys()), sorted(parsed.keys()))
        self.assertEqual(parsed["tables"]["profile"][0]["student_name"], "Ada")

        md_text = bmd.decode("utf-8")
        self.assertIn("# Engine Database Snapshot", md_text)
        self.assertIn("## Table Row Counts", md_text)
        self.assertIn("Ada", md_text)
        self.assertEqual(db.get_sidecars(db_path), [])


class TestValidateState(_TempDbTestCase):
    """Tests for validate_state.py API and CLI across valid and corrupted databases."""

    def test_missing_and_non_sqlite_db_exit_2_without_creating_files(self) -> None:
        missing = self.tmp_dir / "no_such.db"
        proc_miss = run_script("validate_state.py", ["--db", str(missing), "--json"])
        self.assertEqual(proc_miss.returncode, 2)
        report_miss = json.loads(proc_miss.stdout)
        self.assertFalse(report_miss["ok"])
        self.assertEqual(report_miss["status"], "missing")
        self.assertFalse(missing.exists())
        self.assertEqual(db.get_sidecars(missing), [])

        junk = self.tmp_dir / "junk.db"
        db.atomic_write_text(junk, "plain text not sqlite\n")
        proc_junk = run_script("validate_state.py", ["--db", str(junk), "--json"])
        self.assertEqual(proc_junk.returncode, 2)
        self.assertEqual(json.loads(proc_junk.stdout)["status"], "missing")

    def test_virgin_temp_db_passes(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "virgin_state.db")
        proc = run_script("validate_state.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["table_count"], 22)
        self.assertFalse(report["sidecars_present"])

    def test_detects_fts5_missing_orphan_and_duplicate_parity_violations(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "fts_parity.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            with db.transaction(conn):
                # 1. Missing concept in concepts_fts
                conn.execute("DELETE FROM concepts_fts WHERE concept_id = 'c_ctrl'")
                # 2. Orphan concept in concepts_fts
                conn.execute(
                    """
                    INSERT INTO concepts_fts (concept_id, slug, title, description, subconcepts_text)
                    VALUES ('c_orphan', 'orphan', 'Orphan', 'Ghost', '')
                    """
                )
                # 3. Duplicate concept_id in concepts_fts
                conn.execute(
                    """
                    INSERT INTO concepts_fts (concept_id, slug, title, description, subconcepts_text)
                    VALUES ('c_own', 'ownership-dup', 'Ownership Dup', 'Dup', '')
                    """
                )

        proc = run_script("validate_state.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "fail")
        errs = "\n".join(report["errors"])
        self.assertIn("missing from concepts_fts", errs)
        self.assertIn("c_ctrl", errs)
        self.assertIn("orphaned concept_id(s)", errs)
        self.assertIn("c_orphan", errs)
        self.assertIn("duplicate concept_id(s)", errs)
        self.assertIn("c_own", errs)

    def test_detects_malformed_json_and_wrong_json_root_types(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "bad_json.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            with db.transaction(conn):
                conn.execute("UPDATE books SET metadata_json = '{broken' WHERE id = 'book_core'")
                conn.execute("UPDATE concepts SET source_refs_json = '{}' WHERE id = 'c_vars'")
                conn.execute("UPDATE profile SET environment_json = '[]' WHERE id = 1")

        report = validate_state.validate_database(db_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "fail")
        errs = "\n".join(report["errors"])
        self.assertIn("Malformed JSON in books.metadata_json", errs)
        self.assertIn("Invalid JSON root type in concepts.source_refs_json", errs)
        self.assertIn("Invalid JSON root type in profile.environment_json", errs)

    def test_detects_invalid_current_topic_id_adr014_reintegration_and_enums(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "coherence.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            # Simulate external corruption bypassing CHECK constraints
            conn.execute("PRAGMA ignore_check_constraints = ON")
            with db.transaction(conn):
                conn.execute("UPDATE meta SET current_topic_id = 'ghost_topic' WHERE id = 1")
                conn.execute(
                    "UPDATE profile SET initialized = 1, student_name = '   ' WHERE id = 1"
                )
                conn.execute(
                    "UPDATE pause_state SET reintegration_active = 1, reintegration_day = NULL WHERE id = 1"
                )
                conn.execute(
                    """
                    INSERT INTO debts (id, tag, description, status, created_at)
                    VALUES ('d1', 'scope', 'Corrupted enum', 'invalid_status', '2026-12-19T14:00:00Z')
                    """
                )

        proc = run_script("validate_state.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        errs = "\n".join(report["errors"])
        self.assertIn("meta.current_topic_id 'ghost_topic'", errs)
        self.assertIn("ADR-014 violation", errs)
        self.assertIn("reintegration_active is 1", errs)
        self.assertIn("debts.status", errs)

    def test_detects_missing_logical_table_without_crashing(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "missing_table.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            conn.execute("DROP TABLE docs_cache")

        report = validate_state.validate_database(db_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["table_count"], 21)
        self.assertIn("docs_cache", "\n".join(report["errors"]))


class TestValidateDag(_TempDbTestCase):
    """Tests for validate_dag.py API and CLI across valid and invalid curricula."""

    def test_missing_and_non_sqlite_db_exit_2_without_creating_files(self) -> None:
        missing = self.tmp_dir / "missing_dag.db"
        proc_miss = run_script("validate_dag.py", ["--db", str(missing), "--json"])
        self.assertEqual(proc_miss.returncode, 2)
        self.assertEqual(json.loads(proc_miss.stdout)["status"], "missing")
        self.assertFalse(missing.exists())

        junk = self.tmp_dir / "not_a_db.bin"
        db.atomic_write_text(junk, "corrupted bytes\n")
        proc_junk = run_script("validate_dag.py", ["--db", str(junk), "--json"])
        self.assertEqual(proc_junk.returncode, 2)
        self.assertEqual(json.loads(proc_junk.stdout)["status"], "missing")

    def test_virgin_temp_db_returns_empty_syllabus(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "empty_dag.db")
        proc = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "empty_syllabus")
        self.assertEqual(report["topic_count"], 0)
        self.assertEqual(report["topological_order"], [])

    def test_empty_syllabus_with_syllabus_ordered_true_fails(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "ordered_empty.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE meta SET syllabus_ordered = 1 WHERE id = 1")

        proc = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "invalid")
        self.assertIn("meta.syllabus_ordered is 1", "\n".join(report["errors"]))

    def test_missing_tier_zero_fails(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "no_tier0.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(
                conn,
                {
                    "syllabus_tiers": [{"tier": 1, "name": "Tier 1"}],
                    "syllabus_topics": [
                        {
                            "id": "t1_only",
                            "tier": 1,
                            "order_index": 1,
                            "title": "Starts at Tier 1",
                            "depth": "full",
                            "status": "ready",
                        }
                    ],
                },
            )

        proc = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "invalid")
        self.assertIn("Tier 0", "\n".join(report["errors"]))

    def test_teaser_overview_leak_in_topics_status_and_concepts_fails(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "leaks.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(
                conn,
                {
                    "concepts": [
                        {
                            "id": "c_overview",
                            "slug": "overview-only",
                            "title": "Overview Concept",
                            "depth": "overview",
                        }
                    ],
                    "syllabus_tiers": [{"tier": 0, "name": "Foundations"}],
                    "syllabus_topics": [
                        {
                            "id": "t0_teaser_active",
                            "tier": 0,
                            "order_index": 1,
                            "title": "Active Teaser Leak",
                            "depth": "teaser",
                            "status": "ready",
                            "is_quarantined": 0,
                        },
                        {
                            "id": "t0_overview_active",
                            "tier": 0,
                            "order_index": 2,
                            "title": "Active Overview Leak",
                            "depth": "overview",
                            "status": "ready",
                            "is_quarantined": 0,
                        },
                        {
                            "id": "t0_deferred_unquarantined",
                            "tier": 0,
                            "order_index": 3,
                            "title": "Deferred Without Quarantine",
                            "depth": "full",
                            "status": "deferred_teaser",
                            "is_quarantined": 0,
                        },
                        {
                            "id": "t0_concept_leak",
                            "concept_id": "c_overview",
                            "tier": 0,
                            "order_index": 4,
                            "title": "Leaks Overview Concept",
                            "depth": "full",
                            "status": "ready",
                            "is_quarantined": 0,
                        },
                    ],
                },
            )

        report = validate_dag.validate_dag(db_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "invalid")
        errs = "\n".join(report["errors"])
        for tid in (
            "t0_teaser_active",
            "t0_overview_active",
            "t0_deferred_unquarantined",
            "t0_concept_leak",
        ):
            self.assertIn(tid, errs)

    def test_active_topic_depending_on_quarantined_topic_fails(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "q_dep.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            with db.transaction(conn):
                conn.execute(
                    "INSERT INTO topic_prerequisites (topic_id, prerequisite_id) VALUES (?, ?)",
                    ("t3_traits", "t3_async_teaser"),
                )

        proc = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        errs = "\n".join(json.loads(proc.stdout)["errors"])
        self.assertIn("t3_async_teaser", errs)
        self.assertIn("quarantined", errs.lower())

    def test_tier_monotonicity_violation_fails_and_same_tier_acyclic_passes(self) -> None:
        # Sample payload already includes same-tier acyclic dependency t0_vars -> t0_funcs
        db_path = create_temp_db(self.tmp_dir, "monotonicity.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())

        valid_report = validate_dag.validate_dag(db_path)
        self.assertTrue(valid_report["ok"])
        self.assertEqual(valid_report["status"], "valid")
        self.assertLess(
            valid_report["topological_order"].index("t0_vars"),
            valid_report["topological_order"].index("t0_funcs"),
        )

        # Now violate monotonicity: Tier 0 depends on Tier 2
        with closing(db.connect(db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute(
                    "INSERT INTO topic_prerequisites (topic_id, prerequisite_id) VALUES (?, ?)",
                    ("t0_vars", "t2_own"),
                )

        proc = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        errs = "\n".join(json.loads(proc.stdout)["errors"])
        self.assertIn("Tier monotonicity violation", errs)

    def test_expansion_id_collision_and_quarantined_or_self_prereq_fail(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "exp_bad.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            with db.transaction(conn):
                # 1. ID collision with syllabus_topics.id ('t1_ctrl')
                conn.execute(
                    """
                    INSERT INTO expansions (
                        id, parent_topic_id, version, title, status,
                        prerequisite_topic_ids_json, created_at, updated_at
                    ) VALUES (
                        't1_ctrl', 't2_own', 2, 'Colliding DLC', 'locked',
                        '["t3_async_teaser"]', '2026-12-19T14:15:00Z', '2026-12-19T14:15:00Z'
                    )
                    """
                )
                # 2. Self-referencing prerequisite_topic_ids_json and quarantined parent
                conn.execute(
                    """
                    INSERT INTO expansions (
                        id, parent_topic_id, version, title, status,
                        prerequisite_topic_ids_json, created_at, updated_at
                    ) VALUES (
                        'exp_self_ref', 't3_async_teaser', 1, 'Bad Parent & Self Ref', 'locked',
                        '["exp_self_ref"]', '2026-12-19T14:15:00Z', '2026-12-19T14:15:00Z'
                    )
                    """
                )

        proc = run_script("validate_dag.py", ["--db", str(db_path), "--json"])
        self.assertEqual(proc.returncode, 1)
        errs = "\n".join(json.loads(proc.stdout)["errors"])
        self.assertIn("Expansion ID collision: 't1_ctrl'", errs)
        self.assertIn("quarantined prerequisite topic 't3_async_teaser'", errs)
        self.assertIn("quarantined parent_topic_id 't3_async_teaser'", errs)
        self.assertIn("cannot reference itself", errs)

    def test_two_node_and_three_node_cycles_reconstructed_deterministically(self) -> None:
        # 2-node cycle: X -> Y -> X
        db_2 = create_temp_db(self.tmp_dir, "cycle2.db")
        with closing(db.connect(db_2, readonly=False)) as conn:
            db.upsert_curriculum(
                conn,
                {
                    "syllabus_tiers": [{"tier": 0, "name": "Foundations"}],
                    "syllabus_topics": [
                        {"id": "Y", "tier": 0, "order_index": 1, "title": "Node Y", "depth": "full"},
                        {"id": "X", "tier": 0, "order_index": 2, "title": "Node X", "depth": "full"},
                    ],
                    "topic_prerequisites": [
                        {"topic_id": "Y", "prerequisite_id": "X"},
                        {"topic_id": "X", "prerequisite_id": "Y"},
                    ],
                },
            )
        proc_2 = run_script("validate_dag.py", ["--db", str(db_2), "--json"])
        self.assertEqual(proc_2.returncode, 1)
        rep_2 = json.loads(proc_2.stdout)
        self.assertEqual(rep_2["status"], "invalid")
        self.assertEqual(rep_2["topological_order"], [])
        self.assertIn(["X", "Y", "X"], rep_2["cycles"])

        # 3-node cycle inserted out of alphabetical order: must rotate canonically to ["A", "B", "C", "A"]
        db_3 = create_temp_db(self.tmp_dir, "cycle3.db")
        with closing(db.connect(db_3, readonly=False)) as conn:
            db.upsert_curriculum(
                conn,
                {
                    "syllabus_tiers": [{"tier": 0, "name": "Foundations"}],
                    "syllabus_topics": [
                        {"id": "C", "tier": 0, "order_index": 1, "title": "Node C", "depth": "full"},
                        {"id": "A", "tier": 0, "order_index": 2, "title": "Node A", "depth": "full"},
                        {"id": "B", "tier": 0, "order_index": 3, "title": "Node B", "depth": "full"},
                        {"id": "D_tail", "tier": 0, "order_index": 4, "title": "Tail", "depth": "full"},
                    ],
                    "topic_prerequisites": [
                        {"topic_id": "B", "prerequisite_id": "A"},
                        {"topic_id": "C", "prerequisite_id": "B"},
                        {"topic_id": "A", "prerequisite_id": "C"},
                        {"topic_id": "D_tail", "prerequisite_id": "C"},
                    ],
                },
            )
        proc_3 = run_script("validate_dag.py", ["--db", str(db_3), "--json"])
        self.assertEqual(proc_3.returncode, 1)
        rep_3 = json.loads(proc_3.stdout)
        self.assertEqual(rep_3["status"], "invalid")
        self.assertEqual(rep_3["topological_order"], [])
        self.assertEqual(rep_3["cycles"], [["A", "B", "C", "A"]])
        self.assertIn("A -> B -> C -> A", "\n".join(rep_3["errors"]))


class TestWindowsCleanupHardening(unittest.TestCase):
    """Dedicated verification that all SQLite handles close cleanly on Windows 11."""

    def test_windows_tempdir_cleanup_after_full_lifecycle_leaves_zero_handles_or_sidecars(self) -> None:
        tracked_dir: Path | None = None
        with tempfile.TemporaryDirectory() as raw_dir:
            tracked_dir = Path(raw_dir)
            db_path = create_temp_db(tracked_dir, "lifecycle.db")
            staging = tracked_dir / "staging.json"
            db.atomic_write_text(staging, json.dumps(build_sample_curriculum_payload()))

            self.assertEqual(
                run_script(
                    "db.py", ["upsert-curriculum", "--db", str(db_path), "--input", str(staging)]
                ).returncode,
                0,
            )
            self.assertEqual(
                run_script(
                    "db.py",
                    ["set-profile", "--db", str(db_path), "--student-name", "Linus", "--initialized", "true"],
                ).returncode,
                0,
            )
            self.assertEqual(
                run_script(
                    "db.py", ["log-metric", "--db", str(db_path), "--command", "/doctor"]
                ).returncode,
                0,
            )
            self.assertEqual(
                run_script("validate_state.py", ["--db", str(db_path), "--json"]).returncode,
                0,
            )
            self.assertEqual(
                run_script("validate_dag.py", ["--db", str(db_path), "--json"]).returncode,
                0,
            )
            self.assertEqual(db.get_sidecars(db_path), [])

        self.assertIsNotNone(tracked_dir)
        assert tracked_dir is not None
        self.assertFalse(tracked_dir.exists())


if __name__ == "__main__":
    unittest.main()
