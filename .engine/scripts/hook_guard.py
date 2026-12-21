"""Deterministic lifecycle hook guard (6-role matrix v2.0.0) for agy learning.

Enforces ADR-011 (strict protojson contract, always exit 0), ADR-017/ADR-026
(deterministic >= 90% lesson and mastery/boss card gates), ADR-022 (cross-platform
subagent identity correlation via transcriptPath), ADR-023 (micro-commit scope),
ADR-037 (Stop always allows), and ADR-045 (canonical 6-role ownership matrix).
Never creates `.engine/state/engine.db` or WAL/SHM sidecars.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import sqlite3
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
import statusline  # noqa: E402
import validate_dag  # noqa: E402
import validate_state  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH: Path = REPO_ROOT / ".engine" / "state" / "engine.db"
PREINV_CACHE_DIR: Path = Path(tempfile.gettempdir()) / "agy-learning-preinv"

# Canonical 6-role matrix v2.0.0 (ADR-045)
CANONICAL_ROLES: frozenset[str] = frozenset(
    {
        "curriculum-architect",
        "teacher",
        "practice-architect",
        "student-coach",
        "code-reviewer",
        "scope-auditor",
    }
)

HIDDEN_TESTS_AUTHORIZED_ROLES: frozenset[str] = frozenset(
    {"practice-architect", "code-reviewer", "scope-auditor"}
)
HIDDEN_TESTS_WRITE_AUTHORIZED_ROLES: frozenset[str] = frozenset(
    {"practice-architect"}
)
HIDDEN_TESTS_READ_DENIED_ROLES: frozenset[str] = frozenset(
    {"curriculum-architect", "teacher", "student-coach"}
)

PRACTICE_WRITE_AUTHORIZED_ROLES: frozenset[str] = frozenset(
    {"practice-architect"}
)
PRACTICE_WRITE_DENIED_ROLES: frozenset[str] = frozenset(
    {
        "curriculum-architect",
        "teacher",
        "student-coach",
        "code-reviewer",
        "scope-auditor",
    }
)

EXCLUSIVE_DIR_OWNERS: tuple[tuple[str, frozenset[str]], ...] = (
    ("student/vault/", frozenset({"teacher"})),
    ("student/books/formatted/", frozenset({"curriculum-architect"})),
    (".engine/state/", frozenset()),
    ("student/cards/", frozenset()),
    ("student/showcase/", frozenset()),
)

# Deterministic >= 90% gate patterns (ADR-017, ADR-026)
LESSON_MD_RE = re.compile(
    r"^student/vault/(?:.*/)?(?:lessons|pizarras)/([^/]+)\.md$",
    re.IGNORECASE,
)
TOPIC_CARD_RE = re.compile(
    r"^student/cards/cards/([^/]+)\.html$",
    re.IGNORECASE,
)
BOSS_CARD_RE = re.compile(
    r"^student/cards/bosses/tier-([0-8])\.html$",
    re.IGNORECASE,
)
CARD_DATA_JSON_RE = re.compile(
    r"^student/cards/data/[^/]+\.card_data\.json$",
    re.IGNORECASE,
)

_ANCHOR_RE = re.compile(
    r"(?:^|/)((?:\.engine|student|\.agents)(?:/.*)?)$",
    re.IGNORECASE,
)
_SENDER_RE = re.compile(r"\bsender\s*=\s*([A-Za-z0-9_.:-]+)")
_PLACEHOLDER_RE = re.compile(r"\{\{[^{}]*\}\}")
_MEDIA_PRINT_RE = re.compile(r"@media\s+print\b", re.IGNORECASE)
_FILE_URI_RE = re.compile(
    r"""(?:href|src)\s*=\s*["'](file://[^"']+)["']""",
    re.IGNORECASE,
)
_ANTI_SPOILER_RE = re.compile(
    r"(?im)^#{1,3}\s*(?:solution|soluci[oó]n\s+completa|answer\s+key|clave\s+de\s+soluci[oó]n)\b"
)

_SAFE_PYTHON_ARG = (
    r"""(?:"[^"`$;&|><()\r\n]+"|'[^'`$;&|><()\r\n]+'|[^\s"'`$;&|><()\r\n]+)"""
)
_UV_SAFE_OPT = rf"""(?:--offline|--python(?:\s+|=){_SAFE_PYTHON_ARG})"""

_ENGINE_SCRIPT_CMD_RE = re.compile(
    rf"""^(?:uv\s+run\s+--no-project\s+(?:{_UV_SAFE_OPT}\s+)*python(?:3)?|python(?:3)?|py)\s+(?:-[A-Za-z]+\s+)*["']?(?:[^"'\s`$;&|><()]*[/\\])?\.engine[/\\]scripts[/\\][A-Za-z0-9_-]+\.py["']?(?:\s+[^`$;&|><\r\n]*)?$""",
    re.IGNORECASE,
)
_CTX7_CMD_RE = re.compile(
    r"""^(?:(?:npx|pnpx|bunx)\s+(?:--yes\s+|-y\s+)?)?ctx7(?:\s+.*)?$""",
    re.IGNORECASE,
)
_INLINE_PYTHON_RE = re.compile(
    rf"""^(?:uv\s+run(?:\s+--no-project)?(?:\s+{_UV_SAFE_OPT})*\s+)?(?:python(?:3)?|py)\b.*\s-[A-Za-z]*c\s+""",
    re.IGNORECASE,
)
_PYTHON_CMD_RE = re.compile(
    rf"""^(?:uv\s+run(?:\s+--no-project)?(?:\s+{_UV_SAFE_OPT})*\s+)?(?:python(?:3)?|py)\b""",
    re.IGNORECASE,
)
_UNSAFE_SHELL_META_RE = re.compile(r"""(?:`|\$\(|[;&|<>])""")
_STATE_DB_TARGET_RE = re.compile(
    r"""(?:\.engine[/\\]state(?:[/\\]|$)|engine\.db(?:-wal|-shm)?\b)""",
    re.IGNORECASE,
)
_HIDDEN_TESTS_REF_RE = re.compile(
    r"""(?:\.engine[/\\])?hidden_tests(?:[/\\]|$|\b)""",
    re.IGNORECASE,
)
_REDIRECTION_TO_STATE_RE = re.compile(
    r"""(?:>>?|[12]>)\s*["']?[^"'\s;|&\n]*(?:\.engine[/\\]state|engine\.db(?:-wal|-shm)?)""",
    re.IGNORECASE,
)
_REDIRECTION_TO_HIDDEN_RE = re.compile(
    r"""(?:>>?|[12]>)\s*["']?[^"'\s;|&\n]*hidden_tests""",
    re.IGNORECASE,
)
_SHELL_MUTATE_VERBS_RE = re.compile(
    r"""\b(?:rm|del|erase|remove-item|ri|mv|move-item|cp|copy-item|ren|rename-item|truncate|set-content|out-file|add-content|clear-content|new-item|ni|touch|sed\s+-i)\b""",
    re.IGNORECASE,
)
_SQL_OR_PY_MUTATE_RE = re.compile(
    r"""\b(?:insert|update|delete|drop|alter|create|replace|vacuum|unlink|remove|rmtree|write_bytes|write_text|truncate)\b""",
    re.IGNORECASE,
)


