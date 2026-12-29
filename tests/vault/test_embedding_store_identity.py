"""Part B Item 1 tests: Embedding store identity, mismatch/unknown blocking, and explicit full re-index."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from Config import settings
from src.living_authenticity.adapter.app import Launcher
from src.living_authenticity.adapter.server import LauncherServer
from src.living_authenticity.database.lancedb_manager import (
    DatabaseOperationError,
    LanceDBManager,
)
from src.living_authenticity.embedding.identity import EMBEDDING_IDENTITY_FIELDS
from src.living_authenticity.knowledge.analysis.retrieval.lancedb_retriever import (
    LanceDBVectorRetriever,
)
from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
    KnowledgeUnit,
)
from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
from src.living_authenticity.knowledge.vault.core_validator import (
    validate_and_load_core,
)
from src.living_authenticity.knowledge.vault.identity import (
    compute_vault_id,
    resolve_vault_index_dir,
)
from src.living_authenticity.knowledge.vault.sync import (
    SYNC_STATE_FRESH,
    SYNC_STATE_REINDEX_REQUIRED,
    VaultSyncSession,
)
from tests.adapter.test_launcher_transport import _request


class _StubEmbedder:
    def __init__(
        self,
        *,
        provider_name: str = "stub_local",
        model_name: str = "model-a",
        model_fingerprint: str = "emb-aaaaaaaaaaaa0001",
        dimension: int = 8,
        seed: float = 0.25,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.model_fingerprint = model_fingerprint
        self.dimension = dimension
        self._seed = seed

    def embed(self, text: str) -> list[float]:
        return [self._seed] * self.dimension

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[self._seed + 0.01 * i] * self.dimension for i in range(len(texts))]


def _make_vault(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    vault = tmp_path / "vault"
    core = vault / "01 Core"
    obs = vault / "02 Observation"
    core.mkdir(parents=True)
    obs.mkdir(parents=True)
    (core / "core-epistemology.md").write_text(
        "---\ntitle: Core Epistemology\ncanonical_type: Core\ndraft: false\n---\n\n"
        "Methodological foundation: All knowledge must trace back to authentic empirical observations.\n",
        encoding="utf-8",
    )
    (obs / "obs-note.md").write_text(
        "---\ntitle: Observation Note\n---\n\n"
        "Empirical observation about calm morning routines and careful study habits.\n",
        encoding="utf-8",
    )
    vdb = tmp_path / "vector_db"
    staging = tmp_path / "staging"
    audit = tmp_path / "audit"
    for d in (vdb, staging, audit):
        d.mkdir(parents=True, exist_ok=True)
    return vault, vdb, staging, audit


def _query_unit() -> KnowledgeUnit:
    return KnowledgeUnit(
        id="ku-emb-id-0001",
        source="<query>",
        original_text="calm morning routines",
        cleaned_text="calm morning routines",
        normalized_text="calm morning routines",
        meaning="calm morning routines",
        position=0,
    )


def _setup_isolated_cfg(tmp_path: Path, monkeypatch) -> Path:
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    real_cfg = settings.ROOT / "Config"
    for name in (
        settings.PATHS_EXAMPLE_FILE,
        settings.LLM_EXAMPLE_FILE,
        settings.LOCALIZATION_EXAMPLE_FILE,
        settings.MODELS_FILE,
    ):
        shutil.copy2(real_cfg / name, cfg / name)
    monkeypatch.setattr(settings, "CONFIG_DIR", cfg)
    return cfg


def test_sync_records_all_four_embedding_identity_fields(tmp_path):
    vault, vdb, staging, audit = _make_vault(tmp_path)
    emb_a = _StubEmbedder(
        provider_name="stub_local",
        model_name="bge-m3-a",
        model_fingerprint="emb-1111111111111111",
        dimension=8,
    )
    pipeline = EvidenceFirstPipeline()
    session = VaultSyncSession()
    try:
        res = session.authorize(
            vault_root=str(vault),
            vector_db_root=str(vdb),
            embedder=emb_a,
            pipeline=pipeline,
            staging_root=str(staging),
            audit_root=str(audit),
            auto_watch=False,
        )
        assert res["status"] == SYNC_STATE_FRESH
        assert res["fresh"] is True

        index_dir = resolve_vault_index_dir(str(vdb), str(vault))
        store = LanceDBManager(db_path=str(index_dir))
        meta = store.get_metadata()
        for field in EMBEDDING_IDENTITY_FIELDS:
            assert field in meta, f"missing {field} in {meta}"
        assert meta["embedding_provider"] == "stub_local"
        assert meta["embedding_model"] == "bge-m3-a"
        assert meta["embedding_model_fingerprint"] == "emb-1111111111111111"
        assert meta["embedding_dimension"] == 8
    finally:
        session.close()


def test_embedding_mismatch_blocks_sync_and_retrieval_without_deleting_vectors(tmp_path):
    vault, vdb, staging, audit = _make_vault(tmp_path)
    emb_a = _StubEmbedder(
        model_name="model-a",
        model_fingerprint="emb-aaaaaaaaaaaaaaaa",
        dimension=8,
    )
    emb_b = _StubEmbedder(
        model_name="model-b",
        model_fingerprint="emb-bbbbbbbbbbbbbbbb",
        dimension=6,
        seed=0.75,
    )
    pipeline = EvidenceFirstPipeline()
    session_a = VaultSyncSession()
    try:
        assert session_a.authorize(
            vault_root=str(vault),
            vector_db_root=str(vdb),
            embedder=emb_a,
            pipeline=pipeline,
            staging_root=str(staging),
            audit_root=str(audit),
            auto_watch=False,
        )["status"] == SYNC_STATE_FRESH
    finally:
        session_a.close()

    index_dir = resolve_vault_index_dir(str(vdb), str(vault))
    store = LanceDBManager(db_path=str(index_dir))
    vectors_before = len(store.show_all())
    assert vectors_before > 0

    # New session with mismatched embedder: authorize() & reconcile() block without deleting
    session_b = VaultSyncSession()
    try:
        auth_b = session_b.authorize(
            vault_root=str(vault),
            vector_db_root=str(vdb),
            embedder=emb_b,
            pipeline=pipeline,
            staging_root=str(staging),
            audit_root=str(audit),
            auto_watch=False,
        )
        assert auth_b["status"] == SYNC_STATE_REINDEX_REQUIRED
        assert auth_b["reindex_required"] is True
        assert auth_b["error_code"] == "embedding_model_mismatch"
        assert auth_b["embedding_status"] == "mismatch"
        assert len(store.show_all()) == vectors_before

        rec_b = session_b.reconcile()
        assert rec_b["status"] == SYNC_STATE_REINDEX_REQUIRED
        assert rec_b["reindex_required"] is True
        assert rec_b["error_code"] == "embedding_model_mismatch"
        assert len(store.show_all()) == vectors_before

        # Retriever also blocks with embedding_model_mismatch and deletes nothing
        validated_core = validate_and_load_core("personal_vault", vault_root=str(vault), pipeline=pipeline)
        retriever = LanceDBVectorRetriever(
            embedding_service=emb_b,
            db_manager=store,
            vault_id=compute_vault_id(str(vault)),
            validated_core=validated_core,
            raise_on_integrity_error=True,
        )
        with pytest.raises(DatabaseOperationError) as exc_info:
            retriever.retrieve(_query_unit())
        assert exc_info.value.error_code == "embedding_model_mismatch"
        assert len(store.show_all()) == vectors_before
    finally:
        session_b.close()


def test_unknown_legacy_store_blocks_without_deleting_vectors(tmp_path):
    vault, vdb, staging, audit = _make_vault(tmp_path)
    emb_a = _StubEmbedder(dimension=8)
    pipeline = EvidenceFirstPipeline()
    session = VaultSyncSession()
    try:
        assert session.authorize(
            vault_root=str(vault),
            vector_db_root=str(vdb),
            embedder=emb_a,
            pipeline=pipeline,
            staging_root=str(staging),
            audit_root=str(audit),
            auto_watch=False,
        )["status"] == SYNC_STATE_FRESH
    finally:
        session.close()

    index_dir = resolve_vault_index_dir(str(vdb), str(vault))
    store = LanceDBManager(db_path=str(index_dir))
    vectors_before = len(store.show_all())
    assert vectors_before > 0

    # Strip the 4 embedding identity fields to simulate a legacy store
    meta = dict(store.get_metadata())
    for field in EMBEDDING_IDENTITY_FIELDS:
        meta.pop(field, None)
    store.save_metadata(meta)

    session2 = VaultSyncSession()
    try:
        auth_u = session2.authorize(
            vault_root=str(vault),
            vector_db_root=str(vdb),
            embedder=emb_a,
            pipeline=pipeline,
            staging_root=str(staging),
            audit_root=str(audit),
            auto_watch=False,
        )
        assert auth_u["status"] == SYNC_STATE_REINDEX_REQUIRED
        assert auth_u["reindex_required"] is True
        assert auth_u["embedding_status"] == "unknown"
        assert auth_u["error_code"] == "embedding_identity_unknown"
        assert len(store.show_all()) == vectors_before

        rec_u = session2.reconcile()
        assert rec_u["status"] == SYNC_STATE_REINDEX_REQUIRED
        assert rec_u["error_code"] == "embedding_identity_unknown"
        assert len(store.show_all()) == vectors_before

        validated_core = validate_and_load_core("personal_vault", vault_root=str(vault), pipeline=pipeline)
        retriever = LanceDBVectorRetriever(
            embedding_service=emb_a,
            db_manager=store,
            vault_id=compute_vault_id(str(vault)),
            validated_core=validated_core,
            raise_on_integrity_error=True,
        )
        with pytest.raises(DatabaseOperationError) as exc_info:
            retriever.retrieve(_query_unit())
        assert exc_info.value.error_code == "embedding_identity_unknown"
        assert len(store.show_all()) == vectors_before
    finally:
        session2.close()


def test_full_reindex_and_api_endpoint_rebuild_across_dimension_change(tmp_path, monkeypatch):
    _setup_isolated_cfg(tmp_path, monkeypatch)
    vault, vdb, staging, audit = _make_vault(tmp_path)
    emb_dir = tmp_path / "emb_dir"
    emb_dir.mkdir()
    (emb_dir / "config.json").write_text('{"architectures": ["XLMRobertaModel"]}', encoding="utf-8")
    (emb_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    (emb_dir / "model.safetensors").write_bytes(b"stub")

    emb_1024 = _StubEmbedder(
        model_name="old-model",
        model_fingerprint="emb-old0000000000000",
        dimension=16,
    )
    emb_768 = _StubEmbedder(
        model_name="new-model",
        model_fingerprint="emb-new0000000000000",
        dimension=12,
        seed=0.5,
    )

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault)},
            "vector_db": {"lancedb": str(vdb)},
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
            "models": {"bge_m3": str(emb_dir)},
        },
        open_browser=False,
    )
    launcher._embedder = emb_1024
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()
    try:
        # Initial sync with emb_1024
        first = launcher.authorize_vault_sync()
        assert first["indexed"] is True
        assert first["status"] == SYNC_STATE_FRESH

        # Switch embedder to emb_768 (different model, fingerprint, and dimension)
        launcher._embedder = emb_768
        blocked = launcher.authorize_vault_sync()
        assert blocked["indexed"] is False
        assert blocked["status"] == SYNC_STATE_REINDEX_REQUIRED
        assert blocked["reindex_required"] is True
        assert blocked["error_code"] == "embedding_model_mismatch"

        # Client-supplied vault_root rejected on /api/vault/sync/reindex
        st_bad, body_bad = _request(
            server,
            "POST",
            "/api/vault/sync/reindex",
            body={"vault_root": str(vault)},
            token=launcher.token,
        )
        assert st_bad == 400
        assert json.loads(body_bad)["error"]["error_code"] == "client_vault_root_not_allowed"

        # Explicit full re-index via API succeeds across dimension change
        st_ok, body_ok = _request(
            server,
            "POST",
            "/api/vault/sync/reindex",
            body={},
            token=launcher.token,
        )
        assert st_ok == 200, body_ok
        payload = json.loads(body_ok)
        assert payload["indexed"] is True
        assert payload["status"] == SYNC_STATE_FRESH

        # Metadata updated to new embedder & retrieval works with new embedder
        index_dir = resolve_vault_index_dir(str(vdb), str(vault))
        store = LanceDBManager(db_path=str(index_dir))
        meta = store.get_metadata()
        assert meta["embedding_model"] == "new-model"
        assert meta["embedding_model_fingerprint"] == "emb-new0000000000000"
        assert meta["embedding_dimension"] == 12

        pipeline = EvidenceFirstPipeline()
        validated_core = validate_and_load_core("personal_vault", vault_root=str(vault), pipeline=pipeline)
        retriever = LanceDBVectorRetriever(
            embedding_service=emb_768,
            db_manager=store,
            vault_id=compute_vault_id(str(vault)),
            validated_core=validated_core,
            raise_on_integrity_error=True,
        )
        result = retriever.retrieve(_query_unit())
        assert result is not None
        assert len(result.candidates) > 0
    finally:
        server.shutdown()


def test_reindex_vault_uses_newly_selected_model_b_not_cached_model_a(tmp_path, monkeypatch):
    """Item 2: Load model A, select model B, run Full Re-index -> store identity MUST be B."""
    _setup_isolated_cfg(tmp_path, monkeypatch)
    vault, vdb, staging, audit = _make_vault(tmp_path)

    model_a = tmp_path / "model_a"
    model_b = tmp_path / "model_b"
    for d, arch, dim, payload in (
        (model_a, "ModelA", 16, b"weights-model-a"),
        (model_b, "ModelB", 12, b"weights-model-b-different"),
    ):
        d.mkdir()
        (d / "config.json").write_text(json.dumps({"architectures": [arch], "hidden_size": dim}), encoding="utf-8")
        (d / "tokenizer.json").write_text("{}", encoding="utf-8")
        (d / "model.safetensors").write_bytes(payload)

    class _FakeHFModel:
        def __init__(self, path: str) -> None:
            is_b = Path(path).resolve() == model_b.resolve()
            self.provider_name = "fake_hf"
            self.model_name = "model-b" if is_b else "model-a"
            self.model_version = "1.0"
            self._dim = 12 if is_b else 16
            self._val = 0.7 if is_b else 0.3

        def get_dimension(self) -> int:
            return self._dim

        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[self._val] * self._dim for _ in texts]

    monkeypatch.setattr(
        "src.living_authenticity.embedding.service.load_embedding_model",
        lambda path: _FakeHFModel(path),
    )

    picked = {"embedding_model": str(model_a)}
    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault)},
            "vector_db": {"lancedb": str(vdb)},
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
            "models": {"bge_m3": str(model_a)},
        },
        picker=lambda purpose: ("configured", picked[purpose], ""),
        open_browser=False,
    )
    try:
        # 1. Initial sync loads & caches model A
        res_a = launcher.authorize_vault_sync()
        assert res_a["status"] == SYNC_STATE_FRESH
        index_dir = resolve_vault_index_dir(str(vdb), str(vault))
        store = LanceDBManager(db_path=str(index_dir))
        meta_a = store.get_metadata()
        assert meta_a["embedding_model"] == "model-a"
        assert meta_a["embedding_dimension"] == 16
        assert launcher._embedder is not None

        # 2. Pick model B via launcher -> invalidates cached model A
        picked["embedding_model"] = str(model_b)
        pick_res = launcher.pick_folder_detailed("embedding_model")
        assert pick_res["status"] == "configured", pick_res
        assert launcher._embedder is None

        # 3. Full Re-index must use model B
        res_b = launcher.reindex_vault()
        assert res_b["status"] == SYNC_STATE_FRESH
        meta_b = LanceDBManager(db_path=str(index_dir)).get_metadata()
        assert meta_b["embedding_model"] == "model-b"
        assert meta_b["embedding_dimension"] == 12
        assert meta_b["embedding_model_fingerprint"] != meta_a["embedding_model_fingerprint"]

        # 4. Even if a stale embedder for model A was still cached directly while session points to model B:
        from src.living_authenticity.embedding.service import EmbeddingService
        launcher._embedder = EmbeddingService(str(model_a))
        launcher._embedder_model_path = launcher._norm_model_path(str(model_a))
        launcher._session_destinations["embedding_model"] = str(model_b)
        res_b2 = launcher.reindex_vault()
        assert res_b2["status"] == SYNC_STATE_FRESH
        meta_b2 = LanceDBManager(db_path=str(index_dir)).get_metadata()
        assert meta_b2["embedding_model"] == "model-b"
        assert meta_b2["embedding_dimension"] == 12
    finally:
        launcher.close()


def test_reindex_and_run_mutual_exclusion(tmp_path, monkeypatch):
    """Item 3: Full Re-index blocked during active run; new/retry/fix run blocked during re-index."""
    import threading
    from src.living_authenticity.adapter.app import AdapterError

    _setup_isolated_cfg(tmp_path, monkeypatch)
    vault, vdb, staging, audit = _make_vault(tmp_path)
    emb_dir = tmp_path / "emb_mutex"
    emb_dir.mkdir()
    (emb_dir / "config.json").write_text('{"architectures": ["XLMRobertaModel"]}', encoding="utf-8")
    (emb_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    (emb_dir / "model.safetensors").write_bytes(b"stub")

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault)},
            "vector_db": {"lancedb": str(vdb)},
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
            "models": {"bge_m3": str(emb_dir)},
        },
        open_browser=False,
    )
    launcher._embedder = _StubEmbedder(dimension=8)
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()
    try:
        # Case A: Active run blocks POST /api/vault/sync/reindex with HTTP 409
        launcher._active_run_id = "run-active-mutex"
        st_r, body_r = _request(server, "POST", "/api/vault/sync/reindex", body={}, token=launcher.token)
        assert st_r == 409, body_r
        assert json.loads(body_r)["error"]["error_code"] == "reindex_blocked_active_run"
        launcher._active_run_id = ""

        # Case B: In-progress Full Re-index blocks POST /api/run, retry, fix, and second re-index
        entered = threading.Event()
        release = threading.Event()
        errors: list[Exception] = []

        class _BlockingSession:
            _embedder = launcher._embedder

            def full_reindex(self, **kwargs):
                entered.set()
                release.wait(timeout=5.0)
                raise RuntimeError("simulated reindex failure to verify finally reset")

            def close(self):
                pass

        launcher._vault_sync_session_instance = _BlockingSession()
        launcher._paused_run = {
            "run_id": "run-paused-1",
            "input_text": "hello world",
            "source_mode": "examples",
            "retrieval_mode": "lexical",
            "source_type": "chat_input",
            "input_id": "inp-0123456789ab",
            "recovering": False,
        }

        def _worker():
            try:
                launcher.reindex_vault()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert entered.wait(timeout=5.0)

        try:
            assert launcher.state()["reindex_in_progress"] is True

            st_run, body_run = _request(
                server,
                "POST",
                "/api/run",
                body={"input_text": "hello", "source_mode": "examples", "source_type": "chat_input", "input_type": "text"},
                token=launcher.token,
            )
            assert st_run == 409, body_run
            assert json.loads(body_run)["error"]["error_code"] == "run_blocked_reindex_in_progress"

            st_re2, body_re2 = _request(server, "POST", "/api/vault/sync/reindex", body={}, token=launcher.token)
            assert st_re2 == 409, body_re2
            assert json.loads(body_re2)["error"]["error_code"] == "reindex_in_progress"

            with pytest.raises(AdapterError) as exc_retry:
                launcher.retry_paused_run("run-paused-1")
            assert exc_retry.value.error_code == "run_blocked_reindex_in_progress"

            with pytest.raises(AdapterError) as exc_fix:
                launcher.fix_paused_run(run_id="run-paused-1", input_text="updated text")
            assert exc_fix.value.error_code == "run_blocked_reindex_in_progress"
        finally:
            release.set()
            t.join(timeout=5.0)

        # Even though full_reindex raised, flag must be cleared cleanly
        assert len(errors) == 1
        assert launcher._reindex_in_progress is False
        assert launcher.state()["reindex_in_progress"] is False
    finally:
        server.shutdown()
