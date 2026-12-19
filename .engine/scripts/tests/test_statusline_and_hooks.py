"""Isolated unit and CLI tests for `statusline.py`, `hook_guard.py`, and `.agents/hooks.json`.

Verifies read-only statusline degradation, the 6-role ownership matrix (ADR-045),
sealed `.engine/hidden_tests/` enforcement, direct `engine.db` mutation guards,
shell allow-lists, >= 90% lesson/card/boss gates, cross-platform `transcriptPath`
correlation (ADR-022), `PostToolUse` validators, `PreInvocation` debounce, `Stop`
always allowing (ADR-037), and active hook configuration.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from _fixtures import (
    REPO_ROOT,
    SCRIPTS_DIR,
    build_sample_curriculum_payload,
    create_temp_db,
    run_script,
)

import db
import hook_guard
import progression_engine


class TestStatusline(unittest.TestCase):
    """Tests for read-only single-line status bar degradation and live signals."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_and_virgin_db_degrade_cleanly_without_creating_files(self) -> None:
        missing = self.tmp_dir / "absent.db"
        p_miss = run_script("statusline.py", ["--db", str(missing), "--json"])
        self.assertEqual(p_miss.returncode, 0, p_miss.stderr)
        d_miss = json.loads(p_miss.stdout)
        self.assertFalse(d_miss["configured"])
        self.assertEqual(d_miss["line"], "Unconfigured | eco | Topic: none | Next: /agy-learning")
        self.assertFalse(missing.exists())
        self.assertEqual(db.get_sidecars(missing), [])

        virgin = create_temp_db(self.tmp_dir, "virgin.db")
        p_vir = run_script("statusline.py", ["--db", str(virgin), "--json"])
        self.assertEqual(p_vir.returncode, 0, p_vir.stderr)
        d_vir = json.loads(p_vir.stdout)
        self.assertFalse(d_vir["configured"])
        self.assertEqual(d_vir["line"], "Unconfigured | eco | Topic: none | Next: /agy-learning")
        self.assertEqual(db.get_sidecars(virgin), [])

    def test_populated_db_renders_alerts_and_zero_sidecars(self) -> None:
        db_path = create_temp_db(self.tmp_dir, "active.db")
        with closing(db.connect(db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(
                conn,
                {
                    "initialized": True,
                    "student_name": "Ada",
                    "language": "Python",
                    "language_version": "3.12",
                    "quota_mode": "turbo",
                },
            )
            with db.transaction(conn):
                conn.execute(
                    """
                    INSERT INTO bestiary (
                        bug_id, topic_id, title, status, last_seen_at, next_attack_at,
                        created_at, updated_at
                    ) VALUES (
                        'BUG-SL-1', 't0_vars', 'Mutable default', 'active',
                        '2026-12-01T00:00:00Z', '2026-12-10T00:00:00Z',
                        '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
                    )
                    """
                )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        proc = run_script(
            "statusline.py",
            ["--db", str(db_path), "--now", "2026-12-19T12:00:00Z", "--json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["configured"])
        self.assertIn("Python 3.12 | turbo", data["line"])
        self.assertIn("Bug:1", data["alerts"])
        self.assertIn("Next: /warmup", data["line"])
        self.assertEqual(db.get_sidecars(db_path), [])


class TestHookGuard(unittest.TestCase):
    """Tests for 6-role matrix, path normalization, shell rules, gates, transcript, and Stop."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = create_temp_db(self.tmp_dir, "hook.db")
        with closing(db.connect(self.db_path, readonly=False)) as conn:
            db.upsert_curriculum(conn, build_sample_curriculum_payload())
            db.set_profile(conn, {"initialized": True, "student_name": "Alan", "language": "Rust"})
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_six_role_constants_and_hooks_json_enabled(self) -> None:
        expected_roles = {
            "curriculum-architect",
            "teacher",
            "practice-architect",
            "student-coach",
            "code-reviewer",
            "scope-auditor",
        }
        self.assertEqual(hook_guard.CANONICAL_ROLES, expected_roles)
        self.assertEqual(
            hook_guard.HIDDEN_TESTS_AUTHORIZED_ROLES,
            {"practice-architect", "code-reviewer", "scope-auditor"},
        )
        self.assertEqual(hook_guard.HIDDEN_TESTS_WRITE_AUTHORIZED_ROLES, {"practice-architect"})
        self.assertEqual(
            hook_guard.HIDDEN_TESTS_READ_DENIED_ROLES,
            {"curriculum-architect", "teacher", "student-coach"},
        )
        self.assertEqual(hook_guard.PRACTICE_WRITE_AUTHORIZED_ROLES, {"practice-architect"})

        hooks_json = json.loads((REPO_ROOT / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hooks_json), 5)
        for name, cfg in hooks_json.items():
            self.assertTrue(cfg["enabled"], f"Hook entry '{name}' must be enabled")
            self.assertIn("python -B ../.engine/scripts/hook_guard.py --event ", json.dumps(cfg))

    def test_strip_leading_dot_slash_preserves_dot_dirs_across_platforms(self) -> None:
        self.assertEqual(hook_guard._strip_leading_dot_slash("./.engine/state/engine.db"), ".engine/state/engine.db")
        self.assertEqual(hook_guard._normalize_rel_path(r"C:\fake\.engine\hidden_tests\t.py"), ".engine/hidden_tests/t.py")
        self.assertEqual(hook_guard._normalize_rel_path(r"..\.engine\state\engine.db"), ".engine/state/engine.db")
        self.assertEqual(hook_guard._normalize_rel_path(r"student\vault\pizarras\t0.md"), "student/vault/pizarras/t0.md")
        self.assertEqual(hook_guard._normalize_rel_path("./student/cards/bosses/tier-0.html"), "student/cards/bosses/tier-0.html")

    def test_hidden_tests_practice_writes_and_exclusive_dir_owners(self) -> None:
        # Sealed hidden_tests read: authorized roles allowed; denied roles & role=None blocked fail-closed
        for role in ("practice-architect", "code-reviewer", "scope-auditor"):
            self.assertEqual(
                hook_guard.handle_pre_tool_use(
                    {"agentRole": role, "toolName": "read_file", "toolInput": {"Path": ".engine/hidden_tests/test_a.py"}},
                    db_path=self.db_path,
                )["decision"],
                "allow",
            )
        for role in ("curriculum-architect", "teacher", "student-coach", None):
            pl: dict[str, object] = {"toolName": "read_file", "toolInput": {"Path": ".engine/hidden_tests/test_a.py"}}
            if role is not None:
                pl["agentRole"] = role
            self.assertEqual(hook_guard.handle_pre_tool_use(pl, db_path=self.db_path)["decision"], "deny")

        # hidden_tests write: only practice-architect
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "practice-architect", "toolName": "write_file", "toolInput": {"Path": ".engine/hidden_tests/test_a.py"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        for role in ("code-reviewer", "scope-auditor", "teacher", None):
            pl = {"toolName": "write_file", "toolInput": {"Path": ".engine/hidden_tests/test_a.py"}}
            if role is not None:
                pl["agentRole"] = role
            self.assertEqual(hook_guard.handle_pre_tool_use(pl, db_path=self.db_path)["decision"], "deny")

        # student/practices/: only practice-architect; README solution block rejected
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "practice-architect", "toolName": "write_file", "toolInput": {"Path": "student/practices/t0/main.py"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        for role in ("curriculum-architect", "teacher", "student-coach", "code-reviewer", "scope-auditor", None):
            pl = {"toolName": "edit_file", "toolInput": {"Path": "student/practices/t0/main.py"}}
            if role is not None:
                pl["agentRole"] = role
            self.assertEqual(hook_guard.handle_pre_tool_use(pl, db_path=self.db_path)["decision"], "deny")

        # EXCLUSIVE_DIR_OWNERS
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "teacher", "toolName": "write_file", "toolInput": {"Path": "student/vault/notes.md"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "student-coach", "toolName": "write_file", "toolInput": {"Path": "student/vault/notes.md"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "curriculum-architect", "toolName": "write_file", "toolInput": {"Path": "student/books/formatted/ch1.md"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "teacher", "toolName": "write_file", "toolInput": {"Path": "student/books/formatted/ch1.md"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )
        # student/cards/data/*.card_data.json allowed for role=None, denied for subagents
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "write_file", "toolInput": {"Path": "student/cards/data/t0_vars.card_data.json"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "teacher", "toolName": "write_file", "toolInput": {"Path": "student/cards/data/t0_vars.card_data.json"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )
        # .engine/state/ and student/showcase/ blocked for direct writes
        for blocked in (".engine/state/engine.db", ".engine/state/engine.db-wal", ".engine/state/engine.db-shm", "student/showcase/index.html"):
            self.assertEqual(
                hook_guard.handle_pre_tool_use(
                    {"toolName": "write_file", "toolInput": {"Path": blocked}},
                    db_path=self.db_path,
                )["decision"],
                "deny",
            )

    def test_run_command_guards_and_allowlists(self) -> None:
        # Allowed commands
        for ok_cmd in (
            'ctx7 docs /rust-lang/book "ownership"',
            'npx ctx7 docs /python/cpython "pathlib"',
            "uv run --no-project python -B ../.engine/scripts/fsrs_engine.py due --json",
            "uv run --no-project python -B .engine/scripts/engine_cli.py doctor --json",
            'git add student/practices/t0_vars/main.py && git commit -m "wip(t0): progress"',
        ):
            res = hook_guard.handle_pre_tool_use(
                {"toolName": "run_command", "toolInput": {"CommandLine": ok_cmd}},
                db_path=self.db_path,
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for: {ok_cmd}")

        # Denied commands
        for bad_cmd in (
            'sqlite3 .engine/state/engine.db "DELETE FROM meta"',
            "Remove-Item .engine/state/engine.db",
            "echo corrupt > .engine/state/engine.db",
            'uv run --no-project python -Bc "import sqlite3; sqlite3.connect(\'.engine/state/engine.db\').execute(\'DELETE FROM meta\')"',
            "rm -rf student/",
            "Remove-Item student/practices -Recurse -Force",
            "git push --force origin main",
            "git clean -fd",
            "git add .",
            "git add .agents/hooks.json",
            "Get-Content .engine/hidden_tests/test_t0.py",
        ):
            res = hook_guard.handle_pre_tool_use(
                {"toolName": "run_command", "toolInput": {"CommandLine": bad_cmd}},
                db_path=self.db_path,
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for: {bad_cmd}")

        # BypassSandbox: true blocked
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "run_command", "toolInput": {"CommandLine": "echo ok", "BypassSandbox": True}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )

    def test_mastery_gates_pizarras_cards_and_bosses(self) -> None:
        # t0_vars unlocked (no prereqs) -> allowed for teacher; t0_funcs needs t0_vars >= 90% -> denied
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "teacher", "toolName": "write_file", "toolInput": {"Path": "student/vault/pizarras/t0_vars.md"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "teacher", "toolName": "write_file", "toolInput": {"Path": "student/vault/pizarras/t0_funcs.md"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "write_file", "toolInput": {"Path": "student/cards/cards/t0_vars.html"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "write_file", "toolInput": {"Path": "student/cards/bosses/tier-0.html"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )

        # Pass t0_vars >= 90% -> unlocks t0_funcs pizarra and t0_vars card; tier-0 boss still blocked
        progression_engine.check_gate(
            self.db_path, mode="day0", topic_id="t0_vars", score=95.0, now="2026-12-01T10:00:00Z", apply=True
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"agentRole": "teacher", "toolName": "write_file", "toolInput": {"Path": "student/vault/pizarras/t0_funcs.md"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "write_file", "toolInput": {"Path": "student/cards/cards/t0_vars.html"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "write_file", "toolInput": {"Path": "student/cards/bosses/tier-0.html"}},
                db_path=self.db_path,
            )["decision"],
            "deny",
        )

        # Pass t0_funcs + boss gate -> bosses/tier-0.html allowed
        progression_engine.check_gate(
            self.db_path, mode="day0", topic_id="t0_funcs", score=92.0, now="2026-12-01T11:00:00Z", apply=True
        )
        progression_engine.check_gate(
            self.db_path, mode="boss", tier=0, now="2026-12-01T12:00:00Z", apply=True
        )
        self.assertEqual(
            hook_guard.handle_pre_tool_use(
                {"toolName": "write_file", "toolInput": {"Path": "student/cards/bosses/tier-0.html"}},
                db_path=self.db_path,
            )["decision"],
            "allow",
        )

    def test_transcript_correlation_windows_and_posix_paths(self) -> None:
        brain = self.tmp_dir / "brain"
        parent_log = brain / "parent-01" / ".system_generated" / "logs" / "transcript.jsonl"
        sub_rev = brain / "sub-rev" / ".system_generated" / "logs" / "transcript.jsonl"
        sub_tea = brain / "sub-tea" / ".system_generated" / "logs" / "transcript.jsonl"
        user_log = brain / "user-main" / ".system_generated" / "logs" / "transcript.jsonl"
        for p in (parent_log, sub_rev, sub_tea, user_log):
            p.parent.mkdir(parents=True, exist_ok=True)

        parent_entries = [
            {
                "tool": "invoke_subagent",
                "toolCallId": "c1",
                "arguments": {"TypeName": '"teacher"', "Prompt": '"Teach ownership rules"'},
            },
            {
                "tool": "invoke_subagent",
                "toolCallId": "c2",
                "arguments": {"TypeName": '"code-reviewer"', "Prompt": '"Review submission against hidden tests"'},
            },
            {"toolCallId": "c1", "result": {"conversationId": "sub-tea"}},
            {"toolCallId": "c2", "result": {"conversationId": "sub-rev"}},
        ]
        parent_log.write_text("\n".join(json.dumps(e) for e in parent_entries) + "\n", encoding="utf-8", newline="\n")
        sub_tea.write_text(
            json.dumps({"source": "SYSTEM", "content": "[sender=parent-01] Teach ownership rules"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        sub_rev.write_text(
            json.dumps({"source": "SYSTEM", "content": "[sender=parent-01] Review submission against hidden tests"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        user_log.write_text(
            json.dumps({"source": "USER_EXPLICIT", "content": "Hi"}) + "\n"
            + json.dumps({"source": "SYSTEM", "content": "[sender=parent-01] ignored"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # Windows native path & POSIX forward-slash path
        self.assertEqual(hook_guard.extract_agent_role({"transcriptPath": str(sub_rev)}), "code-reviewer")
        self.assertEqual(hook_guard.extract_agent_role({"transcriptPath": sub_tea.as_posix()}), "teacher")
        self.assertIsNone(hook_guard.extract_agent_role({"transcriptPath": str(user_log)}))

    def test_post_tool_use_pre_invocation_debounce_and_stop_always_allow(self) -> None:
        # PostToolUse validators
        valid_md = "---\ntitle: Variables\ntopic_id: t0_vars\ntier: 0\nstatus: ready\n---\n\n# Pizarra\n"
        self.assertEqual(hook_guard._validate_vault_frontmatter(valid_md), [])
        self.assertGreater(len(hook_guard._validate_vault_frontmatter("# No FM\n")), 0)

        valid_html = (
            "<!DOCTYPE html><html><head><style>"
            "body{background:#1e1e2e;color:#cdd6f4;border-color:#fab387;}@media print{body{background:#fff;}}"
            "</style></head><body>"
            '<a href="file:///C:/Dev/student/vault/pizarras/t0_vars.md">ok</a></body></html>'
        )
        self.assertEqual(hook_guard._validate_card_html(valid_html), [])
        self.assertGreaterEqual(
            len(hook_guard._validate_card_html('<html><body>{{BAD}}<a href="file://C:\\bad">x</a></body></html>')),
            4,
        )

        # PreInvocation SHA-256 debounce
        cache_dir = self.tmp_dir / "preinv"
        first = hook_guard.handle_pre_invocation({"conversationId": "s-1"}, db_path=self.db_path, cache_dir=cache_dir)
        second = hook_guard.handle_pre_invocation({"conversationId": "s-1"}, db_path=self.db_path, cache_dir=cache_dir)
        self.assertIn("injectSteps", first)
        self.assertEqual(second, {})

        # Stop always returns {"decision": "allow"} (CLI + API)
        self.assertEqual(hook_guard.handle_stop({"reason": "aborted"}), {"decision": "allow"})
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "hook_guard.py"), "--event", "Stop", "--db", str(self.db_path)],
            input="{malformed",
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})
        self.assertEqual(db.get_sidecars(self.db_path), [])


if __name__ == "__main__":
    unittest.main()
