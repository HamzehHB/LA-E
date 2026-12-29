"""Focused security regression tests for symlink, junction, and boundary enforcement.

Tests verify:
1. Pre-resolve symlink/junction detection across Vault root, parent components,
   Vector DB root, and final per-Vault index/table directories.
2. Deterministic unit/simulation tests proving `.resolve()` before symlink checks
   does not conceal a symlink whose canonical target is a normal directory.
3. Live Windows NTFS junction tests via `_winapi.CreateJunction` when on Windows.
4. Live filesystem symlink tests when OS privileges permit (explicitly skipped
   without hiding if OS privileges reject symlink creation).
5. Fail-closed prevention of LanceDB opening, read-only retrieval, and Vault
   synchronization authorization, with distinguishable error codes & audit trails.
"""
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from src.living_authenticity.adapter import Launcher
from src.living_authenticity.adapter.app import AdapterError
from src.living_authenticity.adapter.picker import STATUS_INVALID, validate_purpose
from src.living_authenticity.database.lancedb_manager import (
    DatabaseOperationError,
    LanceDBManager,
)
from src.living_authenticity.database.schema import VECTOR_DIMENSION
from src.living_authenticity.knowledge.integration.vector import (
    build_vector_components,
    check_vector_store_eligible,
)
from src.living_authenticity.knowledge.vault.core_validator import (
    CoreFailureCategory,
    CoreResolutionError,
    validate_and_load_core,
)


def _make_test_input_provenance(
    text: str,
    *,
    operating_mode: str = "personal_vault",
    run_id: str = "",
):
    import hashlib
    from src.living_authenticity.knowledge.input.processor import InputProvenance

    encoded = text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return InputProvenance(
        input_id=f"inp-{digest[:12]}",
        input_hash=digest,
        source_type="chat_input",
        resolved_type="text",
        input_type="text",
        byte_length=len(encoded),
        char_length=len(text),
        timestamp="2026-12-27T00:00:00Z",
        operating_mode=operating_mode,
        run_id=run_id,
    )
from src.living_authenticity.knowledge.vault.identity import (
    compute_vault_id,
    resolve_vault_index_dir,
)
from src.living_authenticity.knowledge.vault.sync import (
    VaultSyncError,
    VaultSyncSession,
    inspect_vault_index_drift,
    verify_snapshot_fallback_eligibility,
)
from src.living_authenticity.security.path_boundary import (
    PathBoundary,
    PathOutsideBoundaryError,
    PathSymlinkError,
    find_symlink_component,
    is_symlink_or_junction,
    validate_no_symlink_path,
)


class _DummyEmbedder:
    dimension = VECTOR_DIMENSION
    provider_name = "dummy_provider"
    model_name = "dummy_model"
    model_version = "1.0.0"

    def __init__(self) -> None:
        self.batch_calls = 0
        self.embed_calls = 0

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        self.batch_calls += 1
        return [[0.01 * (i + 1)] * self.dimension for i in range(len(texts))]

    def embed(self, text: str) -> list[float]:
        self.embed_calls += 1
        return [0.01] * self.dimension


def _write_core_vault(vault: Path, title: str = "Core Anchor") -> Path:
    core_dir = vault / "01 Core"
    core_dir.mkdir(parents=True, exist_ok=True)
    core_note = core_dir / "core.md"
    core_note.write_text(
        f"---\nid: core_anchor\ntitle: {title}\ncanonical_type: Core\ndraft: false\n---\n# {title}\n"
        "Core thesis content established purely for synthetic test validation.",
        encoding="utf-8",
    )
    (vault / "ordinary.md").write_text(
        "# Ordinary Note\nSynthetic ordinary vault note content for snapshot validation.",
        encoding="utf-8",
    )
    return core_note


def _init_verified_vault(tmp_path: Path, name: str = "main") -> tuple[dict[str, Any], Path, Path, Path]:
    base = tmp_path / name
    vault = base / "vault"
    vdb = base / "vector_db"
    staging = base / "staging"
    audit = base / "audit"
    for p in (vault, vdb, staging, audit):
        p.mkdir(parents=True, exist_ok=True)
    _write_core_vault(vault)
    paths: dict[str, Any] = {
        "vault": {"root": str(vault)},
        "vector_db": {"root": str(vdb)},
        "staging": {"root": str(staging)},
        "audit": {"root": str(audit)},
    }
    launcher = Launcher(paths=paths, llm_config={"llm": {"provider": "disabled"}})
    launcher._embedder = _DummyEmbedder()
    auth = launcher.authorize_vault_sync(str(vault))
    assert auth["indexed"] is True
    launcher.close()
    return paths, vault, vdb, audit


