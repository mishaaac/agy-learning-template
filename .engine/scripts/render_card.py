"""SQLite-native Mastery/Boss Card, Gallery, and Showcase renderer (ADR-030, ADR-033, ADR-037).

Single source of truth: `.engine/state/engine.db` (opened strictly `readonly=True`,
zero WAL/SHM sidecars). Implements 5 CLI subcommands:
- `validate-card-data`
- `render-topic`
- `render-boss`
- `rebuild-gallery [--sync-assets]`
- `export-showcase [--standalone]`

Enforces closed card_data allowlist, HTML/brace escaping, strict SVG allowlist
sanitization, `vscode://file/...` scoping to `student/practices/`, A4 print
compaction (`MAX_VISIBLE_PRACTICE_ROWS = 6`), and atomic verified writes via
`hook_guard._validate_card_html`. Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import db  # noqa: E402
import hook_guard  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

MAX_VISIBLE_PRACTICE_ROWS: int = 6
MAX_VISIBLE_BESTIARY_ITEMS: int = 2
MIN_MASTERY_PERCENT: float = 90.0

TIER_SLUG_RE = re.compile(r"^(?:boss-)?tier-([0-8])$", re.IGNORECASE)

ALLOWED_CARD_DATA_KEYS: frozenset[str] = frozenset(
    {
        "topic_id",
        "boss_id",
        "title",
        "subtitle",
        "mental_model",
        "analogy",
        "core_rule",
        "pitfall",
        "code_snippet",
        "mini_glossary",
        "quick_flashback",
        "diagram_svg",
        "mascot",
        "tags",
        "key_takeaways",
        "practice_notes",
        "bestiary_notes",
    }
)

IGNORED_STATE_DERIVED_KEYS: frozenset[str] = frozenset(
    {
        "score_percent",
        "rarity",
        "version",
        "attempts_count",
        "mastered_date",
    }
)

_SVG_ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        "svg",
        "g",
        "path",
        "rect",
        "circle",
        "ellipse",
        "line",
        "polyline",
        "polygon",
        "defs",
        "lineargradient",
        "radialgradient",
        "stop",
        "title",
        "desc",
        "clippath",
        "text",
        "tspan",
    }
)

_SVG_ALLOWED_ATTRS: frozenset[str] = frozenset(
    {
        "xmlns",
        "viewbox",
        "width",
        "height",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "d",
        "points",
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-dasharray",
        "stroke-opacity",
        "opacity",
        "transform",
        "id",
        "class",
        "role",
        "aria-label",
        "offset",
        "stop-color",
        "stop-opacity",
        "text-anchor",
        "font-size",
        "font-weight",
        "font-family",
        "clip-path",
        "style",
    }
)

_SVG_DANGEROUS_PREAMBLE_RE = re.compile(
    r"<!(?:DOCTYPE|ENTITY)|<\?xml-stylesheet",
    re.IGNORECASE,
)
_SVG_DANGEROUS_STYLE_RE = re.compile(
    r"(?:url\s*\(|expression\s*\(|javascript\s*:|@import|behavior\s*:)",
    re.IGNORECASE,
)
_SVG_EXTERNAL_URI_RE = re.compile(
    r"(?:https?://|javascript:|data:|vbscript:|file://)",
    re.IGNORECASE,
)
_EXTERNAL_CSS_BLOCK_RE = re.compile(
    r"<!--\s*agy:external-css-start\s*-->.*?<!--\s*agy:external-css-end\s*-->",
    re.DOTALL,
)
_EXTERNAL_JS_BLOCK_RE = re.compile(
    r"<!--\s*agy:external-js-start\s*-->.*?<!--\s*agy:external-js-end\s*-->",
    re.DOTALL,
)
_BOSS_STATUS_RANK: dict[str, int] = {
    "passed": 5,
    "in_progress": 4,
    "ready": 3,
    "failed": 2,
    "locked": 1,
}


def safe_html(value: Any) -> str:
    """Escape HTML quotes/tags and neutralize `{{`/`}}` to guarantee 0 template markers."""
    escaped = html.escape(str(value if value is not None else ""), quote=True)
    return escaped.replace("{{", "&#123;&#123;").replace("}}", "&#125;&#125;")


def safe_vscode_practice_href(raw_path: str | None, repo_root: Path) -> str | None:
    """Return a `vscode://file/...` link ONLY when `raw_path` resolves inside `student/practices/`."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    cleaned = raw_path.strip().replace("\\", "/")
    if ".." in cleaned.split("/"):
        return None

    practices_root = (repo_root / "student" / "practices").resolve()
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = (repo_root / cleaned).resolve()
    else:
        candidate = candidate.resolve()

    try:
        candidate.relative_to(practices_root)
    except ValueError:
        return None

    posix_abs = candidate.as_posix()
    if not posix_abs.startswith("/"):
        posix_abs = "/" + posix_abs
    return f"vscode://file{posix_abs}"


def _strip_svg_ns(tag: str) -> tuple[str | None, str]:
    if tag.startswith("{") and "}" in tag:
        ns, local = tag[1:].split("}", 1)
        return ns, local
    return None, tag


def sanitize_svg(raw_svg: str) -> str:
    """Strictly sanitize inline SVG against XSS, XXE, external xmlns, and unsafe styles."""
    if not isinstance(raw_svg, str) or not raw_svg.strip():
        raise ValueError("SVG content must be a non-empty string.")
    if _SVG_DANGEROUS_PREAMBLE_RE.search(raw_svg):
        raise ValueError("Forbidden XML preamble (DOCTYPE/ENTITY/stylesheet) in SVG.")

    try:
        root = ET.fromstring(raw_svg)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid SVG XML: {exc}") from exc

    allowed_ns = {None, "", "http://www.w3.org/2000/svg"}

    def _clean_elem(elem: ET.Element) -> ET.Element:
        ns, local = _strip_svg_ns(elem.tag)
        if ns not in allowed_ns:
            raise ValueError(f"Forbidden SVG XML namespace: {ns!r}")
        local_low = local.lower()
        if local_low not in _SVG_ALLOWED_TAGS:
            raise ValueError(f"Disallowed SVG element: <{local}>")

        clean_attrib: dict[str, str] = {}
        for attr_name, attr_val in elem.attrib.items():
            a_ns, a_local = _strip_svg_ns(attr_name)
            if a_ns not in allowed_ns:
                raise ValueError(f"Disallowed SVG attribute namespace: {a_ns!r}")
            a_low = a_local.lower()
            if a_low.startswith("on"):
                raise ValueError(f"Disallowed SVG event attribute: {a_local!r}")
            if a_low in ("href", "xlink:href", "src"):
                raise ValueError(f"Disallowed SVG external reference attribute: {a_local!r}")
            if a_low not in _SVG_ALLOWED_ATTRS:
                raise ValueError(f"Disallowed SVG attribute: {a_local!r}")

            val_str = str(attr_val)
            if a_low == "xmlns":
                if val_str != "http://www.w3.org/2000/svg":
                    raise ValueError(f"Forbidden external xmlns in SVG: {val_str!r}")
            else:
                if a_low == "style" and _SVG_DANGEROUS_STYLE_RE.search(val_str):
                    raise ValueError(f"Dangerous CSS in SVG style attribute: {val_str!r}")
                if _SVG_EXTERNAL_URI_RE.search(val_str):
                    raise ValueError(f"External or unsafe URI in SVG attribute '{a_local}': {val_str!r}")
            clean_attrib[a_local] = val_str.replace("{{", "&#123;&#123;").replace("}}", "&#125;&#125;")

        new_el = ET.Element(local, clean_attrib)
        if elem.text:
            new_el.text = elem.text.replace("{{", "&#123;&#123;").replace("}}", "&#125;&#125;")
        if elem.tail:
            new_el.tail = elem.tail.replace("{{", "&#123;&#123;").replace("}}", "&#125;&#125;")
        for child in list(elem):
            new_el.append(_clean_elem(child))
        return new_el

    _, root_local = _strip_svg_ns(root.tag)
    if root_local.lower() != "svg":
        raise ValueError(f"SVG root element must be <svg>, got <{root_local}>")

    sanitized_root = _clean_elem(root)
    sanitized_root.set("xmlns", "http://www.w3.org/2000/svg")
    return ET.tostring(sanitized_root, encoding="unicode")


