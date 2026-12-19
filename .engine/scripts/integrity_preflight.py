"""Anti-copy / anti-LLM conceptual defense preflight analyzer (ADR-039, ADR-044).

Combines structural / LLM cliché heuristics with 3-gram and 5-gram containment
overlap against the topic chalkboard (`student/vault/pizarras/<slug>.md`,
excluding YAML frontmatter and fenced code blocks). Guarantees compact valid
JSON output strictly `<= 2048` bytes with exact contractual keys.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
MAX_REPORT_BYTES: int = 2048

_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", re.DOTALL)
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_TOKEN_RE = re.compile(r"[a-z0-9áéíóúüñ]+", re.IGNORECASE)

_MD_HEADING_RE = re.compile(r"(?m)^\s*#{2,6}\s+\S+")
_BOLD_BULLET_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+\.)\s+\*\*[^*\n]+\*\*\s*:")
_BULLET_LINE_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+\.)\s+\S+")

_LLM_CLICHES: tuple[str, ...] = (
    "en conclusión",
    "en resumen",
    "es importante destacar",
    "cabe mencionar",
    "cabe señalar",
    "a continuación",
    "en términos sencillos",
    "en esencia",
    "por otro lado",
    "en síntesis",
    "en definitiva",
    "como podemos observar",
    "desglosemos",
    "puntos clave",
    "in conclusion",
    "to summarize",
    "it is important to note",
    "delve into",
    "let's break",
    "key takeaways",
    "here's a breakdown",
    "in essence",
    "furthermore",
    "moreover",
)


def strip_chalkboard_noise(markdown_text: str) -> str:
    """Remove YAML frontmatter and fenced code blocks from chalkboard markdown."""
    normalized = markdown_text.replace("\r\n", "\n").replace("\r", "\n")
    no_fm = _FRONTMATTER_RE.sub("", normalized, count=1)
    no_code = _FENCED_CODE_RE.sub(" ", no_fm)
    return no_code


def _tokenize(text: str) -> list[str]:
    return [tok.lower() for tok in _TOKEN_RE.findall(text)]


def _ngrams(tokens: Sequence[str], n: int) -> set[tuple[str, ...]]:
    if len(tokens) < n:
        return set()
    return {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def compute_ngram_overlap(answer_text: str, chalkboard_text: str) -> dict[str, float]:
    """Compute 3-gram and 5-gram containment ratio of `answer_text` in `chalkboard_text`."""
    ans_tokens = _tokenize(answer_text)
    ref_tokens = _tokenize(strip_chalkboard_noise(chalkboard_text))

    ans_3 = _ngrams(ans_tokens, 3)
    ref_3 = _ngrams(ref_tokens, 3)
    ans_5 = _ngrams(ans_tokens, 5)
    ref_5 = _ngrams(ref_tokens, 5)

    ratio_3 = (len(ans_3 & ref_3) / len(ans_3)) if ans_3 else 0.0
    ratio_5 = (len(ans_5 & ref_5) / len(ans_5)) if ans_5 else 0.0

    return {
        "trigram_ratio": round(ratio_3, 4),
        "fivegram_ratio": round(ratio_5, 4),
    }


def _resolve_chalkboard_path(
    repo_root: Path,
    topic: str | None,
    explicit_chalkboard: Path | None,
) -> Path | None:
    if explicit_chalkboard is not None:
        return explicit_chalkboard if explicit_chalkboard.is_file() else None
    if not topic:
        return None
    pizarras_dir = repo_root / "student" / "vault" / "pizarras"
    for cand in (topic, topic.replace("-", "_"), topic.replace("_", "-")):
        p = pizarras_dir / f"{cand}.md"
        if p.is_file():
            return p
    return None


def _serialize_compact(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _fit_2048_budget(payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    payload["payload_bytes"] = 0
    raw = _serialize_compact(payload)
    for _ in range(6):
        size = len(raw)
        if payload["payload_bytes"] == size:
            break
        payload["payload_bytes"] = size
        raw = _serialize_compact(payload)

    while len(raw) > MAX_REPORT_BYTES and payload.get("signals"):
        payload["signals"] = payload["signals"][:-1]
        payload["payload_bytes"] = 0
        raw = _serialize_compact(payload)
        for _ in range(4):
            size = len(raw)
            if payload["payload_bytes"] == size:
                break
            payload["payload_bytes"] = size
            raw = _serialize_compact(payload)

    return payload, raw


def analyze_integrity(
    answer_text: str,
    *,
    repo_root: Path = REPO_ROOT,
    topic: str | None = None,
    chalkboard_path: Path | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Analyze a conceptual defense answer and return a compact `<= 2048` byte report."""
    if not isinstance(answer_text, str) or not answer_text.strip():
        raise ValueError("Answer text must be non-empty.")

    clean_answer = answer_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    lower_answer = clean_answer.lower()
    words = _tokenize(clean_answer)
    word_count = len(words)

    signals: list[str] = []
    llm_score = 0

    # 1. Structural LLM heuristics
    headings = len(_MD_HEADING_RE.findall(clean_answer))
    bold_bullets = len(_BOLD_BULLET_RE.findall(clean_answer))
    bullets = len(_BULLET_LINE_RE.findall(clean_answer))
    em_dashes = clean_answer.count("—")

    if headings >= 1:
        signals.append("markdown_headings")
        llm_score += 22 if headings >= 2 else 14
    if bold_bullets >= 2:
        signals.append("formal_bold_bullets")
        llm_score += 24
    elif bullets >= 4:
        signals.append("dense_bullet_list")
        llm_score += 14
    if em_dashes >= 3:
        signals.append("em_dash_overuse")
        llm_score += 10

    matched_cliches = [phrase for phrase in _LLM_CLICHES if phrase in lower_answer]
    if matched_cliches:
        signals.append(f"llm_cliches:{len(matched_cliches)}")
        llm_score += min(45, 18 * len(matched_cliches))

    # 2. Chalkboard 3-gram & 5-gram containment overlap
    resolved_cb = _resolve_chalkboard_path(repo_root, topic, chalkboard_path)
    chalkboard_found = resolved_cb is not None
    if resolved_cb is not None:
        cb_text = resolved_cb.read_text(encoding="utf-8", errors="replace")
        overlap_vals = compute_ngram_overlap(clean_answer, cb_text)
    else:
        overlap_vals = {"trigram_ratio": 0.0, "fivegram_ratio": 0.0}

    tri = overlap_vals["trigram_ratio"]
    five = overlap_vals["fivegram_ratio"]

    overlap_score = 0
    if five >= 0.18:
        signals.append("high_5gram_overlap")
        overlap_score += 55
    elif five >= 0.08:
        signals.append("moderate_5gram_overlap")
        overlap_score += 28

    if tri >= 0.35:
        signals.append("high_3gram_overlap")
        overlap_score += 40
    elif tri >= 0.18:
        signals.append("moderate_3gram_overlap")
        overlap_score += 20

    total_score = min(100, llm_score + overlap_score)

    if (
        total_score >= 55
        or five >= 0.18
        or tri >= 0.35
        or llm_score >= 50
    ):
        risk_level = "high"
        recommended_action = "invalidate_and_reprobe_new_questions"
    elif total_score >= 25 or five >= 0.08 or tri >= 0.18:
        risk_level = "medium"
        recommended_action = "probe_with_followup"
    else:
        risk_level = "low"
        recommended_action = "accept_proceed"

    report: dict[str, Any] = {
        "ok": True,
        "topic": topic,
        "risk_level": risk_level,
        "recommended_action": recommended_action,
        "score": total_score,
        "word_count": word_count,
        "overlap": {
            "chalkboard_found": chalkboard_found,
            "trigram_ratio": tri,
            "fivegram_ratio": five,
        },
        "signals": signals[:12],
    }
    return _fit_2048_budget(report)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for integrity_preflight.py."""
    parser = argparse.ArgumentParser(
        prog="integrity_preflight.py",
        description="Compact anti-copy / anti-LLM preflight analyzer (ADR-039, ADR-044).",
    )
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Repository root path.")
    parser.add_argument("--topic", default=None, help="Topic slug to locate chalkboard.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--answer", default=None, help="Student conceptual answer text.")
    group.add_argument("--answer-file", type=Path, default=None, help="Path to text file with student answer.")
    parser.add_argument("--chalkboard", type=Path, default=None, help="Optional explicit chalkboard markdown path.")
    parser.add_argument("--json", action="store_true", help="Emit compact JSON output (<= 2048 bytes).")
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for integrity_preflight.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.answer_file is not None:
            if not args.answer_file.is_file():
                raise FileNotFoundError(f"Answer file not found: {args.answer_file}")
            answer_text = args.answer_file.read_text(encoding="utf-8")
        else:
            answer_text = str(args.answer or "")

        report, compact_bytes = analyze_integrity(
            answer_text,
            repo_root=args.repo_root,
            topic=args.topic,
            chalkboard_path=args.chalkboard,
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        err = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if args.json:
            sys.stderr.write(json.dumps(err, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(compact_bytes.decode("utf-8") + "\n")
    else:
        ov = report["overlap"]
        sys.stdout.write(
            f"Integrity preflight: risk={report['risk_level']} score={report['score']} "
            f"action={report['recommended_action']} "
            f"overlap(3g={ov['trigram_ratio']}, 5g={ov['fivegram_ratio']}) "
            f"bytes={report['payload_bytes']}/{MAX_REPORT_BYTES}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