def _make_junction(link: Path, target: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("NTFS junctions only exist on Windows")
    import _winapi  # type: ignore[import-not-found]

    create_fn = getattr(_winapi, "CreateJunction", None)
    if not callable(create_fn):
        pytest.skip("_winapi.CreateJunction unavailable")
    try:
        create_fn(str(target), str(link))
    except OSError as exc:
        pytest.skip(f"NTFS junction creation unavailable: {exc}")


def _make_symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = True) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _count_lancedb_connect(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import lancedb
    import src.living_authenticity.database.lancedb_manager as mgr_mod

    calls: list[str] = []
    real_connect = lancedb.connect

    def _spy(uri: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(str(uri))
        return real_connect(uri, *args, **kwargs)

    monkeypatch.setattr(lancedb, "connect", _spy)
    monkeypatch.setattr(mgr_mod.lancedb, "connect", _spy)
    return calls


# ==============================================================================
# 1 & 7. Normal non-symlink & canonicalized non-symlink paths accepted
# ==============================================================================

def test_normal_and_canonicalized_paths_inside_boundary_accepted(tmp_path: Path):
    paths, vault, vdb, _audit = _init_verified_vault(tmp_path, "normal_ok")
    sub = vault / "sub"
    sub.mkdir()
    dotdot_vault = sub / ".."
    canonical_vault = validate_no_symlink_path(dotdot_vault, must_exist=True, must_be_dir=True)
    assert canonical_vault == vault.resolve()

    resolved_idx = PathBoundary(str(vdb.resolve())).validate_no_symlink(
        resolve_vault_index_dir(str(vdb), str(dotdot_vault)),
        must_exist=True,
        must_be_dir=True,
        check_children=True,
    )
    assert resolved_idx == resolve_vault_index_dir(str(vdb), str(vault))

    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    res_drift = inspect_vault_index_drift(
        str(dotdot_vault),
        str(vdb),
        pipeline=EvidenceFirstPipeline(),
    )
    assert res_drift["usable"] is True, res_drift
    assert res_drift["fresh"] is True

    launcher = Launcher(paths=paths, llm_config={"llm": {"provider": "disabled"}})
    embedder = _DummyEmbedder()
    launcher._embedder = embedder
    report = launcher._execute_run(
        run_id="run-normal-non-symlink",
        input_text="Observation: Canonicalized non-symlink Vault paths must allow read-only retrieval cleanly.",
        mode_value="personal_vault",
        retrieval_mode="semantic",
        input_provenance=_make_test_input_provenance(
            "Observation: Canonicalized non-symlink Vault paths must allow read-only retrieval cleanly.",
            operating_mode="personal_vault",
            run_id="run-normal-non-symlink",
        ),
    )
    assert report is not None
    assert embedder.embed_calls >= 1
    launcher.close()


# ==============================================================================
# Deterministic unit/simulation tests (proving pre-resolve order)
# ==============================================================================

def test_deterministic_pre_resolve_catches_leaf_and_parent_symlink_without_os_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Prove pre-resolve detection rejects symlink components even when resolve()
    points to an ordinary non-symlink directory whose resolve().is_symlink() is False."""
    real_root = tmp_path / "real_root"
    real_vault = real_root / "vault"
    real_vault.mkdir(parents=True)
    _write_core_vault(real_vault)
    real_vdb = tmp_path / "real_vdb"
    real_vdb.mkdir()

    alias_parent = tmp_path / "alias_parent"
    alias_parent.mkdir()
    alias_vault = alias_parent / "vault"
    alias_vault.mkdir()

    orig_is_symlink = Path.is_symlink

    # Simulate alias_parent/vault being a symlink whose .resolve() lands on real_vault.
    def _fake_is_symlink(self: Path) -> bool:
        if self == alias_vault:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    # Confirm the simulated resolve() bypass scenario: resolved target is NOT a symlink.
    assert alias_vault.resolve().is_symlink() is True  # same Path name without target redirect...
    # Now redirect resolve() to real_vault (which returns False for is_symlink()):
    orig_resolve = Path.resolve

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == alias_vault:
            return orig_resolve(real_vault, strict=strict)
        if alias_vault in self.parents:
            rel = self.relative_to(alias_vault)
            return orig_resolve(real_vault / rel, strict=strict)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    assert alias_vault.resolve().is_symlink() is False

    connect_calls = _count_lancedb_connect(monkeypatch)

    # 1) inspect_vault_index_drift must fail closed BEFORE opening LanceDB or Vault
    res = inspect_vault_index_drift(str(alias_vault), str(real_vdb))
    assert res["usable"] is False
    assert res["error_code"] == "snapshot_integrity_failure"
    assert "vault_root" in res["reason"]
    assert connect_calls == []

    # 2) verify_snapshot_fallback_eligibility must fail closed identically
    fb = verify_snapshot_fallback_eligibility(str(alias_vault), str(real_vdb))
    assert fb["usable"] is False
    assert fb["error_code"] == "snapshot_integrity_failure"
    assert connect_calls == []

    # 3) VaultSyncSession.authorize must refuse authorization
    session = VaultSyncSession()
    with pytest.raises(VaultSyncError, match="vault_root"):
        session.authorize(str(alias_vault), str(real_vdb), embedder=_DummyEmbedder())
    assert session.is_authorized is False
    assert connect_calls == []

    # 4) identity & core validator & picker must reject
    with pytest.raises(PathSymlinkError):
        compute_vault_id(str(alias_vault))
    with pytest.raises(PathSymlinkError):
        resolve_vault_index_dir(str(real_vdb), str(alias_vault))
    with pytest.raises(CoreResolutionError) as exc_core:
        validate_and_load_core("personal_vault", vault_root=str(alias_vault))
    assert exc_core.value.category == CoreFailureCategory.CONFIG_UNAVAILABLE
    status, _disp, reason = validate_purpose("vault", str(alias_vault))
    assert status == STATUS_INVALID
    assert "symlink" in reason.lower()


def test_deterministic_parent_component_with_dotdot_and_index_dir_child_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simulate a symlinked parent traversed via `..` and a symlinked `.lance` table dir."""
    parent_link = tmp_path / "sym_parent"
    parent_link.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    traversal_path = parent_link / ".." / "outside"

    vdb_dir = tmp_path / "vdb"
    idx_dir = vdb_dir / "vault_abc123def456"
    table_dir = idx_dir / "knowledge_vectors.lance"
    table_dir.mkdir(parents=True)

    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self == parent_link or self == table_dir:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    # Parent component before `..` must be caught by find_symlink_component
    found = find_symlink_component(traversal_path)
    assert found == parent_link
    with pytest.raises(PathSymlinkError):
        validate_no_symlink_path(traversal_path)

    # Child `.lance` table symlink inside index_dir must be caught without calling lancedb.connect
    connect_calls = _count_lancedb_connect(monkeypatch)
    with pytest.raises(PathSymlinkError, match="symlink or junction child"):
        PathBoundary(str(vdb_dir)).validate_no_symlink(
            idx_dir, must_exist=True, must_be_dir=True, check_children=True
        )
    with pytest.raises(DatabaseOperationError) as exc_db:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_db.value, "error_code", "") == "snapshot_integrity_failure"
    with pytest.raises(PathSymlinkError) as exc_vec:
        build_vector_components(str(idx_dir), embedder=_DummyEmbedder(), read_only=True)
    assert getattr(exc_vec.value, "error_code", "") == "snapshot_integrity_failure"
    assert connect_calls == []


def test_deterministic_broken_symlink_rejected_by_vector_store_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Broken symlink (exists() == False, is_symlink() == True) must still be rejected."""
    broken_vdb = tmp_path / "broken_vdb"
    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self == broken_vdb:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    assert not broken_vdb.exists()
    eligible, reason, _chk = check_vector_store_eligible(str(broken_vdb), "")
    assert eligible is False
    assert "symlink" in reason.lower()


def test_deterministic_intra_root_index_symlink_and_audit_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An index_dir symlink targeting another valid directory INSIDE vector_db_root must fail closed
    and persist an auditable `snapshot_integrity_failure` record distinct from `core_missing`."""
    paths, vault, vdb, audit = _init_verified_vault(tmp_path, "intra_root")
    idx_dir = resolve_vault_index_dir(str(vdb), str(vault))
    sibling_dir = vdb / "vault_other123456"
    sibling_dir.mkdir(parents=True, exist_ok=True)

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve

    def _fake_is_symlink(self: Path) -> bool:
        if self == idx_dir:
            return True
        return orig_is_symlink(self)

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == idx_dir:
            return orig_resolve(sibling_dir, strict=strict)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    # PathBoundary.validate() alone accepts sibling_dir inside vdb,
    # whereas validate_no_symlink() / inspect_vault_index_drift() / Launcher MUST reject it.
    assert PathBoundary(str(vdb)).is_allowed(str(idx_dir)) is True
    with pytest.raises(PathSymlinkError):
        PathBoundary(str(vdb)).validate_no_symlink(idx_dir, must_exist=False, must_be_dir=True)

    connect_calls = _count_lancedb_connect(monkeypatch)
    drift = inspect_vault_index_drift(str(vault), str(vdb))
    assert drift["usable"] is False
    assert drift["error_code"] == "snapshot_integrity_failure"
    assert "index path" in drift["reason"].lower()
    assert connect_calls == []

    # Execute through real Launcher.start_run() and confirm no retrieval & audited failure
    launcher = Launcher(paths=paths, llm_config={"llm": {"provider": "disabled"}})
    embedder = _DummyEmbedder()
    launcher._embedder = embedder
    started = launcher.start_run(
        input_text="Observation: Symlinked persistent Vault index must fail closed and record audit evidence.",
        source_mode="personal_vault",
        retrieval_mode="semantic",
    )
    run_id = started["run_id"]
    for _ in range(80):
        st = launcher.run_status(run_id)
        if st.get("outcome") in ("FAILED", "STOPPED", "COMPLETED"):
            break
        time.sleep(0.05)

    st = launcher.run_status(run_id)
    assert st.get("outcome") == "FAILED"
    assert st.get("error_code") == "snapshot_integrity_failure"
    assert embedder.embed_calls == 0
    assert connect_calls == []

    errors_log = audit / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    records = [json.loads(ln) for ln in errors_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    matched = [r for r in records if r.get("run_id") == run_id]
    assert len(matched) == 1
    assert matched[0]["validation_result"] == "FAILED"
    assert "symlink" in matched[0]["stop_reason"].lower()
    assert launcher.close() is None


# ==============================================================================
# Real Windows NTFS Junction Tests (live reparse-point checks on Windows)
# ==============================================================================

def test_real_windows_junction_vault_root_and_parent_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real OS NTFS junction checks (explicitly reported as NTFS junctions, distinct from symlinks)."""
    paths, vault, vdb, audit = _init_verified_vault(tmp_path, "junc_vault")
    outside_vault = tmp_path / "outside_vault"
    outside_vault.mkdir()
    _write_core_vault(outside_vault, title="Outside Vault Core")

    # Case A: Junction as Vault root targeting directory outside original boundary
    junc_vault = tmp_path / "vault_junction"
    _make_junction(junc_vault, outside_vault)
    assert is_symlink_or_junction(junc_vault) is True

    connect_calls = _count_lancedb_connect(monkeypatch)
    drift = inspect_vault_index_drift(str(junc_vault), str(vdb))
    assert drift["usable"] is False
    assert drift["error_code"] == "snapshot_integrity_failure"
    assert "vault_root" in drift["reason"]
    assert connect_calls == []

    session = VaultSyncSession()
    with pytest.raises(VaultSyncError, match="vault_root"):
        session.authorize(str(junc_vault), str(vdb), embedder=_DummyEmbedder())
    assert session.is_authorized is False
    assert connect_calls == []

    # Case B: Real junction parent component traversed by child directory path
    junc_parent = tmp_path / "parent_junction"
    real_parent_target = tmp_path / "parent_real"
    (real_parent_target / "nested_vault").mkdir(parents=True)
    _write_core_vault(real_parent_target / "nested_vault")
    _make_junction(junc_parent, real_parent_target)

    nested_via_junction = junc_parent / "nested_vault"
    assert find_symlink_component(nested_via_junction) == junc_parent
    drift_parent = inspect_vault_index_drift(str(nested_via_junction), str(vdb))
    assert drift_parent["usable"] is False
    assert drift_parent["error_code"] == "snapshot_integrity_failure"
    assert "vault_root" in drift_parent["reason"]
    assert connect_calls == []

    # Case C: Launcher run rejects junctioned vault_root & persists distinguishable audit record
    junc_paths = dict(paths)
    junc_paths["vault"] = {"root": str(junc_vault)}
    launcher = Launcher(paths=junc_paths, llm_config={"llm": {"provider": "disabled"}})
    embedder = _DummyEmbedder()
    launcher._embedder = embedder
    started = launcher.start_run(
        input_text="Observation: Real Windows NTFS junctioned vault path must fail closed cleanly.",
        source_mode="personal_vault",
        retrieval_mode="semantic",
    )
    run_id = started["run_id"]
    for _ in range(80):
        st = launcher.run_status(run_id)
        if st.get("outcome") in ("FAILED", "STOPPED", "COMPLETED"):
            break
        time.sleep(0.05)

    st = launcher.run_status(run_id)
    assert st.get("outcome") == "FAILED"
    assert embedder.embed_calls == 0
    assert connect_calls == []
    errors_log = audit / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    launcher.close()


def test_real_windows_junction_vector_db_and_final_index_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real OS NTFS junction checks for vector_db_root, final index_dir, and intra-root escape."""
    paths, vault, vdb, audit = _init_verified_vault(tmp_path, "junc_vdb")
    idx_dir = resolve_vault_index_dir(str(vdb), str(vault))

    # Case A: Junctioned vector_db_root targeting outside dir
    outside_vdb = tmp_path / "outside_vdb"
    outside_vdb.mkdir()
    junc_vdb = tmp_path / "vdb_junction"
    _make_junction(junc_vdb, outside_vdb)

    eligible, reason, _ = check_vector_store_eligible(str(junc_vdb), "")
    assert eligible is False
    assert "symlink" in reason.lower() or "junction" in reason.lower()

    connect_calls = _count_lancedb_connect(monkeypatch)
    drift_vdb = inspect_vault_index_drift(str(vault), str(junc_vdb))
    assert drift_vdb["usable"] is False
    assert drift_vdb["error_code"] == "snapshot_integrity_failure"
    assert "vector_db_root" in drift_vdb["reason"]
    assert connect_calls == []

    session = VaultSyncSession()
    with pytest.raises(VaultSyncError, match="vector_db_root"):
        session.authorize(str(vault), str(junc_vdb), embedder=_DummyEmbedder())
    assert session.is_authorized is False
    assert connect_calls == []

    # Case B: Junction replacing final index_dir targeting outside DB directory
    import shutil

    outside_index = tmp_path / "outside_index"
    shutil.copytree(idx_dir, outside_index)
    shutil.rmtree(idx_dir)
    _make_junction(idx_dir, outside_index)

    assert is_symlink_or_junction(idx_dir) is True
    drift_idx = inspect_vault_index_drift(str(vault), str(vdb))
    assert drift_idx["usable"] is False
    assert drift_idx["error_code"] == "snapshot_integrity_failure"
    assert "index" in drift_idx["reason"].lower()
    assert connect_calls == []

    with pytest.raises(DatabaseOperationError) as exc_mgr:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_mgr.value, "error_code", "") == "snapshot_integrity_failure"
    with pytest.raises(PathSymlinkError):
        build_vector_components(str(idx_dir), embedder=_DummyEmbedder(), read_only=True)
    assert connect_calls == []

    # Launcher read-only retrieval must fail closed with snapshot_integrity_failure and write audit
    launcher = Launcher(paths=paths, llm_config={"llm": {"provider": "disabled"}})
    embedder = _DummyEmbedder()
    launcher._embedder = embedder
    started = launcher.start_run(
        input_text="Observation: Real junctioned final index directory must fail closed cleanly.",
        source_mode="personal_vault",
        retrieval_mode="semantic",
    )
    run_id = started["run_id"]
    for _ in range(80):
        st = launcher.run_status(run_id)
        if st.get("outcome") in ("FAILED", "STOPPED", "COMPLETED"):
            break
        time.sleep(0.05)

    st = launcher.run_status(run_id)
    assert st.get("outcome") == "FAILED"
    assert st.get("error_code") == "snapshot_integrity_failure"
    assert embedder.embed_calls == 0
    assert connect_calls == []
    errors_log = audit / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    launcher.close()


# ==============================================================================
# Real Filesystem Symlink Tests (executed live when OS privileges permit)
# ==============================================================================

def test_real_filesystem_symlink_vault_parent_vdb_and_index_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real filesystem symlink checks; skipped only if OS denies symlink privilege."""
    outside = tmp_path / "outside_real_target"
    outside.mkdir()
    _write_core_vault(outside, title="Outside Target")

    sym_vault = tmp_path / "sym_vault"
    _make_symlink_or_skip(sym_vault, outside, target_is_directory=True)

    # Also construct real parent symlink, vector_db symlink, and index_dir symlink
    real_parent = tmp_path / "real_parent_target"
    nested = real_parent / "nested_vault"
    nested.mkdir(parents=True)
    _write_core_vault(nested)
    sym_parent = tmp_path / "sym_parent_dir"
    _make_symlink_or_skip(sym_parent, real_parent, target_is_directory=True)

    real_vdb = tmp_path / "real_vdb_for_sym"
    real_vdb.mkdir()
    sym_vdb = tmp_path / "sym_vdb_dir"
    _make_symlink_or_skip(sym_vdb, real_vdb, target_is_directory=True)

    connect_calls = _count_lancedb_connect(monkeypatch)

    # 1. Symlinked Vault root rejected before open/auth
    drift_v = inspect_vault_index_drift(str(sym_vault), str(real_vdb))
    assert drift_v["usable"] is False
    assert drift_v["error_code"] == "snapshot_integrity_failure"
    assert "vault_root" in drift_v["reason"]
    assert connect_calls == []

    # 2. Symlinked parent component rejected before open/auth
    drift_p = inspect_vault_index_drift(str(sym_parent / "nested_vault"), str(real_vdb))
    assert drift_p["usable"] is False
    assert drift_p["error_code"] == "snapshot_integrity_failure"
    assert "vault_root" in drift_p["reason"]
    assert connect_calls == []

    # 3. Symlinked Vector DB root rejected before open/auth
    eligible, reason, _ = check_vector_store_eligible(str(sym_vdb), "")
    assert eligible is False
    assert "symlink" in reason.lower()
    drift_vdb = inspect_vault_index_drift(str(outside), str(sym_vdb))
    assert drift_vdb["usable"] is False
    assert drift_vdb["error_code"] == "snapshot_integrity_failure"
    assert "vector_db_root" in drift_vdb["reason"]
    assert connect_calls == []

    # 4. Symlinked final index_dir rejected before open/auth
    idx_dir = resolve_vault_index_dir(str(real_vdb), str(outside))
    outside_idx = tmp_path / "outside_idx"
    outside_idx.mkdir()
    _make_symlink_or_skip(idx_dir, outside_idx, target_is_directory=True)

    drift_idx = inspect_vault_index_drift(str(outside), str(real_vdb))
    assert drift_idx["usable"] is False
    assert drift_idx["error_code"] == "snapshot_integrity_failure"
    assert "index" in drift_idx["reason"].lower()
    assert connect_calls == []

    session = VaultSyncSession()
    with pytest.raises(VaultSyncError):
        session.authorize(str(outside), str(real_vdb), embedder=_DummyEmbedder())
    assert session.is_authorized is False
    assert connect_calls == []


# ==============================================================================
# Assessment A — Bounded Recursive LanceDB Child Validation (Depth 3+)
# ==============================================================================

def test_lancedb_storage_layout_and_bounded_recursive_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify actual LanceDB 0.34.0 nested layout is accepted, and bounds/errors fail closed."""
    _paths, vault, vdb, _audit = _init_verified_vault(tmp_path, "layout_ok")
    idx_dir = resolve_vault_index_dir(str(vdb), str(vault))

    # Directly verify real LanceDB 0.34.0 nested directories and depth-3 files
    kv_dir = idx_dir / "knowledge_vectors.lance"
    assert (kv_dir / "data").is_dir()
    assert (kv_dir / "_versions").is_dir()
    assert (kv_dir / "_transactions").is_dir()
    depth3_files = [
        p for p in (kv_dir / "data").iterdir() if p.is_file()
    ] + [
        p for p in (kv_dir / "_versions").iterdir() if p.is_file()
    ]
    assert len(depth3_files) >= 2, "Expected real LanceDB depth-3 fragment/manifest files"

    # Normal nested LanceDB storage passes bounded recursive validation
    canonical = validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    assert canonical == idx_dir.resolve()

    # Depth exhaustion: 3-level tree (root -> a -> b -> c.txt) rejected at max_child_depth=2
    nested_root = tmp_path / "depth_tree"
    (nested_root / "a" / "b").mkdir(parents=True)
    (nested_root / "a" / "b" / "c.txt").write_text("depth3", encoding="utf-8")
    with pytest.raises(PathOutsideBoundaryError, match="maximum traversal depth"):
        validate_no_symlink_path(
            nested_root,
            must_exist=True,
            must_be_dir=True,
            check_children=True,
            max_child_depth=2,
        )
    # Empty directory at depth 2 has zero deeper children and remains permitted at max_child_depth=2
    (nested_root / "a" / "b" / "c.txt").unlink()
    assert validate_no_symlink_path(
        nested_root,
        must_exist=True,
        must_be_dir=True,
        check_children=True,
        max_child_depth=2,
    ) == nested_root.resolve()

    # Entry-count exhaustion: fail closed when inspected entries exceed max_child_entries
    many_root = tmp_path / "many_tree"
    many_root.mkdir()
    for idx in range(5):
        (many_root / f"f{idx}.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PathOutsideBoundaryError, match="maximum entry limit"):
        validate_no_symlink_path(
            many_root,
            must_exist=True,
            must_be_dir=True,
            check_children=True,
            max_child_entries=3,
        )

    # Unreadable directory (PermissionError) & unexpected OSError fail closed before connect
    connect_calls = _count_lancedb_connect(monkeypatch)
    real_scandir = os.scandir

    def _deny_data_scandir(target: Any = "."):
        if Path(target) == (kv_dir / "data"):
            raise PermissionError("simulated unreadable directory")
        return real_scandir(target)

    monkeypatch.setattr(os, "scandir", _deny_data_scandir)
    with pytest.raises(PathOutsideBoundaryError, match="cannot be inspected safely"):
        validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    with pytest.raises(DatabaseOperationError) as exc_db:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_db.value, "error_code", "") == "snapshot_integrity_failure"
    assert connect_calls == []

    def _boom_scandir(target: Any = "."):
        if Path(target) == (kv_dir / "_versions"):
            raise OSError("simulated I/O failure")
        return real_scandir(target)

    monkeypatch.setattr(os, "scandir", _boom_scandir)
    with pytest.raises(PathOutsideBoundaryError, match="cannot be inspected safely"):
        validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    assert connect_calls == []


def test_real_windows_junction_deep_inside_lancedb_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real OS NTFS junctions at depth 3 inside LanceDB storage fail closed before connect()."""
    paths, vault, vdb, audit = _init_verified_vault(tmp_path, "deep_junc_db")
    idx_dir = resolve_vault_index_dir(str(vdb), str(vault))
    kv_dir = idx_dir / "knowledge_vectors.lance"

    # Case 1: Depth-3 junction inside _indices pointing OUTSIDE index_dir
    indices_dir = kv_dir / "_indices"
    indices_dir.mkdir(exist_ok=True)
    outside_target = tmp_path / "outside_idx_payload"
    outside_target.mkdir()
    (outside_target / "evil.idx").write_text("external", encoding="utf-8")
    junc_out = indices_dir / "junc_outside"
    _make_junction(junc_out, outside_target)

    connect_calls = _count_lancedb_connect(monkeypatch)
    with pytest.raises(PathSymlinkError, match="symlink or junction child"):
        validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    with pytest.raises(DatabaseOperationError) as exc_db:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_db.value, "error_code", "") == "snapshot_integrity_failure"
    with pytest.raises(PathSymlinkError) as exc_vec:
        build_vector_components(str(idx_dir), embedder=_DummyEmbedder(), read_only=True)
    assert getattr(exc_vec.value, "error_code", "") == "snapshot_integrity_failure"

    drift = inspect_vault_index_drift(str(vault), str(vdb))
    assert drift["usable"] is False
    assert drift["error_code"] == "snapshot_integrity_failure"
    assert connect_calls == []

    # Remove outside junction and test Case 2:
    # Depth-3 junction inside data/ pointing INSIDE index_dir (same-root link must also fail)
    junc_out.rmdir()
    intra_target = idx_dir / "intra_dir_target"
    intra_target.mkdir()
    junc_in = kv_dir / "data" / "junc_intra"
    _make_junction(junc_in, intra_target)

    with pytest.raises(PathSymlinkError, match="symlink or junction child"):
        validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    with pytest.raises(DatabaseOperationError) as exc_db2:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_db2.value, "error_code", "") == "snapshot_integrity_failure"
    assert connect_calls == []

    # Full Launcher read-only retrieval must fail closed and audit without calling connect()
    launcher = Launcher(paths=paths, llm_config={"llm": {"provider": "disabled"}})
    embedder = _DummyEmbedder()
    launcher._embedder = embedder
    started = launcher.start_run(
        input_text="Observation: Deep nested junction inside LanceDB data must fail closed cleanly.",
        source_mode="personal_vault",
        retrieval_mode="semantic",
    )
    run_id = started["run_id"]
    for _ in range(80):
        st = launcher.run_status(run_id)
        if st.get("outcome") in ("FAILED", "STOPPED", "COMPLETED"):
            break
        time.sleep(0.05)
    st = launcher.run_status(run_id)
    assert st.get("outcome") == "FAILED"
    assert st.get("error_code") == "snapshot_integrity_failure"
    assert embedder.embed_calls == 0
    assert connect_calls == []
    assert (audit / "errors" / "audit.jsonl").is_file()
    launcher.close()


def test_deterministic_symlink_deep_inside_lancedb_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Deterministic simulation: depth-3 symlinked fragment inside LanceDB fails before connect()."""
    _paths, vault, vdb, _audit = _init_verified_vault(tmp_path, "deep_sym_det")
    idx_dir = resolve_vault_index_dir(str(vdb), str(vault))
    data_files = sorted(p for p in (idx_dir / "knowledge_vectors.lance" / "data").iterdir() if p.is_file())
    assert data_files
    target_frag = data_files[0]

    orig_is_symlink = Path.is_symlink

    def _fake_frag_symlink(self: Path) -> bool:
        if self == target_frag:
            return True
        return orig_is_symlink(self)

    connect_calls = _count_lancedb_connect(monkeypatch)
    monkeypatch.setattr(Path, "is_symlink", _fake_frag_symlink)
    with pytest.raises(PathSymlinkError, match="symlink or junction child"):
        validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    with pytest.raises(DatabaseOperationError) as exc_db:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_db.value, "error_code", "") == "snapshot_integrity_failure"
    assert connect_calls == []


