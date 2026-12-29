"""Embedding model identity and vector-store compatibility checks (stdlib only).

Prevents silently mixing vectors produced by different embedding models
or legacy stores whose embedding identity was never recorded.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

EMBEDDING_IDENTITY_FIELDS = (
    "embedding_provider",
    "embedding_model",
    "embedding_model_fingerprint",
    "embedding_dimension",
)

_SMALL_CONFIG_FILES = (
    "config.json",
    "modules.json",
    "sentence_bert_config.json",
    "tokenizer_config.json",
)
_WEIGHT_SUFFIXES = frozenset({".safetensors", ".bin", ".pt", ".onnx"})
_MAX_CONFIG_BYTES = 256 * 1024


def compute_model_fingerprint(
    model_path: str = "",
    provider_name: str = "",
    model_name: str = "",
    model_version: str = "",
    dimension: int = 0,
) -> str:
    """Compute a privacy-safe fingerprint without loading weights or leaking raw paths."""
    dim = int(dimension or 0)
    p = Path(model_path) if isinstance(model_path, str) and model_path.strip() else None
    if p is not None and p.is_dir() and not p.is_symlink():
        payload: dict[str, Any] = {
            "dimension": dim,
            "configs": {},
            "weights": [],
        }
        for name in _SMALL_CONFIG_FILES:
            cfg = p / name
            if cfg.is_file() and not cfg.is_symlink():
                try:
                    if cfg.stat().st_size <= _MAX_CONFIG_BYTES:
                        payload["configs"][name] = hashlib.sha256(
                            cfg.read_bytes()
                        ).hexdigest()
                except OSError:
                    continue
        try:
            for child in sorted(p.iterdir(), key=lambda c: c.name):
                if (
                    child.is_file()
                    and not child.is_symlink()
                    and child.suffix.lower() in _WEIGHT_SUFFIXES
                ):
                    try:
                        payload["weights"].append([child.name, int(child.stat().st_size)])
                    except OSError:
                        continue
        except OSError:
            pass
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return "emb-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    raw = f"{provider_name}|{model_name}|{model_version}|{dim}"
    return "emb-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def extract_embedder_identity(embedder: Any) -> dict[str, Any]:
    """Extract canonical embedding identity fields from an embedder instance."""
    provider_name = str(getattr(embedder, "provider_name", None) or "").strip()
    if not provider_name:
        provider_name = type(embedder).__name__
    model_name = str(getattr(embedder, "model_name", None) or "").strip()
    if not model_name:
        model_name = type(embedder).__name__
    model_version = str(getattr(embedder, "model_version", None) or "1.0").strip()
    raw_dim = getattr(embedder, "dimension", 0)
    try:
        dimension = int(raw_dim or 0)
    except (TypeError, ValueError):
        dimension = 0
    model_path = str(getattr(embedder, "model_path", None) or "")
    fingerprint = str(getattr(embedder, "model_fingerprint", None) or "").strip()
    if not fingerprint:
        fingerprint = compute_model_fingerprint(
            model_path=model_path,
            provider_name=provider_name,
            model_name=model_name,
            model_version=model_version,
            dimension=dimension,
        )
    return {
        "embedding_provider": provider_name,
        "embedding_model": model_name,
        "embedding_model_fingerprint": fingerprint,
        "embedding_dimension": dimension,
    }


def extract_stored_identity(meta: dict | None) -> dict[str, Any]:
    """Extract the four identity fields recorded in store metadata."""
    data = meta if isinstance(meta, dict) else {}
    raw_dim = data.get("embedding_dimension", 0)
    try:
        dim = int(raw_dim or 0)
    except (TypeError, ValueError):
        dim = 0
    return {
        "embedding_provider": str(data.get("embedding_provider", "") or "").strip(),
        "embedding_model": str(data.get("embedding_model", "") or "").strip(),
        "embedding_model_fingerprint": str(
            data.get("embedding_model_fingerprint", "") or ""
        ).strip(),
        "embedding_dimension": dim,
    }


def check_store_embedding_compatibility(
    meta: dict | None,
    embedder: Any,
    vector_count: int,
) -> dict[str, Any]:
    """Compare stored vector-store identity against active embedder (fail closed).

    - Empty store (``vector_count <= 0``) is compatible (``status='empty'``).
    - Populated store missing any identity field is ``status='unknown'``
      (never assumed compatible; requires explicit user full re-index).
    - Populated store with any differing field is ``status='mismatch'``
      (requires explicit user full re-index).
    """
    active = extract_embedder_identity(embedder)
    stored = extract_stored_identity(meta)
    if int(vector_count or 0) <= 0:
        return {
            "compatible": True,
            "status": "empty",
            "error_code": "",
            "reason": "",
            "stored": stored,
            "active": active,
        }

    missing = [
        key
        for key in EMBEDDING_IDENTITY_FIELDS
        if (key == "embedding_dimension" and stored[key] <= 0)
        or (key != "embedding_dimension" and not stored[key])
    ]
    if missing:
        return {
            "compatible": False,
            "status": "unknown",
            "error_code": "embedding_identity_unknown",
            "reason": (
                "Existing vector store lacks embedding model identity "
                f"({', '.join(missing)}). Do not mix vectors; run an explicit full re-index."
            ),
            "stored": stored,
            "active": active,
        }

    diffs = [key for key in EMBEDDING_IDENTITY_FIELDS if stored[key] != active[key]]
    if diffs:
        return {
            "compatible": False,
            "status": "mismatch",
            "error_code": "embedding_model_mismatch",
            "reason": (
                "Embedding model mismatch between vector store and active model "
                f"({', '.join(diffs)}). Refusing to mix vectors; run an explicit full re-index."
            ),
            "stored": stored,
            "active": active,
        }

    return {
        "compatible": True,
        "status": "match",
        "error_code": "",
        "reason": "",
        "stored": stored,
        "active": active,
    }


__all__ = (
    "EMBEDDING_IDENTITY_FIELDS",
    "compute_model_fingerprint",
    "extract_embedder_identity",
    "extract_stored_identity",
    "check_store_embedding_compatibility",
)
