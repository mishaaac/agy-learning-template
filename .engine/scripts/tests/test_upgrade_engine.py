"""Isolated unit and CLI tests for `.engine/scripts/upgrade_engine.py` (ADR-032).

Covers `--source` and `--ref` from a temporary Git repository, `--dry-run` vs.
`--apply`, SHA-256 immutable protection of `.engine/state/engine.db`,
`.engine/ingested/`, `.engine/hidden_tests/`, `student/`, `.git/` (summarized),
and `.vscode/`, `/gallery --sync-assets` recommendation on `assets_changed`,
unsafe ref rejection, manual sanitized tar rejection of traversal/symlinks/FIFOs,
and post-apply SQLite state validation. Standard library only (Python 3.10+).
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import create_temp_db, run_script

import db
import upgrade_engine


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestUpgradeEngine(unittest.TestCase):
    """Comprehensive tests for safe SQLite-native engine upgrades."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.repo = self.tmp_dir / "repo"
        self.repo.mkdir()

        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test User")

        for rel_dir in (
            ".agents",
            ".engine/scripts",
            ".engine/templates/assets",
            ".engine/ingested",
            ".engine/hidden_tests",
            "student/vault",
            ".vscode",
        ):
            (self.repo / rel_dir).mkdir(parents=True, exist_ok=True)

        (self.repo / ".agents" / "rule.md").write_text("v1\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "scripts" / "helper.py").write_text("V = 1\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "templates" / "assets" / "logo.svg").write_text("<svg>1</svg>\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "ingested" / "raw.json").write_text('{"v":1}\n', encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "hidden_tests" / "test_sec.py").write_text("SEC = 1\n", encoding="utf-8", newline="\n")
        (self.repo / "student" / "vault" / "notes.md").write_text("my notes\n", encoding="utf-8", newline="\n")
        (self.repo / ".vscode" / "settings.json").write_text('{"a":1}\n', encoding="utf-8", newline="\n")
        self.db_path = create_temp_db(self.repo / ".engine" / "state", "engine.db")

        self._git("add", ".")
        self._git("commit", "-m", "v1 base")

        # Create v2 branch mutating allowed + protected directories
        self._git("checkout", "-b", "release-v2")
        (self.repo / ".agents" / "rule.md").write_text("v2\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "scripts" / "helper.py").write_text("V = 2\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "scripts" / "new_mod.py").write_text("NEW = True\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "templates" / "assets" / "logo.svg").write_text("<svg>2</svg>\n", encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "ingested" / "raw.json").write_text('{"v":999}\n', encoding="utf-8", newline="\n")
        (self.repo / ".engine" / "hidden_tests" / "test_sec.py").write_text("OVERWRITTEN\n", encoding="utf-8", newline="\n")
        (self.repo / "student" / "vault" / "notes.md").write_text("WIPED\n", encoding="utf-8", newline="\n")
        (self.repo / ".vscode" / "settings.json").write_text('{"a":999}\n', encoding="utf-8", newline="\n")
        self._git("add", ".")
        self._git("commit", "-m", "v2 release")

        # Return to main and customize student DB
        self._git("checkout", "main")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.set_profile(conn, {"initialized": True, "student_name": "Intact Student", "language": "Rust"})
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> None:
        proc = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")

    def test_ref_dry_run_and_apply_preserve_all_protected_assets_and_validate_db(self) -> None:
        protected_files = (
            self.db_path,
            self.repo / ".engine" / "ingested" / "raw.json",
            self.repo / ".engine" / "hidden_tests" / "test_sec.py",
            self.repo / "student" / "vault" / "notes.md",
            self.repo / ".vscode" / "settings.json",
        )
        before_hashes = {p: _sha256(p) for p in protected_files}

        # 1. Dry-run preview (default) does not write files
        r_dry = run_script(
            "upgrade_engine.py",
            ["--repo-root", str(self.repo), "--ref", "release-v2", "--dry-run", "--json"],
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        dry = json.loads(r_dry.stdout)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertIn(".engine/scripts/new_mod.py", dry["added"])
        self.assertIn(".engine/scripts/helper.py", dry["updated"])
        self.assertTrue(dry["assets_changed"])
        self.assertEqual(dry["recommended_followup"], "/gallery --sync-assets")
        self.assertEqual((self.repo / ".engine" / "scripts" / "helper.py").read_text(encoding="utf-8"), "V = 1\n")

        # 2. Apply updates allowed paths only, preserves all protected SHA-256 hashes, validates SQLite
        r_app = run_script(
            "upgrade_engine.py",
            ["--repo-root", str(self.repo), "--ref", "release-v2", "--apply", "--json"],
        )
        self.assertEqual(r_app.returncode, 0, r_app.stderr)
        app = json.loads(r_app.stdout)
        self.assertTrue(app["ok"])
        self.assertTrue(app["applied"])
        self.assertTrue(app["assets_changed"])
        self.assertEqual(app["recommended_followup"], "/gallery --sync-assets")
        self.assertTrue(app["state_validation"]["ok"])

        self.assertEqual((self.repo / ".agents" / "rule.md").read_text(encoding="utf-8"), "v2\n")
        self.assertEqual((self.repo / ".engine" / "scripts" / "helper.py").read_text(encoding="utf-8"), "V = 2\n")
        self.assertTrue((self.repo / ".engine" / "scripts" / "new_mod.py").is_file())
        for p, old_hash in before_hashes.items():
            self.assertEqual(_sha256(p), old_hash, f"Protected asset mutated: {p}")
        self.assertEqual(db.get_sidecars(self.db_path), [])

    def test_source_directory_summarizes_git_dir_and_skips_pycache(self) -> None:
        src_dir = self.tmp_dir / "source_tree"
        (src_dir / ".git" / "objects" / "ab").mkdir(parents=True)
        (src_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8", newline="\n")
        (src_dir / ".git" / "objects" / "ab" / "1234").write_bytes(b"obj")
        (src_dir / ".engine" / "scripts" / "__pycache__").mkdir(parents=True)
        (src_dir / ".engine" / "scripts" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"pyc")
        (src_dir / ".engine" / "scripts" / "from_src.py").write_text("OK = 1\n", encoding="utf-8", newline="\n")

        proc = run_script(
            "upgrade_engine.py",
            ["--repo-root", str(self.repo), "--source", str(src_dir), "--dry-run", "--json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn(".engine/scripts/from_src.py", data["added"])
        self.assertIn(".git/", data["skipped_protected"])
        self.assertFalse(any(p.startswith(".git/") and p != ".git/" for p in data["skipped_protected"]))
        self.assertFalse(any("__pycache__" in p or p.endswith(".pyc") for p in data["added"] + data["updated"]))

    def test_rejects_unsafe_git_refs_and_malicious_tar_members(self) -> None:
        for bad_ref in ("--upload-pack=evil", "-bad", "main..HEAD", "bad ref"):
            with self.assertRaises(ValueError):
                upgrade_engine.validate_git_ref(bad_ref)

        r_cli_bad = run_script(
            "upgrade_engine.py",
            ["--repo-root", str(self.repo), "--ref=--bad-ref", "--json"],
        )
        self.assertEqual(r_cli_bad.returncode, 1)

        # Malicious tar entries: traversal, absolute path, Windows drive, symlink, hardlink, FIFO
        cases = (
            ("../escape.txt", tarfile.REGTYPE, None),
            ("/etc/passwd", tarfile.REGTYPE, None),
            ("C:/Windows/evil.txt", tarfile.REGTYPE, None),
            ("sym.txt", tarfile.SYMTYPE, "/etc/passwd"),
            ("hard.txt", tarfile.LNKTYPE, "target.txt"),
            ("pipe.fifo", tarfile.FIFOTYPE, None),
        )
        for name, mtype, linkname in cases:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:") as tf:
                ti = tarfile.TarInfo(name=name)
                ti.type = mtype
                if linkname is not None:
                    ti.linkname = linkname
                    tf.addfile(ti)
                elif mtype == tarfile.REGTYPE:
                    payload = b"evil"
                    ti.size = len(payload)
                    tf.addfile(ti, io.BytesIO(payload))
                else:
                    tf.addfile(ti)
            buf.seek(0)
            with tarfile.open(fileobj=buf, mode="r:") as tf:
                with self.assertRaises(ValueError, msg=f"Tar member not rejected: {name}"):
                    upgrade_engine._extract_tar_sanitized(tf, self.tmp_dir / "extract_out")


if __name__ == "__main__":
    unittest.main()
