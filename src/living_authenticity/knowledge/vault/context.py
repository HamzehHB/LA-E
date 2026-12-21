"""Bounded read-only vault access: discovery, context, and retrieval units.

Everything here is strictly read-only. The vault is never written,
renamed, deleted, or mutated, and every path is confined to the
configured vault root by ``PathBoundary``.
"""
from collections import deque
from dataclasses import dataclass
import os
from pathlib import Path
import stat

import yaml

from src.living_authenticity.security.path_boundary import (
    PathBoundary,
    find_symlink_component,
    is_symlink_or_junction,
)

_MAX_FILES = 500
_MAX_BYTES_PER_FILE = 1048576
_MAX_TOTAL_BYTES = 10485760
_MAX_SCAN_ENTRIES = 10_000
_ALLOWED_SUFFIXES = frozenset({".md"})


@dataclass(frozen=True)
class VaultScanResult:
    """Structured read-only vault scan outcome separating file skips from non-file/limit events."""

    files: list[Path]
    files_skipped: int
    unprocessed_entries: int = 0
    scan_truncated: bool = False


def _validate_vault_root_and_boundary(vault_root) -> tuple[Path, PathBoundary] | None:
    """Validate configured vault_root without canonicalizing away symlinks/junctions first."""
    if not isinstance(vault_root, str) or not vault_root.strip():
        return None
    root = Path(vault_root)
    if (
        find_symlink_component(vault_root) is not None
        or is_symlink_or_junction(root)
        or not root.is_dir()
    ):
        return None
    try:
        boundary = PathBoundary(vault_root)
    except Exception:
        return None
    return (root, boundary)


def _is_lexically_within(candidate: Path, base: Path) -> bool:
    """Return True when lexical ``candidate`` stays at or beneath ``base``."""
    try:
        norm_base = os.path.normcase(os.path.normpath(str(base)))
        norm_cand = os.path.normcase(os.path.normpath(str(candidate)))
        return os.path.commonpath([norm_base, norm_cand]) == norm_base
    except (ValueError, OSError):
        return False


def _is_markdown_file_link(
    entry: os.DirEntry[str],
    entry_path: Path,
    entry_is_junction: bool,
    *,
    root: Path,
    canon_root: Path,
) -> bool:
    """Return True only when a rejected link is a verified in-boundary regular Markdown file symlink.

    Never follows symlinks during traversal, never reads file contents, and
    never inspects paths outside ``canon_root``. Directory links, non-Markdown
    links, broken links, chained links, Windows junctions, out-of-boundary
    links, and filesystem inspection errors conservatively return ``False``.
    """
    if entry_is_junction or entry_path.suffix.lower() not in _ALLOWED_SUFFIXES:
        return False
    try:
        lst = os.lstat(entry_path)
    except OSError:
        return False
    file_attrs = int(getattr(lst, "st_file_attributes", 0))
    dir_attr = int(getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0))
    if (dir_attr and (file_attrs & dir_attr)) or stat.S_ISDIR(lst.st_mode):
        return False
    if not stat.S_ISLNK(lst.st_mode):
        return False

    try:
        raw_target = os.readlink(entry_path)
    except (OSError, ValueError):
        return False
    if raw_target.startswith("\\\\?\\") and not raw_target.startswith("\\\\?\\UNC\\"):
        raw_target = raw_target[4:]
    if not raw_target:
        return False

    raw_p = Path(raw_target)
    if raw_p.is_absolute():
        if ".." in raw_p.parts or not _is_lexically_within(raw_p, canon_root):
            return False
        try:
            rel_str = os.path.relpath(os.path.normpath(str(raw_p)), str(canon_root))
        except ValueError:
            return False
        rel_parts = Path(rel_str).parts
        if not rel_str or rel_str == "." or not rel_parts or ".." in rel_parts:
            return False
        curr = canon_root
        for part in rel_parts:
            if not part or part == ".":
                continue
            curr = curr / part
            if not _is_lexically_within(curr, canon_root):
                return False
            try:
                comp_st = os.lstat(curr)
                if stat.S_ISLNK(comp_st.st_mode) or is_symlink_or_junction(curr):
                    return False
            except OSError:
                return False
    else:
        if raw_p.drive or raw_p.root:
            return False
        try:
            rel_parent = entry_path.parent.relative_to(root)
        except ValueError:
            return False
        curr = canon_root / rel_parent
        for part in raw_p.parts:
            if not part or part == ".":
                continue
            if part == "..":
                curr = curr.parent
                if not _is_lexically_within(curr, canon_root):
                    return False
                continue
            curr = curr / part
            if not _is_lexically_within(curr, canon_root):
                return False
            try:
                comp_st = os.lstat(curr)
                if stat.S_ISLNK(comp_st.st_mode) or is_symlink_or_junction(curr):
                    return False
            except OSError:
                return False

    if curr == canon_root or curr.suffix.lower() not in _ALLOWED_SUFFIXES:
        return False
    try:
        target_st = os.lstat(curr)
    except OSError:
        return False
    target_attrs = int(getattr(target_st, "st_file_attributes", 0))
    if dir_attr and (target_attrs & dir_attr):
        return False
    return bool(stat.S_ISREG(target_st.st_mode))