def _allow() -> dict[str, str]:
    return {"decision": "allow"}


def _deny(reason: str) -> dict[str, str]:
    return {"decision": "deny", "reason": reason}


def _inject(message: str) -> dict[str, Any]:
    return {"injectSteps": [{"systemMessage": message}]}


def _unwrap_json_string(value: Any) -> str:
    """Repeatedly unwrap JSON-quoted strings (e.g. '\"teacher\"' -> 'teacher')."""
    if not isinstance(value, str):
        return ""
    current = value.strip()
    for _ in range(3):
        if len(current) >= 2 and current[0] == '"' and current[-1] == '"':
            try:
                decoded = json.loads(current)
            except json.JSONDecodeError:
                break
            if isinstance(decoded, str):
                current = decoded.strip()
                continue
        break
    return current


def _normalize_role(value: Any) -> str | None:
    text = _unwrap_json_string(value).strip().lower()
    if text in CANONICAL_ROLES:
        return text
    return None


def _strip_leading_dot_slash(path_str: str) -> str:
    result = path_str
    while result.startswith("./"):
        result = result[2:]
    return result.lstrip("/")


def _normalize_rel_path(raw_path: str, repo_root: Path = REPO_ROOT) -> str:
    """Normalize a Windows or POSIX file path to a repo-relative POSIX string."""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return ""

    # Attempt exact resolution relative to repo_root first.
    try:
        candidate = Path(cleaned)
        if candidate.is_absolute():
            rel = candidate.resolve().relative_to(repo_root.resolve())
            norm_rel = _strip_leading_dot_slash(rel.as_posix())
            return "" if norm_rel == "." else norm_rel
    except (ValueError, OSError):
        pass

    slash_path = cleaned.replace("\\", "/")
    anchor_match = _ANCHOR_RE.search(slash_path)
    if anchor_match:
        norm = posixpath.normpath(anchor_match.group(1))
        return "" if norm == "." else _strip_leading_dot_slash(norm)

    norm = posixpath.normpath(slash_path)
    while norm.startswith("../"):
        norm = norm[3:]
    norm = _strip_leading_dot_slash(norm)
    return "" if norm == "." else norm


def _resolve_existing_file(raw_path: str, repo_root: Path = REPO_ROOT) -> Path | None:
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return None
    candidate = Path(cleaned)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    rel = _normalize_rel_path(cleaned, repo_root)
    if rel:
        joined = repo_root / rel
        if joined.is_file():
            return joined
    direct = repo_root / cleaned
    if direct.is_file():
        return direct
    return None


def _extract_conversation_id_from_transcript_path(transcript_path: Path) -> str | None:
    parts = [p for p in transcript_path.parts]
    for idx, part in enumerate(parts):
        if part == ".system_generated" and idx > 0:
            return parts[idx - 1]
    if len(parts) >= 2:
        return parts[-2]
    return None


def _locate_parent_transcript(
    sub_transcript: Path,
    parent_id: str,
) -> Path | None:
    """Resolve the parent conversation's transcript.jsonl relative to the subagent path."""
    parts = list(sub_transcript.parts)
    for idx, part in enumerate(parts):
        if part == ".system_generated" and idx >= 2:
            brain_root = Path(*parts[: idx - 1])
            tail = Path(*parts[idx:])
            cand = brain_root / parent_id / tail
            if cand.is_file():
                return cand
            alt = brain_root / parent_id / "transcript.jsonl"
            if alt.is_file():
                return alt
            break

    # Simplified test fixture layout: <brain>/<conv_id>/transcript.jsonl
    if len(parts) >= 3:
        brain_root = sub_transcript.parent.parent
        for rel in (
            Path(parent_id) / ".system_generated" / "logs" / "transcript.jsonl",
            Path(parent_id) / "transcript.jsonl",
        ):
            cand = brain_root / rel
            if cand.is_file():
                return cand
    return None


def _collect_text_fragments(obj: Any) -> list[str]:
    fragments: list[str] = []
    if isinstance(obj, str):
        fragments.append(obj)
    elif isinstance(obj, dict):
        for key in ("content", "text", "message", "prompt", "Prompt", "body"):
            if key in obj:
                fragments.extend(_collect_text_fragments(obj[key]))
    elif isinstance(obj, list):
        for item in obj:
            fragments.extend(_collect_text_fragments(item))
    return fragments


