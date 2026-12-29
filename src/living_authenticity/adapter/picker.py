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


def _lookup_path(mapping: dict | None, section: str, key: str) -> str:
    if not isinstance(mapping, dict):
        return ""
    sub = mapping.get(section)
    if not isinstance(sub, dict):
        return ""
    val = sub.get(key)
    return val.strip() if isinstance(val, str) else ""


_MAX_MODEL_CONFIG_BYTES = 1024 * 1024
_TOKENIZER_MARKERS = (
    "tokenizer.json",
    "tokenizer_config.json",
    "sentencepiece.bpe.model",
    "vocab.txt",
    "spm.model",
)
_WEIGHT_MARKERS = (
    "model.safetensors",
    "pytorch_model.bin",
    "model.safetensors.index.json",
    "pytorch_model.bin.index.json",
)


def _validate_embedding_model_dir(candidate: Path) -> tuple[bool, str]:
    """Validate that ``candidate`` looks like a usable embedding model folder without loading weights."""
    import json

    try:
        entries = list(candidate.iterdir())
    except OSError:
        return (False, "embedding model directory is unreadable")

    names = {e.name for e in entries}
    if any(n.endswith(".lance") for n in names):
        return (False, "selected folder appears to be a LanceDB vector database, not an embedding model")
    if "manifests" in names and "blobs" in names:
        return (False, "selected folder appears to be an Ollama LLM store, not an embedding model")

    cfg_path = candidate / "config.json"
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return (False, "embedding model folder must contain a non-symlink config.json file")
    try:
        if cfg_path.stat().st_size > _MAX_MODEL_CONFIG_BYTES:
            return (False, "embedding model config.json exceeds maximum metadata size")
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (False, "embedding model config.json is not valid JSON")
    if not isinstance(cfg_data, dict):
        return (False, "embedding model config.json must be a JSON object")

    has_tokenizer = any(
        (candidate / m).is_file() and not (candidate / m).is_symlink()
        for m in _TOKENIZER_MARKERS
    )
    if not has_tokenizer:
        return (False, "embedding model folder is missing tokenizer files")

    has_weights = any(
        (candidate / m).is_file() and not (candidate / m).is_symlink()
        for m in _WEIGHT_MARKERS
    ) or any(
        e.is_file() and not e.is_symlink() and e.suffix.lower() in (".safetensors", ".bin")
        for e in entries
    ) or (
        (candidate / "modules.json").is_file() and not (candidate / "modules.json").is_symlink()
    )
    if not has_weights:
        return (False, "embedding model folder is missing model weight files")
    return (True, "")


def _validate_local_llm_dir(candidate: Path) -> tuple[bool, str]:
    """Validate that ``candidate`` is a valid Ollama models folder (empty or manifests/+blobs/)."""
    try:
        entries = list(candidate.iterdir())
    except OSError:
        return (False, "local LLM directory is unreadable")

    if not entries:
        return (True, "")

    names = {e.name for e in entries}
    if any(n.endswith(".lance") for n in names):
        return (False, "selected folder appears to be a LanceDB vector database, not a local LLM store")
    if ".obsidian" in names or any(e.is_file() and e.suffix.lower() == ".md" for e in entries):
        return (False, "selected folder appears to be a notes vault, not a local LLM store")
    has_hf_model = "config.json" in names and any(
        e.is_file() and e.suffix.lower() in (".safetensors", ".bin") for e in entries
    )
    if has_hf_model:
        return (False, "selected folder appears to be an embedding/HuggingFace model, not an Ollama LLM store")

    manifests = candidate / "manifests"
    blobs = candidate / "blobs"
    if (
        manifests.is_dir()
        and not manifests.is_symlink()
        and blobs.is_dir()
        and not blobs.is_symlink()
    ):
        return (True, "")

    return (
        False,
        "local LLM folder must be empty or contain Ollama manifests/ and blobs/ directories",
    )


