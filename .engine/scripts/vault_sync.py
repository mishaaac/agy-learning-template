"""Native Obsidian vault synchronizer and auditor for agy learning v2.0.0 (ADR-039).

Reads `.engine/state/engine.db` strictly in `readonly=True` mode (zero WAL/SHM
sidecars), atomically regenerates `student/vault/00-Dashboard.md` and
`student/vault/Bestiario-de-Bugs.md`, syncs the Obsidian CSS snippet by SHA-256,
and audits broken wikilinks and orphan chalkboards without ever modifying
`student/vault/pizarras/*.md`. Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import fsrs_engine  # noqa: E402
import progression_engine  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_chalkboard_slug(
    topic_id: str,
    concept_slug: str | None,
    existing_stems: set[str],
) -> str | None:
    """Return matching chalkboard stem under `student/vault/pizarras/` if it exists."""
    candidates: list[str] = [
        topic_id,
        topic_id.replace("_", "-"),
        topic_id.replace("-", "_"),
    ]
    if concept_slug:
        candidates.extend(
            [
                concept_slug,
                concept_slug.replace("_", "-"),
                concept_slug.replace("-", "_"),
            ]
        )
    for cand in candidates:
        if cand in existing_stems:
            return cand
    return None


def _render_dashboard_md(
    snapshot: dict[str, Any],
    existing_stems: set[str],
    now_iso: str,
) -> tuple[str, int]:
    profile = snapshot["profile"]
    rec = snapshot["recommendation"]
    signals = snapshot["signals"]
    tiers = snapshot["tiers"]
    expansions = snapshot["expansions"]

    student = profile.get("student_name") or "Estudiante"
    language = profile.get("language") or "Sin configurar"
    version = profile.get("language_version") or ""
    lang_label = f"{language} {version}".strip()
    quota_mode = profile.get("quota_mode") or "eco"

    wikilinks_emitted = 0
    lines: list[str] = [
        "---",
        "title: Panel de Control del Curso",
        f"updated_at: {now_iso}",
        "generated_by: vault_sync.py",
        "---",
        "",
        "# 🧭 Panel de Control — agy learning v2.0.0",
        "",
        "## Resumen del Estudiante",
        "",
        f"- **Estudiante:** {student}",
        f"- **Lenguaje objetivo:** `{lang_label}`",
        f"- **Modo de cuota:** `{quota_mode}`",
        f"- **Siguiente comando recomendado:** `{rec['command']}` — {rec['reason']}",
        f"- **Warmups activos:** `{signals['warmup_count']}` | **Bugs vencidos:** `{signals['overdue_bestiary_count']}`",
        "",
        "## Escalera Curricular (Tiers 0–8)",
        "",
    ]

    if not tiers:
        lines.append("_Aún no hay temas activos en el temario. Ejecuta `/ingest-books` y `/order`._")
        lines.append("")
    else:
        for tier in tiers:
            boss_txt = f" — Boss `{tier['boss']['status']}`" if tier.get("boss") else ""
            lines.append(f"### Tier {tier['tier']}: {tier['name']}{boss_txt}")
            lines.append("")
            lines.append("| Tema | Estado | Puntaje | Pizarra |")
            lines.append("| :--- | :--- | ---: | :--- |")
            for topic in tier["topics"]:
                tid = topic["id"]
                score = f"{topic['score_percent']:.0f}%" if topic["score_percent"] is not None else "—"
                stem = _resolve_chalkboard_slug(tid, topic.get("concept_slug"), existing_stems)
                if stem is not None:
                    link_cell = f"[[pizarras/{stem}]]"
                    wikilinks_emitted += 1
                else:
                    link_cell = topic["title"]
                lines.append(f"| `{tid}` | `{topic['status']}` | {score} | {link_cell} |")
            lines.append("")

    if expansions:
        lines.append("## Expansiones DLC")
        lines.append("")
        for exp in expansions:
            lines.append(
                f"- `{exp['id']}` (v{exp['version']}, padre `{exp['parent_topic_id']}`): "
                f"{exp['title']} — **`{exp['status']}`**"
            )
        lines.append("")

    lines.append("## Enlaces Rápidos")
    lines.append("")
    lines.append("- [[Bestiario-de-Bugs]]")
    lines.append("")
    return "\n".join(lines), wikilinks_emitted


def _render_bestiary_md(
    bugs: list[dict[str, Any]],
    topic_to_slug: dict[str, str | None],
    existing_stems: set[str],
    now_iso: str,
) -> tuple[str, int]:
    grouped: dict[str, list[dict[str, Any]]] = {
        "active": [],
        "contained": [],
        "defeated": [],
    }
    for bug in bugs:
        status = str(bug.get("status") or "active")
        grouped.setdefault(status, []).append(bug)

    wikilinks_emitted = 0
    lines: list[str] = [
        "---",
        "title: Bestiario de Bugs",
        f"updated_at: {now_iso}",
        "generated_by: vault_sync.py",
        "---",
        "",
        "# 🐉 Bestiario de Bugs",
        "",
        f"- **Activos (`active`):** {len(grouped['active'])}",
        f"- **Contenidos (`contained`):** {len(grouped['contained'])}",
        f"- **Derrotados (`defeated`):** {len(grouped['defeated'])}",
        "",
    ]

    section_titles = (
        ("active", "Activos (`active`)"),
        ("contained", "Contenidos (`contained`)"),
        ("defeated", "Derrotados (`defeated`)"),
    )
    for status_key, heading in section_titles:
        items = grouped.get(status_key, [])
        lines.append(f"## {heading}")
        lines.append("")
        if not items:
            lines.append("_Sin registros en esta categoría._")
            lines.append("")
            continue
        for bug in items:
            tid = bug.get("topic_id")
            topic_ref = "—"
            if tid:
                stem = _resolve_chalkboard_slug(str(tid), topic_to_slug.get(str(tid)), existing_stems)
                if stem is not None:
                    topic_ref = f"[[pizarras/{stem}]]"
                    wikilinks_emitted += 1
                else:
                    topic_ref = f"`{tid}`"
            lines.append(f"### `{bug['bug_id']}` — {bug['title']}")
            lines.append(f"- **Categoría:** `{bug['category']}` | **Estado:** `{bug['status']}` | **Ocurrencias:** `{bug['occurrences']}`")
            lines.append(f"- **Tema relacionado:** {topic_ref}")
            if bug.get("symptom"):
                lines.append(f"- **Síntoma:** {bug['symptom']}")
            if bug.get("root_cause"):
                lines.append(f"- **Causa raíz:** {bug['root_cause']}")
            if bug.get("prevention_rule"):
                lines.append(f"- **Regla de prevención:** {bug['prevention_rule']}")
            lines.append("")

    lines.append("- Volver al [[00-Dashboard]]")
    lines.append("")
    return "\n".join(lines), wikilinks_emitted


def _audit_vault(
    vault_dir: Path,
    pizarras_dir: Path,
    known_topic_ids: set[str],
    known_concept_slugs: set[str],
    virtual_files: dict[str, str] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Audit broken wikilinks and orphan chalkboards strictly read-only."""
    known_tokens: set[str] = set()
    for val in known_topic_ids | known_concept_slugs:
        low = val.lower()
        known_tokens.add(low)
        known_tokens.add(low.replace("_", "-"))
        known_tokens.add(low.replace("-", "_"))

    orphan_chalkboards: list[str] = []
    existing_md_rel: set[str] = set()
    existing_md_stems: set[str] = set()

    if vault_dir.is_dir():
        for md_file in sorted(vault_dir.rglob("*.md")):
            rel_no_ext = md_file.relative_to(vault_dir).with_suffix("").as_posix()
            existing_md_rel.add(rel_no_ext.lower())
            existing_md_stems.add(md_file.stem.lower())

    if virtual_files:
        for rel_name in virtual_files:
            rel_no_ext = Path(rel_name).with_suffix("").as_posix()
            existing_md_rel.add(rel_no_ext.lower())
            existing_md_stems.add(Path(rel_name).stem.lower())

    if pizarras_dir.is_dir():
        for p_file in sorted(pizarras_dir.glob("*.md")):
            if p_file.stem.lower() not in known_tokens:
                orphan_chalkboards.append(f"pizarras/{p_file.name}")

    broken_wikilinks: list[dict[str, str]] = []
    files_to_scan: list[tuple[str, str]] = []
    seen_rel_names: set[str] = set()

    if virtual_files:
        for rel_name, content in sorted(virtual_files.items()):
            files_to_scan.append((rel_name, content))
            seen_rel_names.add(rel_name)

    if vault_dir.is_dir():
        for md_file in sorted(vault_dir.rglob("*.md")):
            rel_name = md_file.relative_to(vault_dir).as_posix()
            if rel_name in seen_rel_names:
                continue
            try:
                content = md_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            files_to_scan.append((rel_name, content))

    for rel_name, content in files_to_scan:
        scrubbed = _FENCED_CODE_RE.sub("", content)
        for target in _WIKILINK_RE.findall(scrubbed):
            clean = target.strip().replace("\\", "/")
            if clean.lower().endswith(".md"):
                clean = clean[:-3]
            clean_low = clean.lower()
            exists = (clean_low in existing_md_rel) or (
                "/" not in clean_low and clean_low in existing_md_stems
            )
            if not exists:
                broken_wikilinks.append({"source": rel_name, "target": target.strip()})

    return broken_wikilinks, orphan_chalkboards