def validate_card_data(data: Any) -> dict[str, Any]:
    """Validate card_data payload against closed key allowlist and 3-tag mini_glossary rule."""
    errors: list[str] = []
    warnings: list[str] = []
    ignored_keys: list[str] = []

    if not isinstance(data, dict):
        return {
            "ok": False,
            "errors": ["card_data must be a JSON object."],
            "warnings": [],
            "ignored_keys": [],
            "mini_glossary_location": None,
            "sanitized_data": {},
        }

    sanitized: dict[str, Any] = {}
    for key, val in data.items():
        if key in IGNORED_STATE_DERIVED_KEYS:
            ignored_keys.append(key)
            warnings.append(
                f"State-derived key '{key}' is ignored and discarded (engine.db is single source of truth)."
            )
            continue
        if key not in ALLOWED_CARD_DATA_KEYS:
            errors.append(f"Unknown key '{key}' is not in ALLOWED_CARD_DATA_KEYS.")
            continue
        sanitized[key] = val

    # Validate mini_glossary: exact 3 entries in code_snippet.mini_glossary (preferred) OR root, never both.
    code_snippet = sanitized.get("code_snippet")
    in_snippet = isinstance(code_snippet, dict) and ("mini_glossary" in code_snippet)
    in_root = "mini_glossary" in sanitized

    glossary_loc: str | None = None
    glossary_raw: Any = None
    if in_snippet and in_root:
        errors.append(
            "Ambiguous duplicate 'mini_glossary': specify in 'code_snippet.mini_glossary' OR at root, not both."
        )
    elif in_snippet:
        glossary_loc = "code_snippet.mini_glossary"
        glossary_raw = code_snippet.get("mini_glossary")
    elif in_root:
        glossary_loc = "root.mini_glossary"
        glossary_raw = sanitized.get("mini_glossary")
    else:
        errors.append(
            "Missing required 'mini_glossary' (expected 3 tags in 'code_snippet.mini_glossary' or root)."
        )

    normalized_glossary: list[dict[str, str]] = []
    if glossary_loc is not None:
        if not isinstance(glossary_raw, list) or len(glossary_raw) != 3:
            got = len(glossary_raw) if isinstance(glossary_raw, list) else type(glossary_raw).__name__
            errors.append(f"'mini_glossary' must contain exactly 3 tags, got {got}.")
        else:
            for idx, item in enumerate(glossary_raw):
                if isinstance(item, str) and item.strip():
                    normalized_glossary.append({"term": item.strip(), "definition": ""})
                elif isinstance(item, dict):
                    term = str(item.get("term") or item.get("label") or "").strip()
                    defn = str(item.get("definition") or item.get("desc") or "").strip()
                    if not term:
                        errors.append(f"'mini_glossary[{idx}]' is missing a non-empty term/label.")
                    else:
                        normalized_glossary.append({"term": term, "definition": defn})
                else:
                    errors.append(f"'mini_glossary[{idx}]' must be a non-empty string or object.")

    if "diagram_svg" in sanitized and sanitized["diagram_svg"] is not None:
        try:
            sanitized["diagram_svg"] = sanitize_svg(str(sanitized["diagram_svg"]))
        except ValueError as exc:
            errors.append(f"Invalid 'diagram_svg': {exc}")

    sanitized["_normalized_mini_glossary"] = normalized_glossary
    ignored_keys.sort()

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "ignored_keys": ignored_keys,
        "mini_glossary_location": glossary_loc,
        "sanitized_data": sanitized,
    }


def _atomic_write_verified_html(target: Path, rendered_html: str) -> list[str]:
    """Verify rendered HTML with `hook_guard._validate_card_html` and replace atomically."""
    validation_errors = hook_guard._validate_card_html(rendered_html, path=target)
    if validation_errors:
        raise ValueError(
            "Rendered HTML failed hook_guard._validate_card_html: "
            + "; ".join(validation_errors)
        )

    normalized = rendered_html.replace("\r\n", "\n").replace("\r", "\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(normalized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return []


def _compute_rarity(score: float, tier: int, is_boss: bool = False) -> str:
    if is_boss:
        return "Legendary" if score >= 95.0 else "Epic"
    if score >= 98.0 or tier >= 7:
        return "Legendary"
    if score >= 95.0 or tier >= 4:
        return "Epic"
    if score >= 92.0:
        return "Rare"
    return "Common"


def _apply_placeholders(template_text: str, mapping: dict[str, str]) -> str:
    result = template_text
    for key, val in mapping.items():
        result = result.replace("{{" + key + "}}", val)
    return result


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _default_diagram_svg(title: str, tier: int) -> str:
    safe_label = safe_html(title[:28])
    return sanitize_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 360 110" width="360" height="110" role="img">'
        f"<title>{safe_label}</title>"
        '<rect x="6" y="18" width="96" height="68" rx="10" fill="#313244" stroke="#89b4fa" stroke-width="2"/>'
        '<rect x="132" y="18" width="96" height="68" rx="10" fill="#313244" stroke="#fab387" stroke-width="2.5"/>'
        '<rect x="258" y="18" width="96" height="68" rx="10" fill="#313244" stroke="#a6e3a1" stroke-width="2"/>'
        '<path d="M102 52 H130 M228 52 H256" stroke="#cdd6f4" stroke-width="2.5" stroke-linecap="round"/>'
        f'<text x="54" y="56" text-anchor="middle" fill="#cdd6f4" font-size="12">Tier {tier}</text>'
        '<text x="180" y="56" text-anchor="middle" fill="#fab387" font-size="12">Core</text>'
        '<text x="306" y="56" text-anchor="middle" fill="#a6e3a1" font-size="12">90%+</text>'
        "</svg>"
    )


