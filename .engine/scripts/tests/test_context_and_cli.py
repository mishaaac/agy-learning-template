"""Isolated unit and CLI tests for `get_topic_context.py` and `engine_cli.py`.

Covers bounded SQLite micro-context with 520 topics / 20 books (<= 4096 bytes +
tight budget trimming preserving totals), FTS5 BM25 candidate lookup, and all 9
Fast-Path subcommands of `engine_cli.py` including Zero-MCP `doctor` scenarios.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import (
    REPO_ROOT,
    build_large_curriculum_payload,
    build_sample_curriculum_payload,
    create_temp_db,
    run_script,
)

import db


class TestGetTopicContext(unittest.TestCase):
    """Tests for bounded JSON micro-context, 7 trimming stages, and FTS5 lookup."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "ctx_large.db")
        large = build_large_curriculum_payload(topic_count=520, book_count=20)
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, large)
            with db.transaction(conn):
                all_cids = [c["id"] for c in large["concepts"]]
                conn.execute(
                    """
                    UPDATE meta
                    SET current_topic_id = 't0_001',
                        allowed_concepts_json = ?,
                        forbidden_concepts_json = ?
                    WHERE id = 1
                    """,
                    (json.dumps(all_cids[:15]), json.dumps(all_cids[15:])),
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_large_scale_520_topics_20_books_fits_4096_and_tight_budget(self) -> None:
        p_std = run_script(
            "get_topic_context.py",
            ["--db", str(self.db_path), "--topic", "t0_001", "--max-bytes", "4096", "--json"],
        )
        self.assertEqual(p_std.returncode, 0, p_std.stderr)
        raw_std = p_std.stdout.strip().encode("utf-8")
        data_std = json.loads(raw_std.decode("utf-8"))
        self.assertTrue(data_std["ok"])
        self.assertLessEqual(len(raw_std), 4096)
        self.assertEqual(data_std["payload_bytes"], len(raw_std))
        self.assertEqual(data_std["totals"]["topics"], 520)
        self.assertEqual(data_std["totals"]["books"], 20)
        self.assertGreaterEqual(data_std["totals"]["forbidden_concepts_total"], 500)

        # Extreme 650-byte budget still returns valid JSON with intact totals
        p_tight = run_script(
            "get_topic_context.py",
            ["--db", str(self.db_path), "--topic", "t0_001", "--max-bytes", "650", "--json"],
        )
        self.assertEqual(p_tight.returncode, 0, p_tight.stderr)
        raw_tight = p_tight.stdout.strip().encode("utf-8")
        data_tight = json.loads(raw_tight.decode("utf-8"))
        self.assertLessEqual(len(raw_tight), 650)
        self.assertEqual(data_tight["payload_bytes"], len(raw_tight))
        self.assertEqual(data_tight["totals"]["topics"], 520)
        self.assertEqual(data_tight["totals"]["books"], 20)
        self.assertGreaterEqual(data_tight["trim_stage"], 6)
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_current_expansion_and_sync_candidates_fts5(self) -> None:
        p_cur = run_script("get_topic_context.py", ["--db", str(self.db_path), "--current", "--json"])
        self.assertEqual(p_cur.returncode, 0, p_cur.stderr)
        cur = json.loads(p_cur.stdout)
        self.assertEqual(cur["mode"], "current")
        self.assertEqual(cur["topic"]["id"], "t0_001")

        p_exp = run_script(
            "get_topic_context.py",
            ["--db", str(self.db_path), "--expansion", "exp_dlc_t1_v1", "--json"],
        )
        self.assertEqual(p_exp.returncode, 0, p_exp.stderr)
        exp = json.loads(p_exp.stdout)
        self.assertEqual(exp["mode"], "expansion")
        self.assertEqual(exp["expansion"]["id"], "exp_dlc_t1_v1")
        self.assertLessEqual(exp["payload_bytes"], 4096)

        p_fts = run_script(
            "get_topic_context.py",
            [
                "--db",
                str(self.db_path),
                "--sync-candidates",
                "--query",
                "ownership borrowing",
                "--limit",
                "5",
                "--json",
            ],
        )
        self.assertEqual(p_fts.returncode, 0, p_fts.stderr)
        fts = json.loads(p_fts.stdout)
        self.assertEqual(fts["mode"], "sync-candidates")
        self.assertGreaterEqual(len(fts["candidates"]), 1)
        self.assertLessEqual(len(fts["candidates"]), 5)
        self.assertEqual(db.get_sidecars(self.db_path), [])


class TestEngineCli(unittest.TestCase):
    """Tests for all 9 Fast-Path subcommands of `engine_cli.py`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.repo = self.tmp_dir / "repo"
        (self.repo / ".agents").mkdir(parents=True)
        (self.repo / "student" / "vault").mkdir(parents=True)
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")

        (self.repo / ".agents" / "hooks.json").write_text(
            (REPO_ROOT / ".agents" / "hooks.json").read_text(encoding="utf-8"),
            encoding="utf-8",
            newline="\n",
        )
        (self.repo / ".agents" / "mcp_config.json").write_text(
            '{"mcpServers": {}}\n', encoding="utf-8", newline="\n"
        )
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_doctor_zero_mcp_pass_info_and_fail_plus_native_vault(self) -> None:
        # 1. Clean Zero-MCP pass
        r_pass = run_script(
            "engine_cli.py",
            ["doctor", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"],
        )
        self.assertEqual(r_pass.returncode, 0, r_pass.stderr)
        d_pass = json.loads(r_pass.stdout)
        self.assertTrue(d_pass["ok"])
        self.assertEqual(d_pass["checks"]["mcp_config"]["status"], "pass")
        self.assertEqual(d_pass["checks"]["vault_native"]["status"], "pass")
        self.assertEqual(d_pass["checks"]["hooks"]["status"], "pass")
        self.assertEqual(d_pass["checks"]["database_state"]["status"], "pass")
        self.assertEqual(d_pass["checks"]["database_dag"]["status"], "pass")
        self.assertEqual(db.get_sidecars(self.db_path), [])

        # 2. Optional legacy MCP key -> non-blocking info with warning
        (self.repo / ".agents" / "mcp_config.json").write_text(
            '{"mcpServers": {"obsidian": {"command": "npx"}}}\n', encoding="utf-8", newline="\n"
        )
        r_info = run_script(
            "engine_cli.py",
            ["doctor", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"],
        )
        self.assertEqual(r_info.returncode, 0)
        d_info = json.loads(r_info.stdout)
        self.assertEqual(d_info["checks"]["mcp_config"]["status"], "info")
        self.assertTrue(d_info["checks"]["mcp_config"]["warnings"])

        # 3. Invalid JSON -> fail
        (self.repo / ".agents" / "mcp_config.json").write_text("{bad json", encoding="utf-8", newline="\n")
        r_fail = run_script(
            "engine_cli.py",
            ["doctor", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"],
        )
        self.assertEqual(r_fail.returncode, 1)
        self.assertEqual(json.loads(r_fail.stdout)["checks"]["mcp_config"]["status"], "fail")

    def test_all_remaining_fast_path_subcommands_and_spanish_footer(self) -> None:
        # init-profile enforces ADR-014
        r_adr = run_script(
            "engine_cli.py",
            ["init-profile", "--db", str(self.db_path), "--initialized", "true", "--json"],
        )
        self.assertNotEqual(r_adr.returncode, 0)

        r_init = run_script(
            "engine_cli.py",
            [
                "init-profile",
                "--db",
                str(self.db_path),
                "--repo-root",
                str(self.repo),
                "--student-name",
                "Ada",
                "--language",
                "Python",
                "--language-version",
                "3.12",
                "--quota-mode",
                "eco",
                "--initialized",
                "true",
                "--json",
            ],
        )
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        self.assertEqual(json.loads(r_init.stdout)["profile"]["initialized"], 1)

        # roadmap, next, start-day in Spanish include mandatory REQ-21 closing block
        for sub in ("doctor", "roadmap", "next", "start-day", "metrics"):
            proc = run_script(
                "engine_cli.py",
                [sub, "--db", str(self.db_path), "--repo-root", str(self.repo)],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("### 👉 Siguiente Paso Recomendado", proc.stdout)

        # pause --dry-run does not mutate; real pause persists
        r_pd = run_script(
            "engine_cli.py",
            ["pause", "--reason", "Trip", "--dry-run", "--now", "2026-12-10T10:00:00Z", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(r_pd.returncode, 0)
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT is_paused FROM pause_state WHERE id = 1").fetchone()[0], 0)

        r_pa = run_script(
            "engine_cli.py",
            ["pause", "--reason", "Trip", "--now", "2026-12-10T10:00:00Z", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(r_pa.returncode, 0)
        self.assertTrue(json.loads(r_pa.stdout)["persisted"])

        # resume --dry-run keeps paused; real resume activates ramp and refreshes next
        r_rd = run_script(
            "engine_cli.py",
            ["resume", "--dry-run", "--now", "2026-12-14T10:00:00Z", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(r_rd.returncode, 0)
        with closing(db.connect(self.db_path, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT is_paused FROM pause_state WHERE id = 1").fetchone()[0], 1)

        r_ra = run_script(
            "engine_cli.py",
            ["resume", "--now", "2026-12-14T10:00:00Z", "--db", str(self.db_path), "--json"],
        )
        self.assertEqual(r_ra.returncode, 0)
        self.assertTrue(json.loads(r_ra.stdout)["persisted"])

        # log-metric + metrics target <= 7
        r_lm = run_script(
            "engine_cli.py",
            [
                "log-metric",
                "--db",
                str(self.db_path),
                "--command",
                "/next-lesson",
                "--topic-id",
                "t0_vars",
                "--subagent-calls",
                "2",
                "--tokens-in",
                "900",
                "--tokens-out",
                "300",
                "--duration-ms",
                "420",
                "--mode",
                "eco",
                "--json",
            ],
        )
        self.assertEqual(r_lm.returncode, 0, r_lm.stderr)
        r_met = run_script("engine_cli.py", ["metrics", "--db", str(self.db_path), "--json"])
        self.assertEqual(r_met.returncode, 0, r_met.stderr)
        met = json.loads(r_met.stdout)
        self.assertEqual(met["total_events"], 1)
        self.assertEqual(met["avg_subagents_per_topic"], 2.0)
        self.assertTrue(met["meets_target"])
        self.assertEqual(db.get_sidecars(self.db_path), [])


if __name__ == "__main__":
    unittest.main()
