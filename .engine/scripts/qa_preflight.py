"""Deterministic QA preflight validator for practice missions (ADR-039).

Validates single missions (`--mission`) or batches (`--batch`) against:
- REQ-11: anti-spoiler checks in `README.md`
- REQ-13: bilingual standard (Spanish README prose; English code & tests)
- REQ-22: multi-language `forbidden_concepts` ceiling from SQLite (`readonly=True`)
- Sandboxed execution of visible tests, `.engine/hidden_tests/` (with `hidden_`
  prefix on filename collision), and syntax/linter checks inside `tempfile.mkdtemp`
  with guaranteed `try...finally` cleanup via `shutil.rmtree`.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import py_compile
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import progression_engine  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

VALID_QA_MODES: tuple[str, ...] = ("solution", "starter")
_STRUCTURAL_ERROR_TYPES: frozenset[str] = frozenset(
    {
        "SyntaxError",
        "IndentationError",
        "TabError",
        "ImportError",
        "ModuleNotFoundError",
        "NameError",
    }
)
_EXPECTED_STUB_ERROR_RE = re.compile(
    r"""(?i)\bNotImplementedError\b|\bAssertionError\b|panic\(\s*["']todo["']\s*\)|todo!\(\)|unimplemented!\(\)|\bTODO\b"""
)
_STARTER_NOT_IMPL_LINE_RE = re.compile(
    r"(?m)^\s*raise\s+NotImplementedError\b[^\n]*$"
)
_UNITTEST_RAN_RE = re.compile(r"(?m)^Ran\s+(\d+)\s+tests?\s+in\b")
_STARTER_JSON_MARKER = "__AGY_STARTER_JSON__"
_STARTER_UNITTEST_RUNNER = (
    "import io, json, re, sys, unittest\n"
    "sandbox = sys.argv[1]\n"
    "sys.path.insert(0, sandbox)\n"
    "loader = unittest.TestLoader()\n"
    "suite = loader.discover(start_dir=sandbox, pattern='*test*.py')\n"
    "buf = io.StringIO()\n"
    "runner = unittest.TextTestRunner(stream=buf, verbosity=2)\n"
    "res = runner.run(suite)\n"
    "def _extract(tb):\n"
    "    lines = [ln.strip() for ln in tb.strip().splitlines() if ln.strip()]\n"
    "    last = lines[-1] if lines else ''\n"
    "    m = re.match(r'^([A-Za-z_][A-Za-z0-9_.]*)(?::\\s*(.*))?$', last)\n"
    "    if m:\n"
    "        return m.group(1).split('.')[-1], (m.group(2) or '')\n"
    "    return 'UnknownError', last\n"
    "failures = []\n"
    "for t, tb in res.failures:\n"
    "    et, em = _extract(tb)\n"
    "    failures.append({'test': str(t), 'exc_type': et, 'message': em[:240]})\n"
    "errors = []\n"
    "for t, tb in res.errors:\n"
    "    et, em = _extract(tb)\n"
    "    t_str = str(t)\n"
    "    errors.append({\n"
    "        'test': t_str,\n"
    "        'exc_type': et,\n"
    "        'message': em[:240],\n"
    "        'is_loader_error': ('_FailedTest' in t_str or 'ModuleImportFailure' in t_str),\n"
    "    })\n"
    "payload = {\n"
    "    'tests_run': res.testsRun,\n"
    "    'was_successful': res.wasSuccessful(),\n"
    "    'failures': failures,\n"
    "    'errors': errors,\n"
    "    'skipped': len(res.skipped),\n"
    "    'output_tail': buf.getvalue()[-1500:],\n"
    "}\n"
    "print('__AGY_STARTER_JSON__' + json.dumps(payload, ensure_ascii=False))\n"
    "sys.exit(0 if res.wasSuccessful() else 1)\n"
)

CODE_EXTENSIONS: frozenset[str] = frozenset(
    {".py", ".rs", ".go", ".js", ".ts", ".java", ".c", ".cpp", ".h", ".hpp", ".cs", ".rb"}
)

_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_SPOILER_HEADING_RE = re.compile(
    r"(?im)^#{1,4}\s*(?:solution|soluci[oó]n(?:\s+completa)?|answer\s+key|clave\s+de\s+soluci[oó]n|c[oó]digo\s+resuelto)\b"
)
_SPOILER_MARKER_RE = re.compile(r"(?i)\b(?:spoiler\s*:|respuesta\s+completa\s*:|complete\s+solution\s*:)")
_SOLUTION_FUNC_RE = re.compile(
    r"(?m)^\s*(?:def\s+\w+\s*\(|fn\s+\w+\s*\(|func\s+\w+\s*\(|class\s+\w+|public\s+static\s+)"
)
_SOLUTION_RETURN_RE = re.compile(r"\b(?:return\s+\S+|println!\s*\(|console\.log\s*\()")
_STUB_MARKERS_RE = re.compile(r"\b(?:TODO|FIXME|pass|unimplemented!|todo!|NotImplementedError)\b|\.\.\.")

_SPANISH_ACCENT_RE = re.compile(r"[áéíóúüñÁÉÍÓÚÜÑ¿¡]")
_SPANISH_WORDS: frozenset[str] = frozenset(
    {
        "el", "la", "los", "las", "de", "del", "que", "en", "para", "con",
        "una", "uno", "como", "debe", "debes", "implementa", "crea", "objetivo",
        "requisitos", "pruebas", "entrada", "salida", "sin", "por", "son",
        "esta", "este", "funcion", "mision", "practica", "ejercicio", "retorna",
    }
)
_ENGLISH_WORDS: frozenset[str] = frozenset(
    {
        "the", "and", "with", "from", "should", "must", "implement", "write",
        "function", "returns", "requirements", "input", "output", "given",
        "create", "ensure", "this", "that", "your", "must", "tests", "using",
    }
)
_SPANISH_CODE_IDENT_RE = re.compile(
    r"\b(?:funcion|calcular|devolver|retornar|prueba|solucion|verificar|imprimir|usuario|resultado|entrada|salida|ejercicio|mision)\b",
    re.IGNORECASE,
)

# Multi-language REQ-22 forbidden-concept pattern catalog: (concept_keywords, regex)
FORBIDDEN_CATALOG: tuple[tuple[tuple[str, ...], re.Pattern[str]], ...] = (
    (
        ("async", "await", "asyncio", "future", "futures", "coroutine"),
        re.compile(r"\b(?:async\s+(?:def|fn|function)|await\b|asyncio\b|tokio\b)|\.await\b"),
    ),
    (
        ("thread", "threading", "concurrency", "channel", "channels", "goroutine", "mutex"),
        re.compile(r"\b(?:threading\b|multiprocessing\b|std::thread|mpsc::|Mutex\b|Arc<|chan\s+)"),
    ),
    (
        ("generator", "generators", "yield"),
        re.compile(r"\byield\b"),
    ),
    (
        ("decorator", "decorators"),
        re.compile(r"(?m)^\s*@[A-Za-z_]\w*"),
    ),
    (
        ("lambda", "lambdas", "closure", "closures"),
        re.compile(r"\blambda\b|=>|\|[A-Za-z0-9_,\s]+\|\s*\{"),
    ),
    (
        ("comprehension", "comprehensions", "list-comprehension"),
        re.compile(r"\[[^\]]+\s+for\s+\w+\s+in\s+[^\]]+\]"),
    ),
    (
        ("class", "classes", "oop", "inheritance"),
        re.compile(r"(?m)^\s*class\s+[A-Za-z_]\w*(?!\s*\(\s*(?:unittest\.)?TestCase\b)"),
    ),
    (
        ("exception", "exceptions", "try-except", "error-handling"),
        re.compile(r"(?m)^\s*(?:try\s*:|except\b|raise\b|throw\b|catch\s*\()"),
    ),
    (
        ("trait", "traits", "generic", "generics"),
        re.compile(r"\b(?:trait\s+\w+|impl\s*<|TypeVar\b|Generic\[)"),
    ),
    (
        ("ownership", "borrowing", "lifetime", "lifetimes", "smart-pointer"),
        re.compile(r"&mut\b|'[a-z]+\b|\bRc<|\bRefCell<|\bBox<"),
    ),
    (
        ("unsafe", "ffi", "pointer", "pointers"),
        re.compile(r"\b(?:unsafe\b|ctypes\b|extern\s+\"C\")"),
    ),
    (
        ("macro", "macros"),
        re.compile(r"\bmacro_rules!\b|#define\b"),
    ),
    (
        ("regex", "regexp", "regular-expression"),
        re.compile(r"\b(?:import\s+re\b|from\s+re\s+import\b|RegExp\b|regex::Regex\b)"),
    ),
    (
        ("iterator", "iterators", "itertools"),
        re.compile(r"\b(?:__iter__|__next__|itertools\b|IntoIterator\b)"),
    ),
)


def _handle_remove_readonly(func: Any, path: str, exc_info: Any) -> None:
    """Windows-safe rmtree error handler clearing read-only attributes."""
    _ = exc_info
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _load_forbidden_terms_and_linter(
    db_path: Path,
    topic_slug: str | None,
) -> tuple[list[dict[str, str]], str | None]:
    """Read forbidden concepts and optional linter config strictly in `readonly=True` mode."""
    if not db_path.is_file():
        return [], None

    terms: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    linter_cmd: str | None = None

    with closing(db.connect(db_path, readonly=True)) as conn:
        prof = conn.execute("SELECT environment_json FROM profile WHERE id = 1").fetchone()
        if prof is not None:
            env_cfg = _parse_json_safe(prof["environment_json"], {})
            if isinstance(env_cfg, dict) and isinstance(env_cfg.get("linter"), str):
                linter_cmd = env_cfg["linter"].strip() or None

        meta = conn.execute("SELECT forbidden_concepts_json FROM meta WHERE id = 1").fetchone()
        forbidden_ids: list[str] = []
        if meta is not None:
            raw_forb = _parse_json_safe(meta["forbidden_concepts_json"], [])
            if isinstance(raw_forb, list):
                forbidden_ids.extend(str(x) for x in raw_forb if isinstance(x, str))

        if not forbidden_ids:
            scope = progression_engine._compute_scope_from_conn(conn)
            forbidden_ids.extend(scope["forbidden_concepts"])

        # If a specific topic is given, include concepts of strictly higher-tier or quarantined topics.
        if topic_slug:
            target = conn.execute(
                """
                SELECT t.id, t.tier, t.order_index
                FROM syllabus_topics AS t
                LEFT JOIN concepts AS c ON c.id = t.concept_id
                WHERE lower(t.id) = lower(?) OR lower(c.slug) = lower(?)
                LIMIT 1
                """,
                (topic_slug, topic_slug),
            ).fetchone()
            if target is not None:
                higher_rows = conn.execute(
                    """
                    SELECT id, concept_id
                    FROM syllabus_topics
                    WHERE is_quarantined = 1
                       OR tier > ?
                       OR (tier = ? AND order_index > ? AND status = 'locked')
                    """,
                    (int(target["tier"]), int(target["tier"]), int(target["order_index"])),
                ).fetchall()
                for row in higher_rows:
                    cid = str(row["concept_id"]) if row["concept_id"] else str(row["id"])
                    forbidden_ids.append(cid)

        concept_rows = conn.execute("SELECT id, slug, title FROM concepts").fetchall()
        concepts_by_id = {str(r["id"]): dict(r) for r in concept_rows}
        topic_rows = conn.execute("SELECT id, title FROM syllabus_topics").fetchall()
        topics_by_id = {str(r["id"]): dict(r) for r in topic_rows}

        for fid in forbidden_ids:
            if fid in seen_ids:
                continue
            seen_ids.add(fid)
            c = concepts_by_id.get(fid)
            t = topics_by_id.get(fid)
            terms.append(
                {
                    "id": fid,
                    "slug": str(c["slug"]) if c else fid,
                    "title": str(c["title"]) if c else (str(t["title"]) if t else fid),
                }
            )

    return terms, linter_cmd


def _check_readme_req11_req13(readme_path: Path) -> list[dict[str, str]]:
    """Audit mission `README.md` for REQ-11 anti-spoiler and REQ-13 Spanish prose."""
    issues: list[dict[str, str]] = []
    if not readme_path.is_file():
        issues.append(
            {
                "rule": "REQ-11",
                "file": readme_path.name,
                "message": "Mission directory is missing README.md.",
            }
        )
        return issues

    text = readme_path.read_text(encoding="utf-8", errors="replace")

    if _SPOILER_HEADING_RE.search(text) or _SPOILER_MARKER_RE.search(text):
        issues.append(
            {
                "rule": "REQ-11",
                "file": readme_path.name,
                "message": "README.md contains explicit spoiler/solution heading or marker.",
            }
        )

    for block in _FENCED_BLOCK_RE.findall(text):
        if (
            _SOLUTION_FUNC_RE.search(block)
            and _SOLUTION_RETURN_RE.search(block)
            and not _STUB_MARKERS_RE.search(block)
        ):
            issues.append(
                {
                    "rule": "REQ-11",
                    "file": readme_path.name,
                    "message": "README.md includes a complete executable solution code block.",
                }
            )
            break

    # REQ-13: README prose (outside code blocks & inline code) must be in Spanish.
    prose = _FENCED_BLOCK_RE.sub(" ", text)
    prose = _INLINE_CODE_RE.sub(" ", prose)
    words = [w.lower() for w in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", prose)]
    if len(words) >= 6:
        has_accents = bool(_SPANISH_ACCENT_RE.search(prose))
        sp_hits = sum(1 for w in words if w in _SPANISH_WORDS) + (2 if has_accents else 0)
        en_hits = sum(1 for w in words if w in _ENGLISH_WORDS)
        if (en_hits >= 3 and sp_hits == 0) or (en_hits >= (sp_hits * 2 + 2)):
            issues.append(
                {
                    "rule": "REQ-13",
                    "file": readme_path.name,
                    "message": (
                        f"README.md prose appears to be in English rather than Spanish "
                        f"(en_markers={en_hits}, es_markers={sp_hits})."
                    ),
                }
            )

    return issues


def _check_code_req13_english(file_path: Path, text: str) -> list[dict[str, str]]:
    """Audit source/test files for REQ-13 English code, identifiers, and comments."""
    issues: list[dict[str, str]] = []
    if _SPANISH_ACCENT_RE.search(text):
        issues.append(
            {
                "rule": "REQ-13",
                "file": file_path.name,
                "message": "Non-English Spanish accented characters detected in code/tests.",
            }
        )
    elif _SPANISH_CODE_IDENT_RE.search(text):
        match = _SPANISH_CODE_IDENT_RE.search(text)
        token = match.group(0) if match else ""
        issues.append(
            {
                "rule": "REQ-13",
                "file": file_path.name,
                "message": f"Spanish identifier/comment keyword '{token}' detected in code/tests.",
            }
        )
    return issues


def _keyword_matches_concept(kw: str, tokens: set[str], combined: str) -> bool:
    if "-" in kw:
        return kw in combined or kw.replace("-", " ") in combined
    return kw in tokens


def _check_code_req22_forbidden(
    file_path: Path,
    text: str,
    forbidden_terms: list[dict[str, str]],
    *,
    allow_not_implemented_stub: bool = False,
) -> list[dict[str, str]]:
    """Scan code/test file against active REQ-22 `forbidden_concepts` catalog."""
    issues: list[dict[str, str]] = []
    matched_rules: set[str] = set()

    for term in forbidden_terms:
        combined = f"{term['id']} {term['slug']} {term['title']}".lower()
        tokens = set(re.findall(r"[a-z0-9]+", combined))
        for keywords, pattern in FORBIDDEN_CATALOG:
            if any(_keyword_matches_concept(kw, tokens, combined) for kw in keywords):
                rule_key = f"{term['id']}:{keywords[0]}"
                if rule_key in matched_rules:
                    continue
                scan_text = text
                if allow_not_implemented_stub and keywords[0] == "exception":
                    scan_text = _STARTER_NOT_IMPL_LINE_RE.sub("", text)
                hit = pattern.search(scan_text)
                if hit:
                    matched_rules.add(rule_key)
                    issues.append(
                        {
                            "rule": "REQ-22",
                            "file": file_path.name,
                            "concept": term["id"],
                            "message": (
                                f"Forbidden concept '{term['id']}' ({term['title']}) detected "
                                f"via syntax '{hit.group(0).strip()}'."
                            ),
                        }
                    )

    return issues


def _discover_hidden_test_files(
    repo_root: Path,
    mission_dir: Path,
    topic_slug: str | None,
) -> list[Path]:
    """Locate matching `.engine/hidden_tests/` files for a mission/topic."""
    hidden_root = repo_root / ".engine" / "hidden_tests"
    if not hidden_root.is_dir():
        return []

    candidate_names: list[str] = [mission_dir.name]
    if topic_slug:
        candidate_names.extend(
            [
                topic_slug,
                topic_slug.replace("-", "_"),
                topic_slug.replace("_", "-"),
            ]
        )

    found: list[Path] = []
    seen: set[Path] = set()

    for name in candidate_names:
        sub = hidden_root / name
        if sub.is_dir():
            for item in sorted(sub.rglob("*")):
                if item.is_file() and "__pycache__" not in item.parts and item not in seen:
                    seen.add(item)
                    found.append(item)
        for ext in CODE_EXTENSIONS:
            for pattern in (f"{name}{ext}", f"test_{name}{ext}"):
                direct = hidden_root / pattern
                if direct.is_file() and direct not in seen:
                    seen.add(direct)
                    found.append(direct)

    return found


def _classify_starter_error(error_entry: dict[str, Any]) -> bool:
    """Return True if an error entry is a structural/unexpected error in starter mode."""
    if error_entry.get("is_loader_error"):
        return True
    exc_type = str(error_entry.get("exc_type") or "")
    message = str(error_entry.get("message") or "")
    if exc_type in _STRUCTURAL_ERROR_TYPES:
        return True
    if exc_type == "AttributeError" and "module " in message and "has no attribute" in message:
        return True
    if exc_type == "NotImplementedError":
        return False
    if _EXPECTED_STUB_ERROR_RE.search(f"{exc_type}: {message}"):
        return False
    if exc_type == "TypeError" and "NoneType" in message:
        return False
    return True


def _run_sandbox_execution(
    mission_dir: Path,
    hidden_files: list[Path],
    linter_cmd: str | None,
    *,
    mode: str = "solution",
) -> dict[str, Any]:
    """Execute visible + hidden tests and syntax/linter checks inside `tempfile.mkdtemp`."""
    sandbox_str = tempfile.mkdtemp(prefix="agy-qa-")
    sandbox = Path(sandbox_str)
    renamed_collisions: list[dict[str, str]] = []
    syntax_errors: list[str] = []
    unexpected_errors: list[str] = []
    test_ran = False
    test_returncode: int | None = None
    test_output = ""
    linter_status = "skipped"
    tests_discovered = 0
    tests_fail_as_expected: bool | None = None if mode == "solution" else False
    timed_out = False

    try:
        visible_files: list[Path] = []
        for src in sorted(mission_dir.rglob("*")):
            if src.is_dir() or "__pycache__" in src.parts:
                continue
            rel = src.relative_to(mission_dir)
            dst = sandbox / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            visible_files.append(dst)

        hidden_copied: list[Path] = []
        for h_src in hidden_files:
            dst = sandbox / h_src.name
            if dst.exists():
                new_name = f"hidden_{h_src.name}"
                idx = 1
                while (sandbox / new_name).exists():
                    new_name = f"hidden_{idx}_{h_src.name}"
                    idx += 1
                renamed_collisions.append({"original": h_src.name, "renamed": new_name})
                dst = sandbox / new_name
            shutil.copy2(h_src, dst)
            hidden_copied.append(dst)

        # Python syntax / AST / compile check inside sandbox
        py_files = [p for p in sorted(sandbox.rglob("*.py")) if "_pyc" not in p.parts]
        pyc_dir = sandbox / "_pyc"
        pyc_dir.mkdir(exist_ok=True)
        for py_file in py_files:
            try:
                src_text = py_file.read_text(encoding="utf-8")
                ast.parse(src_text, filename=str(py_file), feature_version=(3, 10))
                py_compile.compile(
                    str(py_file),
                    cfile=str(pyc_dir / f"{py_file.stem}.pyc"),
                    doraise=True,
                )
            except (SyntaxError, py_compile.PyCompileError, OSError) as exc:
                err_msg = f"{py_file.name}: {exc}"
                syntax_errors.append(err_msg)
                unexpected_errors.append(f"Compile/Syntax error: {err_msg}")

        # Optional external linter if explicitly configured and present in PATH
        if linter_cmd:
            linter_bin = shutil.which(linter_cmd.split()[0])
            if linter_bin:
                try:
                    l_proc = subprocess.run(
                        [linter_bin, *linter_cmd.split()[1:], str(sandbox)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=20,
                        check=False,
                    )
                    linter_status = "pass" if l_proc.returncode == 0 else "fail"
                except subprocess.TimeoutExpired:
                    linter_status = "fail"
                    unexpected_errors.append("External linter timed out in sandbox.")
            else:
                linter_status = "unavailable"
        else:
            linter_status = "pass" if not syntax_errors else "fail"

        if mode == "starter" and linter_status == "fail" and not syntax_errors:
            unexpected_errors.append("Configured linter reported fatal error(s) in starter.")

        # Execute Python unittest suite if test files exist and syntax is valid
        py_test_files = [p for p in py_files if "test" in p.stem.lower()]
        if mode == "starter" and not py_test_files and not syntax_errors:
            unexpected_errors.append(
                "No test files were discovered in mission or hidden_tests for starter validation."
            )
        elif py_test_files and not syntax_errors:
            test_ran = True
            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            try:
                if mode == "starter":
                    proc = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            _STARTER_UNITTEST_RUNNER,
                            str(sandbox),
                        ],
                        cwd=str(sandbox),
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        check=False,
                    )
                    test_returncode = proc.returncode
                    parsed_payload: dict[str, Any] | None = None
                    for line in reversed(proc.stdout.splitlines()):
                        if line.startswith(_STARTER_JSON_MARKER):
                            raw_json = line[len(_STARTER_JSON_MARKER) :]
                            parsed_payload = _parse_json_safe(raw_json, None)
                            break

                    if not isinstance(parsed_payload, dict):
                        combined = (proc.stdout + "\n" + proc.stderr).strip()
                        test_output = combined[-1500:]
                        unexpected_errors.append(
                            f"Starter test runner crashed unexpectedly (returncode={proc.returncode})."
                        )
                    else:
                        tests_discovered = int(parsed_payload.get("tests_run", 0))
                        test_output = str(parsed_payload.get("output_tail", ""))
                        failures = parsed_payload.get("failures", [])
                        errors = parsed_payload.get("errors", [])
                        was_successful = bool(parsed_payload.get("was_successful", False))

                        for err_item in errors:
                            if isinstance(err_item, dict) and _classify_starter_error(err_item):
                                unexpected_errors.append(
                                    f"{err_item.get('test')}: {err_item.get('exc_type')}: "
                                    f"{err_item.get('message')}"
                                )

                        if tests_discovered == 0:
                            unexpected_errors.append(
                                "Test discovery ran 0 tests in starter mode."
                            )

                        if not unexpected_errors and tests_discovered > 0:
                            has_expected_fail = (len(failures) > 0) or (len(errors) > 0)
                            if was_successful or not has_expected_fail:
                                tests_fail_as_expected = False
                            else:
                                tests_fail_as_expected = True
                else:
                    proc = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "unittest",
                            "discover",
                            "-s",
                            str(sandbox),
                            "-p",
                            "*test*.py",
                            "-v",
                        ],
                        cwd=str(sandbox),
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        check=False,
                    )
                    test_returncode = proc.returncode
                    combined = (proc.stdout + "\n" + proc.stderr).strip()
                    test_output = combined[-1500:]
                    ran_match = _UNITTEST_RAN_RE.search(combined)
                    if ran_match:
                        tests_discovered = int(ran_match.group(1))
            except subprocess.TimeoutExpired:
                timed_out = True
                test_returncode = -1
                test_output = "Test execution timed out after 30s."
                unexpected_errors.append("Test execution timed out after 30s in sandbox.")
    finally:
        shutil.rmtree(sandbox, onerror=_handle_remove_readonly)

    sandbox_cleaned = not sandbox.exists()
    starter_compile_ok = (len(syntax_errors) == 0) and (linter_status != "fail")
    tests_passed = (not syntax_errors) and (not timed_out) and (not test_ran or test_returncode == 0)
    return {
        "mode": mode,
        "visible_files_count": len(visible_files),
        "hidden_files_count": len(hidden_files),
        "renamed_collisions": renamed_collisions,
        "syntax_errors": syntax_errors,
        "linter_status": linter_status,
        "starter_compile_ok": starter_compile_ok,
        "test_ran": test_ran,
        "tests_discovered": tests_discovered,
        "test_returncode": test_returncode,
        "tests_passed": tests_passed,
        "tests_fail_as_expected": tests_fail_as_expected,
        "unexpected_errors": unexpected_errors,
        "timed_out": timed_out,
        "test_output_tail": test_output,
        "sandbox_cleaned": sandbox_cleaned,
    }