# ``Knowledge-Schema.yaml`` (tracked, machine-independent) is the single
# source of truth for which vault folder holds Core knowledge. It is read
# at runtime rather than hard-coded, so no folder name can become a
# competing authority and another Vault following the same schema works
# unchanged. Depth: .../src/living_authenticity/knowledge/vault/context.py
_SCHEMA_PATH = Path(__file__).resolve().parents[4] / "Knowledge-Schema.yaml"


def _scan_vault_core(
    root: Path,
    max_files: int,
    max_bytes_per_file: int,
    max_total_bytes: int,
    boundary: PathBoundary,
    max_scan_entries: int = _MAX_SCAN_ENTRIES,
) -> tuple[VaultScanResult, bool]:
    """Execute bounded streaming Vault scan and return ``(VaultScanResult, root_failed)``."""
    if (
        isinstance(max_scan_entries, bool)
        or not isinstance(max_scan_entries, int)
        or max_scan_entries < 1
    ):
        return (
            VaultScanResult(
                files=[],
                files_skipped=0,
                unprocessed_entries=1,
                scan_truncated=False,
            ),
            True,
        )
    if (
        find_symlink_component(root) is not None
        or is_symlink_or_junction(root)
        or not root.is_dir()
    ):
        return (
            VaultScanResult(
                files=[],
                files_skipped=0,
                unprocessed_entries=1,
                scan_truncated=False,
            ),
            True,
        )

    candidates: list[Path] = []
    files_skipped = 0
    unprocessed_entries = 0
    traversed = 0
    visited_dirs: set[Path] = set()
    try:
        canon_root = root.resolve()
        visited_dirs.add(Path(os.path.normcase(str(canon_root))))
    except OSError:
        return (
            VaultScanResult(
                files=[],
                files_skipped=0,
                unprocessed_entries=1,
                scan_truncated=False,
            ),
            True,
        )

    queue: deque[Path] = deque([root])
    while queue:
        current_dir = queue.popleft()
        entries: list[os.DirEntry[str]] = []
        remaining = max_scan_entries - traversed
        overflowed = False
        try:
            with os.scandir(current_dir) as scan_it:
                for entry in scan_it:
                    if len(entries) >= remaining:
                        overflowed = True
                        break
                    entries.append(entry)
        except OSError:
            if current_dir == root and not candidates:
                return (
                    VaultScanResult(
                        files=[],
                        files_skipped=0,
                        unprocessed_entries=1,
                        scan_truncated=False,
                    ),
                    True,
                )
            unprocessed_entries += 1
            continue

        if overflowed:
            # Fail closed without fabricating an exact unprocessed-file count
            # from uninspected directory entries or queued subdirectories.
            unprocessed_entries += len(candidates) + len(entries) + 1 + len(queue)
            return (
                VaultScanResult(
                    files=[],
                    files_skipped=files_skipped,
                    unprocessed_entries=unprocessed_entries,
                    scan_truncated=True,
                ),
                False,
            )

        traversed += len(entries)
        entries.sort(key=lambda item: item.name)

        for entry in entries:
            entry_path = Path(entry.path)
            try:
                entry_is_symlink = entry.is_symlink()
                entry_is_junction_fn = getattr(entry, "is_junction", None)
                entry_is_junction = (
                    bool(entry_is_junction_fn())
                    if callable(entry_is_junction_fn)
                    else False
                )
            except OSError:
                unprocessed_entries += 1
                continue

            if entry_is_symlink or entry_is_junction or is_symlink_or_junction(entry_path):
                if _is_markdown_file_link(
                    entry,
                    entry_path,
                    entry_is_junction,
                    root=root,
                    canon_root=canon_root,
                ):
                    files_skipped += 1
                else:
                    unprocessed_entries += 1
                continue

            if entry.name.startswith("."):
                try:
                    if (
                        entry.is_file(follow_symlinks=False)
                        and entry_path.suffix.lower() in _ALLOWED_SUFFIXES
                    ):
                        files_skipped += 1
                except OSError:
                    unprocessed_entries += 1
                continue

            try:
                is_subdir = entry.is_dir(follow_symlinks=False)
            except OSError:
                unprocessed_entries += 1
                continue

            if is_subdir:
                try:
                    canon_dir = boundary.validate(str(entry_path))
                except Exception:
                    unprocessed_entries += 1
                    continue
                norm_dir = Path(os.path.normcase(str(canon_dir)))
                if norm_dir in visited_dirs:
                    unprocessed_entries += 1
                    continue
                visited_dirs.add(norm_dir)
                queue.append(entry_path)
                continue

            if entry_path.suffix.lower() not in _ALLOWED_SUFFIXES:
                continue

            try:
                is_regular = entry.is_file(follow_symlinks=False)
            except OSError:
                files_skipped += 1
                continue

            if not is_regular:
                unprocessed_entries += 1
                continue

            candidates.append(entry_path)

    candidates.sort(key=lambda p: str(p))
    files: list[Path] = []
    seen_files: set[Path] = set()
    total = 0
    for child in candidates:
        if len(files) >= max_files or total >= max_total_bytes:
            files_skipped += 1
            continue
        if child.suffix.lower() not in _ALLOWED_SUFFIXES:
            files_skipped += 1
            continue
        try:
            rel_parts = child.relative_to(root).parts
        except Exception:
            files_skipped += 1
            continue
        if any(part.startswith(".") for part in rel_parts):
            files_skipped += 1
            continue
        if (
            find_symlink_component(child) is not None
            or is_symlink_or_junction(child)
            or not child.is_file()
        ):
            files_skipped += 1
            continue
        try:
            canon = boundary.validate(str(child))
        except Exception:
            files_skipped += 1
            continue
        norm_canon = Path(os.path.normcase(str(canon)))
        if norm_canon in seen_files:
            files_skipped += 1
            continue
        try:
            size = child.stat().st_size
        except OSError:
            files_skipped += 1
            continue
        if size > max_bytes_per_file:
            files_skipped += 1
            continue
        if total + size > max_total_bytes:
            files_skipped += 1
            continue
        seen_files.add(norm_canon)
        total += size
        files.append(child)
    return (
        VaultScanResult(
            files=files,
            files_skipped=files_skipped,
            unprocessed_entries=unprocessed_entries,
            scan_truncated=False,
        ),
        False,
    )


