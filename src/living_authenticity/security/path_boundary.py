"""Path boundary enforcement (default-deny) for the LivingAuthenticity
Environment.

This is runtime security infrastructure for upcoming checkpoints: ingestion
input validation, execution-target validation, and audit-path validation.

Policy:

* Nothing is allowed unless an allowed root was explicitly configured.
* A path is accepted only when it resolves inside (or equals) one of the
  allowed roots. Resolution normalizes traversal and follows symlinks.
* The production persistent-data root must never be configured by
  development code. Runtime components receive their allowed roots from the
  governed configuration (``Config/paths.local.yaml`` via
  ``Config/settings.py``).
"""

from collections import deque
import os
from pathlib import Path

DEFAULT_MAX_CHILD_SCAN_DEPTH: int = 8
DEFAULT_MAX_CHILD_SCAN_ENTRIES: int = 10_000


class PathOutsideBoundaryError(Exception):
    """Raised when a path resolves outside every allowed root."""


class PathSymlinkError(PathOutsideBoundaryError):
    """Raised when a path or ancestor component is a symlink or junction."""


def is_symlink_or_junction(path: str | os.PathLike[str]) -> bool:
    """Return ``True`` when ``path`` is a symlink or Windows junction (fail closed)."""
    candidate = Path(path)
    try:
        if candidate.is_symlink():
            return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True
    try:
        is_junc = getattr(candidate, "is_junction", None)
        if callable(is_junc) and is_junc():
            return True
        is_os_junc = getattr(os.path, "isjunction", None)
        if callable(is_os_junc) and is_os_junc(str(candidate)):
            return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True
    return False


def find_symlink_component(path: str | os.PathLike[str]) -> Path | None:
    """Return the first symlink/junction component along ``path`` before resolving."""
    if isinstance(path, str):
        if not path.strip():
            return None
        raw = Path(path.strip()).expanduser()
    else:
        raw = Path(path).expanduser()

    parts = raw.parts
    if not parts:
        return raw if is_symlink_or_junction(raw) else None

    if raw.is_absolute():
        curr = Path(raw.anchor) if raw.anchor else Path(parts[0])
        if is_symlink_or_junction(curr):
            return curr
        start_idx = 1 if (raw.anchor or parts[0] == os.sep) else 0
    elif raw.drive:
        # Windows drive-relative path (e.g. ``E:folder\note.md``) resolves
        # relative to the process's current working directory on ``raw.drive``.
        drive_cwd = Path(os.path.abspath(raw.drive))
        for anc in (*reversed(drive_cwd.parents), drive_cwd):
            if is_symlink_or_junction(anc):
                return anc
        curr = drive_cwd
        start_idx = 1
    elif raw.root:
        # Drive-less rooted path on Windows (e.g. ``\folder\note.md``).
        root_anchor = Path(os.path.abspath(raw.root))
        for anc in (*reversed(root_anchor.parents), root_anchor):
            if is_symlink_or_junction(anc):
                return anc
        curr = root_anchor
        start_idx = 1
    else:
        cwd = Path.cwd()
        for anc in (*reversed(cwd.parents), cwd):
            if is_symlink_or_junction(anc):
                return anc
        curr = cwd
        start_idx = 0

    for part in parts[start_idx:]:
        curr = curr / part
        if is_symlink_or_junction(curr):
            return curr

    if is_symlink_or_junction(raw):
        return raw
    return None


def _validate_children_bounded(
    canonical: Path,
    *,
    max_depth: int = DEFAULT_MAX_CHILD_SCAN_DEPTH,
    max_entries: int = DEFAULT_MAX_CHILD_SCAN_ENTRIES,
) -> None:
    """Recursively validate all descendants of ``canonical`` without following symlinks/junctions."""
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise PathOutsideBoundaryError("max_child_depth must be a positive integer")
    if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
        raise PathOutsideBoundaryError("max_child_entries must be a positive integer")

    child_boundary = PathBoundary(str(canonical))
    queue: deque[tuple[Path, int]] = deque([(canonical, 0)])
    inspected = 0

    while queue:
        current_dir, depth = queue.popleft()
        entries: list[os.DirEntry[str]] = []
        remaining = max_entries - inspected
        try:
            with os.scandir(current_dir) as scan_it:
                for entry in scan_it:
                    if depth >= max_depth:
                        raise PathOutsideBoundaryError(
                            f"directory child inspection exceeded maximum traversal depth ({max_depth})"
                        )
                    if len(entries) >= remaining:
                        raise PathOutsideBoundaryError(
                            f"directory child inspection exceeded maximum entry limit ({max_entries})"
                        )
                    entries.append(entry)
        except OSError as exc:
            raise PathOutsideBoundaryError(
                f"directory entries cannot be inspected safely: {exc}"
            ) from exc

        if not entries:
            continue

        entries.sort(key=lambda item: item.name)

        for entry in entries:
            inspected += 1
            if inspected > max_entries:
                raise PathOutsideBoundaryError(
                    f"directory child inspection exceeded maximum entry limit ({max_entries})"
                )

            entry_path = Path(entry.path)
            try:
                rel_label = str(entry_path.relative_to(canonical))
            except ValueError:
                rel_label = entry.name

            try:
                entry_is_symlink = entry.is_symlink()
                entry_is_junction_fn = getattr(entry, "is_junction", None)
                entry_is_junction = (
                    bool(entry_is_junction_fn())
                    if callable(entry_is_junction_fn)
                    else False
                )
            except OSError as exc:
                raise PathOutsideBoundaryError(
                    f"directory entry cannot be inspected safely: {exc}"
                ) from exc

            if entry_is_symlink or entry_is_junction or is_symlink_or_junction(entry_path):
                raise PathSymlinkError(
                    f"directory contains symlink or junction child: {rel_label}"
                )

            child_boundary.validate(str(entry_path))

            try:
                is_subdir = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                raise PathOutsideBoundaryError(
                    f"directory entry cannot be inspected safely: {exc}"
                ) from exc

            if is_subdir:
                queue.append((entry_path, depth + 1))


