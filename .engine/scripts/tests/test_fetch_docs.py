"""Isolated unit tests for `.engine/scripts/fetch_docs.py` (ADR-042).

Uses injected fake `ctx7` runners (zero network calls) inside `TemporaryDirectory`
to verify command/Tier policies, one-time `profile.context7_library_id` resolution,
SQLite `docs_cache` hits/misses, `--offline`, `--max-lines` truncation, TTL expiry,
and `--force-refresh` with zero WAL/SHM sidecars.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import create_temp_db

import db
import fetch_docs


class TestFetchDocs(unittest.TestCase):
    """Tests for `fetch_docs.py` ADR-042 policy and SQLite `docs_cache`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "docs_cache.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.set_profile(
                conn,
                {
                    "initialized": True,
                    "student_name": "Ada",
                    "language": "Python",
                    "language_version": "3.12",
                },
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_command_tier_policy_matrix(self) -> None:
        p_nl = fetch_docs.evaluate_docs_policy("next-lesson", 0)
        self.assertEqual(p_nl["policy"], "mandatory")
        self.assertTrue(p_nl["should_fetch"])

        p_ex = fetch_docs.evaluate_docs_policy("/expand", 2)
        self.assertEqual(p_ex["policy"], "mandatory")
        self.assertTrue(p_ex["should_fetch"])

        p_cp_t1 = fetch_docs.evaluate_docs_policy("create-practice", 1)
        self.assertEqual(p_cp_t1["policy"], "reuse_chalkboard")
        self.assertFalse(p_cp_t1["should_fetch"])

        p_cp_t1_force = fetch_docs.evaluate_docs_policy("create-practice", 1, force_refresh=True)
        self.assertTrue(p_cp_t1_force["should_fetch"])

        p_cp_t3 = fetch_docs.evaluate_docs_policy("create-practice", 3)
        self.assertEqual(p_cp_t3["policy"], "version_sensitive_only")
        self.assertTrue(p_cp_t3["should_fetch"])

    def test_resolve_library_cache_miss_hit_offline_truncation_ttl_and_force_refresh(self) -> None:
        invocations: list[list[str]] = []
        version_counter = {"v": 1}

        def fake_runner(cmd: list[str]) -> tuple[int, str, str]:
            invocations.append(cmd)
            if "library" in cmd:
                return 0, "Matched library: /python/cpython", ""
            v = version_counter["v"]
            lines = [f"v{v} line {idx}: pathlib.Path docs" for idx in range(1, 161)]
            return 0, "\n".join(lines), ""

        # 1. create-practice Tier 1 skips runner completely (reuse_chalkboard, 0 sidecars)
        skip_res = fetch_docs.fetch_docs(
            self.db_path,
            query="pathlib",
            command="create-practice",
            tier=1,
            runner=fake_runner,
        )
        self.assertTrue(skip_res["ok"])
        self.assertEqual(skip_res["policy"], "reuse_chalkboard")
        self.assertEqual(len(invocations), 0)
        self.assertEqual(db.get_sidecars(self.db_path), [])

        # 2. Cache miss resolves library once, truncates to max_lines=20, persists docs_cache & profile
        miss_res = fetch_docs.fetch_docs(
            self.db_path,
            query="pathlib",
            command="next-lesson",
            tier=0,
            max_lines=20,
            ttl_days=30,
            now="2026-12-01T10:00:00Z",
            runner=fake_runner,
        )
        self.assertTrue(miss_res["ok"])
        self.assertFalse(miss_res["cache_hit"])
        self.assertEqual(miss_res["library_id"], "/python/cpython")
        self.assertEqual(miss_res["line_count"], 20)
        self.assertTrue(miss_res["truncated"])
        self.assertEqual(len(invocations), 2)
        self.assertEqual(db.get_sidecars(self.db_path), [])

        with closing(db.connect(self.db_path, readonly=True)) as conn:
            saved_lib = conn.execute("SELECT context7_library_id FROM profile WHERE id = 1").fetchone()[0]
        self.assertEqual(saved_lib, "/python/cpython")

        # 3. Cache hit in --offline mode uses readonly=True (0 new runner calls, 0 sidecars)
        hit_res = fetch_docs.fetch_docs(
            self.db_path,
            query="pathlib",
            command="create-practice",
            tier=4,
            max_lines=20,
            offline=True,
            now="2026-12-15T10:00:00Z",
            runner=fake_runner,
        )
        self.assertTrue(hit_res["ok"])
        self.assertTrue(hit_res["cache_hit"])
        self.assertEqual(hit_res["source"], "cache")
        self.assertIn("v1 line 1:", hit_res["content"])
        self.assertEqual(len(invocations), 2)
        self.assertEqual(db.get_sidecars(self.db_path), [])

        # 4. Expired TTL (> 30 days) fails cleanly under --offline
        exp_offline = fetch_docs.fetch_docs(
            self.db_path,
            query="pathlib",
            command="next-lesson",
            offline=True,
            now="2027-01-10T10:00:00Z",
            runner=fake_runner,
        )
        self.assertFalse(exp_offline["ok"])

        # 5. --force-refresh fetches fresh v2 content without re-resolving library ID
        version_counter["v"] = 2
        refreshed = fetch_docs.fetch_docs(
            self.db_path,
            query="pathlib",
            command="next-lesson",
            max_lines=10,
            force_refresh=True,
            now="2026-12-16T10:00:00Z",
            runner=fake_runner,
        )
        self.assertTrue(refreshed["ok"])
        self.assertFalse(refreshed["cache_hit"])
        self.assertEqual(refreshed["line_count"], 10)
        self.assertIn("v2 line 1:", refreshed["content"])
        self.assertEqual(len(invocations), 3)  # Only 1 docs call, no library re-resolution
        self.assertEqual(db.get_sidecars(self.db_path), [])


if __name__ == "__main__":
    unittest.main()
