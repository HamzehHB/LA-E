"""Reusable security utilities for the LivingAuthenticity Environment.

Default-deny by design. See ``SECURITY.md`` for the operational baseline and
``Coding-Agent-Access.md`` for the filesystem/data-access boundary.
"""

from .diagnostic import (
    safe_exception_diagnostic,
    sanitize_diagnostic_text,
    sanitize_path,
)
from .path_boundary import (
    DEFAULT_MAX_CHILD_SCAN_DEPTH,
    DEFAULT_MAX_CHILD_SCAN_ENTRIES,
    PathBoundary,
    PathOutsideBoundaryError,
    PathSymlinkError,
    find_symlink_component,
    is_symlink_or_junction,
    validate_no_symlink_path,
)
from .sensitive_data import (
    MACHINE_SPECIFIC_PATH_PREFIXES,
    SECRET_PATTERNS,
    contains_machine_specific_path,
    contains_secret,
    find_secrets,
)

__all__ = (
    "DEFAULT_MAX_CHILD_SCAN_DEPTH",
    "DEFAULT_MAX_CHILD_SCAN_ENTRIES",
    "MACHINE_SPECIFIC_PATH_PREFIXES",
    "SECRET_PATTERNS",
    "PathBoundary",
    "PathOutsideBoundaryError",
    "PathSymlinkError",
    "contains_machine_specific_path",
    "contains_secret",
    "find_secrets",
    "find_symlink_component",
    "is_symlink_or_junction",
    "safe_exception_diagnostic",
    "sanitize_diagnostic_text",
    "sanitize_path",
    "validate_no_symlink_path",
)