def sync_vault(
    db_path: Path | str = db.DEFAULT_DB_PATH,
    *,
    repo_root: Path | str = REPO_ROOT,
    now: datetime | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synchronize Obsidian Dashboard, Bestiary, CSS snippet, and run read-only audits."""
    root = Path(repo_root)
    vault_dir = root / "student" / "vault"
    pizarras_dir = vault_dir / "pizarras"
    template_css = root / ".engine" / "templates" / "obsidian-pizarra.css"
    target_css = vault_dir / ".obsidian" / "snippets" / "obsidian-pizarra.css"

    now_dt = now if isinstance(now, datetime) else fsrs_engine.resolve_now(now)
    now_iso = fsrs_engine.format_iso_utc(now_dt)

    # 1. Read SQLite strictly read-only (0 sidecars)
    with closing(db.connect(db_path, readonly=True)) as conn:
        rec = progression_engine.recommend_next_from_conn(conn, now_dt)
        tier_rows = conn.execute(
            "SELECT tier, name, description FROM syllabus_tiers ORDER BY tier ASC"
        ).fetchall()
        topic_rows = conn.execute(
            """
            SELECT
                t.id, t.concept_id, t.tier, t.order_index, t.title,
                t.status AS topic_status, t.is_quarantined,
                c.slug AS concept_slug,
                p.status AS progress_status, p.score_percent
            FROM syllabus_topics AS t
            LEFT JOIN concepts AS c ON c.id = t.concept_id
            LEFT JOIN progress AS p ON p.topic_id = t.id
            ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
            """
        ).fetchall()
        exp_rows = conn.execute(
            "SELECT id, parent_topic_id, version, title, status FROM expansions ORDER BY parent_topic_id ASC, version ASC, id ASC"
        ).fetchall()
        boss_rows = conn.execute(
            "SELECT id, tier, title, status, score_percent FROM boss_fights ORDER BY tier ASC, id ASC"
        ).fetchall()
        bug_rows = conn.execute(
            """
            SELECT bug_id, topic_id, title, category, symptom, root_cause,
                   prevention_rule, status, occurrences
            FROM bestiary
            ORDER BY
                CASE status WHEN 'active' THEN 0 WHEN 'contained' THEN 1 ELSE 2 END,
                occurrences DESC,
                bug_id ASC
            """
        ).fetchall()

    known_topic_ids: set[str] = set()
    known_concept_slugs: set[str] = set()
    topic_to_slug: dict[str, str | None] = {}
    tiers_map: dict[int, dict[str, Any]] = {
        int(r["tier"]): {"tier": int(r["tier"]), "name": str(r["name"]), "topics": [], "boss": None}
        for r in tier_rows
    }

    for row in topic_rows:
        tid = str(row["id"])
        cslug = str(row["concept_slug"]) if row["concept_slug"] is not None else None
        known_topic_ids.add(tid)
        if cslug:
            known_concept_slugs.add(cslug)
        topic_to_slug[tid] = cslug

        if int(row["is_quarantined"]) == 1:
            continue
        t_idx = int(row["tier"])
        if t_idx not in tiers_map:
            tiers_map[t_idx] = {"tier": t_idx, "name": f"Tier {t_idx}", "topics": [], "boss": None}
        eff_status = (
            str(row["progress_status"])
            if row["progress_status"] is not None
            else str(row["topic_status"])
        )
        tiers_map[t_idx]["topics"].append(
            {
                "id": tid,
                "title": str(row["title"]),
                "status": eff_status,
                "score_percent": row["score_percent"],
                "concept_slug": cslug,
            }
        )

    for b in boss_rows:
        t_idx = int(b["tier"])
        if t_idx in tiers_map:
            tiers_map[t_idx]["boss"] = dict(b)

    existing_stems: set[str] = (
        {p.stem for p in pizarras_dir.glob("*.md")} if pizarras_dir.is_dir() else set()
    )

    snapshot = {
        "profile": rec["profile"],
        "recommendation": rec["recommendation"],
        "signals": rec["signals"],
        "tiers": [tiers_map[k] for k in sorted(tiers_map.keys())],
        "expansions": [dict(r) for r in exp_rows],
    }

    dashboard_md, dash_links = _render_dashboard_md(snapshot, existing_stems, now_iso)
    bestiary_md, best_links = _render_bestiary_md(
        [dict(r) for r in bug_rows], topic_to_slug, existing_stems, now_iso
    )

    # 2. CSS snippet sync by SHA-256
    if not template_css.is_file():
        css_status = "template_missing"
    else:
        src_bytes = template_css.read_bytes()
        src_sha = _sha256_bytes(src_bytes)
        dst_sha = _sha256_bytes(target_css.read_bytes()) if target_css.is_file() else None
        if src_sha == dst_sha:
            css_status = "unchanged"
        elif dry_run:
            css_status = "would_sync"
        else:
            db.atomic_write_text(target_css, src_bytes.decode("utf-8"))
            css_status = "synced"

    written_files: list[str] = []
    if not dry_run:
        dash_path = vault_dir / "00-Dashboard.md"
        best_path = vault_dir / "Bestiario-de-Bugs.md"
        db.atomic_write_text(dash_path, dashboard_md)
        db.atomic_write_text(best_path, bestiary_md)
        written_files.extend(["student/vault/00-Dashboard.md", "student/vault/Bestiario-de-Bugs.md"])

    # 3. Audit broken wikilinks and orphan chalkboards (pizarras/*.md never modified!)
    virtual_docs = {
        "00-Dashboard.md": dashboard_md,
        "Bestiario-de-Bugs.md": bestiary_md,
    }
    broken_wikilinks, orphan_chalkboards = _audit_vault(
        vault_dir,
        pizarras_dir,
        known_topic_ids,
        known_concept_slugs,
        virtual_files=virtual_docs,
    )

    return {
        "ok": True,
        "command": "vault_sync",
        "dry_run": dry_run,
        "written_files": written_files,
        "css_status": css_status,
        "wikilinks_emitted": dash_links + best_links,
        "existing_chalkboards": sorted(existing_stems),
        "broken_wikilinks": broken_wikilinks,
        "orphan_chalkboards": orphan_chalkboards,
        "pizarras_preserved": True,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for vault_sync.py."""
    parser = argparse.ArgumentParser(
        prog="vault_sync.py",
        description="Native Obsidian vault synchronizer and auditor (ADR-039).",
    )
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH, help="SQLite DB path.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Repository root path.")
    parser.add_argument("--now", default=None, help="Override UTC timestamp (ISO-8601).")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without writing vault files.")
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
    """CLI entry point for vault_sync.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        result = sync_vault(
            args.db,
            repo_root=args.repo_root,
            now=args.now,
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
        mode = "dry-run" if result["dry_run"] else "synced"
        sys.stdout.write(
            f"Vault sync ({mode}): written={len(result['written_files'])} "
            f"css={result['css_status']} broken_wikilinks={len(result['broken_wikilinks'])} "
            f"orphans={len(result['orphan_chalkboards'])}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
