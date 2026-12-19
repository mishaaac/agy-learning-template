"""Raw book chapter cleaner and SHA-256 cached chunker (ADR-010, ADR-039).

Cleans raw chapters from `student/books/raw/<book>/*.txt|.md` into
`student/books/formatted/<book>/<stem>.md` (stripping standalone page numbers,
rejoining wrapped prose lines, heuristically fencing code blocks, and flagging
`needs_llm_review` on complex layouts). Uses SQLite `chapters.sha256` caching so
unchanged chapters are skipped in < 5 ms without DB or disk writes.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
SUPPORTED_EXTS: frozenset[str] = frozenset({".txt", ".md"})

_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-–—|]*\s*\d{1,4}\s*[-–—|]*|(?:page|p[aá]gina|p\.)\s*\d{1,4}(?:\s*(?:of|de)\s*\d{1,4})?)\s*$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s+\S+|(?:chapter|cap[ií]tulo)\s+\d+[:.\s-]*.*$)", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+\S+")
_CODE_LINE_RE = re.compile(
    r"^(?: {4,}|\t+)(?=\S)|^\s*(?:def\s+\w+\s*\(|fn\s+\w+\s*\(|func\s+\w+\s*\(|class\s+\w+|import\s+\w+|from\s+\w+\s+import\b|let\s+(?:mut\s+)?\w+\s*=|const\s+\w+\s*=|return\s+\S+|pub\s+fn\b|package\s+\w+|#include\s*<).*"
)
_CODE_PUNCT_RE = re.compile(r"[{};]\s*$|\b(?:=>|->|::)\b")
_COMPLEX_TABLE_RE = re.compile(r"(?:\|.*\|.*\|)|(?:\+---+\+)|(?: {3,}\S+ {3,}\S+ {3,}\S+)")
_COMPLEX_MATH_RE = re.compile(r"\$\$|\\(?:frac|sum|int|alpha|beta|sigma|sqrt)\b")
_COMPLEX_FIG_RE = re.compile(r"(?i)^\s*(?:figure|fig\.|diagram|table|tabla|cuadro)\s+\d+")


def _checkpoint_and_close(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _is_code_line(line: str) -> bool:
    if not line.strip():
        return False
    if _CODE_LINE_RE.match(line):
        return True
    stripped = line.strip()
    if len(stripped) <= 100 and _CODE_PUNCT_RE.search(stripped) and not stripped.endswith((".", "?", "!")):
        # Avoid matching ordinary prose containing a semicolon.
        if stripped.endswith(";") and stripped.count(" ") <= 8:
            return True
        if stripped.endswith("{") or stripped == "}" or "=>" in stripped or "::" in stripped:
            return True
    return False


def clean_chapter_text(raw_text: str) -> tuple[str, dict[str, Any]]:
    """Clean raw book text into structured Markdown and detect `needs_llm_review`."""
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    has_ocr_garbage = ("\ufffd" in normalized) or ("\x0c" in normalized)
    normalized = normalized.replace("\x0c", "\n")

    raw_lines = normalized.split("\n")
    page_numbers_removed = 0
    filtered_lines: list[str] = []
    for line in raw_lines:
        if _PAGE_NUM_RE.match(line):
            page_numbers_removed += 1
            continue
        filtered_lines.append(line.rstrip())

    # Heuristic complexity detection for `needs_llm_review`
    table_lines = sum(1 for ln in filtered_lines if _COMPLEX_TABLE_RE.search(ln))
    math_hits = len(_COMPLEX_MATH_RE.findall(normalized))
    figure_hits = sum(1 for ln in filtered_lines if _COMPLEX_FIG_RE.match(ln))
    non_empty = [ln for ln in filtered_lines if ln.strip()]
    short_fragments = sum(1 for ln in non_empty if len(ln.strip()) <= 18)
    fragment_ratio = (short_fragments / len(non_empty)) if non_empty else 0.0

    review_reasons: list[str] = []
    if has_ocr_garbage:
        review_reasons.append("ocr_control_or_replacement_chars")
    if table_lines >= 3:
        review_reasons.append("complex_table_or_columns")
    if math_hits >= 2:
        review_reasons.append("latex_math_blocks")
    if figure_hits >= 2:
        review_reasons.append("dense_figures_or_diagrams")
    if len(non_empty) >= 12 and fragment_ratio >= 0.65:
        review_reasons.append("high_fragmented_line_ratio")

    # Reconstruct clean Markdown: respect existing fences, fence detected code runs, join wrapped prose.
    out_blocks: list[str] = []
    prose_buf: list[str] = []
    code_buf: list[str] = []
    in_existing_fence = False
    code_blocks_fenced = 0

    def flush_prose() -> None:
        if not prose_buf:
            return
        merged = prose_buf[0].strip()
        for nxt in prose_buf[1:]:
            part = nxt.strip()
            if merged.endswith("-") and len(merged) >= 2 and merged[-2].isalpha() and part and part[0].isalpha():
                merged = merged[:-1] + part
            else:
                merged = f"{merged} {part}"
        out_blocks.append(merged)
        prose_buf.clear()

    def flush_code() -> None:
        nonlocal code_blocks_fenced
        if not code_buf:
            return
        min_indent = min(
            (len(ln) - len(ln.lstrip(" \t")) for ln in code_buf if ln.strip()),
            default=0,
        )
        dedented = [
            ln[min_indent:] if len(ln) >= min_indent else ln.lstrip(" \t")
            for ln in code_buf
        ]
        out_blocks.append("```\n" + "\n".join(dedented) + "\n```")
        code_blocks_fenced += 1
        code_buf.clear()

    for line in filtered_lines:
        stripped = line.strip()

        if stripped.startswith("```"):
            flush_prose()
            flush_code()
            in_existing_fence = not in_existing_fence
            out_blocks.append(line)
            continue

        if in_existing_fence:
            out_blocks.append(line)
            continue

        if not stripped:
            flush_prose()
            flush_code()
            continue

        if _HEADING_RE.match(line):
            flush_prose()
            flush_code()
            heading_txt = stripped if stripped.startswith("#") else f"## {stripped}"
            out_blocks.append(heading_txt)
            continue

        if _LIST_ITEM_RE.match(line):
            flush_prose()
            flush_code()
            out_blocks.append(re.sub(r"^\s*•\s+", "- ", line))
            continue

        if _is_code_line(line):
            flush_prose()
            code_buf.append(line)
            continue

        flush_code()
        prose_buf.append(line)

    flush_prose()
    flush_code()

    cleaned_md = "\n\n".join(out_blocks).rstrip() + "\n"
    meta = {
        "page_numbers_removed": page_numbers_removed,
        "code_blocks_fenced": code_blocks_fenced,
        "needs_llm_review": len(review_reasons) > 0,
        "review_reasons": review_reasons,
        "word_count": len(re.findall(r"\w+", cleaned_md)),
    }
    return cleaned_md, meta


def _chapter_id(book_slug: str, relative_path: str) -> str:
    digest = hashlib.sha256(f"{book_slug}:{relative_path}".encode("utf-8")).hexdigest()[:12]
    return f"ch_{book_slug}_{digest}"


def chunk_books(
    db_path: Path | str = db.DEFAULT_DB_PATH,
    *,
    repo_root: Path | str = REPO_ROOT,
    book: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Clean raw book chapters with SQLite SHA-256 caching (`skipped_unchanged`)."""
    started = time.perf_counter()
    root = Path(repo_root)
    raw_root = root / "student" / "books" / "raw"
    formatted_root = root / "student" / "books" / "formatted"

    if not raw_root.is_dir():
        return {
            "ok": True,
            "command": "chunk_book",
            "dry_run": dry_run,
            "books_processed": [],
            "processed": 0,
            "skipped_unchanged": 0,
            "needs_llm_review_count": 0,
            "chapters": [],
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }

    if book:
        book_dirs = [raw_root / book]
        if not book_dirs[0].is_dir():
            raise FileNotFoundError(f"Raw book directory not found: {book_dirs[0]}")
    else:
        book_dirs = [
            d for d in sorted(raw_root.iterdir())
            if d.is_dir() and not d.name.startswith(".")
        ]

    # 1. Read existing chapter hashes strictly read-only (0 sidecars)
    existing_hashes: dict[tuple[str, str], str] = {}
    existing_books: set[str] = set()
    db_file = Path(db_path)
    if db_file.is_file():
        with closing(db.connect(db_file, readonly=True)) as conn:
            for row in conn.execute("SELECT id FROM books").fetchall():
                existing_books.add(str(row["id"]))
            for row in conn.execute(
                "SELECT book_id, relative_path, sha256 FROM chapters"
            ).fetchall():
                if row["sha256"]:
                    existing_hashes[(str(row["book_id"]), str(row["relative_path"]))] = str(row["sha256"])

    to_write: list[dict[str, Any]] = []
    chapter_reports: list[dict[str, Any]] = []
    skipped_unchanged = 0
    needs_review_count = 0

    for b_dir in book_dirs:
        book_id = b_dir.name
        raw_files = [
            f for f in sorted(b_dir.rglob("*"))
            if f.is_file() and f.suffix.lower() in SUPPORTED_EXTS
        ]
        for raw_file in raw_files:
            rel_posix = raw_file.relative_to(b_dir).as_posix()
            raw_bytes = raw_file.read_bytes()
            sha = hashlib.sha256(raw_bytes).hexdigest()
            stem = raw_file.stem
            out_rel = raw_file.relative_to(b_dir).with_suffix(".md")
            out_path = formatted_root / book_id / out_rel

            cached_sha = existing_hashes.get((book_id, rel_posix))
            if cached_sha == sha and out_path.is_file():
                skipped_unchanged += 1
                chapter_reports.append(
                    {
                        "book_id": book_id,
                        "relative_path": rel_posix,
                        "stem": stem,
                        "sha256": sha,
                        "status": "skipped_unchanged",
                        "needs_llm_review": False,
                        "output_path": out_path.relative_to(root).as_posix(),
                    }
                )
                continue

            raw_text = raw_bytes.decode("utf-8", errors="replace")
            cleaned_md, meta = clean_chapter_text(raw_text)
            needs_review = bool(meta["needs_llm_review"])
            if needs_review:
                needs_review_count += 1

            item = {
                "id": _chapter_id(book_id, rel_posix),
                "book_id": book_id,
                "relative_path": rel_posix,
                "stem": stem,
                "sha256": sha,
                "needs_llm_review": needs_review,
                "metadata": meta,
                "cleaned_md": cleaned_md,
                "out_path": out_path,
                "out_rel_repo": out_path.relative_to(root).as_posix(),
            }
            to_write.append(item)
            chapter_reports.append(
                {
                    "book_id": book_id,
                    "relative_path": rel_posix,
                    "stem": stem,
                    "sha256": sha,
                    "status": "would_format" if dry_run else "formatted",
                    "needs_llm_review": needs_review,
                    "review_reasons": meta["review_reasons"],
                    "output_path": item["out_rel_repo"],
                }
            )

    # 2. Persist formatted files & SQLite chapter cache ONLY when not dry_run and changes exist
    if not dry_run and to_write:
        now_iso = db.utc_now_iso()
        for item in to_write:
            db.atomic_write_text(item["out_path"], item["cleaned_md"])

        if db_file.is_file():
            conn = db.connect(db_file, readonly=False)
            try:
                with db.transaction(conn):
                    touched_books = sorted({item["book_id"] for item in to_write})
                    for bid in touched_books:
                        if bid not in existing_books:
                            conn.execute(
                                """
                                INSERT INTO books (
                                    id, title, author, raw_dir, formatted_dir, added_at, metadata_json
                                ) VALUES (?, ?, NULL, ?, ?, ?, '{}')
                                ON CONFLICT(id) DO NOTHING
                                """,
                                (
                                    bid,
                                    bid.replace("-", " ").replace("_", " ").title(),
                                    f"student/books/raw/{bid}",
                                    f"student/books/formatted/{bid}",
                                    now_iso,
                                ),
                            )
                    for item in to_write:
                        conn.execute(
                            """
                            INSERT INTO chapters (
                                id, book_id, relative_path, stem, sha256,
                                needs_llm_review, formatted_at, metadata_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(book_id, relative_path) DO UPDATE SET
                                stem = excluded.stem,
                                sha256 = excluded.sha256,
                                needs_llm_review = excluded.needs_llm_review,
                                formatted_at = excluded.formatted_at,
                                metadata_json = excluded.metadata_json
                            """,
                            (
                                item["id"],
                                item["book_id"],
                                item["relative_path"],
                                item["stem"],
                                item["sha256"],
                                1 if item["needs_llm_review"] else 0,
                                now_iso,
                                json.dumps(item["metadata"], ensure_ascii=False, sort_keys=True),
                            ),
                        )
                    conn.execute("UPDATE meta SET updated_at = ? WHERE id = 1", (now_iso,))
            finally:
                _checkpoint_and_close(conn)

    return {
        "ok": True,
        "command": "chunk_book",
        "dry_run": dry_run,
        "books_processed": [d.name for d in book_dirs],
        "processed": len(to_write),
        "skipped_unchanged": skipped_unchanged,
        "needs_llm_review_count": needs_review_count,
        "chapters": chapter_reports,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for chunk_book.py."""
    parser = argparse.ArgumentParser(
        prog="chunk_book.py",
        description="Clean raw chapters to formatted Markdown with SQLite SHA-256 caching.",
    )
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH, help="SQLite DB path.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Repository root path.")
    parser.add_argument("--book", default=None, help="Optional book folder slug under student/books/raw/.")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without writing files or SQLite.")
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
    """CLI entry point for chunk_book.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        result = chunk_books(
            args.db,
            repo_root=args.repo_root,
            book=args.book,
            dry_run=args.dry_run,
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
        mode = "dry-run" if result["dry_run"] else "applied"
        sys.stdout.write(
            f"Chunk book ({mode}): processed={result['processed']} "
            f"skipped_unchanged={result['skipped_unchanged']} "
            f"needs_llm_review={result['needs_llm_review_count']} "
            f"({result['elapsed_ms']} ms)\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