def test_real_os_symlink_deep_inside_lancedb_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real OS symlink at depth 3 inside LanceDB fails closed (skips only if OS denies symlinks)."""
    _paths, vault, vdb, _audit = _init_verified_vault(tmp_path, "deep_sym_real")
    idx_dir = resolve_vault_index_dir(str(vdb), str(vault))

    outside_file = tmp_path / "outside_frag.lance"
    outside_file.write_bytes(b"fake")
    sym_frag = idx_dir / "knowledge_vectors.lance" / "data" / "linked_frag.lance"
    _make_symlink_or_skip(sym_frag, outside_file, target_is_directory=False)

    connect_calls = _count_lancedb_connect(monkeypatch)
    with pytest.raises(PathSymlinkError, match="symlink or junction child"):
        validate_no_symlink_path(idx_dir, must_exist=True, must_be_dir=True, check_children=True)
    with pytest.raises(DatabaseOperationError) as exc_db_real:
        LanceDBManager(db_path=str(idx_dir))
    assert getattr(exc_db_real.value, "error_code", "") == "snapshot_integrity_failure"
    assert connect_calls == []


# ==============================================================================
# Assessment B1 — Preserve Raw Path Identity During Reconciliation
# ==============================================================================

def test_reconciliation_preserves_raw_path_identity_before_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Prove early .resolve() cannot mask a symlink/junction during _execute_reconcile_mutations."""
    vdb = tmp_path / "vdb"
    vdb.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    _write_core_vault(vault)

    real_sub = vault / "02 Observation"
    real_sub.mkdir()
    real_note = real_sub / "real.md"
    real_note.write_text("# Real Observation\nLegitimate vault note content.", encoding="utf-8")

    # Symlink-simulation directory residing inside vault pointing to real_sub
    alias_sub = vault / "03 Concept" / "alias_dir"
    alias_sub.mkdir(parents=True)
    alias_note = alias_sub / "real.md"
    alias_note.write_text("# Alias Observation\nShadow content.", encoding="utf-8")

    session = VaultSyncSession()
    embedder = _DummyEmbedder()
    rep = session.authorize(str(vault), str(vdb), embedder=embedder, auto_watch=False)
    assert rep["fresh"] is True
    assert session._store is not None
    rows_before = session._store.show_all()

    # Normal eligible note succeeds cleanly through _execute_reconcile_mutations
    real_sha = __import__("hashlib").sha256(real_note.read_bytes()).hexdigest()
    normal_snap = {"entries": {"02 Observation/real.md": {"sha256": real_sha}}}
    processed, _rec = session._execute_reconcile_mutations(
        ticket=None,
        current_snapshot=normal_snap,
        added_paths=[],
        modified_paths=["02 Observation/real.md"],
        removed_paths=[],
        validated_core=None,
        v_root_path=vault,
    )
    assert "02 Observation/real.md" in processed

    # Deterministic symlinked parent directory redirecting via .resolve() to non-symlink real_sub
    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve

    def _fake_is_symlink(self: Path) -> bool:
        if self == alias_sub or self == alias_note:
            return True
        return orig_is_symlink(self)

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == alias_note:
            return orig_resolve(real_note, strict=strict)
        if self == alias_sub:
            return orig_resolve(real_sub, strict=strict)
        return orig_resolve(self, strict=strict)

    alias_sha = __import__("hashlib").sha256(real_note.read_bytes()).hexdigest()
    injected_snap = {"entries": {"03 Concept/alias_dir/real.md": {"sha256": alias_sha}}}

    with monkeypatch.context() as m:
        m.setattr(Path, "is_symlink", _fake_is_symlink)
        m.setattr(Path, "resolve", _fake_resolve)
        assert alias_note.resolve().is_symlink() is False  # resolve() masks raw link identity

        for kwargs in (
            {"added_paths": ["03 Concept/alias_dir/real.md"], "modified_paths": [], "removed_paths": []},
            {"added_paths": [], "modified_paths": ["03 Concept/alias_dir/real.md"], "removed_paths": []},
            {"added_paths": [], "modified_paths": [], "removed_paths": ["03 Concept/alias_dir/real.md"]},
        ):
            with pytest.raises(VaultSyncError, match="symlink or junction") as exc_info:
                session._execute_reconcile_mutations(
                    ticket=None,
                    current_snapshot=injected_snap,
                    validated_core=None,
                    v_root_path=vault,
                    **kwargs,
                )
            assert getattr(exc_info.value, "error_code", "") == "snapshot_integrity_failure"

        # Clean rebuild with ticket must also fail closed on alias path before deleting/indexing
        class _FakeRebuildTicket:
            operation_type = "clean_rebuild"

        with pytest.raises(VaultSyncError, match="symlink or junction") as exc_rb:
            session._execute_reconcile_mutations(
                ticket=_FakeRebuildTicket(),  # type: ignore[arg-type]
                current_snapshot=injected_snap,
                added_paths=[],
                modified_paths=[],
                removed_paths=[],
                validated_core=None,
                v_root_path=vault,
            )
        assert getattr(exc_rb.value, "error_code", "") == "snapshot_integrity_failure"

    # Real Windows NTFS junction injected into reconciliation fails closed without mutating rows
    junc_sub = vault / "junc_sub"
    _make_junction(junc_sub, real_sub)
    with pytest.raises(VaultSyncError, match="symlink or junction") as exc_junc:
        session._execute_reconcile_mutations(
            ticket=None,
            current_snapshot={"entries": {"junc_sub/real.md": {"sha256": real_sha}}},
            added_paths=["junc_sub/real.md"],
            modified_paths=[],
            removed_paths=[],
            validated_core=None,
            v_root_path=vault,
        )
    assert getattr(exc_junc.value, "error_code", "") == "snapshot_integrity_failure"
    assert len(session._store.show_all()) == len(rows_before)


# ==============================================================================
# Assessment B2 — Core Folder & Core Content Junction/Symlink Integrity
# ==============================================================================