def _compact_practice_and_bestiary(
    missions: list[dict[str, Any]],
    expansions: list[dict[str, Any]],
    bugs: list[dict[str, Any]],
    repo_root: Path,
) -> tuple[str, str, str, dict[str, int]]:
    """Apply A4 compaction: <= 6 visible practice/DLC rows (preserving latest DLC) + <= 2 visible bugs."""
    rows: list[dict[str, Any]] = []
    for m in missions:
        rows.append(
            {
                "kind": "mission",
                "title": str(m.get("title") or m.get("id")),
                "status": str(m.get("status") or "pending"),
                "score": m.get("score_percent"),
                "path": m.get("path"),
                "is_dlc": False,
                "version": 0,
            }
        )
    for e in expansions:
        rows.append(
            {
                "kind": "dlc",
                "title": f"DLC v{e.get('version', 1)}: {e.get('title') or e.get('id')}",
                "status": str(e.get("status") or "completed"),
                "score": None,
                "path": None,
                "is_dlc": True,
                "version": int(e.get("version", 1)),
            }
        )

    dlc_rows = [r for r in rows if r["is_dlc"]]
    mission_rows = [r for r in rows if not r["is_dlc"]]
    latest_dlc = max(dlc_rows, key=lambda r: r["version"]) if dlc_rows else None

    visible_rows: list[dict[str, Any]] = []
    overflow_rows: list[dict[str, Any]] = []

    if len(rows) <= MAX_VISIBLE_PRACTICE_ROWS:
        visible_rows = list(rows)
    else:
        if latest_dlc is not None:
            other_dlcs = [r for r in dlc_rows if r is not latest_dlc]
            mission_quota = MAX_VISIBLE_PRACTICE_ROWS - 1
            visible_missions = mission_rows[:mission_quota]
            overflow_missions = mission_rows[mission_quota:]
            visible_rows = visible_missions + [latest_dlc]
            overflow_rows = overflow_missions + other_dlcs
        else:
            visible_rows = mission_rows[:MAX_VISIBLE_PRACTICE_ROWS]
            overflow_rows = mission_rows[MAX_VISIBLE_PRACTICE_ROWS:]

    def _render_rows_table(items: list[dict[str, Any]]) -> str:
        if not items:
            return "<p>Sin registros adicionales.</p>"
        tr_list: list[str] = []
        for it in items:
            badge_cls = "badge-dlc" if it["is_dlc"] else "badge-ok"
            score_txt = f"{float(it['score']):.0f}%" if it["score"] is not None else "DLC"
            href = safe_vscode_practice_href(it.get("path"), repo_root)
            title_html = (
                f'<a href="{safe_html(href)}">{safe_html(it["title"])}</a>'
                if href
                else safe_html(it["title"])
            )
            tr_list.append(
                f"<tr><td>{title_html}</td>"
                f'<td><span class="badge {badge_cls}">{safe_html(it["status"])}</span></td>'
                f"<td>{safe_html(score_txt)}</td></tr>"
            )
        return (
            '<table class="practice-table">'
            "<thead><tr><th>Misión / DLC</th><th>Estado</th><th>Resultado</th></tr></thead>"
            "<tbody>" + "".join(tr_list) + "</tbody></table>"
        )

    visible_bugs = bugs[:MAX_VISIBLE_BESTIARY_ITEMS]
    overflow_bugs = bugs[MAX_VISIBLE_BESTIARY_ITEMS:]

    def _render_bugs_list(items: list[dict[str, Any]]) -> str:
        if not items:
            return "<p>Sin trampas registradas en el Bestiario para este tema.</p>"
        lis: list[str] = []
        for b in items:
            st = str(b.get("status") or "active")
            b_cls = "badge-ok" if st == "defeated" else ("badge-warn" if st == "contained" else "badge-danger")
            rule = str(b.get("prevention_rule") or b.get("root_cause") or "")
            rule_part = f" — {safe_html(rule)}" if rule else ""
            lis.append(
                f'<li><span class="badge {b_cls}">{safe_html(st)}</span> '
                f"<strong>{safe_html(b.get('title') or b.get('bug_id'))}</strong>{rule_part}</li>"
            )
        return "<ul>" + "".join(lis) + "</ul>"

    practice_log_html = _render_rows_table(visible_rows)
    bestiary_html = _render_bugs_list(visible_bugs)

    ext_parts: list[str] = []
    if overflow_rows:
        ext_parts.append("<h3>Prácticas y DLC archivados</h3>" + _render_rows_table(overflow_rows))
    if overflow_bugs:
        ext_parts.append("<h3>Bugs adicionales del Bestiario</h3>" + _render_bugs_list(overflow_bugs))
    extended_history_html = (
        "".join(ext_parts)
        if ext_parts
        else "<p>Todo el historial de prácticas y bugs cabe dentro de la vista compacta A4.</p>"
    )

    counts = {
        "visible_practice_rows": len(visible_rows),
        "overflow_practice_rows": len(overflow_rows),
        "visible_bestiary": len(visible_bugs),
        "overflow_bestiary": len(overflow_bugs),
    }
    return practice_log_html, bestiary_html, extended_history_html, counts


def _load_optional_card_data(
    explicit_path: Path | None,
    default_path: Path,
) -> tuple[dict[str, Any], list[str], list[str]]:
    target = explicit_path if explicit_path is not None else (default_path if default_path.is_file() else None)
    if target is None:
        return {}, [], []
    if not target.is_file():
        raise FileNotFoundError(f"card_data JSON file not found: {target}")
    raw = json.loads(target.read_text(encoding="utf-8"))
    val = validate_card_data(raw)
    if not val["ok"]:
        raise ValueError("Invalid card_data: " + "; ".join(val["errors"]))
    return val["sanitized_data"], val["warnings"], val["ignored_keys"]