def validate_no_symlink_path(
    path: str | os.PathLike[str],
    *,
    must_exist: bool = False,
    must_be_dir: bool = False,
    boundary: "PathBoundary | None" = None,
    check_children: bool = False,
    max_child_depth: int = DEFAULT_MAX_CHILD_SCAN_DEPTH,
    max_child_entries: int = DEFAULT_MAX_CHILD_SCAN_ENTRIES,
) -> Path:
    """Validate raw path and ancestors for symlinks/junctions before canonicalizing.

    Rejects any symlink or Windows junction at the leaf or any ancestor
    component prior to calling ``resolve()``. When ``boundary`` is supplied,
    also verifies that the canonicalized path stays inside ``boundary`` and
    that no configured boundary root contains a symlink/junction component.
    When ``check_children`` is enabled on an existing directory, performs a
    bounded breadth-first inspection up to ``max_child_depth`` and
    ``max_child_entries`` without following symlinks or junctions.
    """
    if isinstance(path, str):
        if not path.strip():
            raise PathOutsideBoundaryError("path must be a non-empty string")
        raw = Path(path.strip()).expanduser()
    elif isinstance(path, os.PathLike):
        raw = Path(path).expanduser()
    else:
        raise PathOutsideBoundaryError(f"path must be string or PathLike, got {type(path).__name__}")

    symlink_part = find_symlink_component(raw)
    if symlink_part is not None:
        raise PathSymlinkError(
            f"symlink or junction component rejected: {symlink_part}"
        )

    if must_exist and not raw.exists():
        raise PathOutsideBoundaryError(f"path does not exist: {raw}")

    if must_be_dir and raw.exists() and not raw.is_dir():
        raise PathOutsideBoundaryError(f"path is not a directory: {raw}")

    resolved = Path(os.path.normcase(str(raw.resolve())))
    # Re-check raw leaf after resolution and verify canonical target matches boundary
    if is_symlink_or_junction(raw):
        raise PathSymlinkError(f"symlink or junction component rejected: {raw}")

    canonical = raw.resolve()
    if boundary is not None:
        for raw_root in getattr(boundary, "_raw_roots", ()):
            root_link = find_symlink_component(raw_root)
            if root_link is not None:
                raise PathSymlinkError(
                    f"boundary root contains symlink or junction: {root_link}"
                )
        boundary.validate(str(canonical))

    if check_children:
        if canonical.exists() and canonical.is_dir():
            _validate_children_bounded(
                canonical,
                max_depth=max_child_depth,
                max_entries=max_child_entries,
            )

    _ = resolved
    return canonical


class PathBoundary:
    """A default-deny path boundary.

    With no roots configured, every path is rejected. Paths are compared
    after full resolution and case normalization, so traversal segments and
    sibling directories with a shared name prefix cannot slip through.
    """

    def __init__(self, *roots):
        self._raw_roots = tuple(Path(root).expanduser() for root in roots)
        self._roots = tuple(self._normalized(root) for root in roots)

    def validate(self, path):
        """Return the resolved ``path`` if it is inside the boundary.

        Raises :class:`PathOutsideBoundaryError` otherwise.
        """

        resolved = self._normalized(path)

        for root in self._roots:
            if resolved == root or root in resolved.parents:
                return Path(path).expanduser().resolve()

        raise PathOutsideBoundaryError(
            f"path is outside every allowed boundary: {resolved}"
        )

    def validate_no_symlink(
        self,
        path: str | os.PathLike[str],
        *,
        must_exist: bool = False,
        must_be_dir: bool = False,
        check_children: bool = False,
        max_child_depth: int = DEFAULT_MAX_CHILD_SCAN_DEPTH,
        max_child_entries: int = DEFAULT_MAX_CHILD_SCAN_ENTRIES,
    ) -> Path:
        """Validate ``path`` without symlinks/junctions and enforce boundary containment."""
        return validate_no_symlink_path(
            path,
            must_exist=must_exist,
            must_be_dir=must_be_dir,
            boundary=self,
            check_children=check_children,
            max_child_depth=max_child_depth,
            max_child_entries=max_child_entries,
        )

    def is_allowed(self, path) -> bool:
        """Return ``True`` when ``path`` resolves inside the boundary."""

        try:
            self.validate(path)
        except PathOutsideBoundaryError:
            return False
        return True

    @staticmethod
    def _normalized(path) -> Path:
        resolved = Path(path).expanduser().resolve()
        return Path(os.path.normcase(str(resolved)))