def test_core_folder_junction_and_symlink_content_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Prove 01 Core cannot be substituted by a Windows junction or symlinked note file."""
    # Case 1: Normal Vault Core passes cleanly
    normal_vault = tmp_path / "normal_core_vault"
    _write_core_vault(normal_vault, title="Authentic Core")
    validated = validate_and_load_core("personal_vault", vault_root=str(normal_vault))
    assert validated.canonical_type == "Core"
    assert len(validated.sha256) == 64

    # Case 2: Real Windows NTFS junction replacing 01 Core pointing INSIDE the same Vault
    intra_vault = tmp_path / "intra_junc_vault"
    obs_dir = intra_vault / "02 Observation"
    obs_dir.mkdir(parents=True)
    (obs_dir / "fake_core.md").write_text(
        "---\nid: fake\ntitle: Fake Core\ncanonical_type: Core\ndraft: false\n---\n# Fake\nImpersonated Core note.",
        encoding="utf-8",
    )
    junc_core_in = intra_vault / "01 Core"
    _make_junction(junc_core_in, obs_dir)

    with pytest.raises(CoreResolutionError) as exc_intra:
        validate_and_load_core("personal_vault", vault_root=str(intra_vault))
    assert exc_intra.value.category == CoreFailureCategory.SECURITY_VIOLATION

    # Case 3: Real Windows NTFS junction replacing 01 Core pointing OUTSIDE Vault
    outside_core = tmp_path / "outside_core"
    outside_core.mkdir()
    (outside_core / "core.md").write_text(
        "---\nid: out\ntitle: Out\ncanonical_type: Core\ndraft: false\n---\n# Out\nExternal target.",
        encoding="utf-8",
    )
    ext_vault = tmp_path / "ext_junc_vault"
    ext_vault.mkdir()
    _make_junction(ext_vault / "01 Core", outside_core)
    with pytest.raises(CoreResolutionError) as exc_ext:
        validate_and_load_core("personal_vault", vault_root=str(ext_vault))
    assert exc_ext.value.category == CoreFailureCategory.SECURITY_VIOLATION

    # Case 4: Real Windows NTFS junction in ancestor directory of Vault
    parent_target = tmp_path / "core_ancestor_real"
    nested_v = parent_target / "vault"
    _write_core_vault(nested_v)
    junc_anc = tmp_path / "core_ancestor_junc"
    _make_junction(junc_anc, parent_target)
    with pytest.raises(CoreResolutionError) as exc_anc:
        validate_and_load_core("personal_vault", vault_root=str(junc_anc / "vault"))
    assert exc_anc.value.category == CoreFailureCategory.CONFIG_UNAVAILABLE

    # Case 5: Core content file is a symlink (deterministic simulation)
    file_sym_vault = tmp_path / "file_sym_vault"
    core_note = _write_core_vault(file_sym_vault)
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == core_note else orig_is_symlink(self))
    with pytest.raises(CoreResolutionError) as exc_file_det:
        validate_and_load_core("personal_vault", vault_root=str(file_sym_vault))
    assert exc_file_det.value.category == CoreFailureCategory.SECURITY_VIOLATION


def test_real_os_symlink_core_content_file_rejected(tmp_path: Path):
    """Real OS symlinked Core content file is rejected before reading (skips only if OS denies symlinks)."""
    real_file_sym_vault = tmp_path / "real_file_sym_vault"
    (real_file_sym_vault / "01 Core").mkdir(parents=True)
    ext_core_file = tmp_path / "ext_core.md"
    ext_core_file.write_text(
        "---\ntitle: Ext\ncanonical_type: Core\ndraft: false\n---\nExternal core file content.",
        encoding="utf-8",
    )
    _make_symlink_or_skip(real_file_sym_vault / "01 Core" / "core.md", ext_core_file, target_is_directory=False)
    with pytest.raises(CoreResolutionError) as exc_file_real:
        validate_and_load_core("personal_vault", vault_root=str(real_file_sym_vault))
    assert exc_file_real.value.category == CoreFailureCategory.SECURITY_VIOLATION


# ==============================================================================
# Assessment B3 — Vault Discovery, Context Resolution & Launcher Lexical Guard
# ==============================================================================

def test_vault_discovery_and_context_block_junctions_and_duplicates(tmp_path: Path):
    """Prove internal/external Vault junctions and junctions at root fail closed cleanly."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        read_vault_context,
        read_vault_units,
        resolve_vault_core_root,
        scan_vault_files,
        snapshot_vault,
    )
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    vault = tmp_path / "context_vault"
    _write_core_vault(vault)
    obs_dir = vault / "02 Observation"
    obs_dir.mkdir()
    (obs_dir / "obs.md").write_text(
        "# Observation\nAuthentic observation note inside 02 Observation directory.",
        encoding="utf-8",
    )
    concepts_dir = vault / "03 Concept"
    concepts_dir.mkdir()
    (concepts_dir / "concept.md").write_text(
        "# Concept\nAuthentic concept note inside 03 Concept directory.",
        encoding="utf-8",
    )

    outside_dir = tmp_path / "outside_notes"
    outside_dir.mkdir()
    (outside_dir / "secret.md").write_text("# Secret\nOutside Vault content.", encoding="utf-8")

    # Create real Windows NTFS junctions inside Vault:
    # 1) internal redirect to 02 Observation (would duplicate obs.md if traversed)
    # 2) internal redirect to 01 Core (would leak Core under 03 Concept)
    # 3) external redirect to outside_dir (would escape Vault if traversed)
    _make_junction(concepts_dir / "junc_obs", obs_dir)
    _make_junction(concepts_dir / "junc_core", vault / "01 Core")
    _make_junction(vault / "junc_outside", outside_dir)

    files, skipped = discover_vault_files(str(vault))
    rel_paths = sorted(p.relative_to(vault).as_posix() for p in files)
    assert rel_paths == [
        "01 Core/core.md",
        "02 Observation/obs.md",
        "03 Concept/concept.md",
        "ordinary.md",
    ]
    assert skipped == 0

    scan = scan_vault_files(str(vault))
    assert sorted(p.relative_to(vault).as_posix() for p in scan.files) == rel_paths
    assert scan.files_skipped == 0
    assert scan.unprocessed_entries == 3
    assert scan.scan_truncated is False

    snap = snapshot_vault(str(vault))
    snap_keys = sorted(p.replace("\\", "/") for p in snap["entries"])
    assert snap_keys == rel_paths
    assert snap["files_discovered"] == 4
    assert snap["files_skipped"] == 0
    assert snap["unprocessed_entries"] == 3
    assert snap["scan_truncated"] is False

    excerpts, exc_skipped = read_vault_context(str(vault))
    assert len(excerpts) == 4
    assert all("secret.md" not in e["source"] and "junc_" not in e["source"] for e in excerpts)
    assert exc_skipped == 0

    units, files_count, unit_skipped = read_vault_units(str(vault), EvidenceFirstPipeline())
    assert files_count == 4
    assert unit_skipped == 0
    assert all("secret.md" not in u.source and "junc_" not in u.source for u in units)

    # resolve_vault_core_root rejects junctioned 01 Core and junctioned vault_root
    assert Path(resolve_vault_core_root(str(vault))).name == "01 Core"
    junc_vault = tmp_path / "junc_vault_ctx"
    _make_junction(junc_vault, vault)
    assert resolve_vault_core_root(str(junc_vault)) == ""
    assert discover_vault_files(str(junc_vault)) == ([], 1)
    junc_snap = snapshot_vault(str(junc_vault))
    assert junc_snap["entries"] == {}
    assert junc_snap["files_discovered"] == 0
    assert junc_snap["files_skipped"] == 0
    assert junc_snap["unprocessed_entries"] == 1
    assert junc_snap["scan_truncated"] is False

    junc_core_vault = tmp_path / "junc_core_ctx"
    junc_core_vault.mkdir()
    _make_junction(junc_core_vault / "01 Core", vault / "01 Core")
    assert resolve_vault_core_root(str(junc_core_vault)) == ""

    # Launcher lexical (token-overlap) retrieval must fail closed on junctioned vault_root
    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(junc_vault)},
            "staging": {"root": str(tmp_path / "stg")},
            "audit": {"root": str(tmp_path / "aud")},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    (tmp_path / "stg").mkdir()
    (tmp_path / "aud").mkdir()
    with pytest.raises(AdapterError) as exc_lex:
        launcher._load_knowledge_corpus(
            "personal_vault",
            EvidenceFirstPipeline(),
            launcher.paths(),
            run_id="run-junc-lex",
        )
    assert getattr(exc_lex.value, "error_code", "") == "snapshot_integrity_failure"
    launcher.close()


def test_vault_discovery_skips_real_internal_and_external_dir_symlinks(tmp_path: Path):
    """Conditional live OS symlink test verifying directory symlinks inside Vault are skipped."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
        snapshot_vault,
    )

    vault = tmp_path / "sym_ctx_vault"
    _write_core_vault(vault)
    obs = vault / "02 Observation"
    obs.mkdir()
    (obs / "note.md").write_text("# Obs\nObservation text.", encoding="utf-8")
    outside = tmp_path / "ext_sym_target"
    outside.mkdir()
    (outside / "ext.md").write_text("# Ext\nOutside note.", encoding="utf-8")

    _make_symlink_or_skip(vault / "sym_obs", obs, target_is_directory=True)
    _make_symlink_or_skip(vault / "sym_out", outside, target_is_directory=True)

    files, skipped = discover_vault_files(str(vault))
    rel = sorted(p.relative_to(vault).as_posix() for p in files)
    assert rel == ["01 Core/core.md", "02 Observation/note.md", "ordinary.md"]
    assert skipped == 0

    scan = scan_vault_files(str(vault))
    assert scan.files_skipped == 0
    assert scan.unprocessed_entries == 2
    assert scan.scan_truncated is False

    snap = snapshot_vault(str(vault))
    assert sorted(p.replace("\\", "/") for p in snap["entries"]) == rel
    assert snap["files_skipped"] == 0
    assert snap["unprocessed_entries"] == 2
    assert snap["scan_truncated"] is False


# ==============================================================================
# Assessment C — Windows Drive-Relative Path Handling
# ==============================================================================

@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive-relative paths apply only on Windows")
def test_windows_drive_relative_path_detects_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify drive-relative paths (e.g. ``E:junc_dir\\note.md``) resolve against drive CWD."""
    real_dir = tmp_path / "real_drive_dir"
    real_dir.mkdir()
    real_note = real_dir / "note.md"
    real_note.write_text("# Drive Relative\nSynthetic test note.", encoding="utf-8")

    junc_dir = tmp_path / "junc_drive_dir"
    _make_junction(junc_dir, real_dir)

    drive = Path(tmp_path).drive
    assert drive and drive.endswith(":")

    monkeypatch.chdir(tmp_path)

    # Drive-relative paths traversing junction must detect junc_dir
    assert find_symlink_component(f"{drive}junc_drive_dir") == junc_dir
    assert find_symlink_component(f"{drive}junc_drive_dir\\note.md") == junc_dir
    assert find_symlink_component(f"{drive}junc_drive_dir\\..\\real_drive_dir\\note.md") == junc_dir

    with pytest.raises(PathSymlinkError):
        validate_no_symlink_path(f"{drive}junc_drive_dir\\note.md")

    # Legitimate non-junction drive-relative and absolute paths return None
    assert find_symlink_component(f"{drive}real_drive_dir\\note.md") is None
    assert find_symlink_component(str(real_note)) is None


# ==============================================================================
# Streaming Enumeration & Bounded Traversal Regression Tests
# ==============================================================================

def _lazy_scandir_cm(
    root_dir: Path,
    names: list[str],
    counter: dict[str, int],
    *,
    dir_names: set[str] | None = None,
):
    """Mocked lazy os.scandir context manager counting yielded entries (not an OS link test)."""
    dirs = dir_names or set()

    class _FakeDirEntry:
        def __init__(self, entry_name: str) -> None:
            self.name = entry_name
            self.path = str(root_dir / entry_name)

        def is_symlink(self) -> bool:
            return False

        def is_junction(self) -> bool:
            return False

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return self.name in dirs

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return self.name not in dirs

    class _LazyScanIter:
        def __enter__(self):
            self._it = self._gen()
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._it)

        def _gen(self):
            for entry_name in names:
                counter["yielded"] += 1
                yield _FakeDirEntry(entry_name)

    return _LazyScanIter()


def test_streaming_bounds_do_not_materialize_full_directory_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Mocked os.scandir proof: enumeration stops at limit+1 without materializing 1000 items."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
        snapshot_vault,
    )

    target_dir = tmp_path / "huge_dir"
    target_dir.mkdir()
    vault_dir = tmp_path / "huge_vault"
    vault_dir.mkdir()

    # 1. Mocked streaming entry limit on validate_no_symlink_path
    counter_path = {"yielded": 0}
    names_1000 = [f"item_{i:04d}.lance" for i in range(1000)]

    def _mock_scandir_path(target: Any = "."):
        if Path(target) == target_dir.resolve():
            return _lazy_scandir_cm(target_dir.resolve(), names_1000, counter_path)
        raise AssertionError(f"Unexpected directory scanned: {target}")

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _mock_scandir_path)
        with pytest.raises(PathOutsideBoundaryError, match="maximum entry limit"):
            validate_no_symlink_path(
                target_dir,
                must_exist=True,
                must_be_dir=True,
                check_children=True,
                max_child_entries=5,
            )
    assert counter_path["yielded"] == 6, (
        f"Expected enumeration to halt after 6th entry (limit=5), yielded {counter_path['yielded']}"
    )

    # 2. Mocked streaming depth limit on validate_no_symlink_path
    deep_root = tmp_path / "depth_mock_root"
    sub = deep_root / "sub"
    sub.mkdir(parents=True)
    counter_depth = {"yielded": 0}
    real_scandir = os.scandir

    def _mock_scandir_depth(target: Any = "."):
        if Path(target) == sub.resolve():
            return _lazy_scandir_cm(sub.resolve(), names_1000, counter_depth)
        return real_scandir(target)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _mock_scandir_depth)
        with pytest.raises(PathOutsideBoundaryError, match="maximum traversal depth"):
            validate_no_symlink_path(
                deep_root,
                must_exist=True,
                must_be_dir=True,
                check_children=True,
                max_child_depth=1,
            )
    assert counter_depth["yielded"] == 1

    # 3. Mocked streaming traversal bound on discover_vault_files, scan_vault_files, and snapshot_vault
    counter_vault = {"yielded": 0}
    md_names = [f"note_{i:04d}.md" for i in range(500)]

    def _mock_scandir_vault(target: Any = "."):
        if Path(target) == vault_dir:
            return _lazy_scandir_cm(vault_dir, md_names, counter_vault)
        raise AssertionError(f"Unexpected vault directory scanned: {target}")

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _mock_scandir_vault)
        files, skipped = discover_vault_files(str(vault_dir), max_scan_entries=5)
    assert files == []
    assert skipped == 0
    assert counter_vault["yielded"] == 6

    counter_scan = {"yielded": 0}

    def _mock_scandir_scan(target: Any = "."):
        if Path(target) == vault_dir:
            return _lazy_scandir_cm(vault_dir, md_names, counter_scan)
        raise AssertionError(f"Unexpected vault directory scanned: {target}")

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _mock_scandir_scan)
        scan = scan_vault_files(str(vault_dir), max_scan_entries=5)
    assert scan.files == []
    assert scan.files_skipped == 0
    assert scan.unprocessed_entries == 6
    assert scan.scan_truncated is True
    assert counter_scan["yielded"] == 6

    counter_snap = {"yielded": 0}

    def _mock_scandir_snap(target: Any = "."):
        if Path(target) == vault_dir:
            return _lazy_scandir_cm(vault_dir, md_names, counter_snap)
        raise AssertionError(f"Unexpected vault directory scanned: {target}")

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _mock_scandir_snap)
        snap = snapshot_vault(str(vault_dir), max_scan_entries=5)
    assert snap["entries"] == {}
    assert snap["files_discovered"] == 0
    assert snap["files_skipped"] == 0
    assert snap["unprocessed_entries"] == 6
    assert snap["scan_truncated"] is True
    assert counter_snap["yielded"] == 6