def _scan_bounded_vault_files(
    root: Path,
    max_files: int,
    max_bytes_per_file: int,
    max_total_bytes: int,
    boundary: PathBoundary,
    max_scan_entries: int = _MAX_SCAN_ENTRIES,
) -> VaultScanResult:
    """Return structured ``VaultScanResult`` for eligible notes under ``root``."""
    scan, _ = _scan_vault_core(
        root,
        max_files,
        max_bytes_per_file,
        max_total_bytes,
        boundary,
        max_scan_entries=max_scan_entries,
    )
    return scan


def _bounded_vault_files(root, max_files, max_bytes_per_file, max_total_bytes,
                         boundary, max_scan_entries: int = _MAX_SCAN_ENTRIES):
    """Return ``(files, skipped)`` for eligible Markdown notes under ``root``.

    Recursively discovers Markdown notes (the real vault stores them in
    nested folders such as ``01 Core/`` and ``02 Observation/``) without
    following directory or file symlinks or Windows NTFS junctions,
    enforcing an incremental traversal entry budget (``max_scan_entries``)
    alongside count, per-file size, and total-size bounds in deterministic
    sorted order. ``skipped`` counts skipped Markdown files only (excluding
    directories, non-Markdown entries, and overflow/unprocessed entry totals,
    while returning ``([], 1)`` on root-level validation or scan failure).
    Callers needing traversal-limit or non-file telemetry should use
    ``scan_vault_files()`` or ``snapshot_vault()``.
    """
    scan, root_failed = _scan_vault_core(
        root,
        max_files,
        max_bytes_per_file,
        max_total_bytes,
        boundary,
        max_scan_entries=max_scan_entries,
    )
    if root_failed:
        return ([], 1)
    return (scan.files, scan.files_skipped)


def scan_vault_files(vault_root, max_files=_MAX_FILES,
                     max_bytes_per_file=_MAX_BYTES_PER_FILE,
                     max_total_bytes=_MAX_TOTAL_BYTES,
                     max_scan_entries=_MAX_SCAN_ENTRIES) -> VaultScanResult:
    """Return structured ``VaultScanResult`` distinguishing skipped files from non-file/limit events."""
    validated = _validate_vault_root_and_boundary(vault_root)
    if validated is None:
        return VaultScanResult(
            files=[],
            files_skipped=0,
            unprocessed_entries=1,
            scan_truncated=False,
        )
    root, boundary = validated
    return _scan_bounded_vault_files(
        root,
        max_files,
        max_bytes_per_file,
        max_total_bytes,
        boundary,
        max_scan_entries=max_scan_entries,
    )


