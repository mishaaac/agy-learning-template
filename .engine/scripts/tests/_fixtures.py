"""Reusable isolated test fixtures for agy learning v2.0.0 engine scripts.

All fixtures operate exclusively on caller-provided temporary directories and
never read, copy, or mutate the host repository's `.engine/state/engine.db`
or `student/` directories (ADR-040). Standard library only (Python 3.10+).
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import db  # noqa: E402

_TIER_NAMES: tuple[tuple[int, str, str], ...] = (
    (0, "Foundations", "Core syntax, values, and basic tooling"),
    (1, "Control Flow", "Branching, iteration, and structured functions"),
    (2, "Data Modeling", "Composite structures, enums, and algebraic types"),
    (3, "Memory & Ownership", "Ownership, borrowing, lifetimes, and safety"),
    (4, "Abstraction", "Generics, traits, interfaces, and polymorphism"),
    (5, "Error & Resource Hygiene", "Recoverable errors, RAII, and invariants"),
    (6, "Concurrency", "Threads, message channels, and synchronization"),
    (7, "Async & I/O", "Async runtimes, futures, streams, and networking"),
    (8, "Architecture & Systems", "Unsafe boundaries, FFI, macros, and profiling"),
)

_DOMAIN_TOPICS: tuple[tuple[str, str, str], ...] = (
    ("Ownership Semantics", "Move semantics and single-owner memory safety", "Drop Order"),
    ("Borrow Checker", "Immutable and mutable reference exclusivity rules", "Lifetime Elision"),
    ("Pattern Matching", "Exhaustive destructuring over algebraic data types", "Match Guards"),
    ("Trait Bounds", "Static dispatch and zero-cost generic abstractions", "Associated Types"),
    ("Error Propagation", "Result combinators and structured error conversion", "Custom Error Types"),
    ("Async Runtime", "Cooperative multitasking with futures and executors", "Pinning Guarantees"),
    ("Concurrency Channels", "Message passing across worker threads without races", "Bounded Queues"),
    ("Iterator Pipelines", "Lazy functional transforms with zero heap allocation", "Custom Iterators"),
    ("Module Visibility", "Crate boundaries, privacy encapsulation, and re-exports", "Workspace Layout"),
    ("Smart Pointers", "Heap indirection, reference counting, and interior mutability", "Weak Cycles"),
)


def _sha256_hex(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def create_temp_db(tmp_dir: Path, name: str = "engine.db") -> Path:
    """Initialize a fresh virgin SQLite database inside `tmp_dir`."""
    db_path = Path(tmp_dir) / name
    db.init_db(db_path)
    return db_path


def build_sample_curriculum_payload(
    *,
    include_quarantined: bool = True,
    include_expansion: bool = True,
    ordered: bool = True,
) -> dict[str, Any]:
    """Build a valid multi-tier staging payload (Tiers 0-3, teaser, DLC expansion)."""
    books = [
        {
            "id": "book_core",
            "title": "Systems Programming Fundamentals",
            "author": "A. Systems",
            "raw_dir": "student/books/raw/core",
            "formatted_dir": "student/books/formatted/core",
            "metadata_json": {"edition": 2, "language": "Rust"},
        }
    ]
    chapters = [
        {
            "id": "ch_01",
            "book_id": "book_core",
            "relative_path": "01-variables.md",
            "stem": "01-variables",
            "sha256": _sha256_hex("book_core:01-variables.md"),
            "needs_llm_review": False,
            "formatted_at": "2026-12-19T12:00:00Z",
            "metadata_json": {"words": 1800},
        },
        {
            "id": "ch_02",
            "book_id": "book_core",
            "relative_path": "02-ownership.md",
            "stem": "02-ownership",
            "sha256": _sha256_hex("book_core:02-ownership.md"),
            "needs_llm_review": False,
            "formatted_at": "2026-12-19T12:05:00Z",
            "metadata_json": {"words": 2400},
        },
    ]
    concepts: list[dict[str, Any]] = [
        {
            "id": "c_vars",
            "slug": "variables-and-mutability",
            "title": "Variables and Mutability",
            "description": "Immutable bindings by default, shadowing, and scalar types.",
            "depth": "full",
            "status": "active",
            "source_book_id": "book_core",
            "source_refs_json": ["ch_01"],
        },
        {
            "id": "c_funcs",
            "slug": "functions-and-expressions",
            "title": "Functions and Expressions",
            "description": "Expression-oriented blocks, signatures, and return values.",
            "depth": "full",
            "status": "active",
            "source_book_id": "book_core",
            "source_refs_json": ["ch_01"],
        },
        {
            "id": "c_ctrl",
            "slug": "control-flow-branching",
            "title": "Control Flow and Loops",
            "description": "Conditional expressions, loop labels, and range iteration.",
            "depth": "full",
            "status": "active",
            "source_book_id": "book_core",
            "source_refs_json": ["ch_01"],
        },
        {
            "id": "c_own",
            "slug": "ownership-and-borrowing",
            "title": "Ownership and Borrowing",
            "description": "Deterministic memory management via move semantics and references.",
            "depth": "full",
            "status": "active",
            "source_book_id": "book_core",
            "source_refs_json": ["ch_02"],
        },
        {
            "id": "c_traits",
            "slug": "traits-and-generics",
            "title": "Traits and Generic Bounds",
            "description": "Shared behavior polymorphism with static dispatch guarantees.",
            "depth": "full",
            "status": "active",
            "source_book_id": "book_core",
            "source_refs_json": ["ch_02"],
        },
    ]
    subconcepts: list[dict[str, Any]] = [
        {
            "id": "sc_vars_1",
            "concept_id": "c_vars",
            "title": "Variable Shadowing",
            "description": "Rebinding an identifier with a new type or value.",
            "source_book_id": "book_core",
            "source_ref": "ch_01#shadowing",
            "sort_order": 1,
        },
        {
            "id": "sc_own_1",
            "concept_id": "c_own",
            "title": "Lifetime Elision",
            "description": "Compiler inference rules for reference lifetime parameters.",
            "source_book_id": "book_core",
            "source_ref": "ch_02#lifetimes",
            "sort_order": 1,
        },
        {
            "id": "sc_own_2",
            "concept_id": "c_own",
            "title": "Exclusive Mutable Borrows",
            "description": "Preventing data races at compile time via aliasing rules.",
            "source_book_id": "book_core",
            "source_ref": "ch_02#borrows",
            "sort_order": 2,
        },
    ]
    syllabus_tiers = [
        {"tier": t, "name": name, "description": desc}
        for t, name, desc in _TIER_NAMES[:4]
    ]
    syllabus_topics: list[dict[str, Any]] = [
        {
            "id": "t0_vars",
            "concept_id": "c_vars",
            "tier": 0,
            "order_index": 1,
            "title": "Variables and Mutability",
            "depth": "full",
            "status": "ready",
            "is_quarantined": 0,
        },
        {
            "id": "t0_funcs",
            "concept_id": "c_funcs",
            "tier": 0,
            "order_index": 2,
            "title": "Functions and Expressions",
            "depth": "full",
            "status": "locked",
            "is_quarantined": 0,
        },
        {
            "id": "t1_ctrl",
            "concept_id": "c_ctrl",
            "tier": 1,
            "order_index": 1,
            "title": "Control Flow and Loops",
            "depth": "full",
            "status": "locked",
            "is_quarantined": 0,
        },
        {
            "id": "t2_own",
            "concept_id": "c_own",
            "tier": 2,
            "order_index": 1,
            "title": "Ownership and Borrowing",
            "depth": "full",
            "status": "locked",
            "is_quarantined": 0,
            "parent_expansion_id": "exp_own_v1" if include_expansion else None,
        },
        {
            "id": "t3_traits",
            "concept_id": "c_traits",
            "tier": 3,
            "order_index": 1,
            "title": "Traits and Generic Bounds",
            "depth": "full",
            "status": "locked",
            "is_quarantined": 0,
        },
    ]
    topic_prerequisites: list[dict[str, str]] = [
        {"topic_id": "t0_funcs", "prerequisite_id": "t0_vars"},
        {"topic_id": "t1_ctrl", "prerequisite_id": "t0_funcs"},
        {"topic_id": "t2_own", "prerequisite_id": "t1_ctrl"},
        {"topic_id": "t3_traits", "prerequisite_id": "t2_own"},
    ]

    if include_quarantined:
        concepts.append(
            {
                "id": "c_async_teaser",
                "slug": "async-await-teaser",
                "title": "Async Await Preview",
                "description": "High-level teaser mention of futures deferred to later tier.",
                "depth": "teaser",
                "status": "active",
                "source_book_id": "book_core",
                "source_refs_json": ["ch_02"],
            }
        )
        syllabus_topics.append(
            {
                "id": "t3_async_teaser",
                "concept_id": "c_async_teaser",
                "tier": 3,
                "order_index": 2,
                "title": "Async Await Preview",
                "depth": "teaser",
                "status": "deferred_teaser",
                "is_quarantined": 1,
            }
        )

    expansions: list[dict[str, Any]] = []
    if include_expansion:
        expansions.append(
            {
                "id": "exp_own_v1",
                "parent_topic_id": "t2_own",
                "version": 1,
                "title": "Advanced Lifetimes DLC",
                "source_book_id": "book_core",
                "status": "locked",
                "prerequisite_topic_ids_json": ["t0_vars", "t1_ctrl"],
                "subconcepts_json": ["sc_own_1", "sc_own_2"],
            }
        )

    return {
        "books": books,
        "chapters": chapters,
        "concepts": concepts,
        "subconcepts": subconcepts,
        "syllabus_tiers": syllabus_tiers,
        "syllabus_topics": syllabus_topics,
        "topic_prerequisites": topic_prerequisites,
        "expansions": expansions,
        "meta": {
            "syllabus_ordered": ordered,
            "last_ordered_at": "2026-12-19T14:00:00Z" if ordered else None,
        },
    }


def build_large_curriculum_payload(
    topic_count: int = 160,
    book_count: int = 5,
) -> dict[str, Any]:
    """Generate a valid synthetic curriculum with >=150 active topics across Tiers 0-8."""
    if topic_count < 9:
        raise ValueError("topic_count must be at least 9 to cover Tiers 0-8.")
    if book_count < 1:
        raise ValueError("book_count must be at least 1.")

    quarantined_count = min(6, max(1, topic_count // 25))
    if topic_count >= 156:
        active_count = topic_count - quarantined_count
    else:
        active_count = topic_count
        quarantined_count = 0

    books: list[dict[str, Any]] = []
    chapters: list[dict[str, Any]] = []
    for b_idx in range(1, book_count + 1):
        book_id = f"book_{b_idx:02d}"
        books.append(
            {
                "id": book_id,
                "title": f"Reference Volume {b_idx}",
                "author": f"Author {b_idx}",
                "raw_dir": f"student/books/raw/{book_id}",
                "formatted_dir": f"student/books/formatted/{book_id}",
                "metadata_json": {"volume": b_idx},
            }
        )
        for ch_idx in range(1, 4):
            rel = f"{ch_idx:02d}-unit-{b_idx}-{ch_idx}.md"
            chapters.append(
                {
                    "id": f"ch_{b_idx:02d}_{ch_idx:02d}",
                    "book_id": book_id,
                    "relative_path": rel,
                    "stem": Path(rel).stem,
                    "sha256": _sha256_hex(f"{book_id}:{rel}"),
                    "needs_llm_review": False,
                    "formatted_at": "2026-12-19T14:00:00Z",
                    "metadata_json": {"chapter_number": ch_idx},
                }
            )

    syllabus_tiers = [
        {"tier": t, "name": name, "description": desc}
        for t, name, desc in _TIER_NAMES
    ]

    concepts: list[dict[str, Any]] = []
    subconcepts: list[dict[str, Any]] = []
    syllabus_topics: list[dict[str, Any]] = []
    topic_prerequisites: list[dict[str, str]] = []
    expansions: list[dict[str, Any]] = []

    topics_by_tier: dict[int, list[str]] = {t: [] for t in range(9)}

    for idx in range(active_count):
        tier = (idx * 9) // active_count
        tier = min(8, max(0, tier))
        order_in_tier = len(topics_by_tier[tier]) + 1
        book_id = books[idx % book_count]["id"]
        ch_id = chapters[idx % len(chapters)]["id"]

        domain_title, domain_desc, sub_label = _DOMAIN_TOPICS[idx % len(_DOMAIN_TOPICS)]
        topic_id = f"t{tier}_{order_in_tier:03d}"
        concept_id = f"c_{idx + 1:03d}"
        slug = f"tier-{tier}-topic-{idx + 1:03d}"

        concepts.append(
            {
                "id": concept_id,
                "slug": slug,
                "title": f"{domain_title} Unit {idx + 1}",
                "description": f"{domain_desc} (Tier {tier}, Module {idx + 1}).",
                "depth": "full",
                "status": "active",
                "source_book_id": book_id,
                "source_refs_json": [ch_id],
            }
        )
        subconcepts.append(
            {
                "id": f"sc_{idx + 1:03d}_a",
                "concept_id": concept_id,
                "title": f"{sub_label} Core {idx + 1}",
                "description": f"Applied drill for {sub_label.lower()} in tier {tier}.",
                "source_book_id": book_id,
                "source_ref": f"{ch_id}#sec-{order_in_tier}",
                "sort_order": 1,
            }
        )
        subconcepts.append(
            {
                "id": f"sc_{idx + 1:03d}_b",
                "concept_id": concept_id,
                "title": f"Edge Cases {idx + 1}",
                "description": f"Diagnostics and invariants for {domain_title.lower()}.",
                "source_book_id": book_id,
                "source_ref": f"{ch_id}#edge-{order_in_tier}",
                "sort_order": 2,
            }
        )

        syllabus_topics.append(
            {
                "id": topic_id,
                "concept_id": concept_id,
                "tier": tier,
                "order_index": order_in_tier,
                "title": f"{domain_title} #{idx + 1}",
                "depth": "full",
                "status": "ready" if tier == 0 and order_in_tier == 1 else "locked",
                "is_quarantined": 0,
            }
        )

        # Acyclic same-tier prerequisite (strictly earlier order_index in the same tier)
        if order_in_tier > 1:
            prev_same_tier = topics_by_tier[tier][-1]
            topic_prerequisites.append(
                {"topic_id": topic_id, "prerequisite_id": prev_same_tier}
            )

        # Monotonic cross-tier prerequisite from lower tier
        if tier > 0 and topics_by_tier[tier - 1]:
            lower_list = topics_by_tier[tier - 1]
            prereq_lower = lower_list[(order_in_tier - 1) % len(lower_list)]
            topic_prerequisites.append(
                {"topic_id": topic_id, "prerequisite_id": prereq_lower}
            )

        topics_by_tier[tier].append(topic_id)

    # Add quarantined teaser topics in upper tiers (isolated from active DAG)
    for q_idx in range(1, quarantined_count + 1):
        q_tier = 3 + ((q_idx - 1) % 6)
        book_id = books[(q_idx - 1) % book_count]["id"]
        q_concept_id = f"c_teaser_{q_idx:02d}"
        concepts.append(
            {
                "id": q_concept_id,
                "slug": f"deferred-teaser-{q_idx:02d}",
                "title": f"Deferred Teaser Topic {q_idx}",
                "description": "Early mention quarantined until full prerequisite coverage.",
                "depth": "teaser",
                "status": "active",
                "source_book_id": book_id,
                "source_refs_json": [chapters[0]["id"]],
            }
        )
        syllabus_topics.append(
            {
                "id": f"t_teaser_{q_idx:02d}",
                "concept_id": q_concept_id,
                "tier": q_tier,
                "order_index": 900 + q_idx,
                "title": f"Deferred Teaser {q_idx}",
                "depth": "teaser",
                "status": "deferred_teaser",
                "is_quarantined": 1,
            }
        )

    # Add valid DLC expansions attached to active topics in Tiers 1..8
    for exp_tier in range(1, 9):
        if not topics_by_tier[exp_tier]:
            continue
        parent_tid = topics_by_tier[exp_tier][0]
        prereq_tids = [topics_by_tier[0][0]]
        if exp_tier > 1 and topics_by_tier[exp_tier - 1]:
            prereq_tids.append(topics_by_tier[exp_tier - 1][0])
        expansions.append(
            {
                "id": f"exp_dlc_t{exp_tier}_v1",
                "parent_topic_id": parent_tid,
                "version": 1,
                "title": f"Tier {exp_tier} Deep Dive DLC",
                "source_book_id": books[exp_tier % book_count]["id"],
                "status": "locked",
                "prerequisite_topic_ids_json": prereq_tids,
                "subconcepts_json": [f"sc_{exp_tier:03d}_a"],
            }
        )

    return {
        "books": books,
        "chapters": chapters,
        "concepts": concepts,
        "subconcepts": subconcepts,
        "syllabus_tiers": syllabus_tiers,
        "syllabus_topics": syllabus_topics,
        "topic_prerequisites": topic_prerequisites,
        "expansions": expansions,
        "meta": {
            "syllabus_ordered": True,
            "last_ordered_at": "2026-12-19T14:15:00Z",
        },
    }


def run_script(
    script_name: str,
    args: list[str],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a script in `.engine/scripts/` using the current Python interpreter."""
    script_path = SCRIPTS_DIR / script_name
    return subprocess.run(
        [sys.executable, "-B", str(script_path), *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