def audit_mission(
    mission_dir: Path,
    *,
    db_path: Path,
    repo_root: Path,
    topic_slug: str | None = None,
    forbidden_terms: list[dict[str, str]] | None = None,
    linter_cmd: str | None = None,
    mode: str = "solution",
) -> dict[str, Any]:
    """Run static REQ-11/REQ-13/REQ-22 checks and sandboxed tests on one mission."""
    if mode not in VALID_QA_MODES:
        raise ValueError(f"Invalid QA mode {mode!r}; expected one of {VALID_QA_MODES}.")
    if not mission_dir.is_dir():
        raise FileNotFoundError(f"Mission directory not found: {mission_dir}")

    if forbidden_terms is None:
        forbidden_terms, linter_cmd = _load_forbidden_terms_and_linter(db_path, topic_slug)

    issues: list[dict[str, str]] = []
    issues.extend(_check_readme_req11_req13(mission_dir / "README.md"))

    hidden_files = _discover_hidden_test_files(repo_root, mission_dir, topic_slug)

    files_to_audit: list[tuple[str, Path]] = []
    for fpath in sorted(mission_dir.rglob("*")):
        if fpath.is_file() and "__pycache__" not in fpath.parts and fpath.suffix.lower() in CODE_EXTENSIONS:
            files_to_audit.append(("visible", fpath))
    for hpath in hidden_files:
        if hpath.suffix.lower() in CODE_EXTENSIONS:
            files_to_audit.append(("hidden", hpath))

    for scope_tag, code_file in files_to_audit:
        text = code_file.read_text(encoding="utf-8", errors="replace")
        for issue in _check_code_req13_english(code_file, text):
            issues.append({**issue, "origin": scope_tag})
        allow_stub_raise = (
            mode == "starter"
            and scope_tag == "visible"
            and "test" not in code_file.stem.lower()
        )
        for issue in _check_code_req22_forbidden(
            code_file,
            text,
            forbidden_terms,
            allow_not_implemented_stub=allow_stub_raise,
        ):
            issues.append({**issue, "origin": scope_tag})

    sandbox_report = _run_sandbox_execution(
        mission_dir, hidden_files, linter_cmd, mode=mode
    )
    if sandbox_report["syntax_errors"]:
        for err in sandbox_report["syntax_errors"]:
            issues.append({"rule": "SYNTAX", "file": mission_dir.name, "message": err})

    if mode == "starter":
        if sandbox_report["linter_status"] == "fail" and not sandbox_report["syntax_errors"]:
            issues.append(
                {
                    "rule": "LINTER",
                    "file": mission_dir.name,
                    "message": "Linter reported fatal error(s) on starter files.",
                }
            )
        for u_err in sandbox_report["unexpected_errors"]:
            if u_err.startswith("Compile/Syntax error:"):
                continue
            issues.append(
                {
                    "rule": "STARTER_ERROR",
                    "file": mission_dir.name,
                    "message": u_err,
                }
            )
        if (
            sandbox_report["test_ran"]
            and not sandbox_report["unexpected_errors"]
            and sandbox_report["tests_passed"]
        ):
            issues.append(
                {
                    "rule": "STARTER_PASS",
                    "file": mission_dir.name,
                    "message": (
                        "Starter unexpectedly passed 100% of tests "
                        "(tests may be trivial or starter already contains a solution)."
                    ),
                }
            )
        elif (
            not sandbox_report["unexpected_errors"]
            and sandbox_report["tests_fail_as_expected"] is not True
        ):
            issues.append(
                {
                    "rule": "STARTER_TESTS",
                    "file": mission_dir.name,
                    "message": "Starter tests did not fail as expected against unimplemented stubs.",
                }
            )

        ok = (
            len(issues) == 0
            and sandbox_report["starter_compile_ok"]
            and sandbox_report["tests_fail_as_expected"] is True
            and len(sandbox_report["unexpected_errors"]) == 0
            and sandbox_report["sandbox_cleaned"]
        )
    else:
        if sandbox_report["timed_out"]:
            issues.append(
                {
                    "rule": "TIMEOUT",
                    "file": mission_dir.name,
                    "message": "Sandboxed test execution timed out.",
                }
            )
        elif sandbox_report["test_ran"] and not sandbox_report["tests_passed"]:
            issues.append(
                {
                    "rule": "TESTS",
                    "file": mission_dir.name,
                    "message": f"Sandboxed test execution failed (returncode={sandbox_report['test_returncode']}).",
                }
            )
        ok = len(issues) == 0 and sandbox_report["tests_passed"] and sandbox_report["sandbox_cleaned"]

    return {
        "ok": ok,
        "mode": mode,
        "mission": mission_dir.name,
        "path": str(mission_dir),
        "issue_count": len(issues),
        "issues": issues,
        "starter_compile_ok": sandbox_report["starter_compile_ok"],
        "tests_fail_as_expected": sandbox_report["tests_fail_as_expected"],
        "unexpected_errors": list(sandbox_report["unexpected_errors"]),
        "sandbox": sandbox_report,
    }