def test_real_filesystem_bounded_traversal_exact_overflow_and_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real filesystem tests for exact limit, overflow, sorted deterministic order, and hidden exclusion."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
    )

    # 1. PathBoundary exact-limit (5 entries including 1 empty dir) passes, 6th fails
    exact_dir = tmp_path / "exact_tree"
    empty_sub = exact_dir / "empty_sub"
    empty_sub.mkdir(parents=True)
    for name in ("z.txt", "a.txt", "m.txt", "b.txt"):
        (exact_dir / name).write_text("ok", encoding="utf-8")

    assert validate_no_symlink_path(
        exact_dir,
        must_exist=True,
        must_be_dir=True,
        check_children=True,
        max_child_entries=5,
        max_child_depth=2,
    ) == exact_dir.resolve()

    # Verify deterministic sorted checking order below limit (a_first checked before z_second)
    visited_order: list[str] = []
    orig_is_symlink = Path.is_symlink

    def _record_order(self: Path) -> bool:
        if self.parent == exact_dir.resolve():
            visited_order.append(self.name)
        return orig_is_symlink(self)

    with monkeypatch.context() as m:
        m.setattr(Path, "is_symlink", _record_order)
        validate_no_symlink_path(
            exact_dir,
            must_exist=True,
            must_be_dir=True,
            check_children=True,
            max_child_entries=5,
        )
    assert visited_order == sorted(visited_order)

    # Overflow by 1 real entry fails closed
    (exact_dir / "overflow.txt").write_text("too many", encoding="utf-8")
    with pytest.raises(PathOutsideBoundaryError, match="maximum entry limit"):
        validate_no_symlink_path(
            exact_dir,
            must_exist=True,
            must_be_dir=True,
            check_children=True,
            max_child_entries=5,
        )

    # 2. Real Vault exact-limit, sorted output, .obsidian non-descent, junction rejection, and overflow
    vault = tmp_path / "bounded_vault"
    sub = vault / "sub"
    sub.mkdir(parents=True)
    obsidian = vault / ".obsidian"
    obsidian.mkdir()
    for i in range(15):
        (obsidian / f"plugin_{i:02d}.md").write_text("hidden", encoding="utf-8")
    (vault / "b.md").write_text("B note", encoding="utf-8")
    (vault / "a.md").write_text("A note", encoding="utf-8")
    (sub / "c.md").write_text("C note", encoding="utf-8")

    # Entries scanned across root + sub: [.obsidian, a.md, b.md, sub] (4) + [c.md] (1) = 5 total entries
    files_exact, skipped_exact = discover_vault_files(str(vault), max_scan_entries=5)
    assert [p.relative_to(vault).as_posix() for p in files_exact] == ["a.md", "b.md", "sub/c.md"]
    assert skipped_exact == 0

    scan_exact = scan_vault_files(str(vault), max_scan_entries=5)
    assert scan_exact.files == files_exact
    assert scan_exact.files_skipped == 0
    assert scan_exact.unprocessed_entries == 0
    assert scan_exact.scan_truncated is False

    # Real Windows NTFS junction inside Vault remains rejected below scan limit
    ext_target = tmp_path / "ext_target"
    ext_target.mkdir()
    (ext_target / "secret.md").write_text("secret", encoding="utf-8")
    _make_junction(vault / "junc_ext", ext_target)

    files_with_junc, skipped_with_junc = discover_vault_files(str(vault), max_scan_entries=10)
    assert [p.relative_to(vault).as_posix() for p in files_with_junc] == ["a.md", "b.md", "sub/c.md"]
    assert skipped_with_junc == 0

    scan_with_junc = scan_vault_files(str(vault), max_scan_entries=10)
    assert scan_with_junc.files == files_with_junc
    assert scan_with_junc.files_skipped == 0
    assert scan_with_junc.unprocessed_entries == 1
    assert scan_with_junc.scan_truncated is False

    # Overflow in nested subdir (`sub/c.md` exceeds max_scan_entries=5) fails closed without partial output:
    # files_skipped stays 0 (no skipped files encountered), while unprocessed_entries records
    # 1 rejected junction + 2 aborted candidates (a.md, b.md) + 1 overflow entry (sub/c.md) = 4
    files_over_sub, skipped_over_sub = discover_vault_files(str(vault), max_scan_entries=5)
    assert files_over_sub == []
    assert skipped_over_sub == 0

    scan_over_sub = scan_vault_files(str(vault), max_scan_entries=5)
    assert scan_over_sub.files == []
    assert scan_over_sub.files_skipped == 0
    assert scan_over_sub.unprocessed_entries == 4
    assert scan_over_sub.scan_truncated is True

    # Overflow inside root directory (5 entries in root > max_scan_entries=4) fails closed cleanly
    files_over_root, skipped_over_root = discover_vault_files(str(vault), max_scan_entries=4)
    assert files_over_root == []
    assert skipped_over_root == 0

    scan_over_root = scan_vault_files(str(vault), max_scan_entries=4)
    assert scan_over_root.files == []
    assert scan_over_root.files_skipped == 0
    assert scan_over_root.unprocessed_entries == 5
    assert scan_over_root.scan_truncated is True


def test_vault_scan_metric_semantics_files_vs_dirs_non_md_and_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify files_skipped tracks skipped files only while dirs/non-md/overflow stay distinct."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
        snapshot_vault,
    )

    vault = tmp_path / "metrics_vault"
    vault.mkdir()
    obsidian = vault / ".obsidian"
    obsidian.mkdir()
    (obsidian / "app.md").write_text("hidden dir markdown", encoding="utf-8")
    (vault / ".hidden_note.md").write_text("hidden root note", encoding="utf-8")
    (vault / "a_ok.md").write_text("Note A content.", encoding="utf-8")
    (vault / "too_big.md").write_text("X" * 500, encoding="utf-8")
    (vault / "ignore.txt").write_text("plain text", encoding="utf-8")
    (vault / "data.json").write_text("{}", encoding="utf-8")
    (vault / "image.png").write_bytes(b"\x89PNG")

    dir_a = vault / "dir_a"
    dir_a.mkdir()
    (dir_a / "alpha.txt").write_text("non-markdown inside dir_a", encoding="utf-8")
    folder = vault / "folder"
    folder.mkdir()
    (folder / "b_ok.md").write_text("Note B content.", encoding="utf-8")

    outside = tmp_path / "outside_junc_target"
    outside.mkdir()
    (outside / "secret.md").write_text("outside secret", encoding="utf-8")
    _make_junction(vault / "junc_outside", outside)

    # 1. Below scan limit: dirs, .obsidian, .txt/.json/.png are NOT counted in files_skipped;
    #    real skipped files (.hidden_note.md, too_big.md) ARE counted in files_skipped (2),
    #    while rejected junction goes to unprocessed_entries (1).
    files, skipped = discover_vault_files(str(vault), max_bytes_per_file=200)
    assert [p.relative_to(vault).as_posix() for p in files] == ["a_ok.md", "folder/b_ok.md"]
    assert skipped == 2

    scan = scan_vault_files(str(vault), max_bytes_per_file=200)
    assert scan.files == files
    assert scan.files_skipped == 2
    assert scan.unprocessed_entries == 1
    assert scan.scan_truncated is False

    snap = snapshot_vault(str(vault), max_bytes_per_file=200)
    assert sorted(p.replace("\\", "/") for p in snap["entries"]) == ["a_ok.md", "folder/b_ok.md"]
    assert snap["files_discovered"] == 2
    assert snap["files_skipped"] == 2
    assert snap["unprocessed_entries"] == 1
    assert snap["scan_truncated"] is False

    # 2. File-count / size cap: max_files=1 skips folder/b_ok.md accurately
    scan_limited = scan_vault_files(str(vault), max_files=1, max_bytes_per_file=200)
    assert [p.relative_to(vault).as_posix() for p in scan_limited.files] == ["a_ok.md"]
    assert scan_limited.files_skipped == 3  # .hidden_note.md + too_big.md + folder/b_ok.md
    assert scan_limited.unprocessed_entries == 1
    assert scan_limited.scan_truncated is False

    # 3. Overflow after collecting root candidates and queued subdirs:
    #    Root has exactly 10 entries; dir_a hits remaining=0 on alpha.txt.
    #    Fail-closed: returns [] (no partial candidates), scan_truncated=True,
    #    files_skipped=1 (.hidden_note.md only), unprocessed_entries=5
    #    (1 junc_outside + 2 aborted candidates + 1 overflow entry + 1 queued folder).
    files_over, skipped_over = discover_vault_files(
        str(vault), max_bytes_per_file=200, max_scan_entries=10
    )
    assert files_over == []
    assert skipped_over == 1

    scan_over = scan_vault_files(str(vault), max_bytes_per_file=200, max_scan_entries=10)
    assert scan_over.files == []
    assert scan_over.files_skipped == 1
    assert scan_over.unprocessed_entries == 5
    assert scan_over.scan_truncated is True

    snap_over = snapshot_vault(str(vault), max_bytes_per_file=200, max_scan_entries=10)
    assert snap_over["entries"] == {}
    assert snap_over["files_discovered"] == 0
    assert snap_over["files_skipped"] == 1
    assert snap_over["unprocessed_entries"] == 5
    assert snap_over["scan_truncated"] is True

    # 4. Overflow during root scan itself (9 < 10 entries in root): fails closed with 0 files_skipped
    scan_root_over = scan_vault_files(str(vault), max_bytes_per_file=200, max_scan_entries=9)
    assert scan_root_over.files == []
    assert scan_root_over.files_skipped == 0
    assert scan_root_over.unprocessed_entries == 10
    assert scan_root_over.scan_truncated is True

    # 5. Mocked lazy os.scandir with mixed directories and non-Markdown entries:
    #    stops at limit+1 and reports files_skipped == 0 (never counts dirs or non-md as skipped files).
    mixed_dir = tmp_path / "mocked_mixed_vault"
    mixed_dir.mkdir()
    mixed_counter = {"yielded": 0}
    mixed_names = ["sub_01", "notes.txt", "raw.json", "sub_02", "blob.bin", "sub_03"]
    mixed_dirs = {"sub_01", "sub_02", "sub_03"}

    def _mock_scandir_mixed(target: Any = "."):
        if Path(target) == mixed_dir:
            return _lazy_scandir_cm(
                mixed_dir, mixed_names, mixed_counter, dir_names=mixed_dirs
            )
        raise AssertionError(f"Unexpected directory scanned: {target}")

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _mock_scandir_mixed)
        mixed_scan = scan_vault_files(str(mixed_dir), max_scan_entries=4)
    assert mixed_counter["yielded"] == 5
    assert mixed_scan.files == []
    assert mixed_scan.files_skipped == 0
    assert mixed_scan.unprocessed_entries == 5
    assert mixed_scan.scan_truncated is True


# ==============================================================================
# Markdown Symlink Classification Regression Tests
# ==============================================================================


class _FakePosixSymlinkStat:
    """Simulated POSIX lstat result for a symlink (no Windows st_file_attributes)."""

    def __init__(self) -> None:
        self.st_mode = stat.S_IFLNK | 0o777


class _SimulatedSymlinkDirEntry:
    """Mocked os.DirEntry representing a symlink entry without target-type hints."""

    def __init__(self, parent_dir: Path, name: str) -> None:
        self.name = name
        self.path = str(parent_dir / name)

    def is_symlink(self) -> bool:
        return True

    def is_junction(self) -> bool:
        return False

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return False

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return False


