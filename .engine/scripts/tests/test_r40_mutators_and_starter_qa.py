"""Isolated unit and CLI tests for Paso R4.0 transactional mutators and starter QA.

Covers:
- `db.py` official CLI mutators: `set-current-topic`, `record-theory` (topic & DLC
  expansion ADR-018), `upsert-mission` (single, natural key & batch), `upsert-bestiary`,
  `upsert-glossary` (single & batch), `upsert-boss-fight` (strict gate enforcement),
  and `record-study-activity` (ADR-028 idempotent streak / pause / monotonic date).
- `qa_preflight.py --mode starter` and `--batch --mode starter` (stub failures,
  structural errors, trivial-pass rejection, REQ-11/REQ-22, and default `solution` mode).
- `hook_guard.handle_pre_tool_use` allowlist verification across roles.
All tests run exclusively inside `tempfile.TemporaryDirectory()` with zero host mutations.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import (
    build_sample_curriculum_payload,
    create_temp_db,
    run_script,
)

import db
import hook_guard
import progression_engine
import validate_state


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _SeededDbTestCase(unittest.TestCase):
    """Base test case managing an isolated seeded SQLite database."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "r40.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(
                conn,
                {
                    "initialized": True,
                    "student_name": "Ada Lovelace",
                    "language": "Python",
                    "language_version": "3.12",
                    "quota_mode": "eco",
                    "rpg_json": {"class": "Architect", "level": 3},
                },
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assert_db_clean_and_valid(self) -> None:
        self.assertEqual(db.get_sidecars(self.db_path), [])
        report = validate_state.validate_database(self.db_path)
        self.assertTrue(report["ok"], report["errors"])


class TestDbCliMutators(_SeededDbTestCase):
    """Comprehensive tests for all 7 new transactional CLI mutators in db.py."""

    def test_global_flags_work_before_and_after_subcommand(self) -> None:
        # Global flags before subcommand
        p_before = run_script(
            "db.py",
            [
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-20T10:00:00Z",
                "--json",
                "--dry-run",
                "set-current-topic",
                "--topic",
                "t0_vars",
            ],
        )
        self.assertEqual(p_before.returncode, 0, p_before.stderr)
        d_before = json.loads(p_before.stdout)
        self.assertTrue(d_before["ok"])
        self.assertTrue(d_before["dry_run"])
        self.assertFalse(d_before["committed"])
        self.assertEqual(d_before["updated_at"], "2026-12-20T10:00:00Z")

        # Global flags after subcommand
        p_after = run_script(
            "db.py",
            [
                "set-current-topic",
                "--topic",
                "t0_vars",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-20T10:05:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_after.returncode, 0, p_after.stderr)
        d_after = json.loads(p_after.stdout)
        self.assertTrue(d_after["committed"])
        self.assertEqual(d_after["current_topic_id"], "t0_vars")
        self.assertEqual(d_after["updated_at"], "2026-12-20T10:05:00Z")

        # Mixed global flags (before + after)
        p_mixed = run_script(
            "db.py",
            [
                "--db",
                str(self.db_path),
                "set-current-topic",
                "--clear",
                "--json",
            ],
        )
        self.assertEqual(p_mixed.returncode, 0, p_mixed.stderr)
        d_mixed = json.loads(p_mixed.stdout)
        self.assertIsNone(d_mixed["current_topic_id"])
        self._assert_db_clean_and_valid()

    def test_set_current_topic_happy_dry_run_quarantine_missing_and_clear(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run must not mutate DB bytes or create sidecars
        p_dry = run_script(
            "db.py",
            ["set-current-topic", "--db", str(self.db_path), "--topic", "t0_vars", "--dry-run", "--json"],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        d_dry = json.loads(p_dry.stdout)
        self.assertTrue(d_dry["dry_run"])
        self.assertFalse(d_dry["committed"])
        self.assertEqual(d_dry["current_topic_id"], "t0_vars")
        self.assertEqual(_sha256_file(self.db_path), sha_before)
        self.assertEqual(db.get_sidecars(self.db_path), [])

        # Missing topic rejected
        p_miss = run_script(
            "db.py",
            ["set-current-topic", "--db", str(self.db_path), "--topic", "no_such_topic", "--json"],
        )
        self.assertEqual(p_miss.returncode, 1)
        self.assertEqual(json.loads(p_miss.stderr)["error_type"], "ValueError")

        # Quarantined teaser topic rejected
        p_quar = run_script(
            "db.py",
            ["set-current-topic", "--db", str(self.db_path), "--topic", "t3_async_teaser", "--json"],
        )
        self.assertEqual(p_quar.returncode, 1)
        self.assertIn("quarantined", json.loads(p_quar.stderr)["error"].lower())

        # Happy path commit + idempotent repeat
        p_ok = run_script(
            "db.py",
            ["set-current-topic", "--db", str(self.db_path), "--topic", "t0_vars", "--json"],
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        d_ok = json.loads(p_ok.stdout)
        self.assertTrue(d_ok["changed"])
        self.assertIsNone(d_ok["previous_topic_id"])
        self.assertEqual(d_ok["current_topic_id"], "t0_vars")

        p_idem = run_script(
            "db.py",
            ["set-current-topic", "--db", str(self.db_path), "--topic", "t0_vars", "--json"],
        )
        self.assertEqual(p_idem.returncode, 0, p_idem.stderr)
        self.assertFalse(json.loads(p_idem.stdout)["changed"])

        # Clear via `--topic none`
        p_none = run_script(
            "db.py",
            ["set-current-topic", "--db", str(self.db_path), "--topic", "none", "--json"],
        )
        self.assertEqual(p_none.returncode, 0, p_none.stderr)
        d_none = json.loads(p_none.stdout)
        self.assertEqual(d_none["previous_topic_id"], "t0_vars")
        self.assertIsNone(d_none["current_topic_id"])
        self._assert_db_clean_and_valid()

    def test_record_theory_topic_and_dlc_expansion_preserves_parent_adr018(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run on ready topic does not mutate DB
        p_dry = run_script(
            "db.py",
            [
                "record-theory",
                "--db",
                str(self.db_path),
                "--topic",
                "t0_vars",
                "--score",
                "95",
                "--increment-attempts",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        d_dry = json.loads(p_dry.stdout)
        self.assertTrue(d_dry["dry_run"])
        self.assertEqual(d_dry["status_before"], "ready")
        self.assertEqual(d_dry["status_after"], "in_progress")
        self.assertEqual(_sha256_file(self.db_path), sha_before)

        # Locked topic and quarantined topic rejected
        p_locked = run_script(
            "db.py",
            ["record-theory", "--db", str(self.db_path), "--topic", "t0_funcs", "--score", "95", "--json"],
        )
        self.assertEqual(p_locked.returncode, 1)
        p_quar = run_script(
            "db.py",
            ["record-theory", "--db", str(self.db_path), "--topic", "t3_async_teaser", "--score", "95", "--json"],
        )
        self.assertEqual(p_quar.returncode, 1)

        # Contradictory passing claim with score < 90% rejected
        p_contra = run_script(
            "db.py",
            [
                "record-theory",
                "--db",
                str(self.db_path),
                "--topic",
                "t0_vars",
                "--score",
                "75",
                "--understanding-check-passed",
                "--json",
            ],
        )
        self.assertEqual(p_contra.returncode, 1)

        # REQ-12 INVALIDATED attempt (0 points, both booleans false) recorded cleanly
        p_inv = run_script(
            "db.py",
            [
                "record-theory",
                "--db",
                str(self.db_path),
                "--topic",
                "t0_vars",
                "--no-theory-completed",
                "--no-understanding-check-passed",
                "--score",
                "0",
                "--increment-attempts",
                "--json",
            ],
        )
        self.assertEqual(p_inv.returncode, 0, p_inv.stderr)
        d_inv = json.loads(p_inv.stdout)
        self.assertFalse(d_inv["theory_completed"])
        self.assertFalse(d_inv["understanding_check_passed"])
        self.assertEqual(d_inv["attempts_count"], 1)
        self.assertEqual(d_inv["status_after"], "in_progress")
        self.assertEqual(d_inv["current_topic_id"], "t0_vars")

        # Passing attempt persists theory_completed=1 and understanding_check_passed=1
        p_pass = run_script(
            "db.py",
            [
                "record-theory",
                "--db",
                str(self.db_path),
                "--topic",
                "t0_vars",
                "--theory-completed",
                "--understanding-check-passed",
                "--score",
                "96",
                "--increment-attempts",
                "--evidence-json",
                '{"integrity_risk": "low"}',
                "--json",
            ],
        )
        self.assertEqual(p_pass.returncode, 0, p_pass.stderr)
        d_pass = json.loads(p_pass.stdout)
        self.assertTrue(d_pass["theory_completed"])
        self.assertTrue(d_pass["understanding_check_passed"])
        self.assertEqual(d_pass["attempts_count"], 2)

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            prog = dict(conn.execute("SELECT * FROM progress WHERE topic_id = 't0_vars'").fetchone())
            meta = dict(conn.execute("SELECT current_topic_id FROM meta WHERE id = 1").fetchone())
        self.assertEqual(prog["theory_completed"], 1)
        self.assertEqual(prog["understanding_check_passed"], 1)
        self.assertEqual(prog["status"], "in_progress")
        self.assertEqual(meta["current_topic_id"], "t0_vars")
        self.assertEqual(json.loads(prog["mastery_evidence_json"])["theory"]["integrity_risk"], "low")

        # DLC expansion mode (ADR-018): locked expansion rejected first
        p_exp_locked = run_script(
            "db.py",
            ["record-theory", "--db", str(self.db_path), "--expansion", "exp_own_v1", "--score", "95", "--json"],
        )
        self.assertEqual(p_exp_locked.returncode, 1)

        # Prepare consolidated parent topic + ready expansion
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
                conn.execute("UPDATE expansions SET status = 'ready' WHERE id = 'exp_own_v1'")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # Missing --score rejected for expansion
        p_exp_noscore = run_script(
            "db.py",
            ["record-theory", "--db", str(self.db_path), "--expansion", "exp_own_v1", "--json"],
        )
        self.assertEqual(p_exp_noscore.returncode, 1)

        # Failed delta (< 90 with --no-understanding-check-passed) keeps status ready
        p_exp_fail = run_script(
            "db.py",
            [
                "record-theory",
                "--db",
                str(self.db_path),
                "--expansion",
                "exp_own_v1",
                "--score",
                "80",
                "--no-understanding-check-passed",
                "--json",
            ],
        )
        self.assertEqual(p_exp_fail.returncode, 0, p_exp_fail.stderr)
        d_exp_fail = json.loads(p_exp_fail.stdout)
        self.assertFalse(d_exp_fail["delta_passed"])
        self.assertEqual(d_exp_fail["status_after"], "ready")

        # Passing delta (score >= 90) transitions ready -> in_progress without touching parent
        p_exp_ok = run_script(
            "db.py",
            [
                "record-theory",
                "--db",
                str(self.db_path),
                "--expansion",
                "exp_own_v1",
                "--score",
                "92",
                "--theory-completed",
                "--understanding-check-passed",
                "--json",
            ],
        )
        self.assertEqual(p_exp_ok.returncode, 0, p_exp_ok.stderr)
        d_exp_ok = json.loads(p_exp_ok.stdout)
        self.assertTrue(d_exp_ok["delta_passed"])
        self.assertTrue(d_exp_ok["parent_topic_preserved"])
        self.assertEqual(d_exp_ok["status_before"], "ready")
        self.assertEqual(d_exp_ok["status_after"], "in_progress")

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            exp_st = conn.execute("SELECT status FROM expansions WHERE id = 'exp_own_v1'").fetchone()[0]
            parent = dict(
                conn.execute(
                    "SELECT status, score_percent, card_version, card_html_preserved, consolidated_at "
                    "FROM progress WHERE topic_id = 't2_own'"
                ).fetchone()
            )
            cur_tid = conn.execute("SELECT current_topic_id FROM meta WHERE id = 1").fetchone()[0]
        self.assertEqual(exp_st, "in_progress")
        self.assertEqual(parent["status"], "consolidated")
        self.assertEqual(parent["score_percent"], 95.0)
        self.assertEqual(parent["card_version"], 2)
        self.assertEqual(parent["card_html_preserved"], 1)
        self.assertEqual(parent["consolidated_at"], "2026-12-02T00:00:00Z")
        self.assertEqual(cur_tid, "t0_vars")
        self._assert_db_clean_and_valid()

    def test_upsert_mission_single_natural_key_batch_and_validation(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run single insert does not modify DB
        p_dry = run_script(
            "db.py",
            [
                "upsert-mission",
                "--db",
                str(self.db_path),
                "--id",
                "m_t0_01",
                "--topic",
                "t0_vars",
                "--mission-type",
                "guided",
                "--title",
                "Bindings Drill",
                "--slug",
                "01-bindings",
                "--path",
                "student/practices/t0_vars/01-bindings",
                "--status",
                "pending",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        self.assertTrue(json.loads(p_dry.stdout)["dry_run"])
        self.assertEqual(_sha256_file(self.db_path), sha_before)

        # Batch file insert (3 missions in 1 atomic transaction)
        batch_file = self.tmp_dir / "missions.json"
        batch_file.write_text(
            json.dumps(
                {
                    "missions": [
                        {
                            "id": "m_t0_01",
                            "topic_id": "t0_vars",
                            "mission_type": "trace",
                            "title": "Trace Bindings",
                            "slug": "01-trace",
                            "path": "student/practices/t0_vars/01-trace",
                            "status": "pending",
                        },
                        {
                            "topic_id": "t0_vars",
                            "mission_type": "blackbox",
                            "title": "Blackbox Calc",
                            "slug": "02-blackbox",
                            "path": "student/practices/t0_vars/02-blackbox",
                            "status": "pending",
                        },
                        {
                            "id": "m_dlc_01",
                            "topic_id": "t2_own",
                            "expansion_id": "exp_own_v1",
                            "mission_type": "dlc",
                            "title": "Lifetimes Delta",
                            "slug": "01-lifetimes",
                            "status": "pending",
                        },
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        p_batch = run_script(
            "db.py",
            ["upsert-mission", "--db", str(self.db_path), "--file", str(batch_file), "--json"],
        )
        self.assertEqual(p_batch.returncode, 0, p_batch.stderr)
        d_batch = json.loads(p_batch.stdout)
        self.assertEqual(d_batch["count"], 3)

        # Update via natural key (topic + slug) + review outcome
        p_upd = run_script(
            "db.py",
            [
                "upsert-mission",
                "--db",
                str(self.db_path),
                "--topic",
                "t0_vars",
                "--slug",
                "02-blackbox",
                "--status",
                "passed",
                "--emrn-grade",
                "E",
                "--score",
                "98",
                "--increment-attempts",
                "--hints-used",
                "1",
                "--now",
                "2026-12-20T12:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_upd.returncode, 0, p_upd.stderr)
        m_upd = json.loads(p_upd.stdout)["mission"]
        self.assertEqual(m_upd["action"], "updated")
        self.assertEqual(m_upd["id"], "t0_vars:02-blackbox")
        self.assertEqual(m_upd["status"], "passed")
        self.assertEqual(m_upd["emrn_grade"], "E")
        self.assertEqual(m_upd["attempts_count"], 1)
        self.assertEqual(m_upd["completed_at"], "2026-12-20T12:00:00Z")

        # Invalid FK topic_id rejected without mutating DB
        p_bad_fk = run_script(
            "db.py",
            [
                "upsert-mission",
                "--db",
                str(self.db_path),
                "--id",
                "m_bad",
                "--topic",
                "missing_topic",
                "--title",
                "Bad",
                "--json",
            ],
        )
        self.assertEqual(p_bad_fk.returncode, 1)

        # Invalid enum rejected by argparse (exit != 0)
        p_bad_enum = run_script(
            "db.py",
            [
                "upsert-mission",
                "--db",
                str(self.db_path),
                "--id",
                "m_t0_01",
                "--status",
                "invented_status",
                "--json",
            ],
        )
        self.assertNotEqual(p_bad_enum.returncode, 0)
        self._assert_db_clean_and_valid()

    def test_upsert_bestiary_lifecycle_attacks_and_validation(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run leaves DB untouched
        p_dry = run_script(
            "db.py",
            [
                "upsert-bestiary",
                "--db",
                str(self.db_path),
                "--bug-id",
                "BUG-MUT-01",
                "--topic",
                "t0_vars",
                "--title",
                "Mutable Default Arg",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        self.assertEqual(_sha256_file(self.db_path), sha_before)

        # Insert active bug
        p_ins = run_script(
            "db.py",
            [
                "upsert-bestiary",
                "--db",
                str(self.db_path),
                "--bug-id",
                "BUG-MUT-01",
                "--topic",
                "t0_vars",
                "--title",
                "Mutable Default Arg",
                "--category",
                "state",
                "--symptom",
                "List leaks across calls",
                "--root-cause",
                "Default list evaluated once at definition time",
                "--prevention-rule",
                "Use None sentinel and allocate inside body",
                "--next-attack-at",
                "2026-12-27T10:00:00Z",
                "--now",
                "2026-12-20T10:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_ins.returncode, 0, p_ins.stderr)
        e1 = json.loads(p_ins.stdout)["entry"]
        self.assertEqual(e1["status"], "active")
        self.assertEqual(e1["occurrences"], 1)
        self.assertEqual(e1["created_at"], "2026-12-20T10:00:00Z")

        # Record occurrence + warmup attack (`last_attacked_at` stored in metadata_json)
        p_atk = run_script(
            "db.py",
            [
                "upsert-bestiary",
                "--db",
                str(self.db_path),
                "--bug-id",
                "BUG-MUT-01",
                "--status",
                "contained",
                "--increment-occurrences",
                "--record-attack",
                "--now",
                "2026-12-27T12:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_atk.returncode, 0, p_atk.stderr)
        e2 = json.loads(p_atk.stdout)["entry"]
        self.assertEqual(e2["status"], "contained")
        self.assertEqual(e2["occurrences"], 2)
        self.assertEqual(e2["attack_count"], 1)
        self.assertEqual(e2["last_attacked_at"], "2026-12-27T12:00:00Z")
        self.assertEqual(e2["created_at"], "2026-12-20T10:00:00Z")

        # Defeat bug -> sets defeated_at and clears next_attack_at
        p_def = run_script(
            "db.py",
            [
                "upsert-bestiary",
                "--db",
                str(self.db_path),
                "--bug-id",
                "BUG-MUT-01",
                "--status",
                "defeated",
                "--now",
                "2027-01-03T12:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_def.returncode, 0, p_def.stderr)
        e3 = json.loads(p_def.stdout)["entry"]
        self.assertEqual(e3["status"], "defeated")
        self.assertEqual(e3["defeated_at"], "2027-01-03T12:00:00Z")
        self.assertIsNone(e3["next_attack_at"])

        # Invalid FK rejected
        p_fk = run_script(
            "db.py",
            [
                "upsert-bestiary",
                "--db",
                str(self.db_path),
                "--bug-id",
                "BUG-BAD-FK",
                "--topic",
                "nonexistent_topic",
                "--title",
                "Bad FK",
                "--json",
            ],
        )
        self.assertEqual(p_fk.returncode, 1)
        self._assert_db_clean_and_valid()

    def test_upsert_glossary_single_batch_uniqueness_and_fk(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run single term leaves DB untouched
        p_dry = run_script(
            "db.py",
            [
                "upsert-glossary",
                "--db",
                str(self.db_path),
                "--term",
                "Shadowing",
                "--definition",
                "Rebinding an identifier in the same or inner scope.",
                "--topic",
                "t0_vars",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        self.assertEqual(_sha256_file(self.db_path), sha_before)

        # Insert single term then update idempotently preserving created_at
        p1 = run_script(
            "db.py",
            [
                "upsert-glossary",
                "--db",
                str(self.db_path),
                "--term",
                "Shadowing",
                "--id",
                "gl-shadowing",
                "--definition",
                "Rebinding an identifier.",
                "--topic",
                "t0_vars",
                "--category",
                "variables",
                "--now",
                "2026-12-20T09:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        g1 = json.loads(p1.stdout)["entry"]
        self.assertEqual(g1["created_at"], "2026-12-20T09:00:00Z")

        p2 = run_script(
            "db.py",
            [
                "upsert-glossary",
                "--db",
                str(self.db_path),
                "--term",
                "Shadowing",
                "--definition",
                "Declaring a new variable with the same name as a previous binding.",
                "--now",
                "2026-12-21T09:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        g2 = json.loads(p2.stdout)["entry"]
        self.assertEqual(g2["action"], "updated")
        self.assertEqual(g2["created_at"], "2026-12-20T09:00:00Z")
        self.assertEqual(g2["id"], "gl-shadowing")

        # Batch file insert
        gloss_file = self.tmp_dir / "glossary.json"
        gloss_file.write_text(
            json.dumps(
                {
                    "glossary": [
                        {
                            "term": "Immutability",
                            "id": "gl-immutability",
                            "topic_id": "t0_vars",
                            "definition": "Value cannot be modified after binding.",
                            "category": "variables",
                        },
                        {
                            "term": "Expression",
                            "id": "gl-expression",
                            "topic_id": "t0_funcs",
                            "definition": "Construct that evaluates to a resulting value.",
                            "category": "functions",
                        },
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        p_batch = run_script(
            "db.py",
            ["upsert-glossary", "--db", str(self.db_path), "--file", str(gloss_file), "--json"],
        )
        self.assertEqual(p_batch.returncode, 0, p_batch.stderr)
        self.assertEqual(json.loads(p_batch.stdout)["count"], 2)

        # Colliding unique `id` across distinct terms rejected atomically
        bad_batch = self.tmp_dir / "bad_glossary.json"
        bad_batch.write_text(
            json.dumps(
                [
                    {"term": "FreshTerm", "definition": "Valid entry."},
                    {"term": "DupIdTerm", "id": "gl-shadowing", "definition": "Collides with Shadowing."},
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        p_dup = run_script(
            "db.py",
            ["upsert-glossary", "--db", str(self.db_path), "--file", str(bad_batch), "--json"],
        )
        self.assertEqual(p_dup.returncode, 1)
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM glossary WHERE term = 'FreshTerm'").fetchone()
            )

        # Invalid FK rejected
        p_fk = run_script(
            "db.py",
            [
                "upsert-glossary",
                "--db",
                str(self.db_path),
                "--term",
                "OrphanTerm",
                "--definition",
                "Has bad FK.",
                "--topic",
                "does_not_exist",
                "--json",
            ],
        )
        self.assertEqual(p_fk.returncode, 1)
        self._assert_db_clean_and_valid()

    def test_upsert_boss_fight_gate_enforcement_and_lifecycle(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run leaves DB untouched
        p_dry = run_script(
            "db.py",
            [
                "upsert-boss-fight",
                "--db",
                str(self.db_path),
                "--tier",
                "0",
                "--slug",
                "cli-calc-boss",
                "--project-path",
                "student/practices/boss-tier-0",
                "--status",
                "in_progress",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        self.assertEqual(_sha256_file(self.db_path), sha_before)

        # Invalid tier FK (tier 7 not present in sample syllabus_tiers 0..3) rejected
        p_bad_tier = run_script(
            "db.py",
            ["upsert-boss-fight", "--db", str(self.db_path), "--tier", "7", "--status", "locked", "--json"],
        )
        self.assertEqual(p_bad_tier.returncode, 1)

        # Insert boss in_progress
        p_init = run_script(
            "db.py",
            [
                "upsert-boss-fight",
                "--db",
                str(self.db_path),
                "--tier",
                "0",
                "--slug",
                "cli-calc-boss",
                "--project-path",
                "student/practices/boss-tier-0",
                "--status",
                "in_progress",
                "--json",
            ],
        )
        self.assertEqual(p_init.returncode, 0, p_init.stderr)
        b_init = json.loads(p_init.stdout)["boss_fight"]
        self.assertEqual(b_init["id"], "tier-0")
        self.assertEqual(b_init["status"], "in_progress")
        self.assertEqual(b_init["project_path"], "student/practices/boss-tier-0")

        # Attempt to mark `passed` BEFORE Tier 0 topics pass >= 90% -> REJECTED!
        p_skip = run_script(
            "db.py",
            [
                "upsert-boss-fight",
                "--db",
                str(self.db_path),
                "--tier",
                "0",
                "--status",
                "passed",
                "--score",
                "96",
                "--defense-passed",
                "--json",
            ],
        )
        self.assertEqual(p_skip.returncode, 1)
        self.assertIn("mastery gates", json.loads(p_skip.stderr)["error"].lower())

        # Pass all Tier 0 core topics >= 90%
        progression_engine.check_gate(
            self.db_path, mode="day0", topic_id="t0_vars", score=95.0, now="2026-12-10T10:00:00Z", apply=True
        )
        progression_engine.check_gate(
            self.db_path, mode="day0", topic_id="t0_funcs", score=92.0, now="2026-12-10T11:00:00Z", apply=True
        )

        # Score < 90% still rejected for `passed`
        p_low = run_script(
            "db.py",
            [
                "upsert-boss-fight",
                "--db",
                str(self.db_path),
                "--tier",
                "0",
                "--status",
                "passed",
                "--score",
                "85",
                "--defense-passed",
                "--json",
            ],
        )
        self.assertEqual(p_low.returncode, 1)

        # Defense not passed still rejected for `passed`
        p_nodef = run_script(
            "db.py",
            [
                "upsert-boss-fight",
                "--db",
                str(self.db_path),
                "--tier",
                "0",
                "--status",
                "passed",
                "--score",
                "95",
                "--no-defense-passed",
                "--json",
            ],
        )
        self.assertEqual(p_nodef.returncode, 1)

        # All requirements met -> `passed` succeeds and records passed_at
        p_pass = run_script(
            "db.py",
            [
                "upsert-boss-fight",
                "--db",
                str(self.db_path),
                "--tier",
                "0",
                "--status",
                "passed",
                "--score",
                "96",
                "--defense-passed",
                "--increment-attempts",
                "--now",
                "2026-12-12T15:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_pass.returncode, 0, p_pass.stderr)
        b_pass = json.loads(p_pass.stdout)["boss_fight"]
        self.assertEqual(b_pass["status"], "passed")
        self.assertEqual(b_pass["score_percent"], 96.0)
        self.assertEqual(b_pass["attempts_count"], 1)
        self.assertEqual(b_pass["passed_at"], "2026-12-12T15:00:00Z")
        self.assertEqual(b_pass["slug"], "cli-calc-boss")
        self.assertEqual(b_pass["project_path"], "student/practices/boss-tier-0")
        self.assertTrue(b_pass["defense_passed"])
        self._assert_db_clean_and_valid()

    def test_record_study_activity_idempotent_pause_and_monotonic_adr028(self) -> None:
        sha_before = _sha256_file(self.db_path)

        # Dry-run leaves DB bytes and sidecars untouched
        p_dry = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-10T10:00:00Z",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        d_dry = json.loads(p_dry.stdout)
        self.assertTrue(d_dry["dry_run"])
        self.assertTrue(d_dry["mutated"])
        self.assertEqual(d_dry["streak_days"], 1)
        self.assertEqual(_sha256_file(self.db_path), sha_before)

        # Day 1 commit
        p_d1 = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-10T10:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_d1.returncode, 0, p_d1.stderr)
        d1 = json.loads(p_d1.stdout)
        self.assertTrue(d1["committed"])
        self.assertEqual(d1["streak_days"], 1)
        self.assertEqual(d1["last_study_date"], "2026-12-10")

        # Same-day repeat is strictly idempotent (zero byte mutations!)
        sha_after_d1 = _sha256_file(self.db_path)
        p_same = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-10T18:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_same.returncode, 0, p_same.stderr)
        d_same = json.loads(p_same.stdout)
        self.assertFalse(d_same["mutated"])
        self.assertEqual(d_same["skipped_reason"], "already_recorded_today")
        self.assertEqual(_sha256_file(self.db_path), sha_after_d1)

        # Earlier date (`today < prev_date`) does not mutate
        p_back = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--date",
                "2026-12-09",
                "--json",
            ],
        )
        self.assertEqual(p_back.returncode, 0, p_back.stderr)
        d_back = json.loads(p_back.stdout)
        self.assertFalse(d_back["mutated"])
        self.assertEqual(d_back["skipped_reason"], "date_before_last_study_date")
        self.assertEqual(_sha256_file(self.db_path), sha_after_d1)

        # Consecutive day increments streak to 2
        p_d2 = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-11T09:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_d2.returncode, 0, p_d2.stderr)
        d2 = json.loads(p_d2.stdout)
        self.assertEqual(d2["streak_days"], 2)
        self.assertEqual(d2["best_streak_days"], 2)
        self.assertEqual(d2["total_study_days"], 2)

        # While paused (`pause_state.is_paused = 1`), does not mutate!
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE pause_state SET is_paused = 1 WHERE id = 1")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        sha_paused = _sha256_file(self.db_path)

        p_paused = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-12T09:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_paused.returncode, 0, p_paused.stderr)
        d_paused = json.loads(p_paused.stdout)
        self.assertFalse(d_paused["mutated"])
        self.assertEqual(d_paused["skipped_reason"], "paused")
        self.assertEqual(d_paused["streak_days"], 2)
        self.assertEqual(_sha256_file(self.db_path), sha_paused)

        # Unpause + study after gap resets streak to 1 while preserving best_streak_days and rpg keys
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE pause_state SET is_paused = 0 WHERE id = 1")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        p_gap = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-16T09:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_gap.returncode, 0, p_gap.stderr)
        d_gap = json.loads(p_gap.stdout)
        self.assertTrue(d_gap["committed"])
        self.assertEqual(d_gap["streak_days"], 1)
        self.assertEqual(d_gap["best_streak_days"], 2)
        self.assertEqual(d_gap["total_study_days"], 3)

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            rpg = json.loads(
                conn.execute("SELECT rpg_profile_json FROM profile WHERE id = 1").fetchone()[0]
            )
        self.assertEqual(rpg["class"], "Architect")
        self.assertEqual(rpg["level"], 3)
        self.assertEqual(rpg["streak_days"], 1)
        self.assertEqual(rpg["best_streak_days"], 2)
        self._assert_db_clean_and_valid()

    def test_all_new_cli_subcommands_allowed_by_hook_guard(self) -> None:
        commands = [
            "uv run --no-project python -B .engine/scripts/db.py set-current-topic --topic t0_vars --json",
            "uv run --no-project python -B .engine/scripts/db.py record-theory --topic t0_vars --theory-completed --understanding-check-passed --score 95 --json",
            "uv run --no-project python -B .engine/scripts/db.py record-theory --expansion exp_own_v1 --score 92 --json",
            'uv run --no-project python -B .engine/scripts/db.py upsert-mission --id m1 --topic t0_vars --title "Lab" --slug lab --status pending --json',
            'uv run --no-project python -B .engine/scripts/db.py upsert-bestiary --bug-id BUG-1 --topic t0_vars --title "Off by one" --status active --json',
            'uv run --no-project python -B .engine/scripts/db.py upsert-glossary --term "Scope" --definition "Visibility region" --json',
            "uv run --no-project python -B .engine/scripts/db.py upsert-boss-fight --tier 0 --status in_progress --project-path student/practices/boss-0 --json",
            "uv run --no-project python -B .engine/scripts/db.py record-study-activity --json",
            "uv run --no-project python -B .engine/scripts/qa_preflight.py --batch student/practices/t0_vars --topic t0_vars --mode starter --json",
            "uv run --no-project python -B .engine/scripts/qa_preflight.py --mission student/practices/t0_vars/01 --topic t0_vars --mode starter --json",
        ]
        for role in (None, "teacher", "practice-architect", "code-reviewer"):
            for cmd in commands:
                payload: dict[str, object] = {
                    "toolName": "run_command",
                    "toolInput": {"CommandLine": cmd},
                }
                if role is not None:
                    payload["agentRole"] = role
                decision = hook_guard.handle_pre_tool_use(payload, db_path=self.db_path)
                self.assertEqual(
                    decision["decision"],
                    "allow",
                    f"Expected allow for role={role!r} cmd={cmd!r}, got {decision}",
                )


class TestQaPreflightStarterMode(unittest.TestCase):
    """Tests for `qa_preflight.py --mode starter` and default `solution` mode."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            with db.transaction(conn):
                # Include both async and exceptions in forbidden_concepts to prove
                # `raise NotImplementedError` starter stubs do not false-positive!
                conn.execute(
                    """
                    INSERT INTO concepts (id, slug, title, description, depth, status, created_at, updated_at)
                    VALUES ('c_exc', 'exceptions', 'Exception Handling', 'try/except blocks', 'full', 'active', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
                    """
                )
                conn.execute(
                    "UPDATE meta SET forbidden_concepts_json = ? WHERE id = 1",
                    (json.dumps(["c_async_teaser", "c_exc"]),),
                )
            db.rebuild_fts(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_spanish_readme(self, mission_dir: Path, title: str = "Misión de Variables") -> None:
        mission_dir.mkdir(parents=True, exist_ok=True)
        (mission_dir / "README.md").write_text(
            f"# {title}\n\nImplementa la función `double_value` en `solution.py` "
            "para multiplicar un número entero por dos y cumplir con los requisitos.\n",
            encoding="utf-8",
            newline="\n",
        )

    def test_valid_starter_stub_passes_single_and_batch(self) -> None:
        batch_dir = self.repo / "student" / "practices" / "t0_vars"

        # Mission 1: starter with `raise NotImplementedError("TODO")` + visible + hidden tests
        m1 = batch_dir / "01_not_impl"
        self._write_spanish_readme(m1, "Práctica 1: Stub NotImplementedError")
        (m1 / "solution.py").write_text(
            'def double_value(n: int) -> int:\n    raise NotImplementedError("TODO: implement")\n',
            encoding="utf-8",
            newline="\n",
        )
        (m1 / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class TestVisible(unittest.TestCase):\n"
            "    def test_positive(self):\n"
            "        self.assertEqual(double_value(4), 8)\n",
            encoding="utf-8",
            newline="\n",
        )
        h1 = self.repo / ".engine" / "hidden_tests" / "01_not_impl"
        h1.mkdir(parents=True)
        (h1 / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class TestHidden(unittest.TestCase):\n"
            "    def test_zero(self):\n"
            "        self.assertEqual(double_value(0), 0)\n",
            encoding="utf-8",
            newline="\n",
        )

        # Mission 2: starter with `pass` stub failing with AssertionError
        m2 = batch_dir / "02_pass_stub"
        self._write_spanish_readme(m2, "Práctica 2: Stub Pass")
        (m2 / "solution.py").write_text(
            "def double_value(n: int) -> int:\n    pass  # TODO\n",
            encoding="utf-8",
            newline="\n",
        )
        (m2 / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class TestVisible(unittest.TestCase):\n"
            "    def test_negative(self):\n"
            "        self.assertEqual(double_value(-3), -6)\n",
            encoding="utf-8",
            newline="\n",
        )

        # Single mission `--mode starter` -> PASS
        r_single = run_script(
            "qa_preflight.py",
            [
                "--db",
                str(self.db_path),
                "--repo-root",
                str(self.repo),
                "--topic",
                "t0_vars",
                "--mission",
                str(m1),
                "--mode",
                "starter",
                "--json",
            ],
        )
        self.assertEqual(r_single.returncode, 0, r_single.stdout + r_single.stderr)
        d_single = json.loads(r_single.stdout)
        self.assertTrue(d_single["ok"])
        self.assertEqual(d_single["mode"], "starter")
        self.assertTrue(d_single["starter_compile_ok"])
        self.assertTrue(d_single["tests_fail_as_expected"])
        self.assertEqual(d_single["unexpected_errors"], [])
        m1_rep = d_single["missions"][0]
        self.assertEqual(m1_rep["sandbox"]["hidden_files_count"], 1)
        self.assertTrue(m1_rep["sandbox"]["sandbox_cleaned"])
        self.assertGreaterEqual(m1_rep["sandbox"]["tests_discovered"], 2)

        # Batch `--batch --mode starter` -> PASS
        r_batch = run_script(
            "qa_preflight.py",
            [
                "--db",
                str(self.db_path),
                "--repo-root",
                str(self.repo),
                "--topic",
                "t0_vars",
                "--batch",
                str(batch_dir),
                "--mode",
                "starter",
                "--json",
            ],
        )
        self.assertEqual(r_batch.returncode, 0, r_batch.stdout + r_batch.stderr)
        d_batch = json.loads(r_batch.stdout)
        self.assertTrue(d_batch["ok"])
        self.assertEqual(d_batch["mode"], "starter")
        self.assertEqual(d_batch["missions_checked"], 2)
        self.assertTrue(d_batch["tests_fail_as_expected"])
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_starter_mode_fails_on_syntax_import_and_name_errors(self) -> None:
        # 1. SyntaxError
        m_syn = self.repo / "student" / "practices" / "bad_syntax"
        self._write_spanish_readme(m_syn)
        (m_syn / "solution.py").write_text("def broken(:\n    pass\n", encoding="utf-8", newline="\n")
        (m_syn / "test_visible.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.fail()\n",
            encoding="utf-8",
            newline="\n",
        )
        r_syn = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_syn), "--mode", "starter", "--json"],
        )
        self.assertEqual(r_syn.returncode, 1)
        d_syn = json.loads(r_syn.stdout)
        self.assertFalse(d_syn["ok"])
        self.assertFalse(d_syn["starter_compile_ok"])
        self.assertFalse(d_syn["tests_fail_as_expected"])
        self.assertTrue(len(d_syn["unexpected_errors"]) > 0)

        # 2. ImportError (missing symbol in starter)
        m_imp = self.repo / "student" / "practices" / "bad_import"
        self._write_spanish_readme(m_imp)
        (m_imp / "solution.py").write_text("def wrong_name(n: int) -> int:\n    raise NotImplementedError()\n", encoding="utf-8", newline="\n")
        (m_imp / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class T(unittest.TestCase):\n    def test_a(self): self.assertEqual(double_value(2), 4)\n",
            encoding="utf-8",
            newline="\n",
        )
        r_imp = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_imp), "--mode", "starter", "--json"],
        )
        self.assertEqual(r_imp.returncode, 1)
        d_imp = json.loads(r_imp.stdout)
        self.assertFalse(d_imp["ok"])
        self.assertFalse(d_imp["tests_fail_as_expected"])
        self.assertTrue(any("ImportError" in e or "_FailedTest" in e for e in d_imp["unexpected_errors"]))

        # 3. NameError inside starter stub
        m_name = self.repo / "student" / "practices" / "bad_name"
        self._write_spanish_readme(m_name)
        (m_name / "solution.py").write_text(
            "def double_value(n: int) -> int:\n    return undefined_symbol + n\n",
            encoding="utf-8",
            newline="\n",
        )
        (m_name / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class T(unittest.TestCase):\n    def test_a(self): self.assertEqual(double_value(2), 4)\n",
            encoding="utf-8",
            newline="\n",
        )
        r_name = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_name), "--mode", "starter", "--json"],
        )
        self.assertEqual(r_name.returncode, 1)
        d_name = json.loads(r_name.stdout)
        self.assertFalse(d_name["ok"])
        self.assertFalse(d_name["tests_fail_as_expected"])
        self.assertTrue(any("NameError" in e for e in d_name["unexpected_errors"]))

    def test_starter_mode_fails_on_trivial_passing_tests(self) -> None:
        m_triv = self.repo / "student" / "practices" / "trivial_pass"
        self._write_spanish_readme(m_triv)
        (m_triv / "solution.py").write_text(
            "def double_value(n: int) -> int:\n    pass  # TODO\n",
            encoding="utf-8",
            newline="\n",
        )
        (m_triv / "test_visible.py").write_text(
            "import unittest\n\nclass TestTrivial(unittest.TestCase):\n"
            "    def test_always_green(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
            newline="\n",
        )
        r_triv = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_triv), "--mode", "starter", "--json"],
        )
        self.assertEqual(r_triv.returncode, 1)
        d_triv = json.loads(r_triv.stdout)
        self.assertFalse(d_triv["ok"])
        self.assertTrue(d_triv["starter_compile_ok"])
        self.assertFalse(d_triv["tests_fail_as_expected"])
        rules = {i["rule"] for i in d_triv["missions"][0]["issues"]}
        self.assertIn("STARTER_PASS", rules)

    def test_starter_mode_enforces_req22_forbidden_and_req11_spoiler(self) -> None:
        batch_dir = self.repo / "student" / "practices" / "policy_fail_batch"

        # REQ-22 violation: forbidden async syntax in starter
        m_forb = batch_dir / "01_forbidden_async"
        self._write_spanish_readme(m_forb)
        (m_forb / "solution.py").write_text(
            'async def double_value(n: int) -> int:\n    raise NotImplementedError("TODO")\n',
            encoding="utf-8",
            newline="\n",
        )
        (m_forb / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class T(unittest.TestCase):\n    def test_a(self): self.assertEqual(double_value(2), 4)\n",
            encoding="utf-8",
            newline="\n",
        )

        # REQ-11 spoiler violation in README.md
        m_spoil = batch_dir / "02_spoiler"
        m_spoil.mkdir(parents=True)
        (m_spoil / "README.md").write_text(
            "# Práctica con Spoiler\n\nImplementa la función.\n\n"
            "## Solución completa\n```python\ndef double_value(n):\n    return n * 2\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        (m_spoil / "solution.py").write_text(
            'def double_value(n: int) -> int:\n    raise NotImplementedError("TODO")\n',
            encoding="utf-8",
            newline="\n",
        )
        (m_spoil / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class T(unittest.TestCase):\n    def test_a(self): self.assertEqual(double_value(2), 4)\n",
            encoding="utf-8",
            newline="\n",
        )

        r_batch = run_script(
            "qa_preflight.py",
            [
                "--db",
                str(self.db_path),
                "--repo-root",
                str(self.repo),
                "--batch",
                str(batch_dir),
                "--mode",
                "starter",
                "--json",
            ],
        )
        self.assertEqual(r_batch.returncode, 1)
        d_batch = json.loads(r_batch.stdout)
        self.assertFalse(d_batch["ok"])
        by_name = {m["mission"]: m for m in d_batch["missions"]}
        self.assertIn("REQ-22", {i["rule"] for i in by_name["01_forbidden_async"]["issues"]})
        self.assertIn("REQ-11", {i["rule"] for i in by_name["02_spoiler"]["issues"]})

    def test_default_solution_mode_preserved_without_regressions(self) -> None:
        m_sol = self.repo / "student" / "practices" / "solved_mission"
        self._write_spanish_readme(m_sol)
        (m_sol / "solution.py").write_text(
            "def double_value(n: int) -> int:\n    return n * 2\n",
            encoding="utf-8",
            newline="\n",
        )
        (m_sol / "test_visible.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(double_value(5), 10)\n",
            encoding="utf-8",
            newline="\n",
        )

        # Default (no --mode flag) == solution mode -> PASS
        r_ok = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_sol), "--json"],
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        d_ok = json.loads(r_ok.stdout)
        self.assertTrue(d_ok["ok"])
        self.assertEqual(d_ok["mode"], "solution")
        self.assertIsNone(d_ok["tests_fail_as_expected"])
        self.assertTrue(d_ok["missions"][0]["sandbox"]["tests_passed"])

        # Same solved mission in `--mode starter` -> FAIL (STARTER_PASS)
        r_st = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_sol), "--mode", "starter", "--json"],
        )
        self.assertEqual(r_st.returncode, 1)
        self.assertFalse(json.loads(r_st.stdout)["tests_fail_as_expected"])

        # Unimplemented stub in default `solution` mode -> FAIL (TESTS)
        (m_sol / "solution.py").write_text(
            'def double_value(n: int) -> int:\n    raise NotImplementedError("TODO")\n',
            encoding="utf-8",
            newline="\n",
        )
        r_fail = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--mission", str(m_sol), "--json"],
        )
        self.assertEqual(r_fail.returncode, 1)
        d_fail = json.loads(r_fail.stdout)
        self.assertFalse(d_fail["ok"])
        self.assertIn("TESTS", {i["rule"] for i in d_fail["missions"][0]["issues"]})


if __name__ == "__main__":
    unittest.main()
