"""Isolated regression tests for Paso R5.1-fix (ADR-062).

Covers:
1. Atomic, idempotent study activity synchronization (`db.sync_study_activity_in_conn`)
   across `progression_engine.check-gate --apply`, `fsrs_engine.review`, and
   `db.py record-study-activity` on consecutive (+1d), non-consecutive (+2d),
   same-day, and retroactive dates.
2. Canonical resolution of `chapters(book_id, relative_path)` in `db.upsert_curriculum`
   following `chunk_book.py`, preserving existing non-null columns and remapping
   alias `chapter_id` / `source_refs_json` / `source_ref` to the canonical ID.
3. Structured JSON output from `db.py export-snapshot --output <path> --json`.
4. ADR-056 `uv run --no-project --offline --python <path>` support and injection /
   arbitrary-script guards in `hook_guard.handle_pre_tool_use`.

All tests run strictly inside `tempfile.TemporaryDirectory()` without touching host state.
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
import fsrs_engine
import hook_guard
import progression_engine
import validate_state


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestStudyActivitySyncADR062(unittest.TestCase):
    """Tests for shared atomic study activity synchronization across engines."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "r51_activity.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(
                conn,
                {
                    "initialized": True,
                    "student_name": "Cristhian",
                    "language": "Python",
                    "language_version": "3.15.3",
                    "quota_mode": "eco",
                    "rpg_json": {"class": "Explorer"},
                },
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read_activity_state(self) -> tuple[str | None, dict[str, object]]:
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            meta_date = conn.execute(
                "SELECT last_study_date FROM meta WHERE id = 1"
            ).fetchone()[0]
            rpg = json.loads(
                conn.execute(
                    "SELECT rpg_profile_json FROM profile WHERE id = 1"
                ).fetchone()[0]
            )
        return meta_date, rpg

    def _assert_clean_state(self) -> None:
        self.assertEqual(db.get_sidecars(self.db_path), [])
        report = validate_state.validate_database(self.db_path)
        self.assertTrue(report["ok"], report["errors"])

    def test_consecutive_and_nonconsecutive_gate_fsrs_record_sequence(self) -> None:
        # Day 1: check-gate --mode day0 --apply records Day 1 atomically in meta + rpg
        g1 = progression_engine.check_gate(
            self.db_path,
            mode="day0",
            topic_id="t0_vars",
            score=100.0,
            battery_complete=True,
            defense_passed=True,
            now="2026-12-21T10:00:00Z",
            apply=True,
        )
        self.assertTrue(g1["passed"])
        meta_d1, rpg_d1 = self._read_activity_state()
        self.assertEqual(meta_d1, "2026-12-21")
        self.assertEqual(rpg_d1["last_study_date"], "2026-12-21")
        self.assertEqual(rpg_d1["streak_days"], 1)
        self.assertEqual(rpg_d1["best_streak_days"], 1)
        self.assertEqual(rpg_d1["total_study_days"], 1)
        self.assertEqual(rpg_d1["class"], "Explorer")

        # Same Day 1: fsrs review + record-study-activity remain strictly idempotent
        f1 = fsrs_engine.review_topic(
            self.db_path,
            "t0_vars",
            4,
            now="2026-12-21T10:05:00Z",
            review_type="day0",
        )
        self.assertTrue(f1["ok"])
        sha_before_repeat = _sha256_file(self.db_path)
        p_same1 = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-21T18:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_same1.returncode, 0, p_same1.stderr)
        d_same1 = json.loads(p_same1.stdout)
        self.assertFalse(d_same1["mutated"])
        self.assertEqual(d_same1["skipped_reason"], "already_recorded_today")
        self.assertEqual(d_same1["streak_days"], 1)
        self.assertEqual(d_same1["total_study_days"], 1)
        self.assertEqual(_sha256_file(self.db_path), sha_before_repeat)

        # Day 2 (+1 consecutive day): check-gate consolidate increments streak=2 & total=2
        g2 = progression_engine.check_gate(
            self.db_path,
            mode="consolidate",
            topic_id="t0_vars",
            score=100.0,
            defense_passed=True,
            now="2026-12-22T12:00:00Z",
            apply=True,
        )
        self.assertTrue(g2["passed"])
        meta_d2, rpg_d2 = self._read_activity_state()
        self.assertEqual(meta_d2, "2026-12-22")
        self.assertEqual(rpg_d2["last_study_date"], "2026-12-22")
        self.assertEqual(rpg_d2["streak_days"], 2)
        self.assertEqual(rpg_d2["best_streak_days"], 2)
        self.assertEqual(rpg_d2["total_study_days"], 2)

        # Same Day 2: fsrs review + record-study-activity stay idempotent
        f2 = fsrs_engine.review_topic(
            self.db_path,
            "t0_vars",
            4,
            now="2026-12-22T12:05:00Z",
            review_type="warmup",
        )
        self.assertTrue(f2["ok"])
        p_same2 = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-22T12:10:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_same2.returncode, 0, p_same2.stderr)
        d_same2 = json.loads(p_same2.stdout)
        self.assertFalse(d_same2["mutated"])
        self.assertEqual(d_same2["skipped_reason"], "already_recorded_today")
        self.assertEqual(d_same2["streak_days"], 2)
        self.assertEqual(d_same2["best_streak_days"], 2)
        self.assertEqual(d_same2["total_study_days"], 2)

        # Day 4 (+2 non-consecutive days): fsrs review resets streak=1, keeps best=2, total=3
        f3 = fsrs_engine.review_topic(
            self.db_path,
            "t0_vars",
            3,
            now="2026-12-24T12:00:00Z",
            review_type="warmup",
        )
        self.assertTrue(f3["ok"])
        meta_d4, rpg_d4 = self._read_activity_state()
        self.assertEqual(meta_d4, "2026-12-24")
        self.assertEqual(rpg_d4["last_study_date"], "2026-12-24")
        self.assertEqual(rpg_d4["streak_days"], 1)
        self.assertEqual(rpg_d4["best_streak_days"], 2)
        self.assertEqual(rpg_d4["total_study_days"], 3)

        # Same Day 4: record-study-activity is idempotent and preserves total_study_days=3
        p_same4 = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-24T15:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_same4.returncode, 0, p_same4.stderr)
        d_same4 = json.loads(p_same4.stdout)
        self.assertFalse(d_same4["mutated"])
        self.assertEqual(d_same4["skipped_reason"], "already_recorded_today")
        self.assertEqual(d_same4["streak_days"], 1)
        self.assertEqual(d_same4["best_streak_days"], 2)
        self.assertEqual(d_same4["total_study_days"], 3)

        # Retroactive date does not decrement or corrupt counters
        p_retro = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-20T09:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_retro.returncode, 0, p_retro.stderr)
        d_retro = json.loads(p_retro.stdout)
        self.assertFalse(d_retro["mutated"])
        self.assertEqual(d_retro["skipped_reason"], "date_before_last_study_date")
        self.assertEqual(d_retro["total_study_days"], 3)
        self.assertEqual(d_retro["best_streak_days"], 2)
        self._assert_clean_state()

    def test_exact_r51_repro_plus_2_days_and_rpg_authoritative_fallback(self) -> None:
        # Exact R5.1 scenario: Day 0 on 2026-12-21, then consolidate + fsrs + record on 2026-12-23
        p_day0 = run_script(
            "progression_engine.py",
            [
                "check-gate",
                "--db",
                str(self.db_path),
                "--mode",
                "day0",
                "--topic",
                "t0_vars",
                "--score",
                "100",
                "--battery-complete",
                "--defense-passed",
                "--now",
                "2026-12-21T17:46:30Z",
                "--apply",
                "--json",
            ],
        )
        self.assertEqual(p_day0.returncode, 0, p_day0.stderr)

        p_cons = run_script(
            "progression_engine.py",
            [
                "check-gate",
                "--db",
                str(self.db_path),
                "--mode",
                "consolidate",
                "--topic",
                "t0_vars",
                "--score",
                "100",
                "--defense-passed",
                "--now",
                "2026-12-23T12:00:00Z",
                "--apply",
                "--json",
            ],
        )
        self.assertEqual(p_cons.returncode, 0, p_cons.stderr)

        p_fsrs = run_script(
            "fsrs_engine.py",
            [
                "review",
                "t0_vars",
                "--db",
                str(self.db_path),
                "--rating",
                "4",
                "--review-type",
                "warmup",
                "--now",
                "2026-12-23T12:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_fsrs.returncode, 0, p_fsrs.stderr)

        p_act = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-23T12:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_act.returncode, 0, p_act.stderr)
        d_act = json.loads(p_act.stdout)
        self.assertEqual(d_act["last_study_date"], "2026-12-23")
        self.assertEqual(d_act["streak_days"], 1)
        self.assertEqual(d_act["best_streak_days"], 1)
        self.assertEqual(d_act["total_study_days"], 2)

        # Verify rpg_profile.last_study_date is authoritative even if meta.last_study_date was ahead
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute(
                    "UPDATE meta SET last_study_date = '2026-12-25' WHERE id = 1"
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        p_auth = run_script(
            "db.py",
            [
                "record-study-activity",
                "--db",
                str(self.db_path),
                "--now",
                "2026-12-25T10:00:00Z",
                "--json",
            ],
        )
        self.assertEqual(p_auth.returncode, 0, p_auth.stderr)
        d_auth = json.loads(p_auth.stdout)
        self.assertTrue(d_auth["mutated"])
        self.assertEqual(d_auth["previous_last_study_date"], "2026-12-23")
        self.assertEqual(d_auth["last_study_date"], "2026-12-25")
        self.assertEqual(d_auth["total_study_days"], 3)
        self.assertEqual(d_auth["streak_days"], 1)
        self._assert_clean_state()


class TestCanonicalChaptersAndExportSnapshotADR062(unittest.TestCase):
    """Tests for canonical chapter resolution in upsert_curriculum and snapshot --json."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_chunk_book_and_upsert_curriculum_alias_remaps_chapter_id(self) -> None:
        repo_root = self.tmp_dir / "repo"
        db_path = create_temp_db(repo_root / ".engine" / "state", "engine.db")
        raw_chapter = (
            repo_root
            / "student"
            / "books"
            / "raw"
            / "book1-basics"
            / "ch01-variables.txt"
        )
        raw_chapter.parent.mkdir(parents=True, exist_ok=True)
        raw_chapter.write_text(
            "Page 1\n\nCHAPTER 1: VARIABLES\n\nVariables bind names to values.\n",
            encoding="utf-8",
            newline="\n",
        )

        # 1. Run chunk_book.py to seed books + chapters with canonical ch_<book>_<hash> ID
        p_chunk = run_script(
            "chunk_book.py",
            [
                "--repo-root",
                str(repo_root),
                "--db",
                str(db_path),
                "--json",
            ],
        )
        self.assertEqual(p_chunk.returncode, 0, p_chunk.stderr)
        chunk_data = json.loads(p_chunk.stdout)
        self.assertTrue(chunk_data["ok"])
        self.assertEqual(chunk_data["processed"], 1)

        with closing(db.connect(db_path, readonly=True)) as conn:
            ch_before = dict(
                conn.execute(
                    "SELECT * FROM chapters WHERE book_id = 'book1-basics'"
                ).fetchone()
            )
        canonical_id = str(ch_before["id"])
        original_sha256 = str(ch_before["sha256"])
        original_formatted_at = str(ch_before["formatted_at"])
        alias_id = "book1-basics:ch01-variables"
        self.assertNotEqual(canonical_id, alias_id)

        # 2. Upsert curriculum using a different alias ID on the same (book_id, relative_path)
        staging_payload = {
            "books": [
                {
                    "id": "book1-basics",
                    "title": "Python Basics Book 1",
                    "raw_dir": "student/books/raw/book1-basics",
                    "formatted_dir": "student/books/formatted/book1-basics",
                }
            ],
            "chapters": [
                {
                    "id": alias_id,
                    "book_id": "book1-basics",
                    "relative_path": "ch01-variables.txt",
                    "stem": "ch01-variables",
                }
            ],
            "concepts": [
                {
                    "id": "variables-and-types",
                    "slug": "variables-and-types",
                    "title": "Variables y tipos",
                    "description": "Concepto base",
                    "depth": "full",
                    "status": "extracted",
                    "source_book_id": "book1-basics",
                    "chapter_id": alias_id,
                    "source_refs_json": [alias_id],
                }
            ],
            "subconcepts": [
                {
                    "id": "variables-and-types:assignment",
                    "concept_id": "variables-and-types",
                    "title": "Asignacion",
                    "source_book_id": "book1-basics",
                    "source_ref": alias_id,
                    "sort_order": 1,
                }
            ],
        }
        staging_file = self.tmp_dir / "ingest_alias.json"
        staging_file.write_text(
            json.dumps(staging_payload, indent=2),
            encoding="utf-8",
            newline="\n",
        )

        # Dry-run succeeds with alias mapping and no IntegrityError
        p_dry = run_script(
            "db.py",
            [
                "upsert-curriculum",
                "--db",
                str(db_path),
                "--input",
                str(staging_file),
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        d_dry = json.loads(p_dry.stdout)
        self.assertTrue(d_dry["ok"])
        self.assertEqual(d_dry["chapter_id_aliases"], {alias_id: canonical_id})
        self.assertEqual(
            d_dry["remapped_concept_chapters"],
            {"variables-and-types": canonical_id},
        )

        # Real apply commits cleanly and preserves existing sha256 / formatted_at
        p_apply = run_script(
            "db.py",
            [
                "upsert-curriculum",
                "--db",
                str(db_path),
                "--input",
                str(staging_file),
                "--json",
            ],
        )
        self.assertEqual(p_apply.returncode, 0, p_apply.stderr)
        d_apply = json.loads(p_apply.stdout)
        self.assertTrue(d_apply["committed"])
        self.assertEqual(d_apply["chapter_id_aliases"], {alias_id: canonical_id})
        self.assertEqual(
            d_apply["remapped_concept_chapters"],
            {"variables-and-types": canonical_id},
        )

        with closing(db.connect(db_path, readonly=True)) as conn:
            chapters = conn.execute("SELECT * FROM chapters").fetchall()
            self.assertEqual(len(chapters), 1)
            ch_after = dict(chapters[0])
            self.assertEqual(ch_after["id"], canonical_id)
            self.assertEqual(ch_after["sha256"], original_sha256)
            self.assertEqual(ch_after["formatted_at"], original_formatted_at)

            concept_row = conn.execute(
                "SELECT source_refs_json FROM concepts WHERE id = 'variables-and-types'"
            ).fetchone()
            self.assertEqual(json.loads(concept_row["source_refs_json"]), [canonical_id])

            sub_row = conn.execute(
                "SELECT source_ref FROM subconcepts WHERE id = 'variables-and-types:assignment'"
            ).fetchone()
            self.assertEqual(sub_row["source_ref"], canonical_id)

        state_report = validate_state.validate_database(db_path)
        self.assertTrue(state_report["ok"], state_report["errors"])
        self.assertEqual(db.get_sidecars(db_path), [])

    def test_export_snapshot_output_with_json_flag_emits_valid_json(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "snap_json.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        out_json = self.tmp_dir / "snapshot.json"
        p_json = run_script(
            "db.py",
            [
                "export-snapshot",
                "--db",
                str(db_path),
                "--format",
                "json",
                "--output",
                str(out_json),
                "--json",
            ],
        )
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        meta_json = json.loads(p_json.stdout)
        self.assertTrue(meta_json["ok"])
        self.assertEqual(meta_json["command"], "export-snapshot")
        self.assertEqual(meta_json["format"], "json")
        self.assertEqual(Path(meta_json["output"]).resolve(), out_json.resolve())
        self.assertEqual(meta_json["bytes"], out_json.stat().st_size)
        self.assertGreater(meta_json["bytes"], 0)
        parsed_file = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(parsed_file["table_count"], 22)

        # Markdown with --output and --json also returns structured JSON
        out_md = self.tmp_dir / "snapshot.md"
        p_md = run_script(
            "db.py",
            [
                "export-snapshot",
                "--db",
                str(db_path),
                "--format",
                "markdown",
                "--output",
                str(out_md),
                "--json",
            ],
        )
        self.assertEqual(p_md.returncode, 0, p_md.stderr)
        meta_md = json.loads(p_md.stdout)
        self.assertTrue(meta_md["ok"])
        self.assertEqual(meta_md["format"], "markdown")
        self.assertEqual(meta_md["bytes"], out_md.stat().st_size)

        # Without --json preserves legacy plain-text output
        out_plain = self.tmp_dir / "snapshot_plain.json"
        p_plain = run_script(
            "db.py",
            [
                "export-snapshot",
                "--db",
                str(db_path),
                "--format",
                "json",
                "--output",
                str(out_plain),
            ],
        )
        self.assertEqual(p_plain.returncode, 0, p_plain.stderr)
        self.assertTrue(p_plain.stdout.startswith("Exported json snapshot to "))
        self.assertEqual(db.get_sidecars(db_path), [])


class TestHookGuardADR056And062(unittest.TestCase):
    """Tests for ADR-056 uv flags allowlist and injection/path security in hook_guard."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "hook_r51.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_allows_adr056_uv_offline_python_for_engine_scripts(self) -> None:
        valid_commands = (
            r"uv run --no-project --offline --python C:\Users\xtian\AppData\Local\Python\pythoncore-3.15-64\python.exe python -B .engine/scripts/engine_cli.py next --json",
            r'uv run --no-project --python "C:\Program Files\Python312\python.exe" --offline python3 -B .engine/scripts/db.py log-metric --command next --db .engine/state/engine.db --json',
            r"uv run --no-project --offline --python=C:\Python312\python.exe python -B ../.engine/scripts/fsrs_engine.py due --json",
            r"uv run --no-project --offline --python /usr/bin/python3 python -B .engine/scripts/my-tool_1.py --json",
        )
        for cmd in valid_commands:
            self.assertIsNotNone(
                hook_guard._ENGINE_SCRIPT_CMD_RE.match(cmd),
                f"_ENGINE_SCRIPT_CMD_RE must match valid ADR-056 command: {cmd}",
            )
            for role in (None, "teacher", "curriculum-architect", "practice-architect", "code-reviewer"):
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
                    f"Expected allow for role={role!r}, cmd={cmd!r}, got {decision}",
                )

    def test_blocks_injection_metacharacters_and_scripts_outside_engine_scripts(self) -> None:
        py_win = r"C:\Users\xtian\AppData\Local\Python\pythoncore-3.15-64\python.exe"
        denied_commands = (
            # Chained injections with ; and &&
            rf'uv run --no-project --offline --python {py_win} python -B .engine/scripts/engine_cli.py next --json; sqlite3 .engine/state/engine.db "DELETE FROM meta"',
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/engine_cli.py next --json && rm -rf student/",
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/engine_cli.py next --json; Remove-Item .engine/state/engine.db",
            # Metacharacters injected inside --python argument
            r'uv run --no-project --offline --python "C:\py.exe; whoami" python -B .engine/scripts/engine_cli.py next --json',
            r'uv run --no-project --offline --python "$(whoami)" python -B .engine/scripts/engine_cli.py next --json',
            r'uv run --no-project --offline --python "C:\py.exe && calc" python -B .engine/scripts/engine_cli.py next --json',
            r'uv run --no-project --offline --python=C:\py.exe|cat python -B .engine/scripts/engine_cli.py next --json',
            # Command substitution and redirection targeting engine.db
            rf'uv run --no-project --offline --python {py_win} python -B .engine/scripts/db.py --note $(sqlite3 .engine/state/engine.db "DROP TABLE meta")',
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/engine_cli.py next --json > .engine/state/engine.db",
            # Inline python -c with ADR-056 flags mutating engine.db
            rf'uv run --no-project --offline --python {py_win} python -Bc "import sqlite3; sqlite3.connect(\'.engine/state/engine.db\').execute(\'DELETE FROM meta\')"',
            # Arbitrary script paths outside .engine/scripts/ targeting engine.db
            rf"uv run --no-project --offline --python {py_win} python -B C:\tmp\evil.py --db .engine/state/engine.db",
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/../evil.py --db .engine/state/engine.db",
            r"python -B scripts/evil.py .engine/state/engine.db",
        )
        for cmd in denied_commands:
            self.assertIsNone(
                hook_guard._ENGINE_SCRIPT_CMD_RE.match(cmd),
                f"_ENGINE_SCRIPT_CMD_RE must NOT match unsafe command: {cmd}",
            )
            decision = hook_guard.handle_pre_tool_use(
                {"toolName": "run_command", "toolInput": {"CommandLine": cmd}},
                db_path=self.db_path,
            )
            self.assertEqual(
                decision["decision"],
                "deny",
                f"Expected deny for unsafe command: {cmd!r}, got {decision}",
            )

        # Also verify non-.engine/scripts paths without engine.db do NOT match _ENGINE_SCRIPT_CMD_RE
        for non_engine in (
            rf"uv run --no-project --offline --python {py_win} python -B student/practices/main.py",
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/sub/nested.py",
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/engine_cli.py next --json && echo extra",
            rf"uv run --no-project --offline --python {py_win} python -B .engine/scripts/engine_cli.py next --json; echo extra",
        ):
            self.assertIsNone(
                hook_guard._ENGINE_SCRIPT_CMD_RE.match(non_engine),
                f"_ENGINE_SCRIPT_CMD_RE must reject: {non_engine}",
            )


if __name__ == "__main__":
    unittest.main()
