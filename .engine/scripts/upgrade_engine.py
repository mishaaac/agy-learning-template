"""Safe SQLite-native engine upgrader for agy learning v2.0.0 (ADR-032).

Updates ONLY `.agents/`, `.engine/scripts/`, and `.engine/templates/`, while
immutably protecting `.engine/state/` (including `engine.db`), `.engine/ingested/`,
`.engine/hidden_tests/`, `student/`, `.git/` (summarized as `".git/"`), and
`.vscode/`. Supports `--source <path>` or `--ref <git-ref>` via `git archive`
with strict `SAFE_REF_RE` validation and Python 3.10+ manual sanitized tar
extraction. Defaults to `--dry-run`; requires `--apply` to write changes.
Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import validate_state  # noqa: E402

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

ALLOWED_UPDATE_PREFIXES: tuple[str, ...] = (
    ".agents/",
    ".engine/scripts/",
    ".engine/templates/",
)

PROTECTED_PREFIXES: tuple[str, ...] = (
    ".engine/state/",
    ".engine/ingested/",
    ".engine/hidden_tests/",
    "student/",
    ".git/",
    ".vscode/",
)

SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@^{}~-]{0,127}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def validate_git_ref(ref: str) -> str:
    """Validate a Git ref against `SAFE_REF_RE`, rejecting option-like or range refs."""
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("Git ref must be a non-empty string.")
    clean = ref.strip()
    if clean.startswith("-"):
        raise ValueError(f"Unsafe Git ref rejected (cannot start with '-'): {clean!r}")
    if ".." in clean or "\x00" in clean:
        raise ValueError(f"Unsafe Git ref rejected: {clean!r}")
    if not SAFE_REF_RE.match(clean):
        raise ValueError(f"Git ref does not match SAFE_REF_RE: {clean!r}")
    return clean


def _is_bytecode_rel(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if "__pycache__" in parts:
        return True
    lower = rel_posix.lower()
    return lower.endswith((".pyc", ".pyo"))


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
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


def _extract_tar_sanitized(tar_obj: tarfile.TarFile, dest_dir: Path) -> list[str]:
    """Python 3.10+ manual sanitized tar extractor rejecting unsafe members.

    Rejects absolute paths, Windows drive paths, `..` traversal, symlinks,
    hardlinks, FIFOs, and device nodes. Skips `__pycache__/`, `*.pyc`, `*.pyo`.
    """
    dest_resolved = dest_dir.resolve()
    extracted: list[str] = []

    for member in tar_obj.getmembers():
        raw_name = member.name
        if not raw_name or raw_name in (".", "./"):
            continue

        # Reject special / non-regular non-directory entries first
        if (
            member.issym()
            or member.islnk()
            or member.isfifo()
            or member.ischr()
            or member.isblk()
            or member.isdev()
            or not (member.isdir() or member.isreg())
        ):
            raise ValueError(
                f"Unsafe tar member type rejected ({member.type!r}): {raw_name!r}"
            )

        norm_slashes = raw_name.replace("\\", "/")
        if norm_slashes.startswith("/") or _WIN_DRIVE_RE.match(norm_slashes):
            raise ValueError(f"Absolute path in tar rejected: {raw_name!r}")

        # Strip leading './' cleanly without disturbing '.agents/' or '.engine/'
        while norm_slashes.startswith("./"):
            norm_slashes = norm_slashes[2:]
        norm_slashes = norm_slashes.rstrip("/")
        if not norm_slashes or norm_slashes == ".":
            continue

        parts = norm_slashes.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError(f"Path traversal in tar rejected: {raw_name!r}")

        if _is_bytecode_rel(norm_slashes):
            continue

        target = (dest_resolved / Path(*parts)).resolve()
        try:
            target.relative_to(dest_resolved)
        except ValueError as exc:
            raise ValueError(f"Escaping tar target rejected: {raw_name!r}") from exc

        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        src_stream = tar_obj.extractfile(member)
        if src_stream is None:
            raise ValueError(f"Unable to read regular tar member: {raw_name!r}")
        with src_stream, target.open("wb") as out_f:
            shutil.copyfileobj(src_stream, out_f)
        extracted.append(norm_slashes)

    return extracted


def _is_allowed_update_path(rel_posix: str) -> bool:
    return any(rel_posix.startswith(prefix) for prefix in ALLOWED_UPDATE_PREFIXES)


def _plan_upgrade_from_dir(source_dir: Path, repo_root: Path) -> dict[str, Any]:
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    skipped_protected: list[str] = []
    seen_git_summary = False
    file_ops: list[tuple[str, Path, Path]] = []

    for src_file in sorted(source_dir.rglob("*")):
        if not src_file.is_file():
            continue
        rel_posix = src_file.relative_to(source_dir).as_posix()

        if _is_bytecode_rel(rel_posix):
            continue

        if rel_posix == ".git" or rel_posix.startswith(".git/"):
            if not seen_git_summary:
                seen_git_summary = True
                skipped_protected.append(".git/")
            continue

        if not _is_allowed_update_path(rel_posix):
            skipped_protected.append(rel_posix)
            continue

        dst_file = repo_root / rel_posix
        if not dst_file.exists():
            added.append(rel_posix)
            file_ops.append((rel_posix, src_file, dst_file))
        else:
            if _sha256_file(src_file) == _sha256_file(dst_file):
                unchanged.append(rel_posix)
            else:
                updated.append(rel_posix)
                file_ops.append((rel_posix, src_file, dst_file))

    skipped_protected.sort()
    assets_changed = any(
        p.startswith(".engine/templates/assets/") for p in (*added, *updated)
    )
    return {
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "skipped_protected": skipped_protected,
        "assets_changed": assets_changed,
        "file_ops": file_ops,
    }


def _load_source_via_git_ref(repo_root: Path, ref: str, staging_dir: Path) -> None:
    clean_ref = validate_git_ref(ref)
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "archive", "--format=tar", "--", clean_ref],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive failed for ref '{clean_ref}': {err_msg}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        _extract_tar_sanitized(tf, staging_dir)


def run_upgrade(
    *,
    repo_root: Path = REPO_ROOT,
    source: Path | None = None,
    ref: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Preview (`apply=False`) or apply (`apply=True`) an engine upgrade safely."""
    if (source is None) == (ref is None):
        raise ValueError("Provide exactly one of --source <path> or --ref <git-ref>.")

    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root not found: {root}")

    with tempfile.TemporaryDirectory(prefix="agy-upgrade-") as td:
        staging_dir = Path(td)
        if ref is not None:
            _load_source_via_git_ref(root, ref, staging_dir)
            effective_source = staging_dir
            source_desc = f"git-ref:{ref.strip()}"
        else:
            assert source is not None
            src_path = Path(source)
            if not src_path.exists():
                raise FileNotFoundError(f"Upgrade source not found: {src_path}")
            if src_path.is_file():
                with tarfile.open(src_path, mode="r:*") as tf:
                    _extract_tar_sanitized(tf, staging_dir)
                effective_source = staging_dir
            else:
                effective_source = src_path
            source_desc = str(src_path)

        plan = _plan_upgrade_from_dir(effective_source, root)
        file_ops: list[tuple[str, Path, Path]] = plan.pop("file_ops")

        state_validation: dict[str, Any] | None = None
        if apply:
            for rel_posix, src_file, dst_file in file_ops:
                # Defense-in-depth double check before writing a single byte.
                if not _is_allowed_update_path(rel_posix):
                    raise RuntimeError(f"Refusing to write protected path: {rel_posix}")
                _atomic_write_bytes(dst_file, src_file.read_bytes())

            db_file = root / ".engine" / "state" / "engine.db"
            if db_file.is_file():
                state_validation = validate_state.validate_database(db_file)

    recommended_followup = (
        "/gallery --sync-assets" if plan["assets_changed"] else None
    )
    ok = True if state_validation is None else bool(state_validation["ok"])

    return {
        "ok": ok,
        "command": "upgrade_engine",
        "source": source_desc,
        "dry_run": not apply,
        "applied": apply,
        "allowed_prefixes": list(ALLOWED_UPDATE_PREFIXES),
        "added": plan["added"],
        "updated": plan["updated"],
        "unchanged": plan["unchanged"],
        "skipped_protected": plan["skipped_protected"],
        "assets_changed": plan["assets_changed"],
        "recommended_followup": recommended_followup,
        "state_validation": state_validation,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for upgrade_engine.py."""
    parser = argparse.ArgumentParser(
        prog="upgrade_engine.py",
        description="Safe SQLite-native engine upgrader protecting student/ and .engine/state/ (ADR-032).",
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--source", type=Path, default=None, help="Source directory or tar archive.")
    src_group.add_argument("--ref", default=None, help="Git ref exported via `git archive --format=tar`.")

    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Target repository root.")

    mode_group = parser.add_mutually_exclusive_group(required=False)
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview upgrade without modifying files (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply upgrade changes atomically and validate SQLite state.",
    )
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
    """CLI entry point for upgrade_engine.py."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        result = run_upgrade(
            repo_root=args.repo_root,
            source=args.source,
            ref=args.ref,
            apply=bool(args.apply),
        )
    except (ValueError, FileNotFoundError, RuntimeError, tarfile.TarError, OSError) as exc:
        err = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if args.json:
            sys.stderr.write(json.dumps(err, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        mode = "applied" if result["applied"] else "dry-run"
        sys.stdout.write(
            f"Upgrade ({mode}): added={len(result['added'])} updated={len(result['updated'])} "
            f"unchanged={len(result['unchanged'])} protected_skipped={len(result['skipped_protected'])} "
            f"assets_changed={result['assets_changed']}\n"
        )
        if result["recommended_followup"]:
            sys.stdout.write(f"Recommended follow-up: {result['recommended_followup']}\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