def render_topic_card(
    db_path: Path,
    repo_root: Path,
    topic_id: str,
    *,
    card_data_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Render a consolidated/decaying topic Mastery Card strictly from `engine.db`."""
    default_data_path = repo_root / "student" / "cards" / "data" / f"{topic_id}.card_data.json"
    card_data, warnings, ignored_keys = _load_optional_card_data(card_data_path, default_data_path)

    with closing(db.connect(db_path, readonly=True)) as conn:
        t_row = conn.execute(
            "SELECT * FROM syllabus_topics WHERE id = ?", (topic_id,)
        ).fetchone()
        if t_row is None:
            raise ValueError(f"Topic '{topic_id}' does not exist in syllabus_topics.")

        p_row = conn.execute(
            "SELECT * FROM progress WHERE topic_id = ?", (topic_id,)
        ).fetchone()
        if p_row is None:
            raise ValueError(f"Progress row missing for topic '{topic_id}'.")

        status = str(p_row["status"])
        if status not in ("consolidated", "decaying"):
            raise ValueError(
                f"Topic '{topic_id}' has status '{status}'; Mastery Card requires 'consolidated' or 'decaying'."
            )

        threshold = float(p_row["mastery_gate_threshold"])
        required_score = max(MIN_MASTERY_PERCENT, round(threshold * 100.0, 4))
        score = float(p_row["score_percent"]) if p_row["score_percent"] is not None else None
        if score is None or score < required_score:
            raise ValueError(
                f"Topic '{topic_id}' score {score!r} is below required gate ({required_score:.1f}%)."
            )

        # Explicit negative flag rejections (ADR-030)
        if int(p_row["battery_complete"]) == 0:
            raise ValueError(f"Topic '{topic_id}' rejected: battery_complete == 0.")
        if int(p_row["theory_completed"]) == 0:
            raise ValueError(f"Topic '{topic_id}' rejected: theory_completed == 0.")
        if int(p_row["defense_passed"]) == 0:
            raise ValueError(f"Topic '{topic_id}' rejected: defense_passed == 0.")
        emrn = p_row["emrn_grade"]
        if emrn is not None and str(emrn) not in ("E", "M"):
            raise ValueError(
                f"Topic '{topic_id}' rejected: emrn_grade is {emrn!r} (expected 'E' or 'M')."
            )

        prof_row = conn.execute("SELECT language, language_version FROM profile WHERE id = 1").fetchone()
        concept_row = (
            conn.execute("SELECT * FROM concepts WHERE id = ?", (t_row["concept_id"],)).fetchone()
            if t_row["concept_id"]
            else None
        )
        missions = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM practice_missions WHERE topic_id = ? ORDER BY id ASC",
                (topic_id,),
            ).fetchall()
        ]
        expansions = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM expansions WHERE parent_topic_id = ? ORDER BY version ASC, id ASC",
                (topic_id,),
            ).fetchall()
        ]
        bugs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM bestiary WHERE topic_id = ? ORDER BY occurrences DESC, bug_id ASC",
                (topic_id,),
            ).fetchall()
        ]

    tier = int(t_row["tier"])
    card_version = int(p_row["card_version"])
    rarity = _compute_rarity(score, tier, is_boss=False)
    lang = (prof_row["language"] if prof_row and prof_row["language"] else "Agnostic")
    lang_ver = (prof_row["language_version"] if prof_row and prof_row["language_version"] else "")
    lang_label = f"{lang} {lang_ver}".strip()

    title = str(card_data.get("title") or t_row["title"])
    subtitle = str(
        card_data.get("subtitle")
        or (concept_row["description"] if concept_row and concept_row["description"] else f"Dominio verificado — Tier {tier}")
    )

    mental_parts: list[str] = []
    if card_data.get("mental_model"):
        mental_parts.append(f"<p>{safe_html(card_data['mental_model'])}</p>")
    else:
        mental_parts.append(f"<p>{safe_html(subtitle)}</p>")
    if card_data.get("analogy"):
        mental_parts.append(f"<p><strong>Analogía:</strong> {safe_html(card_data['analogy'])}</p>")
    if card_data.get("core_rule"):
        mental_parts.append(f"<p><strong>Regla de oro:</strong> {safe_html(card_data['core_rule'])}</p>")
    mental_model_html = "".join(mental_parts)

    diagram_svg_html = (
        str(card_data["diagram_svg"])
        if card_data.get("diagram_svg")
        else _default_diagram_svg(title, tier)
    )

    snippet_obj = card_data.get("code_snippet")
    if isinstance(snippet_obj, dict):
        code_text = str(snippet_obj.get("code") or snippet_obj.get("body") or "// Verified mastery pattern")
    elif isinstance(snippet_obj, str):
        code_text = snippet_obj
    else:
        code_text = "// Verified mastery pattern"
    code_snippet_html = f"<pre><code>{safe_html(code_text)}</code></pre>"

    mini_items = card_data.get("_normalized_mini_glossary") or [
        {"term": f"Tier {tier}", "definition": "Nivel curricular"},
        {"term": topic_id, "definition": "Identificador de tema"},
        {"term": f"{score:.0f}%", "definition": "Compuerta superada"},
    ]
    mini_glossary_html = "".join(
        f'<span class="glossary-chip"><strong>{safe_html(it["term"])}</strong>'
        + (f": {safe_html(it['definition'])}" if it.get("definition") else "")
        + "</span>"
        for it in mini_items
    )

    fb = card_data.get("quick_flashback") or card_data.get("key_takeaways")
    if isinstance(fb, list) and fb:
        quick_flashback_html = "<ul>" + "".join(f"<li>{safe_html(x)}</li>" for x in fb) + "</ul>"
    elif isinstance(fb, str) and fb.strip():
        quick_flashback_html = f"<p>{safe_html(fb)}</p>"
    else:
        quick_flashback_html = f"<p>Tema consolidado con {score:.0f}% de dominio y defensa conceptual aprobada.</p>"

    practice_log_html, bestiary_html, extended_history_html, compact_counts = (
        _compact_practice_and_bestiary(missions, expansions, bugs, repo_root)
    )

    if card_data.get("pitfall"):
        bestiary_html = (
            f"<p><strong>Trampa clásica:</strong> {safe_html(card_data['pitfall'])}</p>"
            + bestiary_html
        )

    template_path = repo_root / ".engine" / "templates" / "card_template.html"
    if not template_path.is_file():
        template_path = REPO_ROOT / ".engine" / "templates" / "card_template.html"
    template_text = template_path.read_text(encoding="utf-8")

    rendered = _apply_placeholders(
        template_text,
        {
            "CARD_KIND": "topic",
            "CARD_TITLE": safe_html(title),
            "CARD_SUBTITLE": safe_html(subtitle),
            "CARD_STATUS_LABEL": safe_html(status.upper()),
            "LANGUAGE_LABEL": safe_html(lang_label),
            "MASCOT_SRC": f"../assets/mascots/tier-{tier}.svg",
            "KPI_SCORE": f"{score:.0f}%",
            "KPI_TIER": f"T{tier}",
            "KPI_RARITY": safe_html(rarity),
            "KPI_VERSION": f"v{card_version}",
            "MENTAL_MODEL_HTML": mental_model_html,
            "DIAGRAM_SVG_HTML": diagram_svg_html,
            "CODE_SNIPPET_HTML": code_snippet_html,
            "MINI_GLOSSARY_HTML": mini_glossary_html,
            "QUICK_FLASHBACK_HTML": quick_flashback_html,
            "PRACTICE_LOG_HTML": practice_log_html,
            "BESTIARY_HTML": bestiary_html,
            "EXTENDED_HISTORY_HTML": extended_history_html,
        },
    )

    out_path = repo_root / "student" / "cards" / "cards" / f"{topic_id}.html"
    if dry_run:
        errs = hook_guard._validate_card_html(rendered, path=out_path)
        if errs:
            raise ValueError("Dry-run HTML validation failed: " + "; ".join(errs))
    else:
        _atomic_write_verified_html(out_path, rendered)

    return {
        "ok": True,
        "command": "render-topic",
        "topic_id": topic_id,
        "status": status,
        "score_percent": score,
        "rarity": rarity,
        "version": card_version,
        "output_path": out_path.relative_to(repo_root).as_posix(),
        "dry_run": dry_run,
        "compaction": compact_counts,
        "warnings": warnings,
        "ignored_keys": ignored_keys,
    }


def _deduplicate_bosses_by_tier(
    boss_rows: Sequence[dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Deduplicate boss_fights rows per Tier (handling `tier-N` and `boss-tier-N`, ADR-033)."""
    chosen: dict[int, dict[str, Any]] = {}
    for row in boss_rows:
        tier = int(row["tier"])
        cur = chosen.get(tier)
        if cur is None:
            chosen[tier] = dict(row)
            continue
        new_rank = _BOSS_STATUS_RANK.get(str(row["status"]), 0)
        cur_rank = _BOSS_STATUS_RANK.get(str(cur["status"]), 0)
        new_score = float(row["score_percent"]) if row["score_percent"] is not None else -1.0
        cur_score = float(cur["score_percent"]) if cur["score_percent"] is not None else -1.0
        if (new_rank, new_score, str(row["id"])) > (cur_rank, cur_score, str(cur["id"])):
            chosen[tier] = dict(row)
    return chosen


def render_boss_card(
    db_path: Path,
    repo_root: Path,
    *,
    boss_slug: str | None = None,
    tier: int | None = None,
    card_data_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Render a Tier Boss Card strictly requiring `boss_fights.<id>.status == 'passed'`."""
    target_tier = tier
    if boss_slug is not None:
        m = TIER_SLUG_RE.match(boss_slug.strip())
        if not m:
            raise ValueError(
                f"Invalid boss identifier {boss_slug!r}; expected '(boss-)?tier-<0..8>'."
            )
        parsed_tier = int(m.group(1))
        if target_tier is not None and target_tier != parsed_tier:
            raise ValueError(
                f"Conflicting tier ({target_tier}) vs boss slug ({boss_slug})."
            )
        target_tier = parsed_tier

    if target_tier is None:
        raise ValueError("Provide --boss <tier-N|boss-tier-N> or --tier <N>.")

    with closing(db.connect(db_path, readonly=True)) as conn:
        all_bosses = [
            dict(r)
            for r in conn.execute("SELECT * FROM boss_fights ORDER BY tier ASC, id ASC").fetchall()
        ]
        deduped = _deduplicate_bosses_by_tier(all_bosses)
        boss_row = deduped.get(target_tier)
        if boss_row is None:
            raise ValueError(f"No boss_fights entry exists for Tier {target_tier}.")
        if str(boss_row["status"]) != "passed":
            raise ValueError(
                f"Boss '{boss_row['id']}' has status '{boss_row['status']}' (requires 'passed')."
            )

        prof_row = conn.execute("SELECT language, language_version FROM profile WHERE id = 1").fetchone()
        tier_topics = [
            dict(r)
            for r in conn.execute(
                """
                SELECT t.id, t.title, COALESCE(p.status, t.status) AS status, p.score_percent
                FROM syllabus_topics AS t
                LEFT JOIN progress AS p ON p.topic_id = t.id
                WHERE t.tier = ? AND t.is_quarantined = 0
                ORDER BY t.order_index ASC, t.id ASC
                """,
                (target_tier,),
            ).fetchall()
        ]

    canonical_id = str(boss_row["id"])
    default_data_path = repo_root / "student" / "cards" / "data" / f"{canonical_id}.card_data.json"
    card_data, warnings, ignored_keys = _load_optional_card_data(card_data_path, default_data_path)

    score = float(boss_row["score_percent"]) if boss_row["score_percent"] is not None else 100.0
    card_version = int(boss_row.get("card_version") or 1)
    rarity = _compute_rarity(score, target_tier, is_boss=True)
    lang = (prof_row["language"] if prof_row and prof_row["language"] else "Agnostic")
    lang_ver = (prof_row["language_version"] if prof_row and prof_row["language_version"] else "")
    lang_label = f"{lang} {lang_ver}".strip()

    title = str(card_data.get("title") or boss_row["title"])
    subtitle = str(card_data.get("subtitle") or f"Boss Fight Tier {target_tier} Superado")

    mental_model_html = (
        f"<p>{safe_html(card_data.get('mental_model') or subtitle)}</p>"
        f"<p><strong>Temas integrados del Tier {target_tier}:</strong> {len(tier_topics)}</p>"
    )
    diagram_svg_html = (
        str(card_data["diagram_svg"])
        if card_data.get("diagram_svg")
        else _default_diagram_svg(title, target_tier)
    )
    code_snippet_html = f"<pre><code>{safe_html('// Tier ' + str(target_tier) + ' Boss Integration Verified')}</code></pre>"
    mini_items = card_data.get("_normalized_mini_glossary") or [
        {"term": canonical_id, "definition": "Jefe de Tier"},
        {"term": f"Tier {target_tier}", "definition": "Hito integrador"},
        {"term": f"{score:.0f}%", "definition": "Evaluación final"},
    ]
    mini_glossary_html = "".join(
        f'<span class="glossary-chip"><strong>{safe_html(it["term"])}</strong>'
        + (f": {safe_html(it['definition'])}" if it.get("definition") else "")
        + "</span>"
        for it in mini_items
    )
    quick_flashback_html = (
        "<ul>"
        + "".join(
            f"<li>{safe_html(t['title'])} ({safe_html(t['status'])})</li>"
            for t in tier_topics[:6]
        )
        + "</ul>"
    )
    def _fmt_pct(val: Any, fallback: str = "—") -> str:
        return f"{float(val):.0f}%" if val is not None else fallback

    practice_log_html = (
        '<table class="practice-table"><thead><tr><th>Tema del Tier</th><th>Estado</th><th>Puntaje</th></tr></thead><tbody>'
        + "".join(
            f"<tr><td>{safe_html(t['title'])}</td><td><span class=\"badge badge-ok\">{safe_html(t['status'])}</span></td>"
            f"<td>{safe_html(_fmt_pct(t['score_percent']))}</td></tr>"
            for t in tier_topics[:MAX_VISIBLE_PRACTICE_ROWS]
        )
        + "</tbody></table>"
    )
    overflow_topics = tier_topics[MAX_VISIBLE_PRACTICE_ROWS:]
    extended_history_html = (
        "<ul>" + "".join(f"<li>{safe_html(t['title'])}</li>" for t in overflow_topics) + "</ul>"
        if overflow_topics
        else "<p>Todos los temas del Tier figuran en la tabla principal.</p>"
    )
    bestiary_html = "<p>Integración completa de Tier sin regresiones activas.</p>"

    template_path = repo_root / ".engine" / "templates" / "card_template.html"
    if not template_path.is_file():
        template_path = REPO_ROOT / ".engine" / "templates" / "card_template.html"
    template_text = template_path.read_text(encoding="utf-8")

    rendered = _apply_placeholders(
        template_text,
        {
            "CARD_KIND": "boss",
            "CARD_TITLE": safe_html(title),
            "CARD_SUBTITLE": safe_html(subtitle),
            "CARD_STATUS_LABEL": "BOSS PASSED",
            "LANGUAGE_LABEL": safe_html(lang_label),
            "MASCOT_SRC": f"../assets/mascots/tier-{target_tier}.svg",
            "KPI_SCORE": f"{score:.0f}%",
            "KPI_TIER": f"T{target_tier}",
            "KPI_RARITY": safe_html(rarity),
            "KPI_VERSION": f"v{card_version}",
            "MENTAL_MODEL_HTML": mental_model_html,
            "DIAGRAM_SVG_HTML": diagram_svg_html,
            "CODE_SNIPPET_HTML": code_snippet_html,
            "MINI_GLOSSARY_HTML": mini_glossary_html,
            "QUICK_FLASHBACK_HTML": quick_flashback_html,
            "PRACTICE_LOG_HTML": practice_log_html,
            "BESTIARY_HTML": bestiary_html,
            "EXTENDED_HISTORY_HTML": extended_history_html,
        },
    )

    out_path = repo_root / "student" / "cards" / "bosses" / f"{canonical_id}.html"
    if dry_run:
        errs = hook_guard._validate_card_html(rendered, path=out_path)
        if errs:
            raise ValueError("Dry-run HTML validation failed: " + "; ".join(errs))
    else:
        _atomic_write_verified_html(out_path, rendered)

    return {
        "ok": True,
        "command": "render-boss",
        "boss_id": canonical_id,
        "tier": target_tier,
        "status": "passed",
        "score_percent": score,
        "rarity": rarity,
        "output_path": out_path.relative_to(repo_root).as_posix(),
        "dry_run": dry_run,
        "warnings": warnings,
        "ignored_keys": ignored_keys,
    }


def _sync_card_assets(repo_root: Path, *, force_sync: bool, dry_run: bool) -> dict[str, Any]:
    """Mirror `.engine/templates/assets/` -> `student/cards/assets/` when requested or missing."""
    src_root = repo_root / ".engine" / "templates" / "assets"
    if not src_root.is_dir():
        src_root = REPO_ROOT / ".engine" / "templates" / "assets"
    dst_root = repo_root / "student" / "cards" / "assets"

    synced: list[str] = []
    unchanged: list[str] = []
    if not src_root.is_dir():
        return {"synced": synced, "unchanged": unchanged}

    for src in sorted(p for p in src_root.rglob("*") if p.is_file()):
        rel = src.relative_to(src_root)
        dst = dst_root / rel
        raw = src.read_bytes()
        src_sha = hashlib.sha256(raw).hexdigest()
        dst_sha = hashlib.sha256(dst.read_bytes()).hexdigest() if dst.is_file() else None
        needs_copy = (dst_sha is None) or (force_sync and dst_sha != src_sha)
        if needs_copy:
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw)
            synced.append(rel.as_posix())
        else:
            unchanged.append(rel.as_posix())
    return {"synced": synced, "unchanged": unchanged}


def _collect_gallery_entities(
    conn: sqlite3.Connection,
    cards_dir: Path,
    bosses_dir: Path,
) -> dict[str, Any]:
    """Collect gallery topics, deduplicated bosses per Tier, RPG profile, and Next Boss (ADR-033)."""
    prof_row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
    profile = dict(prof_row) if prof_row is not None else {}

    tier_rows = conn.execute(
        "SELECT tier, name, description FROM syllabus_tiers ORDER BY tier ASC"
    ).fetchall()
    tier_names = {int(r["tier"]): str(r["name"]) for r in tier_rows}

    topic_rows = conn.execute(
        """
        SELECT
            t.id, t.concept_id, t.tier, t.order_index, t.title,
            t.status AS topic_status, t.is_quarantined,
            p.status AS progress_status, p.score_percent,
            COALESCE(p.mastery_gate_threshold, 0.90) AS threshold,
            COALESCE(p.card_version, 1) AS card_version
        FROM syllabus_topics AS t
        LEFT JOIN progress AS p ON p.topic_id = t.id
        WHERE t.is_quarantined = 0
        ORDER BY t.tier ASC, t.order_index ASC, t.id ASC
        """
    ).fetchall()

    topics: list[dict[str, Any]] = []
    tier_stats: dict[int, dict[str, int]] = {}
    for r in topic_rows:
        tid = str(r["id"])
        tier = int(r["tier"])
        eff_status = str(r["progress_status"]) if r["progress_status"] is not None else str(r["topic_status"])
        score = float(r["score_percent"]) if r["score_percent"] is not None else None
        req_score = max(MIN_MASTERY_PERCENT, round(float(r["threshold"]) * 100.0, 4))
        qualifies_done = (
            eff_status in ("provisional", "consolidated")
            and score is not None
            and score >= req_score
        )
        st = tier_stats.setdefault(tier, {"total": 0, "done": 0})
        st["total"] += 1
        if qualifies_done:
            st["done"] += 1

        card_file = cards_dir / f"{tid}.html"
        href = f"./cards/{tid}.html" if card_file.is_file() else ""
        rarity = _compute_rarity(score or 0.0, tier) if score is not None else "Common"
        topics.append(
            {
                "id": tid,
                "kind": "topic",
                "tier": tier,
                "order_index": int(r["order_index"]),
                "title": str(r["title"]),
                "status": eff_status,
                "score_percent": score,
                "qualifies_boss_done": qualifies_done,
                "rarity": rarity,
                "version": int(r["card_version"]),
                "rendered": bool(href),
                "href": href,
            }
        )

    boss_rows = [
        dict(r)
        for r in conn.execute("SELECT * FROM boss_fights ORDER BY tier ASC, id ASC").fetchall()
    ]
    deduped_bosses = _deduplicate_bosses_by_tier(boss_rows)

    all_tiers = sorted(set(tier_stats.keys()) | set(deduped_bosses.keys()))
    bosses: list[dict[str, Any]] = []
    for tier in all_tiers:
        st = tier_stats.get(tier, {"total": 0, "done": 0})
        synthetic_ready = st["total"] > 0 and st["done"] == st["total"]
        b_row = deduped_bosses.get(tier)
        if b_row is not None:
            bid = str(b_row["id"])
            b_status = str(b_row["status"])
            if b_status == "locked" and synthetic_ready:
                b_status = "ready"
            b_title = str(b_row["title"])
            b_score = float(b_row["score_percent"]) if b_row["score_percent"] is not None else None
        else:
            bid = f"tier-{tier}"
            b_status = "ready" if synthetic_ready else "locked"
            b_title = f"Tier {tier} Boss: {tier_names.get(tier, f'Tier {tier}')}"
            b_score = None

        b_file = bosses_dir / f"{bid}.html"
        alt_file = bosses_dir / f"tier-{tier}.html"
        if b_file.is_file():
            href = f"./bosses/{bid}.html"
        elif alt_file.is_file():
            href = f"./bosses/tier-{tier}.html"
        else:
            href = ""

        bosses.append(
            {
                "id": bid,
                "kind": "boss",
                "tier": tier,
                "title": b_title,
                "status": b_status,
                "score_percent": b_score,
                "done": st["done"],
                "total": st["total"],
                "synthetic_ready": synthetic_ready,
                "rendered": bool(href),
                "href": href,
            }
        )

    # Next Boss Fight: first non-passed tier boss in ascending Tier order
    next_boss = next((b for b in bosses if b["status"] != "passed"), None)

    glossary_rows = [
        dict(r)
        for r in conn.execute("SELECT * FROM glossary ORDER BY term ASC").fetchall()
    ]
    expansions_completed = int(
        conn.execute("SELECT COUNT(*) FROM expansions WHERE status = 'completed'").fetchone()[0]
    )

    return {
        "profile": profile,
        "tier_names": tier_names,
        "topics": topics,
        "bosses": bosses,
        "next_boss": next_boss,
        "glossary": glossary_rows,
        "expansions_completed": expansions_completed,
    }


def _build_map_svg(topics: list[dict[str, Any]], bosses: list[dict[str, Any]]) -> str:
    by_tier: dict[int, list[dict[str, Any]]] = {}
    for t in topics:
        by_tier.setdefault(int(t["tier"]), []).append(t)
    boss_by_tier = {int(b["tier"]): b for b in bosses}
    tiers = sorted(set(by_tier.keys()) | set(boss_by_tier.keys()))

    row_h = 84
    width = 680
    height = max(160, len(tiers) * row_h + 40)
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img">',
        "<title>Mapa Interactivo de Progresión Tiers 0-8</title>",
    ]

    status_color = {
        "consolidated": "#a6e3a1",
        "passed": "#a6e3a1",
        "provisional": "#f9e2af",
        "decaying": "#fab387",
        "ready": "#89b4fa",
        "in_progress": "#cba6f7",
        "locked": "#585b70",
        "failed": "#f38ba8",
    }

    for row_idx, tier in enumerate(tiers):
        y = 32 + row_idx * row_h
        parts.append(
            f'<text x="16" y="{y + 24}" fill="#fab387" font-size="13" font-weight="700">T{tier}</text>'
        )
        t_list = by_tier.get(tier, [])
        for col_idx, t in enumerate(t_list[:4]):
            x = 60 + col_idx * 124
            col = status_color.get(str(t["status"]), "#585b70")
            parts.append(
                f'<g class="map-node" tabindex="0" data-map-node-id="{safe_html(t["id"])}" '
                f'data-title="{safe_html(t["title"])}" data-tier="{tier}" '
                f'data-status="{safe_html(t["status"])}" data-href="{safe_html(t["href"])}">'
                f'<rect x="{x}" y="{y}" width="110" height="44" rx="10" fill="#313244" stroke="{col}" stroke-width="2"/>'
                f'<text x="{x + 55}" y="{y + 26}" text-anchor="middle" fill="#cdd6f4" font-size="11">{safe_html(t["id"][:14])}</text>'
                "</g>"
            )
        boss = boss_by_tier.get(tier)
        if boss is not None:
            bx = 564
            bcol = status_color.get(str(boss["status"]), "#585b70")
            parts.append(
                f'<g class="map-node" tabindex="0" data-map-node-id="{safe_html(boss["id"])}" '
                f'data-title="{safe_html(boss["title"])}" data-tier="{tier}" '
                f'data-status="{safe_html(boss["status"])}" data-href="{safe_html(boss["href"])}">'
                f'<rect x="{bx}" y="{y}" width="100" height="44" rx="10" fill="#181825" stroke="{bcol}" stroke-width="2.5"/>'
                f'<text x="{bx + 50}" y="{y + 26}" text-anchor="middle" fill="#fab387" font-size="11">BOSS T{tier}</text>'
                "</g>"
            )

    parts.append("</svg>")
    return "\n".join(parts)


def rebuild_gallery(
    db_path: Path,
    repo_root: Path,
    *,
    sync_assets: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rebuild index.html, map.html, glossary.html, and manifest.js atomically."""
    cards_root = repo_root / "student" / "cards"
    cards_dir = cards_root / "cards"
    bosses_dir = cards_root / "bosses"

    asset_sync = _sync_card_assets(repo_root, force_sync=sync_assets, dry_run=dry_run)

    with closing(db.connect(db_path, readonly=True)) as conn:
        entities = _collect_gallery_entities(conn, cards_dir, bosses_dir)

    profile = entities["profile"]
    student_name = str(profile.get("student_name") or "Estudiante")
    lang = str(profile.get("language") or "Sin configurar")
    lang_ver = str(profile.get("language_version") or "")
    lang_label = f"{lang} {lang_ver}".strip()
    rpg_data = _parse_json_safe(profile.get("rpg_profile_json"), {})
    if not isinstance(rpg_data, dict):
        rpg_data = {}

    topics = entities["topics"]
    bosses = entities["bosses"]
    next_boss = entities["next_boss"]
    glossary_rows = entities["glossary"]

    consolidated_count = sum(1 for t in topics if t["status"] in ("consolidated", "decaying"))
    passed_bosses_count = sum(1 for b in bosses if b["status"] == "passed")
    rpg_class = str(rpg_data.get("class") or "Aprendiz del Sistema")
    rpg_level = int(rpg_data.get("level") or (1 + consolidated_count + passed_bosses_count * 2))

    rpg_profile_html = (
        f"<p><strong>{safe_html(student_name)}</strong> · Clase: <em>{safe_html(rpg_class)}</em> · "
        f"Nivel <strong>{rpg_level}</strong></p>"
        f"<p>Lenguaje: <code>{safe_html(lang_label)}</code> · Consolidados: <strong>{consolidated_count}</strong> · "
        f"Bosses superados: <strong>{passed_bosses_count}</strong></p>"
    )

    if next_boss is not None:
        nb_badge = "badge-ok" if next_boss["status"] == "ready" else "badge-warn"
        next_boss_html = (
            f"<p><strong>{safe_html(next_boss['title'])}</strong> "
            f'<span class="badge {nb_badge}">{safe_html(next_boss["status"])}</span></p>'
            f"<p>Progreso del Tier {next_boss['tier']}: <strong>{next_boss['done']}/{next_boss['total']}</strong> "
            "temas con puntaje &gt;= 90%.</p>"
        )
    else:
        next_boss_html = "<p>Todos los Boss Fights registrados han sido superados.</p>"

    card_tiles: list[str] = []
    for t in topics:
        if not t["rendered"] and t["status"] not in ("consolidated", "decaying"):
            continue
        href = t["href"] or f"./cards/{t['id']}.html"
        score_txt = f"{t['score_percent']:.0f}%" if t["score_percent"] is not None else "—"
        card_tiles.append(
            f'<a class="gallery-card" href="{safe_html(href)}" data-agy-item data-agy-tilt '
            f'data-tier="{t["tier"]}" data-status="{safe_html(t["status"])}" '
            f'data-search="{safe_html(t["id"] + " " + t["title"])}">'
            f'<img class="card-mascot" src="./assets/mascots/tier-{t["tier"]}.svg" alt="">'
            f"<h3>{safe_html(t['title'])}</h3>"
            f'<p><span class="badge badge-ok">{safe_html(t["status"])}</span> '
            f"Tier {t['tier']} · {safe_html(score_txt)} · {safe_html(t['rarity'])}</p></a>"
        )
    for b in bosses:
        if b["status"] != "passed" and not b["rendered"]:
            continue
        href = b["href"] or f"./bosses/{b['id']}.html"
        score_txt = f"{b['score_percent']:.0f}%" if b["score_percent"] is not None else "100%"
        card_tiles.append(
            f'<a class="gallery-card" href="{safe_html(href)}" data-agy-item data-agy-tilt '
            f'data-tier="{b["tier"]}" data-status="passed" '
            f'data-search="{safe_html(b["id"] + " " + b["title"])}">'
            f'<img class="card-mascot" src="./assets/mascots/tier-{b["tier"]}.svg" alt="">'
            f"<h3>{safe_html(b['title'])}</h3>"
            f'<p><span class="badge badge-dlc">BOSS PASSED</span> '
            f"Tier {b['tier']} · {safe_html(score_txt)}</p></a>"
        )
    cards_grid_html = (
        "".join(card_tiles)
        if card_tiles
        else "<p>Aún no hay Mastery Cards renderizadas. Consolida tu primer tema con &gt;= 90%.</p>"
    )

    topic_href_by_id = {t["id"]: (t["href"] or f"./cards/{t['id']}.html") for t in topics}
    boss_href_by_id = {b["id"]: (b["href"] or f"./bosses/{b['id']}.html") for b in bosses}

    glossary_cards: list[str] = []
    for g in glossary_rows:
        term = str(g["term"])
        defn = str(g["definition"])
        cat = str(g.get("category") or "general")
        tid = g.get("topic_id")
        link_html = ""
        if tid:
            tid_s = str(tid)
            if tid_s in topic_href_by_id:
                link_html = f'<p><a href="{safe_html(topic_href_by_id[tid_s])}">Ver Mastery Card ({safe_html(tid_s)})</a></p>'
            elif tid_s in boss_href_by_id:
                link_html = f'<p><a href="{safe_html(boss_href_by_id[tid_s])}">Ver Boss Card ({safe_html(tid_s)})</a></p>'
        glossary_cards.append(
            f'<article class="bento-card" data-agy-item data-search="{safe_html(term + " " + defn + " " + cat)}">'
            f"<h2>{safe_html(term)}</h2>"
            f'<p><span class="badge badge-dlc">{safe_html(cat)}</span></p>'
            f"<p>{safe_html(defn)}</p>{link_html}</article>"
        )
    glossary_items_html = (
        "".join(glossary_cards)
        if glossary_cards
        else "<p>El Glosario Vivo aún no tiene términos registrados.</p>"
    )

    map_svg_html = _build_map_svg(topics, bosses)

    def _read_tpl(name: str) -> str:
        p = repo_root / ".engine" / "templates" / name
        if not p.is_file():
            p = REPO_ROOT / ".engine" / "templates" / name
        return p.read_text(encoding="utf-8")

    index_html = _apply_placeholders(
        _read_tpl("index_template.html"),
        {
            "STUDENT_NAME": safe_html(student_name),
            "RPG_PROFILE_HTML": rpg_profile_html,
            "NEXT_BOSS_HTML": next_boss_html,
            "CARDS_GRID_HTML": cards_grid_html,
        },
    )
    map_html = _apply_placeholders(
        _read_tpl("map_template.html"),
        {
            "STUDENT_NAME": safe_html(student_name),
            "MAP_SVG_HTML": map_svg_html,
        },
    )
    glossary_html = _apply_placeholders(
        _read_tpl("glossary_template.html"),
        {
            "STUDENT_NAME": safe_html(student_name),
            "LANGUAGE_LABEL": safe_html(lang_label),
            "GLOSSARY_ITEMS_HTML": glossary_items_html,
        },
    )

    manifest_obj = {
        "schema_version": db.SCHEMA_VERSION,
        "student_name": student_name,
        "language": lang,
        "language_version": lang_ver,
        "topics": topics,
        "bosses": bosses,
        "next_boss": next_boss,
    }
    manifest_js = (
        "/* Generated by render_card.py rebuild-gallery */\n"
        "window.__AGY_MANIFEST__ = "
        + json.dumps(manifest_obj, ensure_ascii=False, indent=2, sort_keys=True)
        + ";\n"
    )

    written: list[str] = []
    targets_html = (
        (cards_root / "index.html", index_html),
        (cards_root / "map.html", map_html),
        (cards_root / "glossary.html", glossary_html),
    )

    if dry_run:
        for path, content in targets_html:
            errs = hook_guard._validate_card_html(content, path=path)
            if errs:
                raise ValueError(f"Dry-run validation failed for {path.name}: " + "; ".join(errs))
    else:
        for path, content in targets_html:
            _atomic_write_verified_html(path, content)
            written.append(path.relative_to(repo_root).as_posix())
        db.atomic_write_text(cards_root / "manifest.js", manifest_js)
        written.append("student/cards/manifest.js")

    return {
        "ok": True,
        "command": "rebuild-gallery",
        "dry_run": dry_run,
        "written_files": written,
        "assets_sync": asset_sync,
        "topics_count": len(topics),
        "bosses_count": len(bosses),
        "bosses": bosses,
        "next_boss": next_boss,
    }


def _svg_to_data_uri(svg_path: Path) -> str:
    b64 = base64.b64encode(svg_path.read_bytes()).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


def export_showcase(
    db_path: Path,
    repo_root: Path,
    *,
    standalone: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Export `student/showcase/index.html` in dual (`file://`) or `--standalone` mode."""
    cards_root = repo_root / "student" / "cards"
    assets_src = repo_root / ".engine" / "templates" / "assets"
    if not assets_src.is_dir():
        assets_src = REPO_ROOT / ".engine" / "templates" / "assets"

    with closing(db.connect(db_path, readonly=True)) as conn:
        entities = _collect_gallery_entities(conn, cards_root / "cards", cards_root / "bosses")

    profile = entities["profile"]
    student_name = str(profile.get("student_name") or "Estudiante")
    lang = str(profile.get("language") or "Sin configurar")
    lang_ver = str(profile.get("language_version") or "")
    lang_label = f"{lang} {lang_ver}".strip()
    goal = str(profile.get("goal") or "Dominio técnico verificado (>= 90%).")

    topics = entities["topics"]
    bosses = entities["bosses"]
    consolidated = [t for t in topics if t["status"] in ("consolidated", "decaying")]
    passed_bosses = [b for b in bosses if b["status"] == "passed"]
    scores = [float(t["score_percent"]) for t in consolidated if t["score_percent"] is not None]
    avg_score = f"{(sum(scores) / len(scores)):.1f}%" if scores else "—"

    def _asset_src(rel_under_assets: str) -> str:
        if standalone:
            return _svg_to_data_uri(assets_src / rel_under_assets)
        return f"../cards/assets/{rel_under_assets}"

    top_tier = max((int(t["tier"]) for t in consolidated), default=0)
    hero_mascot = _asset_src(f"mascots/tier-{top_tier}.svg")
    print_icon = _asset_src("icons/print.svg")
    shield_icon = _asset_src("icons/shield.svg")
    trophy_icon = _asset_src("icons/trophy.svg")

    profile_html = (
        f"<p><strong>Estudiante:</strong> {safe_html(student_name)}</p>"
        f"<p><strong>Lenguaje:</strong> <code>{safe_html(lang_label)}</code></p>"
        f"<p><strong>Objetivo:</strong> {safe_html(goal)}</p>"
    )
    if passed_bosses:
        def _fmt_boss_score(val: Any) -> str:
            return f"{float(val):.0f}%" if val is not None else "100%"

        bosses_html = (
            "<ul>"
            + "".join(
                f"<li><strong>{safe_html(b['title'])}</strong> — "
                f"{safe_html(_fmt_boss_score(b['score_percent']))}</li>"
                for b in passed_bosses
            )
            + "</ul>"
        )
    else:
        bosses_html = "<p>Aún no hay Boss Fights superados registrados.</p>"

    card_items: list[str] = []
    for t in consolidated:
        score_txt = f"{t['score_percent']:.0f}%" if t["score_percent"] is not None else "—"
        m_src = _asset_src(f"mascots/tier-{t['tier']}.svg")
        card_items.append(
            f'<article class="gallery-card" data-agy-tilt>'
            f'<img class="card-mascot" src="{m_src}" alt="">'
            f"<h3>{safe_html(t['title'])}</h3>"
            f'<p><span class="badge badge-ok">{safe_html(t["status"])}</span> '
            f"Tier {t['tier']} · {safe_html(score_txt)} · {safe_html(t['rarity'])}</p></article>"
        )
    cards_html = (
        "".join(card_items)
        if card_items
        else "<p>Consolida temas (&gt;= 90%) para poblar tu portafolio.</p>"
    )

    tpl_path = repo_root / ".engine" / "templates" / "showcase_template.html"
    if not tpl_path.is_file():
        tpl_path = REPO_ROOT / ".engine" / "templates" / "showcase_template.html"
    tpl_text = tpl_path.read_text(encoding="utf-8")

    if standalone:
        tpl_text = _EXTERNAL_CSS_BLOCK_RE.sub("", tpl_text)
        tpl_text = _EXTERNAL_JS_BLOCK_RE.sub("", tpl_text)
        inline_css = (assets_src / "theme.css").read_text(encoding="utf-8")
        inline_js = (assets_src / "cards.js").read_text(encoding="utf-8")
    else:
        inline_css = "/* External theme.css linked for file:// mode */"
        inline_js = "/* External cards.js linked for file:// mode */"

    rendered = _apply_placeholders(
        tpl_text,
        {
            "STUDENT_NAME": safe_html(student_name),
            "LANGUAGE_LABEL": safe_html(lang_label),
            "SHOWCASE_SUBTITLE": "Exportación Autónoma" if standalone else "Portafolio Local",
            "STANDALONE_FLAG": "true" if standalone else "false",
            "HERO_MASCOT_SRC": hero_mascot,
            "PRINT_ICON_SRC": print_icon,
            "SHIELD_ICON_SRC": shield_icon,
            "TROPHY_ICON_SRC": trophy_icon,
            "KPI_CONSOLIDATED": str(len(consolidated)),
            "KPI_BOSSES": str(len(passed_bosses)),
            "KPI_AVG_SCORE": avg_score,
            "KPI_EXPANSIONS": str(entities["expansions_completed"]),
            "SHOWCASE_PROFILE_HTML": profile_html,
            "SHOWCASE_BOSSES_HTML": bosses_html,
            "SHOWCASE_CARDS_HTML": cards_html,
            "SHOWCASE_INLINE_CSS": inline_css,
            "SHOWCASE_INLINE_JS": inline_js,
        },
    )

    out_path = repo_root / "student" / "showcase" / "index.html"
    if dry_run:
        errs = hook_guard._validate_card_html(rendered, path=out_path)
        if errs:
            raise ValueError("Dry-run showcase validation failed: " + "; ".join(errs))
    else:
        _atomic_write_verified_html(out_path, rendered)

    return {
        "ok": True,
        "command": "export-showcase",
        "standalone": standalone,
        "dry_run": dry_run,
        "output_path": out_path.relative_to(repo_root).as_posix(),
        "consolidated_count": len(consolidated),
        "bosses_passed_count": len(passed_bosses),
        "embedded_svg_count": rendered.count("data:image/svg+xml;base64,"),
    }


def _add_common_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    default_db: Any = argparse.SUPPRESS if suppress_defaults else db.DEFAULT_DB_PATH
    default_root: Any = argparse.SUPPRESS if suppress_defaults else REPO_ROOT
    default_now: Any = argparse.SUPPRESS if suppress_defaults else None
    default_bool: Any = argparse.SUPPRESS if suppress_defaults else False

    parser.add_argument("--db", type=Path, default=default_db, help="SQLite state database path.")
    parser.add_argument("--repo-root", type=Path, default=default_root, help="Repository root path.")
    parser.add_argument("--now", default=default_now, help="Override UTC timestamp (ISO-8601).")
    parser.add_argument("--dry-run", action="store_true", default=default_bool, help="Validate without writing files.")
    parser.add_argument("--json", action="store_true", default=default_bool, help="Emit JSON output.")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for render_card.py."""
    parser = argparse.ArgumentParser(
        prog="render_card.py",
        description="SQLite-native Mastery/Boss Card, Gallery, and Showcase renderer (ADR-030).",
    )
    _add_common_args(parser, suppress_defaults=False)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_val = subparsers.add_parser("validate-card-data", help="Validate card_data.json against closed schema.")
    _add_common_args(p_val, suppress_defaults=True)
    p_val.add_argument("input_path", nargs="?", type=Path, default=None, help="Path to card_data.json.")
    p_val.add_argument("--input", dest="input_opt", type=Path, default=None, help="Alias for card_data.json path.")

    p_topic = subparsers.add_parser("render-topic", help="Render a consolidated/decaying topic Mastery Card.")
    _add_common_args(p_topic, suppress_defaults=True)
    p_topic.add_argument("topic_pos", nargs="?", default=None, help="Topic ID.")
    p_topic.add_argument("--topic", dest="topic_opt", default=None, help="Topic ID.")
    p_topic.add_argument("--card-data", type=Path, default=None, help="Optional explicit card_data.json path.")

    p_boss = subparsers.add_parser("render-boss", help="Render a passed Tier Boss Card.")
    _add_common_args(p_boss, suppress_defaults=True)
    p_boss.add_argument("boss_pos", nargs="?", default=None, help="Boss ID (tier-N or boss-tier-N).")
    p_boss.add_argument("--boss", dest="boss_opt", default=None, help="Boss ID (tier-N or boss-tier-N).")
    p_boss.add_argument("--tier", type=int, default=None, help="Tier index 0..8.")
    p_boss.add_argument("--card-data", type=Path, default=None, help="Optional explicit card_data.json path.")

    p_gal = subparsers.add_parser("rebuild-gallery", help="Rebuild index.html, map.html, glossary.html, manifest.js.")
    _add_common_args(p_gal, suppress_defaults=True)
    p_gal.add_argument("--sync-assets", action="store_true", help="Force sync .engine/templates/assets/ -> student/cards/assets/.")

    p_show = subparsers.add_parser("export-showcase", help="Export student/showcase/index.html (dual or --standalone).")
    _add_common_args(p_show, suppress_defaults=True)
    p_show.add_argument("--standalone", action="store_true", help="Inline CSS, JS, and base64 SVGs into a standalone HTML file.")

    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for render_card.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        sub = args.subcommand
        if sub == "validate-card-data":
            target = args.input_path or args.input_opt
            if target is None:
                raise ValueError("Provide a path to card_data.json (positional or --input).")
            if not target.is_file():
                raise FileNotFoundError(f"card_data.json not found: {target}")
            raw_obj = json.loads(target.read_text(encoding="utf-8"))
            res = validate_card_data(raw_obj)
            # Omit internal helper key from serialized CLI output
            clean_sanitized = {
                k: v for k, v in res["sanitized_data"].items() if not k.startswith("_")
            }
            result = {**res, "command": "validate-card-data", "sanitized_data": clean_sanitized}
        elif sub == "render-topic":
            tid = args.topic_pos or args.topic_opt
            if not tid:
                raise ValueError("Provide a topic ID (positional or --topic).")
            result = render_topic_card(
                args.db,
                args.repo_root,
                tid,
                card_data_path=args.card_data,
                dry_run=args.dry_run,
            )
        elif sub == "render-boss":
            bslug = args.boss_pos or args.boss_opt
            result = render_boss_card(
                args.db,
                args.repo_root,
                boss_slug=bslug,
                tier=args.tier,
                card_data_path=args.card_data,
                dry_run=args.dry_run,
            )
        elif sub == "rebuild-gallery":
            result = rebuild_gallery(
                args.db,
                args.repo_root,
                sync_assets=args.sync_assets,
                dry_run=args.dry_run,
            )
        elif sub == "export-showcase":
            result = export_showcase(
                args.db,
                args.repo_root,
                standalone=args.standalone,
                dry_run=args.dry_run,
            )
        else:
            raise ValueError(f"Unsupported subcommand: {sub}")
    except (ValueError, FileNotFoundError, RuntimeError, sqlite3.Error, json.JSONDecodeError, OSError) as exc:
        err = {
            "ok": False,
            "command": getattr(args, "subcommand", None),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if args.json:
            sys.stderr.write(json.dumps(err, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        sys.stdout.write(
            f"render_card [{result['command']}]: {'OK' if result['ok'] else 'FAIL'}\n"
        )
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