def discover_vault_files(vault_root, max_files=_MAX_FILES,
                         max_bytes_per_file=_MAX_BYTES_PER_FILE,
                         max_total_bytes=_MAX_TOTAL_BYTES,
                         max_scan_entries=_MAX_SCAN_ENTRIES):
    """Return ``(files, skipped)`` for eligible Markdown notes under ``vault_root``, read-only."""
    validated = _validate_vault_root_and_boundary(vault_root)
    if validated is None:
        return ([], 1)
    root, boundary = validated
    return _bounded_vault_files(
        root, max_files, max_bytes_per_file, max_total_bytes, boundary,
        max_scan_entries=max_scan_entries)


def read_vault_context(vault_root: str, max_files=_MAX_FILES,
                       max_bytes_per_file=_MAX_BYTES_PER_FILE,
                       max_total_bytes=_MAX_TOTAL_BYTES):
    """Return ``(excerpts, skipped)`` without writing anywhere."""
    excerpts: list = []
    validated = _validate_vault_root_and_boundary(vault_root)
    if validated is None:
        return ([], 1)
    root, boundary = validated
    files, skipped = _bounded_vault_files(
        root, max_files, max_bytes_per_file, max_total_bytes, boundary)
    total = 0
    for child in files:
        if find_symlink_component(child) is not None or is_symlink_or_junction(child):
            skipped += 1
            continue
        try:
            text = child.read_text(encoding="utf-8")
        except (OSError, ValueError, UnicodeError):
            skipped += 1
            continue
        data = text.encode("utf-8")
        if len(data) > max_bytes_per_file or total + len(data) > max_total_bytes:
            skipped += 1
            continue
        total += len(data)
        excerpts.append({"source": str(child), "excerpt": text})
    return (excerpts, skipped)


def _schema_core_folder() -> str:
    """Return the authoritative Core folder name from ``Knowledge-Schema.yaml``.

    Delegates to ``resolve_schema_core_folder`` to ensure that the canonical
    Core folder name and schema invariants are validated through a single
    authoritative implementation without duplicate or divergent logic.
    Returns ``""`` when the schema cannot be read or is invalid.
    """
    try:
        from src.living_authenticity.knowledge.vault.core_validator import (
            resolve_schema_core_folder,
        )
        return resolve_schema_core_folder(_SCHEMA_PATH)
    except Exception:
        return ""


def resolve_vault_core_root(vault_root):
    """Return the configured vault's Core folder path, or ``""``.

    The Core folder name comes from the schema's ``folder_structure`` (the
    authoritative definition), and the vault root comes from configuration
    (``obsidian.vault``), so nothing here depends on a private path or a
    hard-coded folder name. The folder is returned only when it exists, is
    a real directory, and resolves inside the configured vault root;
    otherwise ``""`` is returned so callers fall back to no Core (or an
    explicitly supplied ``--core-root``). Read-only.
    """
    if not isinstance(vault_root, str) or not vault_root.strip():
        return ""
    root = Path(vault_root)
    if (
        find_symlink_component(vault_root) is not None
        or is_symlink_or_junction(root)
        or not root.is_dir()
    ):
        return ""
    core_folder = _schema_core_folder()
    if not core_folder:
        return ""
    candidate = root / core_folder
    try:
        if (
            find_symlink_component(candidate) is not None
            or is_symlink_or_junction(candidate)
            or not candidate.is_dir()
        ):
            return ""
        PathBoundary(str(root)).validate(str(candidate))
    except Exception:
        return ""
    return str(candidate)


def _ingest_vault_files(files, initial_skipped: int, pipeline):
    """Ingest pre-discovered eligible Markdown files into ``(units, files_discovered, files_skipped)``."""
    units: list = []
    skipped = int(initial_skipped)
    for child in files:
        if find_symlink_component(child) is not None or is_symlink_or_junction(child):
            skipped += 1
            continue
        try:
            ingestion = pipeline.ingestion.ingest(str(child))
        except Exception:
            skipped += 1
            continue
        units.extend(ingestion.knowledge_units)
    return (units, len(files), skipped)