def _run_posix_simulated_link_scan(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    simulated_links: dict[Path, str],
    *,
    lstat_errors: set[Path] | None = None,
    readlink_errors: set[Path] | None = None,
    max_bytes_per_file: int = 1_048_576,
):
    """Run ``scan_vault_files`` / ``discover_vault_files`` / ``snapshot_vault`` with simulated POSIX links."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
        snapshot_vault,
    )

    def _key(p: str | os.PathLike[str]) -> str:
        return os.path.normcase(os.path.normpath(str(p)))

    links_by_key = {_key(p): tgt for p, tgt in simulated_links.items()}
    err_lstat_keys = {_key(p) for p in (lstat_errors or set())}
    err_readlink_keys = {_key(p) for p in (readlink_errors or set())}

    entries_by_dir: dict[str, list[Path]] = {}
    for lp in list(simulated_links.keys()) + list(lstat_errors or set()) + list(readlink_errors or set()):
        entries_by_dir.setdefault(_key(lp.parent), []).append(lp)

    real_scandir = os.scandir
    real_lstat = os.lstat
    real_readlink = os.readlink
    lstat_calls: list[str] = []

    class _MixedScanCM:
        def __init__(self, real_cm: Any, extra_paths: list[Path]) -> None:
            self._real_cm = real_cm
            self._extra_paths = extra_paths

        def __enter__(self):
            real_entries = list(self._real_cm.__enter__())
            extra_entries = [
                _SimulatedSymlinkDirEntry(p.parent, p.name) for p in self._extra_paths
            ]
            return iter(real_entries + extra_entries)

        def __exit__(self, exc_type, exc, tb) -> bool:
            return bool(self._real_cm.__exit__(exc_type, exc, tb))

    def _patched_scandir(target: Any = "."):
        real_cm = real_scandir(target)
        extra = entries_by_dir.get(_key(target), [])
        if extra:
            return _MixedScanCM(real_cm, extra)
        return real_cm

    def _patched_lstat(path: Any, *, dir_fd: Any = None):
        k = _key(path)
        lstat_calls.append(k)
        if k in err_lstat_keys:
            raise PermissionError(f"simulated lstat permission denied: {path}")
        if k in links_by_key or k in err_readlink_keys:
            return _FakePosixSymlinkStat()
        return real_lstat(path, dir_fd=dir_fd)

    def _patched_readlink(path: Any, *, dir_fd: Any = None) -> str:
        k = _key(path)
        if k in err_readlink_keys:
            raise OSError(f"simulated readlink failure: {path}")
        if k in links_by_key:
            return links_by_key[k]
        return real_readlink(path, dir_fd=dir_fd)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", _patched_scandir)
        m.setattr(os, "lstat", _patched_lstat)
        m.setattr(os, "readlink", _patched_readlink)
        scan = scan_vault_files(str(vault), max_bytes_per_file=max_bytes_per_file)
        disc_files, disc_skipped = discover_vault_files(
            str(vault), max_bytes_per_file=max_bytes_per_file
        )
        snap = snapshot_vault(str(vault), max_bytes_per_file=max_bytes_per_file)
    return scan, (disc_files, disc_skipped), snap, lstat_calls


def test_markdown_symlink_classification_posix_semantics_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Deterministic POSIX link-semantics test executing on all OSes (not skipped)."""
    import src.living_authenticity.knowledge.vault.context as context_mod

    outside = tmp_path / "outside_area"
    outside.mkdir()
    (outside / "secret.md").write_text("# Secret\nOutside note.", encoding="utf-8")
    outside_sub = outside / "outside_dir"
    outside_sub.mkdir()
    (outside_sub / "leak.md").write_text("# Leak\nOutside dir note.", encoding="utf-8")
    outside_prefix = os.path.normcase(os.path.normpath(str(outside)))

    def _make_base_vault(name: str) -> Path:
        v = tmp_path / name
        v.mkdir()
        (v / "real.md").write_text("# Real\nAuthentic markdown note.", encoding="utf-8")
        (v / "notes.txt").write_text("Plain text.", encoding="utf-8")
        sub = v / "subdir"
        sub.mkdir()
        (sub / "inside.md").write_text("# Inside\nNested note.", encoding="utf-8")
        return v

    # 1. POSIX .md symlink pointing to a regular directory -> NOT files_skipped, NOT traversed
    v1 = _make_base_vault("v_posix_dir")
    scan1, (files1, skip1), snap1, _ = _run_posix_simulated_link_scan(
        v1, monkeypatch, {v1 / "dir_link.md": "subdir"}
    )
    assert [p.relative_to(v1).as_posix() for p in files1] == ["real.md", "subdir/inside.md"]
    assert skip1 == 0
    assert scan1.files_skipped == 0
    assert scan1.unprocessed_entries == 1
    assert snap1["files_skipped"] == 0
    assert snap1["unprocessed_entries"] == 1

    # 2. POSIX .md symlink pointing to a directory named *.md -> NOT files_skipped
    v2 = _make_base_vault("v_posix_md_dir")
    md_dir = v2 / "dir_target.md"
    md_dir.mkdir()
    (md_dir / "nested_in_md_dir.md").write_text("# Nested\nInside dir_target.md.", encoding="utf-8")
    scan2, (files2, skip2), _, _ = _run_posix_simulated_link_scan(
        v2, monkeypatch, {v2 / "md_dir_link.md": "dir_target.md"}
    )
    assert [p.relative_to(v2).as_posix() for p in files2] == [
        "dir_target.md/nested_in_md_dir.md",
        "real.md",
        "subdir/inside.md",
    ]
    assert skip2 == 0
    assert scan2.files_skipped == 0
    assert scan2.unprocessed_entries == 1

    # 3. POSIX .md symlink pointing to a regular .md file (relative, parent-relative, and in-vault abs)
    v3a = _make_base_vault("v_posix_md_rel")
    scan3a, (files3a, skip3a), _, _ = _run_posix_simulated_link_scan(
        v3a, monkeypatch, {v3a / "good_rel.md": "real.md"}
    )
    assert [p.relative_to(v3a).as_posix() for p in files3a] == ["real.md", "subdir/inside.md"]
    assert skip3a == 1
    assert scan3a.files_skipped == 1
    assert scan3a.unprocessed_entries == 0

    v3b = _make_base_vault("v_posix_md_parent_rel")
    scan3b, _, _, _ = _run_posix_simulated_link_scan(
        v3b, monkeypatch, {v3b / "subdir" / "up_link.md": "../real.md"}
    )
    assert scan3b.files_skipped == 1
    assert scan3b.unprocessed_entries == 0

    v3c = _make_base_vault("v_posix_md_abs")
    scan3c, _, _, _ = _run_posix_simulated_link_scan(
        v3c, monkeypatch, {v3c / "good_abs.md": str(v3c.resolve() / "real.md")}
    )
    assert scan3c.files_skipped == 1
    assert scan3c.unprocessed_entries == 0

    # 4. POSIX .md symlink pointing to a non-Markdown file -> NOT files_skipped
    v4 = _make_base_vault("v_posix_non_md_target")
    scan4, (_, skip4), _, _ = _run_posix_simulated_link_scan(
        v4, monkeypatch, {v4 / "wrong_ext.md": "notes.txt"}
    )
    assert skip4 == 0
    assert scan4.files_skipped == 0
    assert scan4.unprocessed_entries == 1

    # 5. Broken POSIX .md symlink -> NOT counted as verified Markdown file
    v5 = _make_base_vault("v_posix_broken")
    scan5, (_, skip5), _, _ = _run_posix_simulated_link_scan(
        v5, monkeypatch, {v5 / "dangling.md": "does_not_exist.md"}
    )
    assert skip5 == 0
    assert scan5.files_skipped == 0
    assert scan5.unprocessed_entries == 1

    # 6. Out-of-boundary .md symlink (external file & external dir, relative & absolute) ->
    #    NOT files_skipped, NOT traversed, and external targets are NEVER lstat-probed
    v6 = _make_base_vault("v_posix_external")
    scan6, (files6, skip6), _, lstat_calls6 = _run_posix_simulated_link_scan(
        v6,
        monkeypatch,
        {
            v6 / "ext_rel_file.md": "../outside_area/secret.md",
            v6 / "ext_rel_dir.md": "../outside_area/outside_dir",
            v6 / "ext_abs_file.md": str(outside.resolve() / "secret.md"),
        },
    )
    assert all("outside" not in p.as_posix() and "secret" not in p.as_posix() for p in files6)
    assert skip6 == 0
    assert scan6.files_skipped == 0
    assert scan6.unprocessed_entries == 3
    assert all(outside_prefix not in call for call in lstat_calls6), (
        f"External path was probed via os.lstat: {lstat_calls6}"
    )

    # 7. Chained POSIX .md symlink (chain.md -> good_rel.md -> real.md) ->
    #    chain.md stays unprocessed_entries (never followed), good_rel.md stays files_skipped (1)
    v7 = _make_base_vault("v_posix_chained")
    scan7, _, _, _ = _run_posix_simulated_link_scan(
        v7,
        monkeypatch,
        {
            v7 / "good_rel.md": "real.md",
            v7 / "chain.md": "good_rel.md",
        },
    )
    assert scan7.files_skipped == 1
    assert scan7.unprocessed_entries == 1

    # 8. Ordinary non-Markdown file symlink -> NOT files_skipped
    v8 = _make_base_vault("v_posix_txt_link")
    scan8, (_, skip8), _, _ = _run_posix_simulated_link_scan(
        v8, monkeypatch, {v8 / "alias.txt": "real.md"}
    )
    assert skip8 == 0
    assert scan8.files_skipped == 0
    assert scan8.unprocessed_entries == 1

    # 9. Filesystem inspection errors during link classification -> conservatively excluded from files_skipped
    v9 = _make_base_vault("v_posix_errors")
    scan9_err, _, _, _ = _run_posix_simulated_link_scan(
        v9,
        monkeypatch,
        {},
        lstat_errors={v9 / "err_lstat.md"},
        readlink_errors={v9 / "err_readlink.md"},
    )
    assert scan9_err.files_skipped == 0
    assert scan9_err.unprocessed_entries == 2

    # Error inside target-component symlink/junction inspection raises OSError -> fail closed to unprocessed_entries
    import inspect

    orig_is_symlink_or_junction = context_mod.is_symlink_or_junction

    def _raise_on_real_md(p: Any) -> bool:
        if Path(p).name == "real.md" and any(
            frame.function == "_is_markdown_file_link" for frame in inspect.stack()
        ):
            raise OSError("simulated target component inspection error")
        return orig_is_symlink_or_junction(p)

    with monkeypatch.context() as m:
        m.setattr(context_mod, "is_symlink_or_junction", _raise_on_real_md)
        scan9_target_err, _, _, _ = _run_posix_simulated_link_scan(
            v3a, monkeypatch, {v3a / "good_rel.md": "real.md"}
        )
    assert scan9_target_err.files_skipped == 0
    assert scan9_target_err.unprocessed_entries == 1

    # 10. Combined separation check across ordinary skipped .md files, valid .md symlink, and non-md/dir/broken links
    v10 = _make_base_vault("v_posix_combined")
    (v10 / ".hidden.md").write_text("hidden markdown note", encoding="utf-8")
    (v10 / "oversized.md").write_text("X" * 500, encoding="utf-8")
    scan10, (files10, skip10), snap10, _ = _run_posix_simulated_link_scan(
        v10,
        monkeypatch,
        {
            v10 / "good_link.md": "real.md",
            v10 / "dir_link.md": "subdir",
            v10 / "txt_link.md": "notes.txt",
            v10 / "broken_link.md": "missing.md",
            v10 / "ext_link.md": "../outside_area/outside_dir",
        },
        max_bytes_per_file=200,
    )
    assert [p.relative_to(v10).as_posix() for p in files10] == ["real.md", "subdir/inside.md"]
    assert skip10 == 3  # .hidden.md + oversized.md + verified good_link.md
    assert scan10.files_skipped == 3
    assert scan10.unprocessed_entries == 4  # dir_link.md + txt_link.md + broken_link.md + ext_link.md
    assert scan10.scan_truncated is False
    assert snap10["files_discovered"] == 2
    assert snap10["files_skipped"] == 3
    assert snap10["unprocessed_entries"] == 4
    assert snap10["scan_truncated"] is False


