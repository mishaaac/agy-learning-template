"""Isolated unit and CLI tests for 0-token maintenance scripts (ADR-039, ADR-044).

Covers `vault_sync.py`, `qa_preflight.py`, `integrity_preflight.py`, and
`chunk_book.py` completely inside `TemporaryDirectory` with zero host mutations.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import REPO_ROOT, build_sample_curriculum_payload, create_temp_db, run_script

import chunk_book
import db
import validate_state


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestVaultSync(unittest.TestCase):
    """Tests for Obsidian vault generation, conditional wikilinks, CSS sync, and audits."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        (self.repo / "student" / "vault" / "pizarras").mkdir(parents=True)
        (self.repo / ".engine" / "templates").mkdir(parents=True)
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(conn, {"initialized": True, "student_name": "Ada", "language": "Rust"})
            with db.transaction(conn):
                for bid, tid, st in (
                    ("BUG-A", "t0_vars", "active"),
                    ("BUG-C", "t0_funcs", "contained"),
                    ("BUG-D", "t1_ctrl", "defeated"),
                ):
                    conn.execute(
                        """
                        INSERT INTO bestiary (
                            bug_id, topic_id, title, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
                        """,
                        (bid, tid, f"Bug {bid}", st),
                    )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dashboard_bestiary_conditional_wikilinks_css_sync_and_pizarra_preservation(self) -> None:
        piz_ok = self.repo / "student" / "vault" / "pizarras" / "t0_vars.md"
        piz_ok.write_text("---\ntitle: Variables\ntopic_id: t0_vars\n---\n\n# Nota\n", encoding="utf-8", newline="\n")
        piz_hash_before = _sha256(piz_ok)

        piz_orphan = self.repo / "student" / "vault" / "pizarras" / "orphan_note.md"
        piz_orphan.write_text("---\ntitle: Orphan\ntopic_id: x\n---\n\nVer [[broken-link]]\n", encoding="utf-8", newline="\n")

        # 1. Before CSS template exists -> template_missing
        r1 = run_script("vault_sync.py", ["--db", str(self.db_path), "--repo-root", str(self.repo), "--json"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["css_status"], "template_missing")
        self.assertIn("pizarras/orphan_note.md", d1["orphan_chalkboards"])
        self.assertTrue(any(b["target"] == "broken-link" for b in d1["broken_wikilinks"]))

        dash = (self.repo / "student" / "vault" / "00-Dashboard.md").read_text(encoding="utf-8")
        best = (self.repo / "student" / "vault" / "Bestiario-de-Bugs.md").read_text(encoding="utf-8")
        self.assertIn("[[pizarras/t0_vars]]", dash)
        self.assertNotIn("[[pizarras/t0_funcs]]", dash)
        self.assertIn("BUG-A", best)
        self.assertIn("BUG-C", best)
        self.assertIn("BUG-D", best)
        self.assertEqual(_sha256(piz_ok), piz_hash_before)

        # 2. Copy real master obsidian-pizarra.css -> synced then unchanged
        shutil.copy2(
            REPO_ROOT / ".engine" / "templates" / "obsidian-pizarra.css",
            self.repo / ".engine" / "templates" / "obsidian-pizarra.css",
        )
        d2 = json.loads(run_script("vault_sync.py", ["--db", str(self.db_path), "--repo-root", str(self.repo), "--json"]).stdout)
        self.assertEqual(d2["css_status"], "synced")
        self.assertEqual(
            _sha256(self.repo / ".engine" / "templates" / "obsidian-pizarra.css"),
            _sha256(self.repo / "student" / "vault" / ".obsidian" / "snippets" / "obsidian-pizarra.css"),
        )
        d3 = json.loads(run_script("vault_sync.py", ["--db", str(self.db_path), "--repo-root", str(self.repo), "--json"]).stdout)
        self.assertEqual(d3["css_status"], "unchanged")
        self.assertEqual(db.get_sidecars(self.db_path), [])


class TestQaPreflight(unittest.TestCase):
    """Tests for REQ-11, REQ-13, REQ-22, hidden_ collision renaming, and sandbox cleanup."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            with db.transaction(conn):
                conn.execute(
                    "UPDATE meta SET forbidden_concepts_json = ? WHERE id = 1",
                    (json.dumps(["c_async_teaser"]),),
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_single_mission_and_batch_req11_req13_req22_and_hidden_collision(self) -> None:
        batch_dir = self.repo / "student" / "practices" / "batch"
        good_dir = batch_dir / "t0_vars"
        good_dir.mkdir(parents=True)
        (good_dir / "README.md").write_text(
            "# Práctica de Variables\n\nImplementa la función `double_value` en `solution.py` "
            "para multiplicar un entero por dos y pasar todas las pruebas.\n",
            encoding="utf-8",
            newline="\n",
        )
        (good_dir / "solution.py").write_text(
            "def double_value(n: int) -> int:\n    return n * 2\n",
            encoding="utf-8",
            newline="\n",
        )
        (good_dir / "test_suite.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class TestVisible(unittest.TestCase):\n"
            "    def test_pos(self):\n        self.assertEqual(double_value(4), 8)\n",
            encoding="utf-8",
            newline="\n",
        )

        # Colliding hidden test filename `test_suite.py` -> must rename to `hidden_test_suite.py`
        hidden_dir = self.repo / ".engine" / "hidden_tests" / "t0_vars"
        hidden_dir.mkdir(parents=True)
        (hidden_dir / "test_suite.py").write_text(
            "import unittest\nfrom solution import double_value\n\n"
            "class TestHidden(unittest.TestCase):\n"
            "    def test_zero(self):\n        self.assertEqual(double_value(0), 0)\n",
            encoding="utf-8",
            newline="\n",
        )

        # Single mission mode passes
        r_single = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--topic", "t0_vars", "--mission", str(good_dir), "--json"],
        )
        self.assertEqual(r_single.returncode, 0, r_single.stdout + r_single.stderr)
        d_single = json.loads(r_single.stdout)
        self.assertTrue(d_single["ok"])
        m_rep = d_single["missions"][0]
        self.assertTrue(m_rep["sandbox"]["tests_passed"])
        self.assertTrue(m_rep["sandbox"]["sandbox_cleaned"])
        self.assertTrue(any(c["renamed"] == "hidden_test_suite.py" for c in m_rep["sandbox"]["renamed_collisions"]))

        # Add failing mission with REQ-11 spoiler, REQ-13 English README, and REQ-22 forbidden async
        bad_dir = batch_dir / "bad_lab"
        bad_dir.mkdir(parents=True)
        (bad_dir / "README.md").write_text(
            "# Practice Lab\n\nImplement the function with the given input and output requirements.\n\n"
            "## Solution\n```python\ndef solve(x):\n    return x\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        (bad_dir / "solution.py").write_text("async def fetch():\n    return 1\n", encoding="utf-8", newline="\n")

        r_batch = run_script(
            "qa_preflight.py",
            ["--db", str(self.db_path), "--repo-root", str(self.repo), "--batch", str(batch_dir), "--json"],
        )
        self.assertEqual(r_batch.returncode, 1)
        d_batch = json.loads(r_batch.stdout)
        self.assertEqual(d_batch["missions_checked"], 2)
        by_name = {m["mission"]: m for m in d_batch["missions"]}
        self.assertTrue(by_name["t0_vars"]["ok"])
        self.assertFalse(by_name["bad_lab"]["ok"])
        bad_rules = {i["rule"] for i in by_name["bad_lab"]["issues"]}
        self.assertTrue({"REQ-11", "REQ-13", "REQ-22"}.issubset(bad_rules))
        self.assertEqual(db.get_sidecars(self.db_path), [])


class TestIntegrityPreflight(unittest.TestCase):
    """Tests for anti-copy / anti-LLM preflight report <= 2048 bytes (ADR-044)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        piz_dir = self.repo / "student" / "vault" / "pizarras"
        piz_dir.mkdir(parents=True)
        (piz_dir / "t0_vars.md").write_text(
            "---\ntitle: Variables\ntopic_id: t0_vars\n---\n\n"
            "En Rust todas las variables son inmutables por defecto para evitar mutaciones inesperadas "
            "y garantizar seguridad al razonar sobre el estado compartido del programa.\n\n"
            "```rust\nlet x = 1;\n```\n",
            encoding="utf-8",
            newline="\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_human_low_vs_copied_llm_high_under_2048_bytes(self) -> None:
        human = "Si no pongo mut no puedo cambiar el número después, eso me protege de errores tontos."
        r_low = run_script(
            "integrity_preflight.py",
            ["--repo-root", str(self.repo), "--topic", "t0_vars", "--answer", human, "--json"],
        )
        self.assertEqual(r_low.returncode, 0, r_low.stderr)
        low_raw = r_low.stdout.strip().encode("utf-8")
        low = json.loads(low_raw.decode("utf-8"))
        self.assertLessEqual(len(low_raw), 2048)
        self.assertEqual(low["risk_level"], "low")
        self.assertEqual(low["recommended_action"], "accept_proceed")

        copied_llm = (
            "### Análisis del concepto\n"
            "- **Inmutabilidad:** En Rust todas las variables son inmutables por defecto para evitar mutaciones inesperadas.\n"
            "- **Seguridad:** Permite garantizar seguridad al razonar sobre el estado compartido del programa.\n"
            "En conclusión, es importante destacar que cabe mencionar esta ventaja en términos sencillos."
        )
        r_high = run_script(
            "integrity_preflight.py",
            ["--repo-root", str(self.repo), "--topic", "t0_vars", "--answer", copied_llm, "--json"],
        )
        self.assertEqual(r_high.returncode, 0, r_high.stderr)
        high_raw = r_high.stdout.strip().encode("utf-8")
        high = json.loads(high_raw.decode("utf-8"))
        self.assertLessEqual(len(high_raw), 2048)
        self.assertEqual(high["risk_level"], "high")
        self.assertEqual(high["recommended_action"], "invalidate_and_reprobe_new_questions")
        self.assertGreater(high["overlap"]["trigram_ratio"], 0.25)
        self.assertGreater(high["overlap"]["fivegram_ratio"], 0.15)


class TestChunkBook(unittest.TestCase):
    """Tests for ADR-010 raw->formatted cleaning, SHA-256 caching, and needs_llm_review."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")
        raw_dir = self.repo / "student" / "books" / "raw" / "book-one"
        raw_dir.mkdir(parents=True)
        (raw_dir / "01-basics.txt").write_text(
            "Chapter 1: Basics\n42\n"
            "Programs use variables for effi-\ncient execution.\n\n"
            "    def greet():\n        return 'ok'\n"
            "Page 43\n",
            encoding="utf-8",
            newline="\n",
        )
        (raw_dir / "02-math-table.txt").write_text(
            "Chapter 2: Complex\n"
            "| A | B | C |\n| 1 | 2 | 3 |\n| 4 | 5 | 6 |\n"
            "$$\\frac{1}{n} + \\sum_{i=1}^n x_i$$\n",
            encoding="utf-8",
            newline="\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_and_sha256_cache_hit_zero_sidecars(self) -> None:
        r1 = run_script("chunk_book.py", ["--db", str(self.db_path), "--repo-root", str(self.repo), "--json"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["processed"], 2)
        self.assertEqual(d1["skipped_unchanged"], 0)
        self.assertEqual(d1["needs_llm_review_count"], 1)

        formatted_1 = (self.repo / "student" / "books" / "formatted" / "book-one" / "01-basics.md").read_text(encoding="utf-8")
        self.assertIn("efficient execution.", formatted_1)
        self.assertIn("```", formatted_1)
        self.assertNotIn("Page 43", formatted_1)

        # Second run hits SHA-256 cache without rewriting files or leaving WAL sidecars
        d2 = chunk_book.chunk_books(self.db_path, repo_root=self.repo)
        self.assertEqual(d2["processed"], 0)
        self.assertEqual(d2["skipped_unchanged"], 2)
        self.assertTrue(validate_state.validate_database(self.db_path)["ok"])
        self.assertEqual(db.get_sidecars(self.db_path), [])


if __name__ == "__main__":
    unittest.main()
