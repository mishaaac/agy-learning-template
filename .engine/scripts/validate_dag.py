"""SQLite-only curriculum and topological DAG validator for agy learning v2.0.0.

Enforces Universal Tier Ladder (0-8), strict teaser/overview quarantine, DLC
expansion integrity, and DAG acyclicity via deterministic Kahn topological sort
with exact DFS cycle reconstruction. Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import heapq
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Iterator, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402

_REQUIRED_TABLES: tuple[str, ...] = (
    "meta",
    "concepts",
    "syllabus_tiers",
    "syllabus_topics",
    "topic_prerequisites",
    "expansions",
)


def _topic_sort_key(topic: dict[str, Any]) -> tuple[int, int, str]:
    tier = topic.get("tier")
    order_index = topic.get("order_index")
    safe_tier = tier if isinstance(tier, int) and not isinstance(tier, bool) else 999
    safe_order = (
        order_index
        if isinstance(order_index, int) and not isinstance(order_index, bool)
        else 0
    )
    return (safe_tier, safe_order, str(topic["id"]))


def _canonicalize_cycle(cycle_nodes: list[str]) -> list[str]:
    """Rotate a directed cycle so the lexicographically smallest node leads."""
    if not cycle_nodes:
        return []
    min_idx = min(range(len(cycle_nodes)), key=lambda i: cycle_nodes[i])
    rotated = cycle_nodes[min_idx:] + cycle_nodes[:min_idx]
    return rotated + [rotated[0]]


def _reconstruct_cycles_dfs(
    remaining_nodes: list[str],
    dependents: dict[str, set[str]],
    existing_cycles: list[list[str]],
) -> list[list[str]]:
    """Reconstruct exact directed cycles deterministically from unvisited Kahn nodes."""
    white, gray, black = 0, 1, 2
    remaining_sorted = sorted(remaining_nodes)
    remaining_set = set(remaining_sorted)
    color: dict[str, int] = {node: white for node in remaining_sorted}

    cycles: list[list[str]] = list(existing_cycles)
    seen_keys: set[tuple[str, ...]] = {tuple(cycle) for cycle in cycles}

    for start in remaining_sorted:
        if color[start] != white:
            continue

        color[start] = gray
        path: list[str] = [start]
        pos: dict[str, int] = {start: 0}
        first_neighbors = sorted(
            nxt for nxt in dependents.get(start, set()) if nxt in remaining_set and nxt != start
        )
        stack: list[tuple[str, Iterator[str]]] = [(start, iter(first_neighbors))]

        while stack:
            node, neighbor_iter = stack[-1]
            try:
                nxt = next(neighbor_iter)
            except StopIteration:
                stack.pop()
                path.pop()
                pos.pop(node, None)
                color[node] = black
                continue

            if color[nxt] == gray:
                canonical = _canonicalize_cycle(path[pos[nxt] :])
                key = tuple(canonical)
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    cycles.append(canonical)
            elif color[nxt] == white:
                color[nxt] = gray
                pos[nxt] = len(path)
                path.append(nxt)
                nxt_neighbors = sorted(
                    cand
                    for cand in dependents.get(nxt, set())
                    if cand in remaining_set and cand != nxt
                )
                stack.append((nxt, iter(nxt_neighbors)))

    cycles.sort(key=tuple)
    return cycles


def _missing_report(path: Path, error_message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "missing",
        "db_path": str(path),
        "topic_count": 0,
        "active_topic_count": 0,
        "quarantined_count": 0,
        "expansion_count": 0,
        "tiers_present": [],
        "topological_order": [],
        "cycles": [],
        "errors": [error_message],
        "warnings": [],
    }


def validate_dag(db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, Any]:
    """Validate curriculum tier rules, teaser quarantine, DLC integrity, and DAG acyclicity."""
    path = Path(db_path)
    if not path.is_file():
        return _missing_report(path, f"Database file not found: {path}")

    errors: list[str] = []
    warnings: list[str] = []

    try:
        with closing(db.connect(path, readonly=True)) as conn:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            present_tables = set(db.list_logical_tables(conn))
            missing_tables = [t for t in _REQUIRED_TABLES if t not in present_tables]
            if missing_tables:
                return {
                    "ok": False,
                    "status": "invalid",
                    "db_path": str(path),
                    "topic_count": 0,
                    "active_topic_count": 0,
                    "quarantined_count": 0,
                    "expansion_count": 0,
                    "tiers_present": [],
                    "topological_order": [],
                    "cycles": [],
                    "errors": [
                        "Missing required curriculum table(s): "
                        + ", ".join(missing_tables)
                    ],
                    "warnings": [],
                }

            meta_row = conn.execute(
                "SELECT syllabus_ordered FROM meta WHERE id = 1"
            ).fetchone()
            tier_rows = conn.execute(
                "SELECT tier FROM syllabus_tiers ORDER BY tier ASC"
            ).fetchall()
            concept_rows = conn.execute(
                "SELECT id, depth FROM concepts ORDER BY id ASC"
            ).fetchall()
            topic_rows = conn.execute(
                """
                SELECT id, concept_id, tier, order_index, title, depth,
                       status, is_quarantined, parent_expansion_id
                FROM syllabus_topics
                ORDER BY tier ASC, order_index ASC, id ASC
                """
            ).fetchall()
            prereq_rows = conn.execute(
                """
                SELECT topic_id, prerequisite_id
                FROM topic_prerequisites
                ORDER BY topic_id ASC, prerequisite_id ASC
                """
            ).fetchall()
            expansion_rows = conn.execute(
                """
                SELECT id, parent_topic_id, version, title, status,
                       prerequisite_topic_ids_json
                FROM expansions
                ORDER BY parent_topic_id ASC, version ASC, id ASC
                """
            ).fetchall()
    except (FileNotFoundError, sqlite3.DatabaseError, OSError) as exc:
        return _missing_report(
            path,
            f"Database file is unreadable or not a valid SQLite database "
            f"({type(exc).__name__}): {exc}",
        )

    topics = [dict(row) for row in topic_rows]
    expansions = [dict(row) for row in expansion_rows]
    registered_tiers = {
        row["tier"]
        for row in tier_rows
        if isinstance(row["tier"], int) and not isinstance(row["tier"], bool)
    }
    concepts_by_id = {str(row["id"]): dict(row) for row in concept_rows}

    if meta_row is None:
        errors.append("Database singleton 'meta' (id=1) is missing.")
        syllabus_ordered = None
    else:
        syllabus_ordered = meta_row["syllabus_ordered"]

    # Virgin / empty syllabus handling
    if len(topics) == 0:
        if len(expansions) > 0:
            errors.append(
                f"Syllabus has 0 topics in syllabus_topics but {len(expansions)} expansion(s) exist."
            )
        if len(prereq_rows) > 0:
            errors.append(
                f"Syllabus has 0 topics in syllabus_topics but {len(prereq_rows)} prerequisite edge(s) exist."
            )
        if syllabus_ordered == 1:
            errors.append(
                "Syllabus has 0 topics in syllabus_topics while meta.syllabus_ordered is 1."
            )
        elif syllabus_ordered not in (0, None):
            errors.append(
                f"Invalid meta.syllabus_ordered value: {syllabus_ordered!r} (expected 0 or 1)."
            )

        if errors:
            return {
                "ok": False,
                "status": "invalid",
                "db_path": str(path),
                "topic_count": 0,
                "active_topic_count": 0,
                "quarantined_count": 0,
                "expansion_count": len(expansions),
                "tiers_present": [],
                "topological_order": [],
                "cycles": [],
                "errors": errors,
                "warnings": warnings,
            }
        return {
            "ok": True,
            "status": "empty_syllabus",
            "db_path": str(path),
            "topic_count": 0,
            "active_topic_count": 0,
            "quarantined_count": 0,
            "expansion_count": 0,
            "tiers_present": [],
            "topological_order": [],
            "cycles": [],
            "errors": [],
            "warnings": [],
        }

    all_topics_by_id: dict[str, dict[str, Any]] = {str(t["id"]): t for t in topics}
    active_topics_by_id: dict[str, dict[str, Any]] = {}
    quarantined_topics_by_id: dict[str, dict[str, Any]] = {}

    # 1. Classify topics, enforce Universal Tier Ladder (0-8), and strict quarantine
    for topic in topics:
        tid = str(topic["id"])
        tier = topic["tier"]
        depth = topic["depth"]
        status = topic["status"]
        is_q = topic["is_quarantined"]
        concept_id = topic["concept_id"]

        if is_q not in (0, 1):
            errors.append(
                f"Topic '{tid}' has invalid is_quarantined={is_q!r} (expected 0 or 1)."
            )

        if is_q == 1:
            quarantined_topics_by_id[tid] = topic
            if depth != "teaser":
                errors.append(
                    f"Quarantined topic '{tid}' must have depth='teaser', found {depth!r}."
                )
            if status != "deferred_teaser":
                errors.append(
                    f"Quarantined topic '{tid}' must have status='deferred_teaser', "
                    f"found {status!r}."
                )
        else:
            active_topics_by_id[tid] = topic
            if (
                isinstance(tier, bool)
                or not isinstance(tier, int)
                or not (0 <= tier <= 8)
            ):
                errors.append(
                    f"Active topic '{tid}' has invalid tier {tier!r} (must be integer in 0..8)."
                )
            elif tier not in registered_tiers:
                errors.append(
                    f"Active topic '{tid}' references unregistered tier {tier} "
                    "(missing in syllabus_tiers)."
                )

            if depth in ("teaser", "overview"):
                errors.append(
                    f"Quarantine leak: active topic '{tid}' has forbidden depth {depth!r} "
                    "(teaser/overview topics must be quarantined or promoted to 'full')."
                )
            elif depth != "full":
                errors.append(
                    f"Active topic '{tid}' has unrecognized depth {depth!r} (expected 'full')."
                )

            if status == "deferred_teaser":
                errors.append(
                    f"Quarantine violation: active topic '{tid}' has status='deferred_teaser' "
                    "while is_quarantined=0."
                )

            if concept_id is not None:
                cid = str(concept_id)
                concept = concepts_by_id.get(cid)
                if concept is None:
                    errors.append(
                        f"Active topic '{tid}' references missing concept_id '{cid}'."
                    )
                elif concept["depth"] != "full":
                    errors.append(
                        f"Quarantine leak via concepts: active topic '{tid}' points to "
                        f"concept '{cid}' with depth={concept['depth']!r} (expected 'full')."
                    )

    tiers_present = sorted(
        {
            int(t["tier"])
            for t in active_topics_by_id.values()
            if isinstance(t["tier"], int)
            and not isinstance(t["tier"], bool)
            and 0 <= t["tier"] <= 8
        }
    )

    if len(active_topics_by_id) > 0:
        if 0 not in tiers_present:
            errors.append(
                "Universal Tier Ladder violation: active syllabus is missing mandatory "
                "Tier 0 (at least one active topic must belong to tier 0)."
            )
    else:
        warnings.append(
            "Syllabus contains only quarantined teaser topics and zero active topics."
        )

    # 2. Validate expansions (DLC) in two passes: ID collisions first, then references
    topic_id_set = set(all_topics_by_id.keys())
    expansion_id_set = {str(exp["id"]) for exp in expansions}
    colliding_ids = sorted(topic_id_set & expansion_id_set)
    for cid in colliding_ids:
        errors.append(
            f"Expansion ID collision: '{cid}' exists in both syllabus_topics and expansions."
        )

    for exp in expansions:
        exp_id = str(exp["id"])
        parent_id = str(exp["parent_topic_id"])
        if parent_id not in all_topics_by_id:
            errors.append(
                f"Expansion '{exp_id}' references missing parent_topic_id '{parent_id}'."
            )
        elif parent_id not in active_topics_by_id:
            errors.append(
                f"Expansion '{exp_id}' references quarantined parent_topic_id '{parent_id}' "
                "(parent topic must be active)."
            )

        raw_prereqs = exp["prerequisite_topic_ids_json"]
        if not isinstance(raw_prereqs, str):
            errors.append(
                f"Expansion '{exp_id}' has non-string prerequisite_topic_ids_json."
            )
            continue
        try:
            parsed_prereqs = json.loads(raw_prereqs)
        except json.JSONDecodeError as exc:
            errors.append(
                f"Expansion '{exp_id}' has malformed prerequisite_topic_ids_json: {exc}."
            )
            continue
        if not isinstance(parsed_prereqs, list):
            errors.append(
                f"Expansion '{exp_id}' prerequisite_topic_ids_json must be a JSON array, "
                f"got {type(parsed_prereqs).__name__}."
            )
            continue

        for prereq_item in parsed_prereqs:
            if not isinstance(prereq_item, str) or not prereq_item.strip():
                errors.append(
                    f"Expansion '{exp_id}' contains invalid prerequisite entry {prereq_item!r}."
                )
                continue
            if prereq_item == exp_id:
                errors.append(
                    f"Expansion '{exp_id}' cannot reference itself in prerequisite_topic_ids_json."
                )
                continue
            if prereq_item not in all_topics_by_id:
                errors.append(
                    f"Expansion '{exp_id}' references missing prerequisite topic '{prereq_item}'."
                )
            elif prereq_item not in active_topics_by_id:
                errors.append(
                    f"Expansion '{exp_id}' references quarantined prerequisite topic "
                    f"'{prereq_item}' (prerequisites must be active topics)."
                )

    # 3. Validate prerequisite edges and build active dependency graph (prereq -> topic)
    dependents: dict[str, set[str]] = {tid: set() for tid in active_topics_by_id}
    in_degree: dict[str, int] = {tid: 0 for tid in active_topics_by_id}
    cycles: list[list[str]] = []
    seen_self_loops: set[str] = set()

    for row in prereq_rows:
        tid = str(row["topic_id"])
        pid = str(row["prerequisite_id"])

        missing_end = False
        if tid not in all_topics_by_id:
            errors.append(
                f"Orphaned prerequisite edge: topic_id '{tid}' does not exist in syllabus_topics."
            )
            missing_end = True
        if pid not in all_topics_by_id:
            errors.append(
                f"Orphaned prerequisite edge: prerequisite_id '{pid}' does not exist in syllabus_topics."
            )
            missing_end = True
        if missing_end:
            continue

        if tid == pid:
            if tid not in seen_self_loops:
                seen_self_loops.add(tid)
                cycles.append([tid, tid])
                errors.append(f"Self-loop cycle detected: {tid} -> {tid}.")
            if tid in in_degree:
                in_degree[tid] += 1
            continue

        topic = all_topics_by_id[tid]
        prereq = all_topics_by_id[pid]

        if tid in active_topics_by_id:
            prereq_blocked = (
                pid not in active_topics_by_id
                or prereq["depth"] in ("teaser", "overview")
                or prereq["status"] == "deferred_teaser"
            )
            if prereq_blocked:
                errors.append(
                    f"Quarantine violation: active topic '{tid}' cannot depend on "
                    f"quarantined/non-full prerequisite '{pid}' "
                    f"(is_quarantined={prereq['is_quarantined']}, "
                    f"depth={prereq['depth']!r}, status={prereq['status']!r})."
                )
                continue

            topic_tier = topic["tier"]
            prereq_tier = prereq["tier"]
            if (
                isinstance(topic_tier, int)
                and not isinstance(topic_tier, bool)
                and isinstance(prereq_tier, int)
                and not isinstance(prereq_tier, bool)
                and prereq_tier > topic_tier
            ):
                errors.append(
                    f"Tier monotonicity violation: active topic '{tid}' (tier {topic_tier}) "
                    f"cannot depend on prerequisite '{pid}' in higher tier {prereq_tier}."
                )

            if tid not in dependents[pid]:
                dependents[pid].add(tid)
                in_degree[tid] += 1

    # 4. Deterministic Kahn topological sort with heapq tie-breaking by (tier, order_index, id)
    heap: list[tuple[int, int, str]] = [
        _topic_sort_key(active_topics_by_id[tid])
        for tid, deg in in_degree.items()
        if deg == 0
    ]
    heapq.heapify(heap)

    topological_order: list[str] = []
    while heap:
        _, _, current = heapq.heappop(heap)
        topological_order.append(current)
        for dep in sorted(
            dependents[current], key=lambda nid: _topic_sort_key(active_topics_by_id[nid])
        ):
            in_degree[dep] -= 1
            if in_degree[dep] == 0:
                heapq.heappush(heap, _topic_sort_key(active_topics_by_id[dep]))

    if len(topological_order) < len(active_topics_by_id):
        visited_set = set(topological_order)
        remaining_nodes = [tid for tid in active_topics_by_id if tid not in visited_set]
        prior_cycle_set = {tuple(c) for c in cycles}
        cycles = _reconstruct_cycles_dfs(remaining_nodes, dependents, cycles)
        for cycle in cycles:
            if tuple(cycle) not in prior_cycle_set:
                errors.append("Dependency cycle detected: " + " -> ".join(cycle) + ".")
        if not cycles:
            errors.append(
                "Topological sort incomplete: unresolved cycle among active topics: "
                + ", ".join(sorted(remaining_nodes))
            )
        topological_order = []

    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": "valid" if ok else "invalid",
        "db_path": str(path),
        "topic_count": len(topics),
        "active_topic_count": len(active_topics_by_id),
        "quarantined_count": len(quarantined_topics_by_id),
        "expansion_count": len(expansions),
        "tiers_present": tiers_present,
        "topological_order": topological_order,
        "cycles": cycles,
        "errors": errors,
        "warnings": warnings,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for validate_dag.py."""
    parser = argparse.ArgumentParser(
        prog="validate_dag.py",
        description="Read-only SQLite curriculum and topological DAG validator for agy learning v2.0.0.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=db.DEFAULT_DB_PATH,
        help="Path to the SQLite state database.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning exit code 0 (valid/empty), 1 (invalid), or 2 (missing)."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    report = validate_dag(args.db)

    if args.json:
        sys.stdout.write(
            json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        )
    else:
        stream = sys.stderr if report["status"] == "missing" else sys.stdout
        stream.write(
            f"DAG validation: {report['status'].upper()} "
            f"(db={report['db_path']}, topics={report['topic_count']}, "
            f"active={report['active_topic_count']}, "
            f"quarantined={report['quarantined_count']}, "
            f"expansions={report['expansion_count']})\n"
        )
        for warn in report["warnings"]:
            stream.write(f"  WARN: {warn}\n")
        for err in report["errors"]:
            stream.write(f"  ERROR: {err}\n")

    if report["status"] in ("valid", "empty_syllabus"):
        return 0
    if report["status"] == "missing":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
