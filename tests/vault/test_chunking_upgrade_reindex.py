"""Temporary-vault upgrade path test: old index -> reindex_required -> full_reindex -> fresh."""
from pathlib import Path

from src.living_authenticity.database.lancedb_manager import LanceDBManager
from src.living_authenticity.embedding.identity import extract_embedder_identity
from src.living_authenticity.knowledge.ingestion.chunking import CHUNKING_VERSION
from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
from src.living_authenticity.knowledge.vault.sync import (
    SYNC_STATE_FRESH,
    SYNC_STATE_REINDEX_REQUIRED,
    VaultSyncSession,
    compute_vault_id,
    resolve_vault_index_dir,
)


class _DeterministicFakeEmbedder:
    provider_name = "fake_local"
    model_name = "fake_bge_m3"
    model_version = "1.0"
    model_fingerprint = "emb-fake-upgrade-test"
    dimension = 8

    def embed(self, text: str) -> list[float]:
        return self._vec(text)

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def _vec(self, text: str) -> list[float]:
        base = float((len(text) % 7) + 1)
        return [base / 10.0] * self.dimension


def _make_temp_vault(root: Path) -> Path:
    vault = root / "vault"
    (vault / "01 Core").mkdir(parents=True)
    (vault / "02 Observation").mkdir(parents=True)
    long_core_body = " ".join(
        f"Core principle sentence number {i} establishes durable epistemic grounding."
        for i in range(1, 55)
    )
    assert len(long_core_body) > 1600
    (vault / "01 Core" / "active-core.md").write_text(
        "---\n"
        "canonical_type: Core\n"
        "---\n\n"
        "Observation:\n"
        f"{long_core_body}\n",
        encoding="utf-8",
    )
    (vault / "02 Observation" / "short-note.md").write_text(
        "Observation:\nShort note fitting inside a single structural chunk.\n",
        encoding="utf-8",
    )
    long_obs_body = " ".join(
        f"Observation sentence {i} describes sustained cognitive load in daily research."
        for i in range(1, 50)
    )
    assert len(long_obs_body) > 1600
    (vault / "02 Observation" / "long-note.md").write_text(
        "Observation:\n"
        f"{long_obs_body}\n",
        encoding="utf-8",
    )
    return vault


def test_old_index_requires_explicit_reindex_then_succeeds_with_long_core_note(tmp_path):
    vault = _make_temp_vault(tmp_path)
    vector_db = tmp_path / "vector_db"
    vector_db.mkdir()
    embedder = _DeterministicFakeEmbedder()
    index_dir = resolve_vault_index_dir(str(vector_db), str(vault))
    vault_id = compute_vault_id(str(vault))

    # Seed an OLD index: populated row + embedding identity, NO chunking_version/chunking_max_chars
    store = LanceDBManager(db_path=str(index_dir))
    store.create_knowledge_vector_table(dimension=embedder.dimension)
    store.store(
        text="legacy indexed note",
        embedding=embedder.embed("legacy indexed note"),
        metadata={"source": str(vault / "02 Observation" / "short-note.md"), "position": 0},
        record_id="ku-legacy-0001",
    )
    emb_id = extract_embedder_identity(embedder)
    store.save_metadata({
        "vault_id": vault_id,
        "status": SYNC_STATE_FRESH,
        "indexed_notes": 1,
        "indexed_vectors": 1,
        "embedding_provider": emb_id["embedding_provider"],
        "embedding_model": emb_id["embedding_model"],
        "embedding_model_fingerprint": emb_id["embedding_model_fingerprint"],
        "embedding_dimension": emb_id["embedding_dimension"],
        "manifest": {"entries": {}},
    })

    pipeline = EvidenceFirstPipeline()
    session = VaultSyncSession()
    try:
        report = session.authorize(
            vault_root=str(vault),
            vector_db_root=str(vector_db),
            embedder=embedder,
            pipeline=pipeline,
            auto_watch=False,
        )
        assert report["status"] == SYNC_STATE_REINDEX_REQUIRED
        assert report["reindex_required"] is True
        assert report["error_code"] == "chunking_config_unknown"
        assert "re-index required" in report["error"].lower()
        # No silent mutation of the old store
        assert store.inspect_store_state()["vector_count"] == 1

        # Explicit user approval triggers full_reindex()
        reindex_report = session.full_reindex(
            vault_root=str(vault),
            vector_db_root=str(vector_db),
            embedder=embedder,
            pipeline=pipeline,
            auto_watch=False,
        )
        assert reindex_report["status"] == SYNC_STATE_FRESH
        assert session.get_status()["reindex_required"] is False
        assert reindex_report["fresh"] is True

        post_state = LanceDBManager(db_path=str(index_dir)).inspect_store_state()
        post_meta = post_state["metadata"]
        assert post_meta["chunking_version"] == CHUNKING_VERSION
        assert post_meta["chunking_max_chars"] == 1600
        # Long Core note + long Observation note produced multiple chunk-bounded vectors
        assert post_state["vector_count"] >= 5
    finally:
        session.close()
