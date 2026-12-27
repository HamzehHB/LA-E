"""Native folder selection for the launcher (closed purpose enum).

The dialog runs inside the launcher process on the user's machine; the
frontend can only request a purpose and receives a typed, backend-validated
result. No frontend-supplied absolute path is ever accepted, and no
selection is persisted here (configuration persistence is deferred).
"""
from pathlib import Path

from Config.settings import ROOT as REPOSITORY_ROOT

# Closed purpose enum. The frontend never selects arbitrary paths.
FOLDER_PURPOSES = (
    "vault",
    "staging",
    "audit",
    "vector_db",
    "local_llm",
    "embedding_model",
)

# Status vocabulary (mirrors frontend transport contract).
STATUS_CONFIGURED = "configured"
STATUS_INVALID = "invalid"
STATUS_UNAVAILABLE = "unavailable"
STATUS_CANCELLED = "cancelled"


def normalize_purpose(value) -> str:
    if isinstance(value, str) and value in FOLDER_PURPOSES:
        return value
    raise ValueError("purpose must be one of: " + ", ".join(FOLDER_PURPOSES))


def display_for(path) -> str:
    """Safe, non-authoritative display label (basename only)."""
    if not isinstance(path, str) or not path.strip():
        return ""
    try:
        return Path(path).name or str(path)
    except OSError:
        return ""


def tkinter_pick(purpose: str):
    """Open the native OS folder dialog on a dedicated thread.

    Returns ``(status, path, reason)``: ``"cancelled"`` when the user
    closes the dialog, ``"unavailable"`` when no native dialog can be
    opened (headless), else ``"selected"`` with the absolute path.
    No path is treated as validated here.
    """
    import threading

    result: dict = {}

    def _dialog():
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            path = filedialog.askdirectory(
                title="Select folder: " + purpose)
            try:
                root.destroy()
            except Exception:
                pass
            result["path"] = path or ""
        except Exception:
            result["path"] = ""
            result["error"] = True

    worker = threading.Thread(target=_dialog, daemon=True)
    worker.start()
    worker.join()
    if result.get("error"):
        return (STATUS_UNAVAILABLE, "",
                "native folder dialog unavailable on this system")
    if not result.get("path"):
        return (STATUS_CANCELLED, "", "selection cancelled")
    return (STATUS_CONFIGURED, str(result["path"]), "")


