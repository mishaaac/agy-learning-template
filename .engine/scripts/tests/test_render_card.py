"""Isolated unit and CLI tests for `.engine/scripts/render_card.py` and Catppuccin assets.

Covers all 5 subcommands (`validate-card-data`, `render-topic`, `render-boss`,
`rebuild-gallery`, `export-showcase [--standalone]`), A4 compaction, XSS/SVG
sanitization, `vscode://file/...` scoping, ADR-033 boss deduplication & >= 90%
gate, `node --check` on generated `manifest.js`, and 18/18 SHA-256 asset parity.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import REPO_ROOT, build_sample_curriculum_payload, create_temp_db, run_script

import db
import hook_guard
import render_card


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestRenderCardAndAssets(unittest.TestCase):
    """Comprehensive tests for `render_card.py` and the 18/18 asset mirror parity."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.repo = self.tmp_dir / "repo"
        shutil.copytree(REPO_ROOT / ".engine" / "templates", self.repo / ".engine" / "templates")
        (self.repo / "student" / "practices" / "t0_vars").mkdir(parents=True)
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")

        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(
                conn,
                {
                    "initialized": True,
                    "student_name": "Ada Lovelace",
                    "language": "Rust",
                    "language_version": "1.84",
                    "goal": "Production systems mastery",
                    "quota_mode": "eco",
                },
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_host_master_and_mirror_assets_have_18_of_18_sha256_parity(self) -> None:
        master_root = REPO_ROOT / ".engine" / "templates" / "assets"
        mirror_root = REPO_ROOT / "student" / "cards" / "assets"
        master_files = sorted(p for p in master_root.rglob("*") if p.is_file())
        mirror_files = sorted(p for p in mirror_root.rglob("*") if p.is_file())
        self.assertEqual(len(master_files), 18)
        self.assertEqual(len(mirror_files), 18)
        for src in master_files:
            rel = src.relative_to(master_root)
            dst = mirror_root / rel
            self.assertTrue(dst.is_file(), f"Missing mirror asset: {rel}")
            self.assertEqual(_sha256(src), _sha256(dst), f"SHA-256 mismatch on {rel}")

    def test_validate_card_data_allowlist_state_derived_strip_and_mini_glossary_rules(self) -> None:
        valid_payload = {
            "topic_id": "t0_vars",
            "title": "Variables & Mutability",
            "code_snippet": {
                "code": "let x = 1;",
                "mini_glossary": ["let", "mut", "shadowing"],
            },
            "score_percent": 99.0,
            "rarity": "Fake",
            "version": 8,
            "attempts_count": 5,
            "mastered_date": "2020-01-01",
        }
        p_valid = self.tmp_dir / "valid.json"
        p_valid.write_text(json.dumps(valid_payload), encoding="utf-8", newline="\n")

        proc = run_script("render_card.py", ["validate-card-data", str(p_valid), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(set(res["ignored_keys"]), render_card.IGNORED_STATE_DERIVED_KEYS)
        self.assertEqual(len(res["warnings"]), 5)
        for derived_key in render_card.IGNORED_STATE_DERIVED_KEYS:
            self.assertNotIn(derived_key, res["sanitized_data"])

        # Unknown key rejected
        p_unk = self.tmp_dir / "unknown.json"
        p_unk.write_text(json.dumps({"topic_id": "t0", "unexpected": True, "mini_glossary": ["a", "b", "c"]}), encoding="utf-8")
        self.assertEqual(run_script("render_card.py", ["validate-card-data", str(p_unk), "--json"]).returncode, 1)

        # Missing mini_glossary rejected
        p_miss = self.tmp_dir / "missing.json"
        p_miss.write_text(json.dumps({"topic_id": "t0"}), encoding="utf-8")
        self.assertEqual(run_script("render_card.py", ["validate-card-data", str(p_miss), "--json"]).returncode, 1)

        # Ambiguous duplicate mini_glossary rejected
        p_dup = self.tmp_dir / "dup.json"
        p_dup.write_text(
            json.dumps({"mini_glossary": ["a", "b", "c"], "code_snippet": {"code": "x=1", "mini_glossary": ["a", "b", "c"]}}),
            encoding="utf-8",
        )
        self.assertEqual(run_script("render_card.py", ["validate-card-data", str(p_dup), "--json"]).returncode, 1)

        # Wrong count (2 tags) rejected
        p_two = self.tmp_dir / "two.json"
        p_two.write_text(json.dumps({"mini_glossary": ["a", "b"]}), encoding="utf-8")
        self.assertEqual(run_script("render_card.py", ["validate-card-data", str(p_two), "--json"]).returncode, 1)

    def test_render_topic_gates_compaction_and_security(self) -> None:
        # Dangerous SVGs blocked
        for bad_svg in (
            '<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg xmlns="http://www.w3.org/2000/svg"></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg" onclick="alert(1)"></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(http://evil.test/x)"/></svg>',
            '<svg xmlns="http://evil.example/ns"></svg>',
        ):
            with self.assertRaises(ValueError):
                render_card.sanitize_svg(bad_svg)

        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                # Start provisional -> MUST be rejected
                conn.execute("UPDATE syllabus_topics SET status = 'provisional' WHERE id = 't0_vars'")
                conn.execute(
                    """
                    INSERT INTO progress (
                        topic_id, status, score_percent, theory_completed,
                        battery_complete, defense_passed, emrn_grade, card_version,
                        provisional_at, updated_at
                    ) VALUES (
                        't0_vars', 'provisional', 96.0, 1, 1, 1, 'E', 1,
                        '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
                    )
                    """
                )
                for idx in range(1, 9):
                    m_path = (
                        "student/practices/t0_vars/main.rs"
                        if idx == 1
                        else (".engine/state/engine.db" if idx == 2 else f"student/practices/t0_vars/p{idx}.rs")
                    )
                    conn.execute(
                        """
                        INSERT INTO practice_missions (id, topic_id, title, slug, path, status, score_percent)
                        VALUES (?, 't0_vars', ?, ?, ?, 'passed', ?)
                        """,
                        (f"m_{idx}", f"Mission {idx}", f"m-{idx}", m_path, 90.0 + idx),
                    )
                for ver in (1, 2):
                    conn.execute(
                        """
                        INSERT INTO expansions (id, parent_topic_id, version, title, status, created_at, updated_at)
                        VALUES (?, 't0_vars', ?, ?, 'completed', '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z')
                        """,
                        (f"dlc_v{ver}", ver, f"Deep Dive v{ver}"),
                    )
                for b_idx in range(1, 5):
                    conn.execute(
                        """
                        INSERT INTO bestiary (bug_id, topic_id, title, status, occurrences, created_at, updated_at)
                        VALUES (?, 't0_vars', ?, 'active', ?, '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z')
                        """,
                        (f"BUG-{b_idx}", f"Trap {b_idx}", 10 - b_idx),
                    )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        card_data_file = self.tmp_dir / "t0_vars.card_data.json"
        card_data_file.write_text(
            json.dumps(
                {
                    "topic_id": "t0_vars",
                    "title": "Vars <script>evil()</script> {{BRACES}}",
                    "code_snippet": {"code": "let x = 42;", "mini_glossary": ["let", "mut", "const"]},
                }
            ),
            encoding="utf-8",
            newline="\n",
        )

        # Reject provisional
        self.assertEqual(
            run_script(
                "render_card.py",
                ["render-topic", "t0_vars", "--db", str(self.db_path), "--repo-root", str(self.repo), "--card-data", str(card_data_file), "--json"],
            ).returncode,
            1,
        )

        # Reject score < 90% even if consolidated
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE progress SET status = 'consolidated', score_percent = 88.0 WHERE topic_id = 't0_vars'")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertEqual(
            run_script(
                "render_card.py",
                ["render-topic", "t0_vars", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"],
            ).returncode,
            1,
        )

        # Consolidated >= 90% succeeds with A4 compaction & full security
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE progress SET status = 'consolidated', score_percent = 96.0 WHERE topic_id = 't0_vars'")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        proc = run_script(
            "render_card.py",
            ["render-topic", "t0_vars", "--db", str(self.db_path), "--repo-root", str(self.repo), "--card-data", str(card_data_file), "--json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["compaction"]["visible_practice_rows"], 6)
        self.assertEqual(res["compaction"]["overflow_practice_rows"], 4)
        self.assertEqual(res["compaction"]["visible_bestiary"], 2)
        self.assertEqual(res["compaction"]["overflow_bestiary"], 2)

        html_out = (self.repo / "student" / "cards" / "cards" / "t0_vars.html").read_text(encoding="utf-8")
        self.assertEqual(hook_guard._validate_card_html(html_out), [])
        self.assertNotIn("<script>evil()</script>", html_out)
        self.assertNotIn("{{", html_out)
        self.assertNotIn("}}", html_out)
        self.assertIn("DLC v2: Deep Dive v2", html_out)
        self.assertIn("vscode://file/", html_out)
        self.assertNotIn("engine.db", html_out)

        # Decaying status ALSO allowed (REQ-26B)
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE progress SET status = 'decaying' WHERE topic_id = 't0_vars'")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertEqual(
            run_script(
                "render_card.py",
                ["render-topic", "t0_vars", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"],
            ).returncode,
            0,
        )
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_render_boss_rebuild_gallery_and_export_showcase_dual_and_standalone(self) -> None:
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            with db.transaction(conn):
                for tid, score in (("t0_vars", 95.0), ("t0_funcs", 93.0)):
                    conn.execute("UPDATE syllabus_topics SET status = 'consolidated' WHERE id = ?", (tid,))
                    conn.execute(
                        """
                        INSERT INTO progress (
                            topic_id, status, score_percent, theory_completed,
                            battery_complete, defense_passed, emrn_grade,
                            provisional_at, consolidated_at, updated_at
                        ) VALUES (?, 'consolidated', ?, 1, 1, 1, 'E', '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z')
                        """,
                        (tid, score),
                    )
                # Tier 1 topic below 90% must NOT qualify for synthetic ready/done (ADR-033)
                conn.execute("UPDATE syllabus_topics SET status = 'provisional' WHERE id = 't1_ctrl'")
                conn.execute(
                    """
                    INSERT INTO progress (topic_id, status, score_percent, theory_completed, battery_complete, defense_passed, updated_at)
                    VALUES ('t1_ctrl', 'provisional', 84.0, 1, 1, 1, '2026-12-03T00:00:00Z')
                    """
                )
                # Duplicate Tier 0 bosses (`tier-0` ready + `boss-tier-0` passed)
                conn.execute(
                    "INSERT INTO boss_fights (id, tier, title, status, updated_at) VALUES ('tier-0', 0, 'T0 Dup', 'ready', '2026-12-02T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO boss_fights (id, tier, title, status, score_percent, passed_at, updated_at) VALUES ('boss-tier-0', 0, 'Tier 0 Boss', 'passed', 97.0, '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO glossary (term, id, topic_id, definition, category, created_at, updated_at) VALUES ('Binding', 'g_1', 't0_vars', 'Enlace de nombre.', 'core', '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z')"
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        self.assertEqual(
            run_script("render_card.py", ["render-topic", "t0_vars", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"]).returncode,
            0,
        )
        r_boss = run_script("render_card.py", ["render-boss", "boss-tier-0", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"])
        self.assertEqual(r_boss.returncode, 0, r_boss.stderr)
        self.assertEqual(json.loads(r_boss.stdout)["boss_id"], "boss-tier-0")

        r_gal = run_script("render_card.py", ["rebuild-gallery", "--sync-assets", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"])
        self.assertEqual(r_gal.returncode, 0, r_gal.stderr)
        gal = json.loads(r_gal.stdout)
        t0_bosses = [b for b in gal["bosses"] if b["tier"] == 0]
        self.assertEqual(len(t0_bosses), 1)
        self.assertEqual(t0_bosses[0]["id"], "boss-tier-0")
        t1_boss = next(b for b in gal["bosses"] if b["tier"] == 1)
        self.assertEqual(t1_boss["done"], 0)
        self.assertFalse(t1_boss["synthetic_ready"])

        # manifest.js syntax valid under node --check
        node_bin = shutil.which("node")
        if node_bin:
            proc_node = subprocess.run(
                [node_bin, "--check", str(self.repo / "student" / "cards" / "manifest.js")],
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_node.returncode, 0, proc_node.stderr)

        for fname in ("index.html", "map.html", "glossary.html"):
            txt = (self.repo / "student" / "cards" / fname).read_text(encoding="utf-8")
            self.assertEqual(hook_guard._validate_card_html(txt), [])

        # export-showcase standard & --standalone
        r_std = run_script("render_card.py", ["export-showcase", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"])
        self.assertEqual(r_std.returncode, 0, r_std.stderr)
        std_html = (self.repo / "student" / "showcase" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(hook_guard._validate_card_html(std_html), [])
        self.assertIn("../cards/assets/theme.css", std_html)
        self.assertIn("../cards/assets/cards.js", std_html)

        r_sa = run_script("render_card.py", ["export-showcase", "--standalone", "--db", str(self.db_path), "--repo-root", str(self.repo), "--json"])
        self.assertEqual(r_sa.returncode, 0, r_sa.stderr)
        sa_html = (self.repo / "student" / "showcase" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(hook_guard._validate_card_html(sa_html), [])
        self.assertNotIn("../cards/assets/theme.css", sa_html)
        self.assertNotIn("../cards/assets/cards.js", sa_html)
        self.assertIn("data:image/svg+xml;base64,", sa_html)
        self.assertIn("__AGY_CARDS_INITIALIZED__", sa_html)
        self.assertNotIn("{{", sa_html)
        self.assertEqual(db.get_sidecars(self.db_path), [])


if __name__ == "__main__":
    unittest.main()