def validate_purpose_detailed(
    purpose: str,
    path: str,
    paths=None,
    allow_test_output: bool = False,
    source_mode: str = "",
    session_destinations: dict | None = None,
    configured_paths: dict | None = None,
) -> dict:
    """Backend-authoritative validation returning structured rejection metadata.

    Returns ``{"status", "display", "reason", "error_code", "conflict_folders"}``.
    """
    from src.living_authenticity.knowledge.integration.guard import (
        _resolves_identically,
        check_audit_eligible,
        check_staging_eligible,
        is_test_mode_authorized,
        resolve_audit_guarded_roots,
        resolve_data_root,
        resolve_guarded_roots,
    )
    from src.living_authenticity.security.path_boundary import (
        PathBoundary,
        find_symlink_component,
    )

    if not isinstance(path, str) or not path.strip():
        return {
            "status": STATUS_INVALID,
            "display": "",
            "reason": "empty path",
            "error_code": "folder_empty_path",
            "conflict_folders": [],
        }
    clean_selected = path.strip()
    symlink_part = find_symlink_component(clean_selected)
    if symlink_part is not None:
        return {
            "status": STATUS_INVALID,
            "display": "",
            "reason": f"selected path is a symlink or junction: {symlink_part}",
            "error_code": "folder_symlink_rejected",
            "conflict_folders": [],
        }
    candidate = Path(clean_selected).expanduser()
    if candidate.is_symlink():
        return {
            "status": STATUS_INVALID,
            "display": "",
            "reason": "selected path is a symlink",
            "error_code": "folder_symlink_rejected",
            "conflict_folders": [],
        }
    if not candidate.is_dir():
        return {
            "status": STATUS_INVALID,
            "display": "",
            "reason": "selected path is not an existing directory",
            "error_code": "folder_not_directory",
            "conflict_folders": [],
        }
    display = display_for(clean_selected)
    test_output_root = (REPOSITORY_ROOT / "tests" / "output").resolve()
    candidate_resolved = candidate.expanduser().resolve()
    is_inside_repo = PathBoundary(str(REPOSITORY_ROOT)).is_allowed(clean_selected)
    is_strict_descendant = (
        test_output_root in candidate_resolved.parents
        and candidate_resolved != test_output_root
    )
    is_test_auth = bool(allow_test_output) and is_test_mode_authorized(allow_test_output)
    if is_inside_repo and not (is_test_auth and is_strict_descendant):
        return {
            "status": STATUS_INVALID,
            "display": display,
            "reason": "selected path is inside the repository workspace",
            "error_code": "folder_inside_repository",
            "conflict_folders": [purpose, "repository"],
        }

    data = paths if isinstance(paths, dict) else {}
    cfg_src = configured_paths if isinstance(configured_paths, dict) else data
    sess = session_destinations if isinstance(session_destinations, dict) else {}

    def _sess_or(key: str, fallback: str) -> str:
        s_val = sess.get(key)
        if isinstance(s_val, str) and s_val.strip():
            return s_val.strip()
        return fallback.strip() if isinstance(fallback, str) else ""

    selected_roles = {
        "vault": _sess_or(
            "vault",
            _lookup_path(cfg_src, "obsidian", "vault")
            or _lookup_path(cfg_src, "vault", "root"),
        ),
        "staging": _sess_or("staging", _lookup_path(cfg_src, "staging", "root")),
        "audit": _sess_or("audit", _lookup_path(cfg_src, "audit", "root")),
        "vector_db": _sess_or(
            "vector_db",
            _lookup_path(cfg_src, "vector_db", "lancedb")
            or _lookup_path(cfg_src, "vector_db", "root"),
        ),
        "embedding_model": _sess_or(
            "embedding_model",
            _lookup_path(cfg_src, "models", "bge_m3"),
        ),
        "local_llm": _sess_or(
            "local_llm",
            _lookup_path(cfg_src, "models", "local_llm"),
        ),
    }

    # 1. Pairwise disjointness across all six user-selectable folders.
    if purpose in selected_roles:
        for other_role, other_path in selected_roles.items():
            if other_role == purpose or not other_path:
                continue
            try:
                overlaps = (
                    PathBoundary(clean_selected).is_allowed(other_path)
                    or PathBoundary(other_path).is_allowed(clean_selected)
                )
            except Exception:
                return {
                    "status": STATUS_INVALID,
                    "display": display,
                    "reason": f"path comparison failed between {purpose} and {other_role}",
                    "error_code": "folder_overlap",
                    "conflict_folders": [purpose, other_role],
                }
            if overlaps:
                return {
                    "status": STATUS_INVALID,
                    "display": display,
                    "reason": f"{purpose} overlaps {other_role}",
                    "error_code": "folder_overlap",
                    "conflict_folders": [purpose, other_role],
                }

    # 2. Reject data.root itself (or any folder enclosing data.root).
    data_root = resolve_data_root(data)
    if data_root:
        try:
            is_data_root_conflict = (
                _resolves_identically(clean_selected, data_root)
                or PathBoundary(clean_selected).is_allowed(data_root)
            )
        except Exception:
            is_data_root_conflict = True
        if is_data_root_conflict:
            return {
                "status": STATUS_INVALID,
                "display": display,
                "reason": f"{purpose} overlaps data_root",
                "error_code": "folder_overlap",
                "conflict_folders": [purpose, "data_root"],
            }

    # 3. Reject overlap with non-selectable guarded roots (memory, zotero, exports, cache, models).
    other_guarded: list[tuple[str, str]] = [
        ("memory", _lookup_path(data, "memory", "root")),
        ("zotero", _lookup_path(data, "zotero", "library")),
        ("exports", _lookup_path(data, "exports", "root")),
        ("cache", _lookup_path(data, "cache", "root")),
    ]
    models_root = _lookup_path(data, "models", "root")
    if models_root:
        other_guarded.append(("models", models_root))
    if purpose != "embedding_model":
        bge_path = _lookup_path(data, "models", "bge_m3")
        if bge_path:
            other_guarded.append(("models", bge_path))
    if purpose != "local_llm":
        llm_path = _lookup_path(data, "models", "local_llm")
        if llm_path:
            other_guarded.append(("models", llm_path))

    for g_role, g_path in other_guarded:
        if not g_path:
            continue
        try:
            overlaps = (
                PathBoundary(clean_selected).is_allowed(g_path)
                or PathBoundary(g_path).is_allowed(clean_selected)
            )
        except Exception:
            return {
                "status": STATUS_INVALID,
                "display": display,
                "reason": f"path comparison failed between {purpose} and {g_role}",
                "error_code": "folder_overlap",
                "conflict_folders": [purpose, g_role],
            }
        if overlaps:
            return {
                "status": STATUS_INVALID,
                "display": display,
                "reason": f"{purpose} overlaps {g_role}",
                "error_code": "folder_overlap",
                "conflict_folders": [purpose, g_role],
            }

    # 4. Purpose-specific eligibility guards.
    # For staging and audit, picking a new folder authorizes ONLY that exact
    # folder once persisted (data.root itself and all guarded/selected overlaps
    # were already rejected above). Execution-time guards stay strictly fail-closed.
    if purpose == "staging":
        eligible, reason, _check = check_staging_eligible(
            clean_selected,
            guarded_roots=resolve_guarded_roots(data),
            authorized_staging_root=clean_selected,
            allow_test_output=allow_test_output,
            data_root=data_root,
        )
        return {
            "status": STATUS_CONFIGURED if eligible else STATUS_INVALID,
            "display": display,
            "reason": reason,
            "error_code": "" if eligible else "folder_ineligible",
            "conflict_folders": [],
        }
    if purpose == "audit":
        eligible, reason, _check = check_audit_eligible(
            clean_selected,
            guarded_roots=resolve_audit_guarded_roots(data),
            authorized_audit_root=clean_selected,
            authorized_passed="",
            authorized_failed="",
            allow_test_output=allow_test_output,
            data_root=data_root,
        )
        return {
            "status": STATUS_CONFIGURED if eligible else STATUS_INVALID,
            "display": display,
            "reason": reason,
            "error_code": "" if eligible else "folder_ineligible",
            "conflict_folders": [],
        }
    if purpose == "vector_db":
        from src.living_authenticity.knowledge.integration.vector import (
            check_vector_store_eligible,
            resolve_production_vector_db,
        )
        prod_vdb = (
            resolve_production_vector_db(data)
            if (allow_test_output or source_mode == "examples")
            else ""
        )
        eligible, reason, _check = check_vector_store_eligible(
            clean_selected,
            prod_vdb,
            selected_roles["vault"],
            selected_roles["audit"],
            selected_roles["staging"],
            allow_test_output=allow_test_output,
        )
        error_code = ""
        conflict_folders: list[str] = []
        if not eligible:
            if "production vector database" in reason.lower():
                error_code = "folder_overlap"
                conflict_folders = ["vector_db", "production_vector_db"]
            else:
                error_code = "folder_ineligible"
        return {
            "status": STATUS_CONFIGURED if eligible else STATUS_INVALID,
            "display": display,
            "reason": reason,
            "error_code": error_code,
            "conflict_folders": conflict_folders,
        }

    if purpose == "embedding_model":
        ok, reason = _validate_embedding_model_dir(candidate)
        if not ok:
            return {
                "status": STATUS_INVALID,
                "display": display,
                "reason": reason,
                "error_code": "folder_invalid_embedding_model",
                "conflict_folders": [],
            }
    if purpose == "local_llm":
        ok, reason = _validate_local_llm_dir(candidate)
        if not ok:
            return {
                "status": STATUS_INVALID,
                "display": display,
                "reason": reason,
                "error_code": "folder_invalid_local_llm",
                "conflict_folders": [],
            }

    # vault / validated local_llm / validated embedding_model
    return {
        "status": STATUS_CONFIGURED,
        "display": display,
        "reason": "",
        "error_code": "",
        "conflict_folders": [],
    }


def validate_purpose(purpose: str, path: str,
                     paths=None, allow_test_output: bool = False,
                     source_mode: str = "",
                     session_destinations: dict | None = None,
                     configured_paths: dict | None = None) -> tuple:
    """Backend-authoritative validation of one selected path.

    Returns ``(status, display, reason)``. Reuses the existing guards:
    ``check_staging_eligible``, ``check_audit_eligible``,
    ``check_vector_store_eligible``; other purposes get the established
    basic directory/containment validation.
    """
    res = validate_purpose_detailed(
        purpose,
        path,
        paths=paths,
        allow_test_output=allow_test_output,
        source_mode=source_mode,
        session_destinations=session_destinations,
        configured_paths=configured_paths,
    )
    return (res["status"], res["display"], res["reason"])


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
    "validate_purpose_detailed",
    "validate_purpose",
    "pick_and_validate",
]