def validate_purpose(purpose: str, path: str,
                     paths=None, allow_test_output: bool = False,
                     source_mode: str = "",
                     session_destinations: dict | None = None) -> tuple:
    """Backend-authoritative validation of one selected path.

    Returns ``(status, display, reason)``. Reuses the existing guards:
    ``check_staging_eligible``, ``check_audit_eligible``,
    ``check_vector_store_eligible``; other purposes get the established
    basic directory/containment validation used by the CLI.
    """
    from src.living_authenticity.knowledge.integration.guard import (
        check_audit_eligible,
        check_roots_disjoint,
        check_staging_eligible,
        is_test_mode_authorized,
        resolve_authorized_audit_failed,
        resolve_authorized_audit_passed,
        resolve_authorized_audit_root,
        resolve_authorized_staging_root,
        resolve_guarded_roots,
    )
    from src.living_authenticity.security.path_boundary import (
        PathBoundary,
        find_symlink_component,
    )

    if not isinstance(path, str) or not path.strip():
        return (STATUS_INVALID, "", "empty path")
    symlink_part = find_symlink_component(path)
    if symlink_part is not None:
        return (STATUS_INVALID, "", f"selected path is a symlink or junction: {symlink_part}")
    candidate = Path(path.strip()).expanduser()
    if candidate.is_symlink():
        return (STATUS_INVALID, "", "selected path is a symlink")
    if not candidate.is_dir():
        return (STATUS_INVALID, "",
                "selected path is not an existing directory")
    test_output_root = (REPOSITORY_ROOT / "tests" / "output").resolve()
    candidate_resolved = candidate.expanduser().resolve()
    is_inside_repo = PathBoundary(str(REPOSITORY_ROOT)).is_allowed(path)
    is_strict_descendant = (
        test_output_root in candidate_resolved.parents
        and candidate_resolved != test_output_root
    )
    is_test_auth = bool(allow_test_output) and is_test_mode_authorized(allow_test_output)
    if is_inside_repo:
        if not (is_test_auth and is_strict_descendant):
            return (STATUS_INVALID, "",
                    "selected path is inside the repository workspace")

    guarded = resolve_guarded_roots(paths)
    data = paths if isinstance(paths, dict) else {}
    sess = session_destinations if isinstance(session_destinations, dict) else {}

    def _sess_or(key: str, fallback) -> str:
        s_val = sess.get(key)
        if isinstance(s_val, str) and s_val.strip():
            return s_val.strip()
        return fallback.strip() if isinstance(fallback, str) else ""

    raw_vault = _sess_or(
        "vault",
        (
            data.get("obsidian", {}).get("vault", "")
            if isinstance(data.get("obsidian"), dict) else ""
        ) or (
            data.get("vault", {}).get("root", "")
            if isinstance(data.get("vault"), dict) else ""
        ),
    )
    raw_staging = _sess_or("staging", resolve_authorized_staging_root(data))
    raw_audit = _sess_or("audit", resolve_authorized_audit_root(data))
    raw_vdb = _sess_or(
        "vector_db",
        (
            data.get("vector_db", {}).get("lancedb", "")
            if isinstance(data.get("vector_db"), dict) else ""
        ) or (
            data.get("vector_db", {}).get("root", "")
            if isinstance(data.get("vector_db"), dict) else ""
        ),
    )
    if purpose in ("vault", "staging", "audit", "vector_db"):
        clean_selected = path.strip()
        disjoint_ok, disjoint_reason, _disjoint_check = check_roots_disjoint(
            staging_root=clean_selected if purpose == "staging" else raw_staging,
            audit_root=clean_selected if purpose == "audit" else raw_audit,
            vector_db_path=clean_selected if purpose == "vector_db" else raw_vdb,
            vault_root=clean_selected if purpose == "vault" else raw_vault,
        )
        if not disjoint_ok:
            return (STATUS_INVALID, display_for(path), disjoint_reason)

    if purpose == "staging":
        eligible, reason, _check = check_staging_eligible(
            path, guarded, resolve_authorized_staging_root(paths),
            allow_test_output=allow_test_output)
        return ((STATUS_CONFIGURED if eligible else STATUS_INVALID),
                display_for(path), reason)
    if purpose == "audit":
        eligible, reason, _check = check_audit_eligible(
            path, guarded,
            resolve_authorized_audit_root(paths),
            resolve_authorized_audit_passed(paths),
            resolve_authorized_audit_failed(paths),
            allow_test_output=allow_test_output)
        return ((STATUS_CONFIGURED if eligible else STATUS_INVALID),
                display_for(path), reason)
    if purpose == "vector_db":
        from src.living_authenticity.knowledge.integration.vector import (
            check_vector_store_eligible,
            resolve_production_vector_db,
        )
        data = paths if isinstance(paths, dict) else {}
        vault_value = data.get("obsidian", {}).get("vault", "")
        vault = vault_value if isinstance(vault_value, str) else ""
        prod_vdb = (
            resolve_production_vector_db(data)
            if (allow_test_output or source_mode == "examples")
            else ""
        )
        eligible, reason, _check = check_vector_store_eligible(
            path,
            prod_vdb,
            vault,
            resolve_authorized_audit_root(data),
            resolve_authorized_staging_root(data),
            allow_test_output=allow_test_output)
        return ((STATUS_CONFIGURED if eligible else STATUS_INVALID),
                display_for(path), reason)
    # vault / local_llm / embedding_model: validated as a usable external
    # directory (existence, non-symlink, containment) — backend-owned.
    return (STATUS_CONFIGURED, display_for(path), "")


def pick_and_validate(purpose: str, picker=None,
                      paths=None, allow_test_output: bool = False,
                      source_mode: str = "") -> tuple:
    """Run the native picker, then validate the result authoritatively."""
    purpose = normalize_purpose(purpose)
    choose = picker if picker is not None else tkinter_pick
    status, path, reason = choose(purpose)
    if status != STATUS_CONFIGURED:
        return (status, "", reason)
    return validate_purpose(purpose, path, paths, allow_test_output=allow_test_output, source_mode=source_mode)


__all__ = [
    "FOLDER_PURPOSES",
    "STATUS_CONFIGURED",
    "STATUS_INVALID",
    "STATUS_UNAVAILABLE",
    "STATUS_CANCELLED",
    "normalize_purpose",
    "display_for",
    "tkinter_pick",
    "validate_purpose",
    "pick_and_validate",
]