def test_windows_md_named_directory_junction_not_counted_as_markdown_file(tmp_path: Path):
    """Live Windows NTFS test proving a *.md-named directory junction never counts as a skipped file."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
        snapshot_vault,
    )

    vault = tmp_path / "win_junc_md_vault"
    vault.mkdir()
    (vault / "real.md").write_text("# Real\nLegitimate note.", encoding="utf-8")

    target_dir = tmp_path / "junction_target_dir"
    target_dir.mkdir()
    (target_dir / "secret.md").write_text("# Secret\nMust never be traversed.", encoding="utf-8")

    # Windows directory junction named ``something.md``
    _make_junction(vault / "something.md", target_dir)

    files, skipped = discover_vault_files(str(vault))
    assert [p.relative_to(vault).as_posix() for p in files] == ["real.md"]
    assert skipped == 0

    scan = scan_vault_files(str(vault))
    assert scan.files == files
    assert scan.files_skipped == 0
    assert scan.unprocessed_entries == 1
    assert scan.scan_truncated is False

    snap = snapshot_vault(str(vault))
    assert sorted(p.replace("\\", "/") for p in snap["entries"]) == ["real.md"]
    assert snap["files_discovered"] == 1
    assert snap["files_skipped"] == 0
    assert snap["unprocessed_entries"] == 1
    assert snap["scan_truncated"] is False


def test_live_os_markdown_symlink_classification(tmp_path: Path):
    """Conditional live OS symlink test separating verified .md file links from dir/txt/broken/ext links."""
    from src.living_authenticity.knowledge.vault.context import (
        discover_vault_files,
        scan_vault_files,
        snapshot_vault,
    )

    vault = tmp_path / "live_sym_classification"
    vault.mkdir()
    real_md = vault / "real.md"
    real_md.write_text("# Real\nAuthentic markdown note.", encoding="utf-8")
    notes_txt = vault / "notes.txt"
    notes_txt.write_text("Plain text.", encoding="utf-8")
    empty_sub = vault / "empty_sub"
    empty_sub.mkdir()
    outside = tmp_path / "outside_live_sym"
    outside.mkdir()
    (outside / "leak.md").write_text("# Leak\nExternal.", encoding="utf-8")

    _make_symlink_or_skip(vault / "sym_to_md.md", real_md, target_is_directory=False)
    _make_symlink_or_skip(vault / "sym_to_dir.md", empty_sub, target_is_directory=True)
    _make_symlink_or_skip(vault / "sym_to_txt.md", notes_txt, target_is_directory=False)
    _make_symlink_or_skip(vault / "sym_broken.md", vault / "missing.md", target_is_directory=False)
    _make_symlink_or_skip(vault / "sym_non_md.txt", real_md, target_is_directory=False)
    _make_symlink_or_skip(vault / "sym_ext_dir.md", outside, target_is_directory=True)

    files, skipped = discover_vault_files(str(vault))
    assert files == [real_md]
    assert skipped == 1  # Only sym_to_md.md

    scan = scan_vault_files(str(vault))
    assert scan.files == [real_md]
    assert scan.files_skipped == 1
    assert scan.unprocessed_entries == 5
    assert scan.scan_truncated is False

    snap = snapshot_vault(str(vault))
    assert sorted(p.replace("\\", "/") for p in snap["entries"]) == ["real.md"]
    assert snap["files_discovered"] == 1
    assert snap["files_skipped"] == 1
    assert snap["unprocessed_entries"] == 5
    assert snap["scan_truncated"] is False


# ==============================================================================
# B-1 & B-2 Integration Tests — Fail-Closed Truncation Enforcement
# ==============================================================================


def test_b1_initial_sync_rejects_truncated_vault_snapshot_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B-1(A): Truncated initial Vault scan must never certify SYNC_STATE_FRESH or persist an empty manifest."""
    import src.living_authenticity.knowledge.vault.sync as sync_mod
    from src.living_authenticity.knowledge.vault.identity import resolve_vault_index_dir
    from src.living_authenticity.knowledge.vault.sync import SYNC_STATE_FAILED, SYNC_STATE_FRESH

    base = tmp_path / "b1_initial"
    vault = base / "vault"
    vdb = base / "vector_db"
    staging = base / "staging"
    audit = base / "audit"
    for d in (vault, vdb, staging, audit):
        d.mkdir(parents=True, exist_ok=True)
    _write_core_vault(vault)

    truncated_snapshot = {
        "vault_root": str(vault),
        "entries": {},
        "files_discovered": 0,
        "files_skipped": 0,
        "unprocessed_entries": 25,
        "scan_truncated": True,
    }

    with monkeypatch.context() as m:
        m.setattr(sync_mod, "snapshot_vault", lambda *_a, **_kw: dict(truncated_snapshot))

        # 1. Direct VaultSyncSession.authorize() initial sync must fail closed & roll back
        session = VaultSyncSession()
        with pytest.raises(VaultSyncError, match="truncated") as exc_init:
            session.authorize(
                vault_root=str(vault),
                vector_db_root=str(vdb),
                embedder=_DummyEmbedder(),
                staging_root=str(staging),
                audit_root=str(audit),
            )
        assert getattr(exc_init.value, "error_code", "") == "snapshot_integrity_failure"
        assert session.is_authorized is False
        assert session.status == SYNC_STATE_FAILED

        # Verify store was rolled back cleanly: never certified SYNC_STATE_FRESH, no manifest persisted
        index_dir = resolve_vault_index_dir(str(vdb), str(vault))
        store = LanceDBManager(db_path=str(index_dir))
        state_info = store.inspect_store_state()
        assert state_info.get("state") == "genuine_first_init"
        assert (state_info.get("metadata") or {}) == {}
        assert store.get_metadata() == {}
        assert state_info.get("vector_count", 0) == 0

        # 2. Launcher.authorize_vault_sync() production entrypoint must also fail closed & preserve error_code
        launcher = Launcher(
            paths={
                "vault": {"root": str(vault)},
                "vector_db": {"root": str(vdb)},
                "staging": {"root": str(staging)},
                "audit": {"root": str(audit)},
            },
            llm_config={"llm": {"provider": "disabled"}},
        )
        launcher._embedder = _DummyEmbedder()
        with pytest.raises(AdapterError, match="truncated") as exc_launcher:
            launcher.authorize_vault_sync(str(vault))
        assert getattr(exc_launcher.value, "error_code", "") == "snapshot_integrity_failure"
        launcher.close()