def _extract_parent_invocations(
    parent_transcript: Path,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Parse parent transcript.jsonl read-only for invoke_subagent calls and results."""
    invocations: list[dict[str, Any]] = []
    call_id_to_conv_id: dict[str, str] = {}
    conv_id_re = re.compile(r'"?conversationId"?\s*[:=]\s*"?([A-Za-z0-9_.:-]+)"?')

    try:
        raw_lines = parent_transcript.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return invocations, call_id_to_conv_id

    def _visit(node: Any, line_idx: int) -> None:
        if isinstance(node, list):
            for item in node:
                _visit(item, line_idx)
            return
        if not isinstance(node, dict):
            return

        # Tool invocation forms:
        # 1) {"tool": "invoke_subagent", "arguments": {...}, "id": "..."}
        # 2) {"name": "invoke_subagent", "input": {...}, "toolCallId": "..."}
        # 3) {"function": {"name": "invoke_subagent", "arguments": {...}}}
        tool_name = node.get("name") or node.get("tool") or node.get("toolName") or node.get("tool_name")
        args_obj: Any = None
        call_id = str(
            node.get("toolCallId") or node.get("tool_call_id") or node.get("callId") or node.get("id") or ""
        )

        if not tool_name and isinstance(node.get("function"), dict):
            fn = node["function"]
            tool_name = fn.get("name")
            args_obj = fn.get("arguments")
        elif tool_name:
            args_obj = (
                node.get("arguments")
                or node.get("args")
                or node.get("input")
                or node.get("toolInput")
                or node.get("parameters")
            )

        if isinstance(tool_name, str) and tool_name.strip().lower() == "invoke_subagent":
            if isinstance(args_obj, str):
                try:
                    args_obj = json.loads(args_obj)
                except json.JSONDecodeError:
                    args_obj = {}
            if isinstance(args_obj, dict):
                type_name = _unwrap_json_string(
                    args_obj.get("TypeName") or args_obj.get("typeName") or args_obj.get("type_name") or ""
                )
                role_label = _unwrap_json_string(args_obj.get("Role") or args_obj.get("role") or "")
                prompt_text = _unwrap_json_string(args_obj.get("Prompt") or args_obj.get("prompt") or "")
                result_conv_id = _unwrap_json_string(
                    node.get("conversationId")
                    or (node.get("result", {}).get("conversationId") if isinstance(node.get("result"), dict) else "")
                    or ""
                )
                invocations.append(
                    {
                        "line_idx": line_idx,
                        "call_id": call_id,
                        "type_name": type_name,
                        "role_label": role_label,
                        "prompt": prompt_text,
                        "returned_conv_id": result_conv_id,
                    }
                )

        # Tool result mapping: {"toolCallId": "...", "result": {"conversationId": "..."}} or text
        res_call_id = str(
            node.get("toolCallId") or node.get("tool_call_id") or node.get("callId") or ""
        )
        if res_call_id:
            if isinstance(node.get("conversationId"), str):
                call_id_to_conv_id[res_call_id] = node["conversationId"].strip()
            for container_key in ("result", "output", "response", "toolOutput", "content"):
                val = node.get(container_key)
                if isinstance(val, dict) and isinstance(val.get("conversationId"), str):
                    call_id_to_conv_id[res_call_id] = val["conversationId"].strip()
                elif isinstance(val, str):
                    m = conv_id_re.search(val)
                    if m:
                        call_id_to_conv_id[res_call_id] = m.group(1)

        for child in node.values():
            if isinstance(child, (dict, list)):
                _visit(child, line_idx)

    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        _visit(obj, idx)

    return invocations, call_id_to_conv_id


def _prompt_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a_norm = " ".join(a.lower().split())
    b_norm = " ".join(b.lower().split())
    if a_norm == b_norm:
        return 1.0
    if a_norm in b_norm or b_norm in a_norm:
        return 0.9
    toks_a = set(re.findall(r"\w+", a_norm))
    toks_b = set(re.findall(r"\w+", b_norm))
    if not toks_a or not toks_b:
        return 0.0
    return len(toks_a & toks_b) / len(toks_a | toks_b)


def _resolve_role_from_transcript(payload: dict[str, Any]) -> str | None:
    """Correlate subagent identity read-only from `transcriptPath` (ADR-022)."""
    raw_path = payload.get("transcriptPath") or payload.get("transcript_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None

    transcript_path = Path(raw_path.strip())
    if not transcript_path.is_file():
        return None

    sub_conv_id = str(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or _extract_conversation_id_from_transcript_path(transcript_path)
        or ""
    ).strip()

    parent_id: str | None = None
    sub_prompt = ""

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_num, line in enumerate(handle):
                if line_num >= 80:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                source = str(
                    entry.get("source")
                    or (entry.get("metadata", {}).get("source") if isinstance(entry.get("metadata"), dict) else "")
                    or ""
                ).strip().upper()

                # Stop immediately on top-level user conversation markers (coordinator).
                if source in ("USER_EXPLICIT", "USER_INPUT"):
                    return None

                if source == "SYSTEM":
                    explicit_sender = entry.get("sender")
                    if isinstance(explicit_sender, str) and explicit_sender.strip():
                        parent_id = explicit_sender.strip()
                    fragments = _collect_text_fragments(entry)
                    combined_text = "\n".join(fragments)
                    if parent_id is None:
                        m = _SENDER_RE.search(combined_text)
                        if m:
                            parent_id = m.group(1).strip()
                    if parent_id is not None:
                        # Strip sender tag to obtain clean prompt text for disambiguation.
                        sub_prompt = _SENDER_RE.sub("", combined_text).strip()
                        break
    except OSError:
        return None

    if not parent_id:
        return None

    parent_transcript = _locate_parent_transcript(transcript_path, parent_id)
    if parent_transcript is None:
        return None

    invocations, call_id_to_conv_id = _extract_parent_invocations(parent_transcript)
    if not invocations:
        return None

    # Pass 1: exact correlation by subagent conversationId.
    if sub_conv_id:
        for inv in reversed(invocations):
            mapped_conv = inv["returned_conv_id"] or call_id_to_conv_id.get(inv["call_id"], "")
            if mapped_conv and mapped_conv == sub_conv_id:
                role = _normalize_role(inv["type_name"]) or _normalize_role(inv["role_label"])
                if role is not None:
                    return role

    # Pass 2: disambiguate parallel invocations by prompt overlap.
    best_score = -1.0
    best_role: str | None = None
    scored_matches: list[tuple[float, str]] = []
    for inv in invocations:
        role = _normalize_role(inv["type_name"]) or _normalize_role(inv["role_label"])
        if role is None:
            continue
        score = _prompt_similarity(sub_prompt, inv["prompt"])
        scored_matches.append((score, role))
        if score > best_score:
            best_score = score
            best_role = role

    if best_role is not None and best_score >= 0.25:
        return best_role

    # Pass 3: unambiguous single canonical role in parent invocations.
    unique_roles = {role for _, role in scored_matches}
    if len(unique_roles) == 1:
        return next(iter(unique_roles))

    return None


def extract_agent_role(payload: dict[str, Any] | None) -> str | None:
    """Resolve canonical subagent role via explicit keys, env vars, or transcriptPath (ADR-022)."""
    if isinstance(payload, dict):
        # 1. Explicit payload keys (top-level and nested metadata/agent objects)
        key_names = (
            "agentRole",
            "agent_role",
            "subagentRole",
            "subagent_role",
            "agentName",
            "agent_name",
            "subagentName",
            "subagent_name",
            "typeName",
            "TypeName",
            "role",
        )
        containers: list[dict[str, Any]] = [payload]
        for nested_key in ("agent", "subagent", "metadata", "context"):
            nested = payload.get(nested_key)
            if isinstance(nested, dict):
                containers.append(nested)

        for container in containers:
            for key in key_names:
                if key in container:
                    role = _normalize_role(container.get(key))
                    if role is not None:
                        return role

    # 2. Environment variables
    for env_key in (
        "AGY_AGENT_ROLE",
        "AGY_SUBAGENT_ROLE",
        "AGY_SUBAGENT_NAME",
        "ANTIGRAVITY_AGENT_ROLE",
        "ANTIGRAVITY_SUBAGENT_ROLE",
    ):
        role = _normalize_role(os.environ.get(env_key))
        if role is not None:
            return role

    # 3. Read-only transcriptPath correlation
    if isinstance(payload, dict):
        return _resolve_role_from_transcript(payload)
    return None


def _extract_tool_name_and_input(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tool_name = str(
        payload.get("toolName")
        or payload.get("tool_name")
        or payload.get("tool")
        or payload.get("name")
        or ""
    ).strip()
    tool_input = (
        payload.get("toolInput")
        or payload.get("tool_input")
        or payload.get("input")
        or payload.get("arguments")
        or {}
    )
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except json.JSONDecodeError:
            tool_input = {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    return tool_name, tool_input


def _extract_path_arg(tool_input: dict[str, Any]) -> str:
    for key in (
        "Path",
        "path",
        "file_path",
        "filePath",
        "TargetFile",
        "target_file",
        "AbsolutePath",
        "absolute_path",
    ):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_command_arg(tool_input: dict[str, Any]) -> str:
    for key in ("CommandLine", "command_line", "command", "cmd"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _find_topic_by_slug(
    conn: sqlite3.Connection,
    slug: str,
) -> dict[str, Any] | None:
    """Match a filename slug against syllabus_topics.id or concepts.slug."""
    candidates = [
        slug,
        slug.replace("-", "_"),
        slug.replace("_", "-"),
    ]
    rows = conn.execute(
        """
        SELECT
            t.id,
            t.concept_id,
            t.tier,
            t.title,
            t.status AS topic_status,
            t.is_quarantined,
            c.slug AS concept_slug,
            p.status AS progress_status,
            p.score_percent,
            COALESCE(p.mastery_gate_threshold, ?) AS threshold
        FROM syllabus_topics AS t
        LEFT JOIN concepts AS c ON c.id = t.concept_id
        LEFT JOIN progress AS p ON p.topic_id = t.id
        ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
        """,
        (progression_engine.DEFAULT_MASTERY_GATE,),
    ).fetchall()

    lower_candidates = {c.lower() for c in candidates}
    for row in rows:
        tid = str(row["id"])
        cslug = str(row["concept_slug"]) if row["concept_slug"] is not None else ""
        if tid.lower() in lower_candidates or (cslug and cslug.lower() in lower_candidates):
            return dict(row)
    return None


def _check_lesson_gate(db_path: Path, slug: str) -> dict[str, str]:
    """Enforce >= 90% prerequisite mastery gate on `LESSON_MD_RE` (ADR-017)."""
    if not db_path.is_file():
        return _deny(
            f"Mastery gate blocked for lesson '{slug}': state database does not exist."
        )
    try:
        with closing(db.connect(db_path, readonly=True)) as conn:
            topic = _find_topic_by_slug(conn, slug)
            if topic is None:
                return _deny(
                    f"Mastery gate blocked for lesson '{slug}': topic is not registered in syllabus_topics."
                )
            if int(topic["is_quarantined"]) == 1:
                return _deny(
                    f"Mastery gate blocked for lesson '{topic['id']}': topic is quarantined as a deferred teaser."
                )

            eff_status = (
                str(topic["progress_status"])
                if topic["progress_status"] is not None
                else str(topic["topic_status"])
            )

            prereq_rows = conn.execute(
                """
                SELECT
                    tp.prerequisite_id,
                    t.status AS topic_status,
                    p.status AS progress_status,
                    p.score_percent,
                    COALESCE(p.mastery_gate_threshold, ?) AS threshold
                FROM topic_prerequisites AS tp
                JOIN syllabus_topics AS t ON t.id = tp.prerequisite_id
                LEFT JOIN progress AS p ON p.topic_id = tp.prerequisite_id
                WHERE tp.topic_id = ?
                ORDER BY tp.prerequisite_id ASC
                """,
                (progression_engine.DEFAULT_MASTERY_GATE, topic["id"]),
            ).fetchall()

            unmet: list[str] = []
            for prow in prereq_rows:
                pid = str(prow["prerequisite_id"])
                p_status = (
                    str(prow["progress_status"])
                    if prow["progress_status"] is not None
                    else str(prow["topic_status"])
                )
                req_score = round(float(prow["threshold"]) * 100.0, 2)
                score = float(prow["score_percent"]) if prow["score_percent"] is not None else None
                if p_status not in ("provisional", "consolidated") or score is None or score < req_score:
                    unmet.append(
                        f"{pid} (status={p_status}, score={score!r}, required>={req_score}%)"
                    )

            if unmet:
                return _deny(
                    f"Mastery gate >= 90% unmet for lesson '{topic['id']}'; blocking prerequisites: "
                    + ", ".join(unmet)
                )

            if eff_status == "locked":
                return _deny(
                    f"Mastery gate >= 90% blocked: topic '{topic['id']}' is still locked."
                )
    except (FileNotFoundError, sqlite3.DatabaseError, OSError) as exc:
        return _deny(f"Mastery gate failed closed (unable to read state DB): {exc}")

    return _allow()


def _check_topic_card_gate(db_path: Path, slug: str) -> dict[str, str]:
    """Enforce >= 90% topic mastery gate before writing `student/cards/cards/<slug>.html`."""
    if not db_path.is_file():
        return _deny(
            f"Mastery Card gate blocked for '{slug}': state database does not exist."
        )
    try:
        with closing(db.connect(db_path, readonly=True)) as conn:
            topic = _find_topic_by_slug(conn, slug)
            if topic is None:
                return _deny(
                    f"Mastery Card gate blocked for '{slug}': topic not found in syllabus_topics."
                )
            eff_status = (
                str(topic["progress_status"])
                if topic["progress_status"] is not None
                else str(topic["topic_status"])
            )
            req_score = round(float(topic["threshold"]) * 100.0, 2)
            score = float(topic["score_percent"]) if topic["score_percent"] is not None else None
            if eff_status not in ("provisional", "consolidated", "decaying"):
                return _deny(
                    f"Mastery Card gate blocked for '{topic['id']}': status is '{eff_status}' "
                    "(requires 'provisional' or 'consolidated')."
                )
            if score is None or score < req_score:
                return _deny(
                    f"Mastery Card gate blocked for '{topic['id']}': score is {score!r} "
                    f"(requires >= {req_score}%)."
                )
    except (FileNotFoundError, sqlite3.DatabaseError, OSError) as exc:
        return _deny(f"Mastery Card gate failed closed: {exc}")

    return _allow()


def _check_boss_card_gate(db_path: Path, tier: int) -> dict[str, str]:
    """Enforce deterministic Tier Boss gate before writing `student/cards/bosses/tier-<N>.html` (ADR-026)."""
    if not db_path.is_file():
        return _deny(
            f"Boss Card gate blocked for tier-{tier}: state database does not exist."
        )
    try:
        with closing(db.connect(db_path, readonly=True)) as conn:
            boss_eval = progression_engine.evaluate_boss_gate(conn, tier)
            if not boss_eval["passed"]:
                return _deny(
                    f"Boss Card gate >= 90% blocked for tier-{tier}: "
                    + "; ".join(boss_eval["reasons"])
                )
            existing = boss_eval["existing_boss"]
            if existing is None or str(existing["status"]) not in ("ready", "passed"):
                status_label = str(existing["status"]) if existing is not None else "missing"
                return _deny(
                    f"Boss Card gate blocked for tier-{tier}: boss_fights status is '{status_label}' "
                    "(run check-gate --mode boss --tier "
                    f"{tier} --apply first)."
                )
            boss_score = existing.get("score_percent")
            if boss_score is not None and float(boss_score) < 90.0:
                return _deny(
                    f"Boss Card gate blocked for tier-{tier}: boss_fights score is {boss_score}% (< 90%)."
                )
    except (FileNotFoundError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        return _deny(f"Boss Card gate failed closed for tier-{tier}: {exc}")

    return _allow()


def _split_shell_segments(command_line: str) -> list[str]:
    """Split a shell command line into top-level segments respecting quotes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    idx = 0
    length = len(command_line)

    while idx < length:
        ch = command_line[idx]
        if quote is not None:
            buf.append(ch)
            if ch == quote and (idx == 0 or command_line[idx - 1] != "\\"):
                quote = None
            idx += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            idx += 1
            continue

        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            idx += 1
            continue

        if ch in ("&", "|") and idx + 1 < length and command_line[idx + 1] == ch:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            idx += 2
            continue

        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            idx += 1
            continue

        buf.append(ch)
        idx += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_simple(segment: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    for idx, ch in enumerate(segment):
        if quote is not None:
            if ch == quote and (idx == 0 or segment[idx - 1] != "\\"):
                quote = None
            else:
                cur.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
            continue
        cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


def _check_run_command(
    tool_input: dict[str, Any],
    role: str | None,
    repo_root: Path,
) -> dict[str, str]:
    """Validate shell commands in PreToolUse."""
    if _is_truthy_flag(tool_input.get("BypassSandbox")) or _is_truthy_flag(
        tool_input.get("bypass_sandbox")
    ):
        return _deny("BypassSandbox: true is forbidden by agy-learning hook_guard.")

    command_line = _extract_command_arg(tool_input)
    if not command_line:
        return _allow()

    segments = _split_shell_segments(command_line)

    for seg in segments:
        seg_lower = seg.lower()
        tokens = _tokenize_simple(seg)
        if not tokens:
            continue

        # 1. Destructive command guards
        head = Path(tokens[0]).name.lower()
        lower_tokens = [t.lower() for t in tokens]

        if head == "rm":
            has_r = any(
                t in ("-r", "-R", "--recursive") or (t.startswith("-") and not t.startswith("--") and "r" in t[1:])
                for t in tokens[1:]
            )
            has_f = any(
                t in ("-f", "--force") or (t.startswith("-") and not t.startswith("--") and "f" in t[1:])
                for t in tokens[1:]
            )
            if has_r and has_f:
                return _deny(f"Destructive command blocked: '{seg}'.")

        if head in ("remove-item", "ri", "del", "erase"):
            has_rec = any(t.startswith("-rec") or t == "-r" for t in lower_tokens[1:])
            has_force = any(t.startswith("-fo") or t == "-f" for t in lower_tokens[1:])
            if has_rec and has_force:
                return _deny(f"Destructive PowerShell removal blocked: '{seg}'.")

        if head in ("rd", "rmdir") and "/s" in lower_tokens[1:] and "/q" in lower_tokens[1:]:
            return _deny(f"Destructive directory removal blocked: '{seg}'.")

        if head == "git" and len(lower_tokens) >= 2:
            sub = lower_tokens[1]
            if sub == "push" and any(
                t in ("-f", "--force", "--force-with-lease") or t.startswith("--force-with-lease=")
                for t in lower_tokens[2:]
            ):
                return _deny(f"Destructive git force-push blocked: '{seg}'.")

            if sub == "clean" and any(
                t in ("-fd", "-df", "-fdx", "-xdf", "-fxd", "-dxf")
                for t in lower_tokens[2:]
            ):
                return _deny(f"Destructive git clean blocked: '{seg}'.")
            if sub == "clean" and (
                any(t in ("-f", "--force") for t in lower_tokens[2:])
                and any(t == "-d" for t in lower_tokens[2:])
            ):
                return _deny(f"Destructive git clean -f -d blocked: '{seg}'.")

            if sub == "reset" and "--hard" in lower_tokens[2:]:
                return _deny(f"Destructive git reset --hard blocked: '{seg}'.")

            # 2. ADR-023: git add restricted strictly to student/practices/
            if sub == "add":
                args_after = tokens[2:]
                if not args_after:
                    return _deny("git add without target path is blocked (ADR-023).")
                targets: list[str] = []
                for arg in args_after:
                    if arg in ("-A", "--all", "-u", "--update", ".", "..", "*"):
                        return _deny(
                            f"Broad git add ('{arg}') is forbidden; only student/practices/ micro-commits are allowed (ADR-023)."
                        )
                    if arg == "--":
                        continue
                    if arg.startswith("-"):
                        continue
                    targets.append(arg)
                if not targets:
                    return _deny("git add requires explicit targets inside student/practices/ (ADR-023).")
                for target in targets:
                    norm_t = _normalize_rel_path(target, repo_root)
                    if not (
                        norm_t == "student/practices"
                        or norm_t.startswith("student/practices/")
                    ):
                        return _deny(
                            f"git add outside student/practices/ is forbidden (ADR-023): '{target}'."
                        )

        # 3. Sealed vault (.engine/hidden_tests/) protection
        if _HIDDEN_TESTS_REF_RE.search(seg):
            if role not in HIDDEN_TESTS_AUTHORIZED_ROLES:
                return _deny(
                    f"Access to .engine/hidden_tests/ via shell is forbidden for role={role!r} (fail-closed)."
                )
            if role not in HIDDEN_TESTS_WRITE_AUTHORIZED_ROLES and (
                _REDIRECTION_TO_HIDDEN_RE.search(seg)
                or _SHELL_MUTATE_VERBS_RE.search(seg)
            ):
                return _deny(
                    f"Mutation of .engine/hidden_tests/ via shell is restricted to practice-architect (role={role!r})."
                )

        # 3b. Guard uv --python against injected shell metacharacters and truncated uv run (ADR-056 / ADR-062)
        if head in ("uv", "uv.exe"):
            for idx_tok, tok in enumerate(tokens):
                tok_low = tok.lower()
                py_val: str | None = None
                if tok_low == "--python" and idx_tok + 1 < len(tokens):
                    py_val = tokens[idx_tok + 1]
                elif tok_low.startswith("--python="):
                    py_val = tok.split("=", 1)[1]
                if py_val is not None and _UNSAFE_SHELL_META_RE.search(py_val):
                    return _deny(
                        f"Unsafe shell metacharacters in uv --python argument: '{py_val}'."
                    )
            if len(lower_tokens) >= 2 and lower_tokens[1] == "run":
                pos = 2
                while pos < len(lower_tokens):
                    flag = lower_tokens[pos]
                    if flag in ("--python", "-p", "--with", "--directory", "--project"):
                        pos += 2
                    elif flag.startswith("-"):
                        pos += 1
                    else:
                        break
                if pos >= len(lower_tokens):
                    return _deny(
                        f"Truncated or shell-injected 'uv run' command (missing executable): '{seg}'."
                    )

        # 4. Explicit allow-list for ctx7 and engine CLI scripts (without DB redirection)
        if _CTX7_CMD_RE.match(seg) and not _REDIRECTION_TO_STATE_RE.search(seg):
            continue
        if _ENGINE_SCRIPT_CMD_RE.match(seg) and not _REDIRECTION_TO_STATE_RE.search(seg):
            continue

        # 5. Protect .engine/state/engine.db (+ -wal/-shm) from direct shell mutation
        if _REDIRECTION_TO_STATE_RE.search(seg):
            return _deny(
                f"Shell redirection mutating .engine/state/engine.db is forbidden: '{seg}'."
            )

        if _STATE_DB_TARGET_RE.search(seg):
            if head in ("sqlite3", "sqlite3.exe"):
                return _deny(
                    "Direct sqlite3 CLI access against .engine/state/engine.db is forbidden; use .engine/scripts/*.py."
                )
            if _SHELL_MUTATE_VERBS_RE.search(seg):
                return _deny(
                    f"Direct file mutation of .engine/state/engine.db is forbidden: '{seg}'."
                )
            if "[system.io.file]::" in seg_lower and any(
                verb in seg_lower for verb in ("write", "delete", "move", "copy", "replace")
            ):
                return _deny(
                    f"Direct .NET file mutation of .engine/state/engine.db is forbidden: '{seg}'."
                )
            if _INLINE_PYTHON_RE.match(seg):
                is_explicit_ro = ("mode=ro" in seg_lower) or ("readonly=true" in seg_lower)
                if _SQL_OR_PY_MUTATE_RE.search(seg) or not is_explicit_ro:
                    return _deny(
                        "Inline python -c mutating .engine/state/engine.db is forbidden; use .engine/scripts/*.py."
                    )
            elif _PYTHON_CMD_RE.match(seg):
                return _deny(
                    "Direct Python execution targeting .engine/state/engine.db outside .engine/scripts/*.py is forbidden."
                )

    return _allow()


def _validate_vault_frontmatter(
    text: str,
    *,
    path: Path | str | None = None,
) -> list[str]:
    """Validate YAML frontmatter for lesson/pizarra Markdown files in `student/vault/`."""
    errors: list[str] = []
    if not isinstance(text, str) or not text.strip():
        return ["Vault markdown file is empty."]

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines[0].strip() != "---":
        errors.append("Missing YAML frontmatter opening delimiter '---' on line 1.")
        return errors

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break

    if end_idx is None:
        errors.append("Missing YAML frontmatter closing delimiter '---'.")
        return errors

    frontmatter_lines = lines[1:end_idx]
    fields: dict[str, str] = {}
    for line in frontmatter_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        if ":" in stripped:
            key, val = stripped.split(":", 1)
            fields[key.strip().lower()] = val.strip().strip('"').strip("'")

    if not fields.get("title"):
        errors.append("Vault frontmatter is missing required 'title' field.")
    if not (fields.get("topic_id") or fields.get("id")):
        errors.append("Vault frontmatter is missing required 'topic_id' (or 'id') field.")

    if "tier" in fields and fields["tier"]:
        try:
            tier_val = int(fields["tier"])
            if not (0 <= tier_val <= 8):
                errors.append(f"Vault frontmatter 'tier' out of range 0..8: {tier_val}.")
        except ValueError:
            errors.append(f"Vault frontmatter 'tier' must be an integer 0..8, got {fields['tier']!r}.")

    if "status" in fields and fields["status"]:
        valid_note_statuses = set(db.VALID_TOPIC_STATUSES) | {"draft", "active"}
        if fields["status"] not in valid_note_statuses:
            errors.append(
                f"Vault frontmatter 'status' has invalid value {fields['status']!r}."
            )

    if _PLACEHOLDER_RE.search(normalized):
        errors.append("Unreplaced template placeholder '{{...}}' detected in vault markdown.")

    return errors


def _validate_card_html(
    html: str,
    *,
    path: Path | str | None = None,
) -> list[str]:
    """Validate rendered Mastery/Boss Card HTML (reusable by `render_card.py`).

    Checks:
    - Zero unreplaced `{{...}}` placeholders
    - `@media print` CSS rule present
    - Catppuccin Mocha Peach brand palette signature (`#fab387` + Mocha dark surface/text)
    - Valid `file:///` links (forward slashes, no backslashes, no protected engine paths)
    """
    errors: list[str] = []
    if not isinstance(html, str) or not html.strip():
        return ["Card HTML content is empty."]

    lower_html = html.lower()
    if "<html" not in lower_html and "<!doctype html" not in lower_html:
        errors.append("Card HTML is missing <!DOCTYPE html> or <html> root element.")

    placeholders = _PLACEHOLDER_RE.findall(html)
    if placeholders:
        sample = ", ".join(placeholders[:3])
        errors.append(f"Unreplaced template placeholder(s) found in card HTML: {sample}.")

    if not _MEDIA_PRINT_RE.search(html):
        errors.append("Card HTML is missing mandatory '@media print' stylesheet block.")

    has_peach = "#fab387" in lower_html
    has_mocha = any(
        token in lower_html
        for token in ("#1e1e2e", "#181825", "#11111b", "#cdd6f4", "catppuccin", "mocha")
    )
    if not (has_peach and has_mocha):
        errors.append(
            "Card HTML is missing Catppuccin Mocha Peach brand signature (#fab387 + Mocha base)."
        )

    for uri in _FILE_URI_RE.findall(html):
        if not uri.lower().startswith("file:///"):
            errors.append(f"Invalid file URI (must use file:/// scheme): {uri}")
        if "\\" in uri:
            errors.append(f"Invalid file URI (must use forward slashes, not backslashes): {uri}")
        if " " in uri:
            errors.append(f"Invalid file URI (contains unescaped spaces): {uri}")
        lower_uri = uri.lower()
        if "/.engine/hidden_tests" in lower_uri or "/.engine/state" in lower_uri:
            errors.append(f"Forbidden protected engine link in card HTML: {uri}")

    return errors


def handle_session_start(
    payload: dict[str, Any],
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Read `engine.db` read-only and inject compact session context."""
    info = statusline.build_status_payload(db_path)
    msg = (
        f"[agy-learning v2.0.0] {info['line']} | "
        f"Configured={info['configured']} | Mode={info['quota_mode']}"
    )
    return _inject(msg)


def handle_pre_tool_use(
    payload: dict[str, Any],
    *,
    db_path: Path = DEFAULT_DB_PATH,
    repo_root: Path = REPO_ROOT,
) -> dict[str, str]:
    """Enforce deterministic role, vault, state, anti-spoiler, and >=90% gate rules."""
    role = extract_agent_role(payload)
    tool_name, tool_input = _extract_tool_name_and_input(payload)
    tool_lower = tool_name.lower()

    if tool_lower == "read_file":
        raw_path = _extract_path_arg(tool_input)
        rel_path = _normalize_rel_path(raw_path, repo_root)
        if rel_path == ".engine/hidden_tests" or rel_path.startswith(".engine/hidden_tests/"):
            if role not in HIDDEN_TESTS_AUTHORIZED_ROLES:
                return _deny(
                    f"Sealed vault '.engine/hidden_tests/' is unreadable for role={role!r} (fail-closed)."
                )
        return _allow()

    if tool_lower in ("write_file", "edit_file"):
        raw_path = _extract_path_arg(tool_input)
        rel_path = _normalize_rel_path(raw_path, repo_root)

        # (a) Block direct mutation of .engine/state/engine.db and WAL/SHM sidecars
        if rel_path in (
            ".engine/state/engine.db",
            ".engine/state/engine.db-wal",
            ".engine/state/engine.db-shm",
        ) or (
            rel_path.startswith(".engine/state/")
            and rel_path.endswith(("engine.db", "engine.db-wal", "engine.db-shm"))
        ):
            return _deny(
                "Direct mutation of .engine/state/engine.db or WAL/SHM sidecars is forbidden. "
                "Use .engine/scripts/*.py CLI subcommands."
            )

        # (b) Exclusive directory ownership (ADR-045)
        for prefix, owners in EXCLUSIVE_DIR_OWNERS:
            if rel_path.startswith(prefix) or rel_path == prefix.rstrip("/"):
                if prefix == "student/cards/" and role is None:
                    # Coordinator (role=None) is allowed for card_data.json and render_card.py card flow
                    # (HTML card targets remain gated in step (e) below).
                    if (
                        CARD_DATA_JSON_RE.match(rel_path)
                        or TOPIC_CARD_RE.match(rel_path)
                        or BOSS_CARD_RE.match(rel_path)
                        or rel_path in ("student/cards/index.html", "student/cards/gallery.html")
                    ):
                        break
                    return _deny(
                        f"Direct write to '{rel_path}' is outside allowed student/cards/ data/render targets."
                    )
                if role not in owners:
                    owner_desc = ", ".join(sorted(owners)) if owners else "deterministic scripts only"
                    return _deny(
                        f"Exclusive directory policy blocks role={role!r} from writing '{rel_path}' "
                        f"(authorized: {owner_desc})."
                    )

        # (c) Protect .engine/hidden_tests/ writes strictly to HIDDEN_TESTS_WRITE_AUTHORIZED_ROLES
        if rel_path == ".engine/hidden_tests" or rel_path.startswith(".engine/hidden_tests/"):
            if role not in HIDDEN_TESTS_WRITE_AUTHORIZED_ROLES:
                return _deny(
                    f"Writing to '.engine/hidden_tests/' is restricted to practice-architect (role={role!r})."
                )

        # (d) Anti-spoiler barrier in student/practices/
        if rel_path == "student/practices" or rel_path.startswith("student/practices/"):
            if role not in PRACTICE_WRITE_AUTHORIZED_ROLES:
                return _deny(
                    f"Anti-spoiler guard blocks role={role!r} from modifying student code in '{rel_path}'."
                )
            if rel_path.lower().endswith("/readme.md"):
                content = str(tool_input.get("Content") or tool_input.get("Replacement") or "")
                if content and _ANTI_SPOILER_RE.search(content):
                    return _deny(
                        f"Anti-spoiler guard blocked explicit solution section in practice README '{rel_path}'."
                    )

        # (e) Deterministic >= 90% mastery gate on lessons/pizarras and Mastery/Boss Cards
        lesson_match = LESSON_MD_RE.match(rel_path)
        if lesson_match:
            return _check_lesson_gate(db_path, lesson_match.group(1))

        topic_card_match = TOPIC_CARD_RE.match(rel_path)
        if topic_card_match:
            return _check_topic_card_gate(db_path, topic_card_match.group(1))

        boss_card_match = BOSS_CARD_RE.match(rel_path)
        if boss_card_match:
            return _check_boss_card_gate(db_path, int(boss_card_match.group(1)))

        return _allow()

    if tool_lower == "run_command":
        return _check_run_command(tool_input, role, repo_root)

    if tool_lower == "call_mcp_tool" or tool_lower.startswith("mcp_"):
        serialized = json.dumps(tool_input, ensure_ascii=False).lower()
        if "hidden_tests" in serialized or "engine.db" in serialized:
            return _deny("MCP access to protected .engine/ assets is forbidden.")
        return _allow()

    return _allow()


def handle_post_tool_use(
    payload: dict[str, Any],
    *,
    db_path: Path = DEFAULT_DB_PATH,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Run read-only post-write checks for vault frontmatter, card HTML, and DB state."""
    tool_name, tool_input = _extract_tool_name_and_input(payload)
    if tool_name.lower() not in ("write_file", "edit_file"):
        return {}

    raw_path = _extract_path_arg(tool_input)
    rel_path = _normalize_rel_path(raw_path, repo_root)
    issues: list[str] = []

    file_obj = _resolve_existing_file(raw_path, repo_root)
    text_content: str | None = None
    if file_obj is not None:
        try:
            text_content = file_obj.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text_content = None
    if text_content is None:
        raw_content = tool_input.get("Content")
        if not isinstance(raw_content, str):
            raw_content = tool_input.get("content")
        if isinstance(raw_content, str):
            text_content = raw_content

    if rel_path.startswith("student/vault/") and rel_path.lower().endswith(".md"):
        if text_content is not None:
            issues.extend(_validate_vault_frontmatter(text_content, path=rel_path))

    if rel_path.startswith("student/cards/") and rel_path.lower().endswith(".html"):
        if text_content is not None:
            issues.extend(_validate_card_html(text_content, path=rel_path))

    if db_path.is_file():
        state_report = validate_state.validate_database(db_path)
        if not state_report["ok"]:
            for err in state_report["errors"][:3]:
                issues.append(f"DB integrity: {err}")
        elif state_report.get("counts", {}).get("syllabus_topics", 0) > 0:
            dag_report = validate_dag.validate_dag(db_path)
            if not dag_report["ok"]:
                for err in dag_report["errors"][:3]:
                    issues.append(f"DAG integrity: {err}")

    if issues:
        bullet_list = "\n".join(f"- {item}" for item in issues)
        return _inject(f"[hook_guard PostToolUse] Validation warnings:\n{bullet_list}")
    return {}


def handle_pre_invocation(
    payload: dict[str, Any],
    *,
    db_path: Path = DEFAULT_DB_PATH,
    cache_dir: Path = PREINV_CACHE_DIR,
) -> dict[str, Any]:
    """Debounce PreInvocation context injection with SHA-256 cache in tempdir."""
    info = statusline.build_status_payload(db_path)
    summary = (
        f"[agy-learning] {info['line']} | mode={info['quota_mode']} | "
        f"next={info['next_command']}"
    )

    session_key = str(
        payload.get("conversationId")
        or payload.get("sessionId")
        or str(db_path.resolve())
    )
    key_hash = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
    state_digest = hashlib.sha256(summary.encode("utf-8")).hexdigest()
    cache_file = cache_dir / f"{key_hash}.sha256"

    try:
        if cache_file.is_file():
            previous = cache_file.read_text(encoding="utf-8", errors="replace").strip()
            if previous == state_digest:
                return {}
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(state_digest + "\n", encoding="utf-8", newline="\n")
    except OSError:
        # Fail-open on cache write errors without crashing the hook.
        return _inject(summary)

    return _inject(summary)


def handle_stop(payload: dict[str, Any] | None = None) -> dict[str, str]:
    """Stop hook MUST ALWAYS allow termination cleanly (ADR-037)."""
    _ = payload
    return _allow()


def dispatch_event(
    event: str,
    payload: dict[str, Any],
    *,
    db_path: Path = DEFAULT_DB_PATH,
    repo_root: Path = REPO_ROOT,
    cache_dir: Path = PREINV_CACHE_DIR,
) -> dict[str, Any]:
    """Dispatch a hook lifecycle event to its deterministic handler."""
    if event == "SessionStart":
        return handle_session_start(payload, db_path=db_path)
    if event == "PreToolUse":
        return handle_pre_tool_use(payload, db_path=db_path, repo_root=repo_root)
    if event == "PostToolUse":
        return handle_post_tool_use(payload, db_path=db_path, repo_root=repo_root)
    if event == "PreInvocation":
        return handle_pre_invocation(payload, db_path=db_path, cache_dir=cache_dir)
    if event == "Stop":
        return handle_stop(payload)
    return _allow()


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for hook_guard.py."""
    parser = argparse.ArgumentParser(
        prog="hook_guard.py",
        description="Deterministic lifecycle hook guard (6-role matrix v2.0.0) for agy learning.",
    )
    parser.add_argument(
        "--event",
        choices=("SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "Stop"),
        required=True,
        help="Hook lifecycle event name.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Optional override path to SQLite state database (for testing).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Optional override repository root directory (for testing).",
    )
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _read_stdin_payload() -> dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point — ALWAYS returns exit code 0 with strict protojson (ADR-011)."""
    _configure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        payload = _read_stdin_payload()
        response = dispatch_event(
            args.event,
            payload,
            db_path=args.db,
            repo_root=args.repo_root,
        )
    except SystemExit as exc:
        if exc.code in (None, 0):
            return 0
        response = _allow()
    except BaseException:
        # Strict ADR-011 resilience: never crash a hook with non-zero exit code.
        response = _allow()

    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