def run_qa_preflight(
    *,
    db_path: Path = db.DEFAULT_DB_PATH,
    repo_root: Path = REPO_ROOT,
    topic_slug: str | None = None,
    mission: Path | None = None,
    batch: Path | None = None,
    mode: str = "solution",
) -> dict[str, Any]:
    """Run QA preflight for a single mission or batch directory."""
    if mode not in VALID_QA_MODES:
        raise ValueError(f"Invalid QA mode {mode!r}; expected one of {VALID_QA_MODES}.")

    forbidden_terms, linter_cmd = _load_forbidden_terms_and_linter(db_path, topic_slug)

    if mission is not None:
        report = audit_mission(
            mission,
            db_path=db_path,
            repo_root=repo_root,
            topic_slug=topic_slug,
            forbidden_terms=forbidden_terms,
            linter_cmd=linter_cmd,
            mode=mode,
        )
        return {
            "ok": report["ok"],
            "mode": mode,
            "target_mode": "mission",
            "topic": topic_slug,
            "forbidden_concepts_checked": len(forbidden_terms),
            "missions_checked": 1,
            "starter_compile_ok": report["starter_compile_ok"],
            "tests_fail_as_expected": report["tests_fail_as_expected"],
            "unexpected_errors": list(report["unexpected_errors"]),
            "missions": [report],
        }

    if batch is not None:
        if not batch.is_dir():
            raise FileNotFoundError(f"Batch directory not found: {batch}")
        mission_dirs = [
            child
            for child in sorted(batch.iterdir())
            if child.is_dir() and child.name != "__pycache__" and not child.name.startswith(".")
        ]
        if not mission_dirs and (batch / "README.md").is_file():
            mission_dirs = [batch]

        results = [
            audit_mission(
                m_dir,
                db_path=db_path,
                repo_root=repo_root,
                topic_slug=topic_slug or m_dir.name,
                forbidden_terms=forbidden_terms,
                linter_cmd=linter_cmd,
                mode=mode,
            )
            for m_dir in mission_dirs
        ]
        all_ok = len(results) > 0 and all(r["ok"] for r in results)
        all_compile_ok = len(results) > 0 and all(r["starter_compile_ok"] for r in results)
        all_fail_expected: bool | None = (
            (len(results) > 0 and all(r["tests_fail_as_expected"] is True for r in results))
            if mode == "starter"
            else None
        )
        all_unexpected = [
            f"{r['mission']}: {err}"
            for r in results
            for err in r["unexpected_errors"]
        ]
        return {
            "ok": all_ok,
            "mode": mode,
            "target_mode": "batch",
            "topic": topic_slug,
            "forbidden_concepts_checked": len(forbidden_terms),
            "missions_checked": len(results),
            "starter_compile_ok": all_compile_ok,
            "tests_fail_as_expected": all_fail_expected,
            "unexpected_errors": all_unexpected,
            "missions": results,
        }

    raise ValueError("Specify either --mission <path> or --batch <dir>.")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for qa_preflight.py."""
    parser = argparse.ArgumentParser(
        prog="qa_preflight.py",
        description="Deterministic QA preflight validator (REQ-11/REQ-13/REQ-22 + sandboxed tests).",
    )
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH, help="SQLite DB path.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Repository root path.")
    parser.add_argument("--topic", default=None, help="Topic ID or slug for scope/hidden_tests matching.")
    parser.add_argument(
        "--mode",
        choices=VALID_QA_MODES,
        default="solution",
        help="Validation mode: 'solution' expects tests to pass; 'starter' validates unimplemented starter stubs.",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--mission", type=Path, default=None, help="Single practice mission directory.")
    group.add_argument("--batch", type=Path, default=None, help="Directory containing multiple missions.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for qa_preflight.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        result = run_qa_preflight(
            db_path=args.db,
            repo_root=args.repo_root,
            topic_slug=args.topic,
            mission=args.mission,
            batch=args.batch,
            mode=args.mode,
        )
    except (ValueError, FileNotFoundError, RuntimeError, sqlite3.Error, OSError) as exc:
        err = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if args.json:
            sys.stderr.write(json.dumps(err, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        status = "PASS" if result["ok"] else "FAIL"
        sys.stdout.write(
            f"QA preflight [{result['target_mode']}/{result['mode']}]: {status} "
            f"(missions={result['missions_checked']}, forbidden_checked={result['forbidden_concepts_checked']})\n"
        )
        for m in result["missions"]:
            sys.stdout.write(
                f"  - {m['mission']}: {'PASS' if m['ok'] else 'FAIL'} "
                f"(issues={m['issue_count']}, hidden_tests={m['sandbox']['hidden_files_count']})\n"
            )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
