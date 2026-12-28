"""Bounded vector-store composition for local-integration runs.

Composition only, no new authority. This module wires the existing
embedding service and the existing LanceDB manager into the existing
retrieval contract; it introduces no new pipeline and no new write
authority for knowledge artifacts.

Writes here are vector-index operations on an explicitly supplied,
isolated vector database — a retrieval cache, never an authoritative
knowledge store. Knowledge artifacts still reach the world only
through the existing ``ControlledExecutor`` boundary.
"""
from pathlib import Path
from typing import Any

from Config.settings import ROOT as REPOSITORY_ROOT
from Config.settings import load_paths
from src.living_authenticity.security.path_boundary import (
    PathBoundary,
    PathOutsideBoundaryError,
    PathSymlinkError,
    find_symlink_component,
    validate_no_symlink_path,
)

from .guard import _ALLOWED_SOURCE_SUFFIXES

# Configuration key holding the production vector database. The isolated
# validation database must never resolve to this location.
PRODUCTION_VECTOR_DB_KEY = "vector_db.lancedb"

# Configuration keys for disjointness checks against audit/staging roots.
AUDIT_PATH_KEY = "audit.root"
STAGING_PATH_KEY = "staging.root"


def _lookup(data: dict, dotted_key: str):
    """Walk nested mappings for one dotted key; return None when absent."""
    value = data
    for part in dotted_key.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def resolve_production_vector_db(config=None) -> str:
    """Return the configured production vector database path, or ``""``."""
    data = config if isinstance(config, dict) else load_paths()
    value = _lookup(data, PRODUCTION_VECTOR_DB_KEY)
    return value.strip() if isinstance(value, str) else ""


def check_vector_store_eligible(db_path, production_vector_db="",
                               vault_root="", audit_root="",
                               staging_root="",
                               allow_test_output: bool = False) -> tuple:
    """Return ``(eligible, reason, check)`` for one vector store candidate.

    The candidate must be explicitly supplied, outside the repository,
    and never identical to (or inside) the configured production vector
    database. As a non-authoritative retrieval index it must also stay
    outside the configured Obsidian vault root, so index artifacts can
    never be written into authoritative notes. It must additionally stay
    disjoint from the configured audit and staging roots. The directory
    may or may not exist yet: LanceDB creates an empty database on first
    connect. When it exists, it must be a real directory and not a
    symlink.
    """
    if not isinstance(db_path, str) or not db_path.strip():
        return (False, "vector store path missing", "vector_db")
    symlink_part = find_symlink_component(db_path)
    if symlink_part is not None:
        return (False, f"vector store path contains a symlink or junction ({symlink_part})", "vector_db")
    candidate = Path(db_path.strip()).expanduser()
    if candidate.is_symlink():
        return (False, "vector store is a symlink", "vector_db")
    if candidate.exists() and not candidate.is_dir():
        return (False, "vector store is not a directory", "vector_db")
    test_output_root = (REPOSITORY_ROOT / "tests" / "output").resolve()
    candidate_resolved = candidate.expanduser().resolve()
    is_inside_repo = PathBoundary(str(REPOSITORY_ROOT)).is_allowed(db_path)
    is_strict_descendant = (
        test_output_root in candidate_resolved.parents
        and candidate_resolved != test_output_root
    )
    from .guard import is_test_mode_authorized
    is_test_auth = bool(allow_test_output) and is_test_mode_authorized(allow_test_output)
    if is_inside_repo:
        if not (is_test_auth and is_strict_descendant):
            return (False, "vector store inside repository workspace", "vector_db")
    production = (
        production_vector_db.strip()
        if isinstance(production_vector_db, str) else ""
    )
    if production and PathBoundary(production).is_allowed(db_path):
        return (False, "vector store is the production vector database",
                "vector_db")
    vault = vault_root.strip() if isinstance(vault_root, str) else ""
    if vault and PathBoundary(vault).is_allowed(db_path):
        return (False, "vector store inside the Obsidian vault",
                "vector_db")
    audit = audit_root.strip() if isinstance(audit_root, str) else ""
    if audit and (PathBoundary(audit).is_allowed(db_path)
                  or PathBoundary(db_path).is_allowed(audit)):
        return (False, "vector store overlaps the audit root",
                "vector_db")
    staging = staging_root.strip() if isinstance(staging_root, str) else ""
    if staging and (PathBoundary(staging).is_allowed(db_path)
                    or PathBoundary(db_path).is_allowed(staging)):
        return (False, "vector store overlaps the staging root",
                "vector_db")
    return (True, "", "")


def build_vector_components(vector_db_path, embedder=None, model_path=None,
                            max_candidates: int = 5, cache=None, vault_id: str = "",
                            validated_core_hash: str = "", validated_core: Any = None,
                            raise_on_integrity_error: bool = False,
                            snapshot_stale: bool = False,
                            index_fresh: bool = True,
                            snapshot_verified: bool = True,
                            read_only: bool = False):
    """Build the isolated vector retrieval triple for one run.

    Returns ``(embedder, store, retriever)``. When ``embedder`` is not
    supplied, the real local embedding service is loaded from
    ``model_path``; tests inject a deterministic stub embedder instead
    so the tracked suite needs no model files.
    """
    from src.living_authenticity.database.lancedb_manager import LanceDBManager
    from src.living_authenticity.embedding.service import EmbeddingService
    from src.living_authenticity.knowledge.analysis.retrieval.lancedb_retriever import (
        LanceDBVectorRetriever,
    )
    try:
        validated_db_path = validate_no_symlink_path(
            vector_db_path,
            must_exist=read_only,
            must_be_dir=True,
            check_children=True,
        )
    except (PathSymlinkError, PathOutsideBoundaryError) as exc:
        setattr(exc, "error_code", "snapshot_integrity_failure")
        raise
    if embedder is not None and hasattr(embedder, "embed"):
        service = embedder
    else:
        if not isinstance(model_path, str) or not model_path.strip():
            raise ValueError("model_path is required without an embedder")
        service = EmbeddingService(model_path)
    store = LanceDBManager(db_path=str(validated_db_path))
    if not read_only:
        store.create_knowledge_vector_table()
    retriever = LanceDBVectorRetriever(
        embedding_service=service, db_manager=store,
        max_candidates=max_candidates, cache=cache, vault_id=vault_id,
        validated_core_hash=validated_core_hash,
        validated_core=validated_core,
        raise_on_integrity_error=raise_on_integrity_error,
        snapshot_stale=snapshot_stale,
        index_fresh=index_fresh,
        snapshot_verified=snapshot_verified)
    return (service, store, retriever)