def read_vault_units(vault_root, pipeline, max_files=_MAX_FILES,
                     max_bytes_per_file=_MAX_BYTES_PER_FILE,
                     max_total_bytes=_MAX_TOTAL_BYTES):
    """Return ``(units, files_discovered, files_skipped)``, read-only.

    Notes are parsed through the existing ingestion stage so vault
    knowledge is represented exactly like any other source. The vault is
    only read; nothing is written back.
    """
    files, skipped = discover_vault_files(
        vault_root, max_files, max_bytes_per_file, max_total_bytes)
    return _ingest_vault_files(files, skipped, pipeline)


def file_identity(path) -> dict:
    """Return a stable read-only identity dict for one vault file."""
    import hashlib

    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError:
        return {"path": str(path), "readable": False}
    digest = hashlib.sha256(data).hexdigest()
    try:
        stat = target.stat()
        size = int(stat.st_size)
        mtime_ns = int(stat.st_mtime_ns)
    except OSError:
        size = len(data)
        mtime_ns = 0
    return {"path": str(path), "readable": True, "size": size,
            "mtime_ns": mtime_ns, "sha256": digest}


def snapshot_vault(vault_root, max_files=_MAX_FILES,
                   max_bytes_per_file=_MAX_BYTES_PER_FILE,
                   max_total_bytes=_MAX_TOTAL_BYTES,
                   max_scan_entries=_MAX_SCAN_ENTRIES) -> dict:
    """Return an inspectable read-only manifest of the vault.

    The manifest maps repository-relative paths to identity dicts
    (size, mtime, sha256). It introduces no watcher and no background
    work: callers snapshot explicitly, then diff or reindex explicitly.
    ``files_skipped`` counts skipped Markdown files only; directory/non-file
    skips and fail-closed traversal overflows are reported separately via
    ``unprocessed_entries`` and ``scan_truncated``.
    """
    scan = scan_vault_files(
        vault_root,
        max_files,
        max_bytes_per_file,
        max_total_bytes,
        max_scan_entries=max_scan_entries,
    )
    files_skipped = scan.files_skipped
    root = Path(vault_root) if isinstance(vault_root, str) else None
    entries = {}
    accepted = 0
    for child in scan.files:
        if find_symlink_component(child) is not None or is_symlink_or_junction(child):
            files_skipped += 1
            continue
        identity = file_identity(child)
        try:
            rel = str(child.relative_to(root)) if root is not None else str(child)
        except Exception:
            rel = str(child)
        entries[rel] = identity
        accepted += 1
    return {
        "vault_root": vault_root,
        "entries": entries,
        "files_discovered": accepted,
        "files_skipped": files_skipped,
        "unprocessed_entries": scan.unprocessed_entries,
        "scan_truncated": scan.scan_truncated,
    }


def diff_manifests(previous, current) -> dict:
    """Diff two manifests; return added/modified/removed/unchanged lists."""
    prev = previous.get("entries", {}) if isinstance(previous, dict) else {}
    curr = current.get("entries", {}) if isinstance(current, dict) else {}
    added = sorted([key for key in curr if key not in prev])
    removed = sorted([key for key in prev if key not in curr])
    modified = sorted([key for key in curr if key in prev
                       and curr[key].get("sha256") != prev[key].get("sha256")])
    unchanged = sorted([key for key in curr if key in prev
                        and curr[key].get("sha256") == prev[key].get("sha256")])
    renamed_hint = sorted([(old, new) for old in removed for new in added
                           if prev[old].get("sha256") == curr[new].get("sha256")])
    return {"added": added, "modified": modified, "removed": removed,
            "unchanged": unchanged, "renamed_hint": renamed_hint,
            "stale": bool(added or modified or removed)}


def verify_index_freshness(manifest, indexed_hashes) -> dict:
    """Report whether a derived index covers the manifest.

    ``indexed_hashes`` maps relative paths (or unit sources) to the
    content hash captured at index time. Missing or mismatched hashes
    are reported as stale; this function mutates nothing.
    """
    entries = manifest.get("entries", {}) if isinstance(manifest, dict) else {}
    indexed = indexed_hashes if isinstance(indexed_hashes, dict) else {}
    missing = sorted([key for key in entries if key not in indexed])
    changed = sorted([key for key in entries
                      if key in indexed and indexed[key] != entries[key].get("sha256")])
    orphaned = sorted([key for key in indexed if key not in entries])
    return {"missing": missing, "changed": changed, "orphaned": orphaned,
            "fresh": not (missing or changed or orphaned),
            "indexed_count": len(indexed),
            "manifest_count": len(entries)}


__all__ = ("VaultScanResult", "scan_vault_files", "discover_vault_files",
           "read_vault_context", "read_vault_units", "resolve_vault_core_root",
           "file_identity", "snapshot_vault", "diff_manifests",
           "verify_index_freshness")