def test_b1_fresh_store_preserves_vectors_and_manifest_on_truncated_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B-1(B): Existing fresh store must not misclassify truncation as deletions or mutate vectors/manifest."""
    import src.living_authenticity.knowledge.vault.sync as sync_mod
    from src.living_authenticity.knowledge.vault.identity import resolve_vault_index_dir
    from src.living_authenticity.knowledge.vault.sync import SYNC_STATE_FAILED, SYNC_STATE_FRESH

    paths, vault, vdb, audit = _init_verified_vault(tmp_path, "b1_existing_fresh")
    staging = Path(paths["staging"]["root"])
    index_dir = resolve_vault_index_dir(str(vdb), str(vault))

    session = VaultSyncSession()
    auth_report = session.authorize(
        vault_root=str(vault),
        vector_db_root=str(vdb),
        embedder=_DummyEmbedder(),
        staging_root=str(staging),
        audit_root=str(audit),
    )
    assert auth_report["status"] == SYNC_STATE_FRESH
    assert session._store is not None

    rows_before = session._store.show_all()
    meta_before = session._store.get_metadata()
    assert len(rows_before) >= 2
    assert meta_before.get("status") == SYNC_STATE_FRESH
    assert "ordinary.md" in meta_before.get("manifest", {}).get("entries", {})

    delete_source_calls = 0
    delete_all_calls = 0
    orig_delete_source = session._store.delete_source
    orig_delete_all = session._store.delete_all

    def _spy_delete_source(source: str) -> int:
        nonlocal delete_source_calls
        delete_source_calls += 1
        return orig_delete_source(source)

    def _spy_delete_all() -> None:
        nonlocal delete_all_calls
        delete_all_calls += 1
        orig_delete_all()

    truncated_snapshot = {
        "vault_root": str(vault),
        "entries": {},
        "files_discovered": 0,
        "files_skipped": 0,
        "unprocessed_entries": 100,
        "scan_truncated": True,
    }

    with monkeypatch.context() as m:
        m.setattr(session._store, "delete_source", _spy_delete_source)
        m.setattr(session._store, "delete_all", _spy_delete_all)
        m.setattr(sync_mod, "snapshot_vault", lambda *_a, **_kw: dict(truncated_snapshot))

        # 1. check_changes() fails closed rather than marking all ordinary notes removed
        with pytest.raises(VaultSyncError, match="truncated") as exc_chk:
            session.check_changes()
        assert getattr(exc_chk.value, "error_code", "") == "snapshot_integrity_failure"
        assert session.status == SYNC_STATE_FAILED

        # 2. request_approval() cannot create a pending approval from truncated data
        with pytest.raises(VaultSyncError, match="truncated") as exc_req:
            session.request_approval(run_id="run-b1-trunc-req")
        assert getattr(exc_req.value, "error_code", "") == "snapshot_integrity_failure"
        assert session._pending_approval is None

        # 3. reconcile() fails closed without deleting vectors or persisting empty manifest
        with pytest.raises(VaultSyncError, match="truncated") as exc_rec:
            session.reconcile()
        assert getattr(exc_rec.value, "error_code", "") == "snapshot_integrity_failure"

        # 4. Restart drift / snapshot fallback checks report snapshot_integrity_failure (NOT core_missing)
        from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

        drift = inspect_vault_index_drift(str(vault), str(vdb), pipeline=EvidenceFirstPipeline())
        assert drift["usable"] is False
        assert drift["verified"] is False
        assert drift["error_code"] == "snapshot_integrity_failure"

        fallback = verify_snapshot_fallback_eligibility(
            str(vault), str(vdb), pipeline=EvidenceFirstPipeline()
        )
        assert fallback["usable"] is False
        assert fallback["verified"] is False
        assert fallback["error_code"] == "snapshot_integrity_failure"

    assert delete_source_calls == 0
    assert delete_all_calls == 0

    check_store = LanceDBManager(db_path=str(index_dir))
    assert sorted(check_store.show_all(), key=lambda r: str(r.get("id", ""))) == sorted(
        rows_before, key=lambda r: str(r.get("id", ""))
    )
    meta_after = check_store.get_metadata()
    assert meta_after == meta_before


def test_b1_pre_commit_revalidation_rejects_independent_truncated_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B-1(C): Independent commit-time snapshot returning scan_truncated=True fails closed before certification."""
    import src.living_authenticity.knowledge.vault.sync as sync_mod
    from src.living_authenticity.knowledge.vault.context import snapshot_vault as real_snapshot_vault
    from src.living_authenticity.knowledge.vault.sync import SYNC_STATE_FAILED, SYNC_STATE_FRESH

    paths, vault, vdb, audit = _init_verified_vault(tmp_path, "b1_commit_trunc")
    staging = Path(paths["staging"]["root"])

    session = VaultSyncSession()
    session.authorize(
        vault_root=str(vault),
        vector_db_root=str(vdb),
        embedder=_DummyEmbedder(),
        staging_root=str(staging),
        audit_root=str(audit),
    )

    # Introduce genuine ordinary note addition and obtain real approval ticket
    (vault / "added_after.md").write_text(
        "# Added Note\nLegitimate ordinary note added before approval.",
        encoding="utf-8",
    )
    app_req = session.request_approval(run_id="run-b1-commit-trunc")
    session.resolve_approval(app_req["approval_id"], "approve", run_id="run-b1-commit-trunc")
    ticket = session._active_ticket
    assert ticket is not None

    # 1st snapshot inside reconcile() succeeds cleanly; 2nd snapshot (inside pre-commit
    # _verify_pre_commit_and_revalidate_core) simulates independent scan truncation.
    snap_calls = 0

    def _truncate_on_commit(v_root: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        if snap_calls == 1:
            return real_snapshot_vault(v_root)
        return {
            "vault_root": v_root,
            "entries": {},
            "files_discovered": 0,
            "files_skipped": 0,
            "unprocessed_entries": 77,
            "scan_truncated": True,
        }

    with monkeypatch.context() as m:
        m.setattr(sync_mod, "snapshot_vault", _truncate_on_commit)
        with pytest.raises(VaultSyncError, match="pre-commit revalidation") as exc_commit:
            session.reconcile(ticket=ticket)

    assert getattr(exc_commit.value, "error_code", "") == "snapshot_integrity_failure"
    assert snap_calls == 2
    assert session.status == SYNC_STATE_FAILED

    assert session._store is not None
    persisted_meta = session._store.get_metadata()
    assert persisted_meta.get("status") != SYNC_STATE_FRESH
    assert persisted_meta.get("manifest", {}).get("scan_truncated", False) is False

    # Defensive verification helpers also fail closed on scan_truncated=True manifests
    ok_cand, reason_cand = session._validate_sync_candidate_consistency(
        candidate_meta={"status": SYNC_STATE_FRESH, "indexed_vectors": 0, "manifest": {"entries": {}}},
        commit_snapshot={"entries": {}, "scan_truncated": True},
    )
    assert ok_cand is False
    assert "scan_truncated" in reason_cand

    # If a persisted manifest is ever tampered to carry scan_truncated=True, baseline check rejects it
    bad_meta = dict(persisted_meta)
    bad_meta["status"] = SYNC_STATE_FRESH
    bad_meta["manifest"] = {"entries": {}, "scan_truncated": True}
    ok_base, reason_base = session._check_index_baseline_consistency(bad_meta)
    assert ok_base is False
    assert "scan_truncated" in reason_base

    session._store.save_metadata(bad_meta)
    drift_bad = inspect_vault_index_drift(str(vault), str(vdb))
    assert drift_bad["usable"] is False
    assert drift_bad["error_code"] == "snapshot_integrity_failure"


def test_b2_lexical_vault_retrieval_fails_closed_on_truncated_scan_and_preserves_empty_and_test_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B-2(A/B/C): Lexical Vault retrieval fails closed on scan_truncated=True while preserving valid empty Vault & Test Mode."""
    import src.living_authenticity.knowledge.vault.context as context_mod
    from src.living_authenticity.knowledge.analysis.retrieval.token_overlap import DefaultRetriever
    from src.living_authenticity.knowledge.governance.audit.persistence import AuditWriter
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
    from src.living_authenticity.knowledge.vault.context import VaultScanResult

    base = tmp_path / "b2_lexical"
    vault = base / "vault"
    staging = base / "staging"
    audit = base / "audit"
    for d in (vault, staging, audit):
        d.mkdir(parents=True, exist_ok=True)
    _write_core_vault(vault)
    AuditWriter(str(audit)).ensure_directories()

    paths_cfg: dict[str, Any] = {
        "obsidian": {"vault": str(vault)},
        "staging": {"root": str(staging)},
        "audit": {
            "root": str(audit),
            "passed": str(audit / "passed"),
            "failed": str(audit / "failed"),
        },
    }

    launcher = Launcher(
        paths=paths_cfg,
        llm_config={"llm": {"provider": "disabled"}},
        is_test_mode=True,
    )
    launcher._session_destinations["vault"] = str(vault)
    launcher._session_destinations["staging"] = str(staging)
    launcher._session_destinations["audit"] = str(audit)

    # A. Lexical Vault overflow -> direct _load_knowledge_corpus & full Launcher.start_run fail closed
    truncated_res = VaultScanResult(
        files=[],
        files_skipped=0,
        unprocessed_entries=42,
        scan_truncated=True,
    )

    events: list[dict[str, Any]] = []
    orig_sink = launcher._sink

    def _capture_sink(payload: dict[str, Any]) -> None:
        events.append(dict(payload))
        orig_sink(payload)

    launcher._sink = _capture_sink

    retrieve_calls = 0
    orig_retrieve = DefaultRetriever.retrieve

    def _spy_retrieve(self: DefaultRetriever, *args: Any, **kwargs: Any):
        nonlocal retrieve_calls
        retrieve_calls += 1
        return orig_retrieve(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(context_mod, "scan_vault_files", lambda *_a, **_kw: truncated_res)
        m.setattr(DefaultRetriever, "retrieve", _spy_retrieve)

        # Direct loader check
        with pytest.raises(AdapterError, match="truncated") as exc_load:
            launcher._load_knowledge_corpus(
                "personal_vault",
                EvidenceFirstPipeline(),
                launcher.paths(),
                run_id="run-b2-direct",
            )
        assert getattr(exc_load.value, "error_code", "") == "snapshot_integrity_failure"
        assert retrieve_calls == 0

        # Full Launcher.start_run(..., retrieval_mode="lexical") flow
        events.clear()
        started = launcher.start_run(
            "Observation: Lexical retrieval over a truncated Vault scan must fail closed without false zero-note success.",
            source_mode="personal_vault",
            retrieval_mode="lexical",
        )
        run_id = started["run_id"]
        st: dict[str, Any] = {}
        for _ in range(80):
            st = launcher.run_status(run_id)
            if st.get("outcome") in ("FAILED", "STOPPED", "COMPLETED") or (
                st.get("accepted") is False and st.get("active") is False
            ):
                break
            time.sleep(0.05)

        assert retrieve_calls == 0
        assert st.get("accepted") is False
        assert st.get("error_code") == "snapshot_integrity_failure"
        assert any(
            ev.get("kind") == "run_rejected"
            and ev.get("error_code") == "snapshot_integrity_failure"
            for ev in events
        )
        assert any(
            ev.get("kind") == "status"
            and ev.get("operation") == "vault_discovery"
            and ev.get("phase") == "failed"
            and ev.get("error_code") == "snapshot_integrity_failure"
            for ev in events
        )
        assert not any(
            "evaluated against authentic Vault" in str(ev.get("message", ""))
            for ev in events
        )

        # C. Mode isolation: Test Mode ("examples") remains completely unaffected by scan_vault_files truncation
        ex_units, ex_core, _ex_ctx = launcher._load_knowledge_corpus(
            "examples",
            EvidenceFirstPipeline(),
            launcher.paths(),
            run_id="run-b2-examples",
        )
        assert len(ex_core) >= 1
        assert isinstance(ex_units, list)

    # B. Legitimately empty (non-truncated) Vault retains valid behavior:
    #    complete scan with 0 ordinary notes (scan_truncated=False) succeeds cleanly
    empty_ord_vault = base / "empty_ordinary_vault"
    empty_ord_vault.mkdir()
    _write_core_vault(empty_ord_vault)
    (empty_ord_vault / "ordinary.md").unlink()
    launcher._session_destinations["vault"] = str(empty_ord_vault)

    empty_scan = VaultScanResult(files=[], files_skipped=0, unprocessed_entries=0, scan_truncated=False)
    with monkeypatch.context() as m:
        m.setattr(context_mod, "scan_vault_files", lambda *_a, **_kw: empty_scan)
        events.clear()
        v_units, c_units, _v_ctx = launcher._load_knowledge_corpus(
            "personal_vault",
            EvidenceFirstPipeline(),
            {"obsidian": {"vault": str(empty_ord_vault)}},
            run_id="run-b2-empty-valid",
        )
    assert v_units == []
    assert len(c_units) >= 1
    assert any(
        ev.get("kind") == "status"
        and "evaluated against authentic Vault (0 vault unit(s)" in str(ev.get("message", ""))
        for ev in events
    )
    assert not any(ev.get("phase") == "failed" for ev in events)

    launcher.close()


# ==============================================================================
# D-1, D-2, and D-4 Regression Tests
# ==============================================================================


def test_d1_pick_folder_vault_switch_without_initialized_sync_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """D-1: Switching Vault folders when _vault_sync_session_instance is _UNSET_SYNC_SESSION
    must not call .revoke() on the sentinel object, while still revoking an initialized session."""
    import http.client
    import Config.settings as settings_mod
    from src.living_authenticity.adapter.app import _UNSET_SYNC_SESSION
    from src.living_authenticity.adapter.picker import STATUS_CONFIGURED
    from src.living_authenticity.adapter.server import LauncherServer

    base = tmp_path / "d1_switch"
    vault_a = base / "vault_a"
    vault_b = base / "vault_b"
    vault_c = base / "vault_c"
    vdb = base / "vector_db"
    staging = base / "staging"
    audit = base / "audit"
    for d in (vault_a, vault_b, vault_c, vdb, staging, audit):
        d.mkdir(parents=True, exist_ok=True)
    for v in (vault_a, vault_b, vault_c):
        _write_core_vault(v)

    saved_mappings: list[dict[str, Any]] = []
    monkeypatch.setattr(
        settings_mod, "save_paths_local", lambda mapping: saved_mappings.append(dict(mapping))
    )

    selected = {"path": str(vault_b)}
    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_a)},
            "vector_db": {"root": str(vdb)},
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
        },
        llm_config={"llm": {"provider": "disabled"}},
        picker=lambda _purpose: (STATUS_CONFIGURED, selected["path"], ""),
    )
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()
    try:
        assert launcher.session_destination("vault") == str(vault_a)
        assert launcher._vault_sync_session_instance is _UNSET_SYNC_SESSION

        # Switch from bootstrapped vault_a to vault_b over real HTTP /api/folders/pick
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
        body = json.dumps({"purpose": "vault"}).encode("utf-8")
        conn.request(
            "POST",
            "/api/folders/pick",
            body=body,
            headers={
                "Content-Type": "application/json",
                "X-LAE-Token": launcher.token,
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 200, raw
        payload = json.loads(raw)
        assert payload["status"] == STATUS_CONFIGURED
        assert launcher.session_destination("vault") == str(vault_b)
        assert launcher._vault_sync_session_instance is _UNSET_SYNC_SESSION

        # Initialize and authorize sync session on vault_b, then switch to vault_c:
        # existing initialized session MUST still be revoked.
        launcher._embedder = _DummyEmbedder()
        auth = launcher.authorize_vault_sync(str(vault_b))
        assert auth["indexed"] is True
        assert launcher._vault_sync_session.is_authorized is True

        selected["path"] = str(vault_c)
        st_c, _disp_c, _reason_c = launcher.pick_folder("vault")
        assert st_c == STATUS_CONFIGURED
        assert launcher.session_destination("vault") == str(vault_c)
        assert launcher._vault_sync_session.is_authorized is False
        assert launcher._vault_sync_session.status == "revoked"
        assert len(saved_mappings) == 2
    finally:
        server.shutdown()
        launcher.close()


def test_d2_http_vault_sync_endpoints_preserve_snapshot_integrity_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """D-2: Real HTTP responses preserve error.error_code == 'snapshot_integrity_failure'
    across authorize and reconcile (with and without ticket) without leaking HTTP 500."""
    import http.client
    import src.living_authenticity.knowledge.vault.sync as sync_mod
    from src.living_authenticity.adapter.server import LauncherServer
    from src.living_authenticity.knowledge.vault.context import (
        snapshot_vault as real_snapshot_vault,
    )
    from src.living_authenticity.knowledge.vault.identity import resolve_vault_index_dir

    base = tmp_path / "d2_http_errors"
    vault = base / "vault"
    vdb = base / "vector_db"
    staging = base / "staging"
    audit = base / "audit"
    for d in (vault, vdb, staging, audit):
        d.mkdir(parents=True, exist_ok=True)
    _write_core_vault(vault)

    launcher = Launcher(
        paths={
            "vault": {"root": str(vault)},
            "vector_db": {"root": str(vdb)},
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    launcher._embedder = _DummyEmbedder()
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()

    def _http_post(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
        body = json.dumps(payload).encode("utf-8")
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Content-Type": "application/json",
                "X-LAE-Token": launcher.token,
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        return resp.status, json.loads(raw)

    truncated_snapshot: dict[str, Any] = {
        "vault_root": str(vault),
        "entries": {},
        "files_discovered": 0,
        "files_skipped": 0,
        "unprocessed_entries": 33,
        "scan_truncated": True,
    }

    try:
        # 1. POST /api/vault/sync/authorize under scan_truncated=True
        with monkeypatch.context() as m:
            m.setattr(sync_mod, "snapshot_vault", lambda *_a, **_kw: dict(truncated_snapshot))
            status1, data1 = _http_post("/api/vault/sync/authorize", {})
        assert status1 == 400, data1
        assert data1["error"]["kind"] == "validation_error"
        assert "truncated" in data1["error"]["message"].lower()
        assert data1["error"]["error_code"] == "snapshot_integrity_failure"

        # Now perform genuine initial authorize cleanly via HTTP
        status_ok, data_ok = _http_post("/api/vault/sync/authorize", {})
        assert status_ok == 200, data_ok
        assert data_ok["indexed"] is True

        index_dir = resolve_vault_index_dir(str(vdb), str(vault))
        store = LanceDBManager(db_path=str(index_dir))
        rows_before = sorted(store.show_all(), key=lambda r: str(r.get("id", "")))
        meta_before = store.get_metadata()

        # 2. POST /api/vault/sync/reconcile without ticket when check_changes() sees scan_truncated=True
        with monkeypatch.context() as m:
            m.setattr(sync_mod, "snapshot_vault", lambda *_a, **_kw: dict(truncated_snapshot))
            status2, data2 = _http_post("/api/vault/sync/reconcile", {})
        assert status2 == 400, data2
        assert data2["error"]["kind"] == "reconcile_error"
        assert "truncated" in data2["error"]["message"].lower()
        assert data2["error"]["error_code"] == "snapshot_integrity_failure"

        # 3. POST /api/vault/sync/reconcile without ticket when check_changes() passes non-stale
        #    and the subsequent reconcile() snapshot sees scan_truncated=True
        snap_calls = 0

        def _truncate_second_call(v_root: str, *_a: Any, **_kw: Any) -> dict[str, Any]:
            nonlocal snap_calls
            snap_calls += 1
            if snap_calls == 1:
                return real_snapshot_vault(v_root)
            return dict(truncated_snapshot)

        with monkeypatch.context() as m:
            m.setattr(sync_mod, "snapshot_vault", _truncate_second_call)
            status3, data3 = _http_post("/api/vault/sync/reconcile", {})
        assert snap_calls == 2
        assert status3 == 400, data3
        assert data3["error"]["kind"] == "reconcile_error"
        assert "truncated" in data3["error"]["message"].lower()
        assert data3["error"]["error_code"] == "snapshot_integrity_failure"

        # Verify persisted vectors and manifest remain unchanged across failed reconciles
        check_store = LanceDBManager(db_path=str(index_dir))
        assert sorted(check_store.show_all(), key=lambda r: str(r.get("id", ""))) == rows_before
        assert check_store.get_metadata() == meta_before

        # 4. POST /api/vault/sync/reconcile WITH valid ticket under scan_truncated=True
        (vault / "extra.md").write_text(
            "# Extra Note\nLegitimate ordinary note added before approval ticket.",
            encoding="utf-8",
        )
        app_req = launcher._vault_sync_session.request_approval(run_id="run-d2-ticket")
        resolved = launcher._vault_sync_session.resolve_approval(
            app_req["approval_id"], "approve", run_id="run-d2-ticket"
        )
        ticket_id = resolved["ticket_id"]
        with monkeypatch.context() as m:
            m.setattr(sync_mod, "snapshot_vault", lambda *_a, **_kw: dict(truncated_snapshot))
            status4, data4 = _http_post("/api/vault/sync/reconcile", {"ticket_id": ticket_id})
        assert status4 == 400, data4
        assert data4["error"]["kind"] == "reconcile_error"
        assert "truncated" in data4["error"]["message"].lower()
        assert data4["error"]["error_code"] == "snapshot_integrity_failure"

        # 5. Ordinary AdapterError without error_code must NOT invent an error_code field
        status5, data5 = _http_post(
            "/api/run",
            {
                "input_text": "hello",
                "source_mode": "examples",
                "retrieval_mode": "unsupported_strategy_xyz",
            },
        )
        assert status5 == 400, data5
        assert data5["error"]["kind"] == "validation_error"
        assert "error_code" not in data5["error"]
    finally:
        server.shutdown()
        launcher.close()


def test_d4_post_restart_read_only_semantic_run_keeps_sync_session_unset(tmp_path: Path):
    """D-4: Post-restart read-only semantic retrieval must not eagerly instantiate VaultSyncSession."""
    from src.living_authenticity.adapter.app import _UNSET_SYNC_SESSION

    paths, _vault, _vdb, _audit = _init_verified_vault(tmp_path, "d4_read_only_unset")
    launcher = Launcher(paths=paths, llm_config={"llm": {"provider": "disabled"}})
    launcher._embedder = _DummyEmbedder()
    try:
        assert launcher._vault_sync_session_instance is _UNSET_SYNC_SESSION
        report = launcher._execute_run(
            run_id="run-d4-unset",
            input_text="Observation: Post-restart read-only semantic retrieval must not eagerly instantiate VaultSyncSession.",
            mode_value="personal_vault",
            retrieval_mode="semantic",
            input_provenance=_make_test_input_provenance(
                "Observation: Post-restart read-only semantic retrieval must not eagerly instantiate VaultSyncSession.",
                operating_mode="personal_vault",
                run_id="run-d4-unset",
            ),
        )
        assert report is not None
        assert launcher._vault_sync_run_info["run-d4-unset"]["sync_authorized"] is False
        assert launcher._vault_sync_run_info["run-d4-unset"]["snapshot_verified"] is True
        assert launcher._vault_sync_session_instance is _UNSET_SYNC_SESSION
    finally:
        launcher.close()
