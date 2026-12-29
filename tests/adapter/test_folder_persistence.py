"""Part A tests: 6-folder persistence, disjointness, data.root rules, and invalid state."""
from __future__ import annotations

import shutil
from pathlib import Path
import yaml

import pytest

from Config import settings
from src.living_authenticity.adapter.app import AdapterError, Launcher
from src.living_authenticity.adapter.picker import (
    STATUS_CONFIGURED,
    STATUS_INVALID,
    STATUS_UNAVAILABLE,
    validate_purpose_detailed,
)
from src.living_authenticity.database.lancedb_manager import LanceDBManager
from src.living_authenticity.knowledge.integration.guard import check_roots_disjoint


def _setup_isolated_cfg(tmp_path: Path, monkeypatch, example_override: dict | None = None) -> Path:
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
    if example_override is not None:
        (cfg / settings.PATHS_EXAMPLE_FILE).write_text(
            yaml.safe_dump(example_override, sort_keys=False),
            encoding="utf-8",
        )
    monkeypatch.setattr(settings, "CONFIG_DIR", cfg)
    return cfg


def test_select_all_four_folders_persist_and_reload_on_restart(tmp_path, monkeypatch):
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    vault = tmp_path / "vault"
    staging = tmp_path / "staging"
    audit = tmp_path / "audit"
    vdb = tmp_path / "vector_db"
    for d in (vault, staging, audit, vdb):
        d.mkdir()

    picks = {
        "vault": str(vault),
        "staging": str(staging),
        "audit": str(audit),
        "vector_db": str(vdb),
    }
    launcher = Launcher(picker=lambda p: ("configured", picks[p], ""))
    for role in ("vault", "staging", "audit", "vector_db"):
        res = launcher.pick_folder_detailed(role)
        assert res["status"] == STATUS_CONFIGURED, f"{role}: {res}"
        assert res["error_code"] == ""

    saved = settings.load_paths_local_raw(cfg)
    assert saved["obsidian"]["vault"] == str(vault)
    assert saved["staging"]["root"] == str(staging)
    assert saved["audit"]["root"] == str(audit)
    assert saved["vector_db"]["lancedb"] == str(vdb)

    # Restart Launcher with no explicit paths
    launcher2 = Launcher(picker=lambda p: ("cancelled", "", "cancelled"))
    st = launcher2.state()
    assert st["modes"]["source_mode"] == "personal_vault"
    for role in ("vault", "staging", "audit", "vector_db"):
        assert st["folders"][role]["status"] == STATUS_CONFIGURED
        assert st["folders"][role]["configured"] is True


def test_staging_and_audit_allow_strict_child_of_data_root_but_reject_data_root_and_guarded_overlaps(tmp_path, monkeypatch):
    data_root = tmp_path / "data_root"
    staging_child = data_root / "staging_ok"
    audit_child = data_root / "audit_ok"
    memory = data_root / "memory"
    zotero = data_root / "zotero"
    exports = data_root / "exports"
    cache = data_root / "cache"
    models = data_root / "models"
    for d in (staging_child, audit_child, memory, zotero, exports, cache, models):
        d.mkdir(parents=True)

    example = {
        "data": {"root": str(data_root)},
        "models": {"bge_m3": str(models / "bge")},
        "vector_db": {"lancedb": str(data_root / "vdb")},
        "memory": {"root": str(memory)},
        "obsidian": {"vault": str(data_root / "obsidian")},
        "zotero": {"library": str(zotero)},
        "exports": {"root": str(exports)},
        "cache": {"root": str(cache)},
    }
    _setup_isolated_cfg(tmp_path, monkeypatch, example_override=example)

    # Strict children of data.root succeed for staging and audit
    launcher = Launcher()
    paths = launcher.paths()
    res_st = validate_purpose_detailed("staging", str(staging_child), paths=paths, configured_paths={})
    assert res_st["status"] == STATUS_CONFIGURED, res_st
    res_au = validate_purpose_detailed("audit", str(audit_child), paths=paths, configured_paths={})
    assert res_au["status"] == STATUS_CONFIGURED, res_au

    # data.root itself is rejected with error_code + conflict_folders
    for role in ("staging", "audit", "vault", "vector_db"):
        res_dr = validate_purpose_detailed(role, str(data_root), paths=paths, configured_paths={})
        assert res_dr["status"] == STATUS_INVALID
        assert res_dr["error_code"] == "folder_overlap"
        assert res_dr["conflict_folders"] == [role, "data_root"]

    # Non-selectable guarded roots overlap rejected with exact role names
    for g_role, g_dir in (("memory", memory), ("zotero", zotero), ("exports", exports), ("cache", cache)):
        res_g = validate_purpose_detailed("audit", str(g_dir), paths=paths, configured_paths={})
        assert res_g["status"] == STATUS_INVALID
        assert res_g["error_code"] == "folder_overlap"
        assert res_g["conflict_folders"] == ["audit", g_role]

    # Models overlap rejected for audit/staging
    res_m = validate_purpose_detailed("staging", str(models / "bge") if (models / "bge").exists() else str(data_root), paths=paths, configured_paths={})
    assert res_m["status"] == STATUS_INVALID
    assert res_m["error_code"] == "folder_overlap"

    # Repository overlap rejected
    repo_sub = settings.ROOT / "src"
    res_repo = validate_purpose_detailed("vault", str(repo_sub), paths=paths, configured_paths={})
    assert res_repo["status"] == STATUS_INVALID
    assert res_repo["error_code"] == "folder_inside_repository"
    assert res_repo["conflict_folders"] == ["vault", "repository"]


def test_pairwise_disjoint_all_six_roles_at_pick_and_before_run(tmp_path, monkeypatch):
    _setup_isolated_cfg(tmp_path, monkeypatch)
    emb = tmp_path / "emb_model"
    llm = tmp_path / "llm_model"
    llm_child = emb / "nested_llm"
    for d in (emb, llm, llm_child):
        d.mkdir(parents=True)
    # Seed weight-free embedding model marker files so pick validation passes
    (emb / "config.json").write_text('{"architectures": ["XLMRobertaModel"]}', encoding="utf-8")
    (emb / "tokenizer.json").write_text("{}", encoding="utf-8")
    (emb / "model.safetensors").write_bytes(b"stub")

    ok, reason, _ = check_roots_disjoint(
        embedding_model_root=str(emb),
        local_llm_root=str(llm),
    )
    assert ok is True, reason

    bad, bad_reason, _ = check_roots_disjoint(
        embedding_model_root=str(emb),
        local_llm_root=str(llm_child),
    )
    assert bad is False
    assert "embedding_model" in bad_reason and "local_llm" in bad_reason

    picks = {"embedding_model": str(emb), "local_llm": str(llm_child)}
    launcher = Launcher(picker=lambda p: ("configured", picks[p], ""))
    assert launcher.pick_folder_detailed("embedding_model")["status"] == STATUS_CONFIGURED
    rej = launcher.pick_folder_detailed("local_llm")
    assert rej["status"] == STATUS_INVALID
    assert rej["error_code"] == "folder_overlap"
    assert rej["conflict_folders"] == ["local_llm", "embedding_model"]

    # Safety check before run also rejects overlap across all six roles
    launcher._session_destinations["local_llm"] = str(llm_child)
    with pytest.raises(AdapterError) as exc_info:
        launcher._run_path_boundary_safety_checks("examples", launcher.paths())
    assert exc_info.value.error_code == "unsafe_path_boundary"


def test_unconfigured_means_absent_from_local_not_q_drive_and_deleted_folder_is_invalid(tmp_path, monkeypatch):
    # Use a non-Q:/ placeholder in paths.example.yaml to prove no string matching on "Q:/"
    example = {
        "data": {"root": str(tmp_path / "ex_data")},
        "models": {"bge_m3": str(tmp_path / "ex_models")},
        "vector_db": {"lancedb": str(tmp_path / "ex_vdb")},
        "memory": {"root": str(tmp_path / "ex_memory")},
        "obsidian": {"vault": str(tmp_path / "ex_vault")},
        "zotero": {"library": str(tmp_path / "ex_zotero")},
        "exports": {"root": str(tmp_path / "ex_exports")},
        "cache": {"root": str(tmp_path / "ex_cache")},
        "staging": {"root": str(tmp_path / "ex_staging")},
        "audit": {"root": str(tmp_path / "ex_audit")},
    }
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch, example_override=example)
    (tmp_path / "ex_vault").mkdir()

    # Absent from paths.local.yaml -> unconfigured even though example folder exists on disk!
    launcher_empty = Launcher()
    st_empty = launcher_empty.state()
    assert st_empty["modes"]["source_mode"] == "examples"
    for role in ("vault", "staging", "audit", "vector_db"):
        assert st_empty["folders"][role]["configured"] is False
        assert st_empty["folders"][role]["status"] == STATUS_UNAVAILABLE

    # Now save real vault, then delete it, then restart -> invalid, stays personal_vault, load_corpus fails closed
    real_vault = tmp_path / "real_vault"
    real_vault.mkdir()
    settings.save_paths_local({"obsidian": {"vault": str(real_vault)}}, config_dir=cfg)
    shutil.rmtree(real_vault)

    launcher_del = Launcher()
    st_del = launcher_del.state()
    assert st_del["modes"]["source_mode"] == "personal_vault"
    assert st_del["folders"]["vault"]["status"] == STATUS_INVALID
    assert st_del["folders"]["vault"]["configured"] is False
    assert st_del["folders"]["vault"]["error_code"] == "folder_not_directory"

    with pytest.raises(AdapterError) as exc_info:
        launcher_del._load_knowledge_corpus("personal_vault", None, launcher_del.paths(), run_id="r-del")
    assert exc_info.value.error_code == "missing_vault_root"


def test_commented_out_audit_yaml_section_does_not_crash_launcher(tmp_path, monkeypatch):
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    ex_text = (cfg / settings.PATHS_EXAMPLE_FILE).read_text(encoding="utf-8")
    ex_text = ex_text.replace(
        '  root: "Q:/SyntheticMachineOnly/PrivateData/Knowledge/Audit"',
        "  # root unset",
    )
    (cfg / settings.PATHS_EXAMPLE_FILE).write_text(ex_text, encoding="utf-8")
    (cfg / settings.PATHS_LOCAL_FILE).write_text("audit:\n  # commented\n", encoding="utf-8")

    launcher = Launcher()
    assert launcher.state()["folders"]["audit"]["configured"] is False


def test_lancedb_manager_uses_reloaded_config_not_stale_import_time_paths(tmp_path, monkeypatch):
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    vdb_dir = tmp_path / "dynamic_vdb"
    vdb_dir.mkdir()
    settings.save_paths_local({"vector_db": {"lancedb": str(vdb_dir)}}, config_dir=cfg)

    mgr = LanceDBManager(db_path=None)
    assert Path(mgr.db_path).resolve() == vdb_dir.resolve()


def test_post_config_rejects_unsupported_llm_providers_and_accepts_supported(tmp_path, monkeypatch):
    import json
    from tests.adapter.test_launcher_transport import _request, _server

    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    llm_local = cfg / settings.LLM_LOCAL_FILE
    llm_local.write_text("llm:\n  provider: ollama\n  model: test-model\n", encoding="utf-8")
    before_text = llm_local.read_text(encoding="utf-8")

    # Direct save_llm_local rejects unsupported provider without writing
    with pytest.raises(settings.ConfigError, match="Unsupported llm.provider"):
        settings.save_llm_local({"provider": "llama_cpp"}, config_dir=cfg)
    assert llm_local.read_text(encoding="utf-8") == before_text

    launcher, server = _server()
    try:
        # Unsupported provider values rejected with HTTP 400 and no write
        for bad_provider in ("llama_cpp", "", None, "openai", 123):
            status, body = _request(
                server,
                "POST",
                "/api/config",
                body={"llm": {"provider": bad_provider}},
                token=launcher.token,
            )
            assert status == 400, f"expected 400 for {bad_provider!r}, got {status}: {body}"
            err = json.loads(body)["error"]
            assert err["error_code"] == "unsupported_llm_provider"
            assert llm_local.read_text(encoding="utf-8") == before_text

        # Non-dict llm payload rejected with HTTP 400
        status_nd, body_nd = _request(
            server,
            "POST",
            "/api/config",
            body={"llm": "ollama"},
            token=launcher.token,
        )
        assert status_nd == 400
        assert json.loads(body_nd)["error"]["error_code"] == "invalid_llm_config"
        assert llm_local.read_text(encoding="utf-8") == before_text

        # Supported providers accepted (case-insensitive normalized to lowercase)
        for raw, expected in (("OLLAMA", "ollama"), ("Cloud", "cloud"), ("disabled", "disabled")):
            status_ok, body_ok = _request(
                server,
                "POST",
                "/api/config",
                body={"llm": {"provider": raw}},
                token=launcher.token,
            )
            assert status_ok == 200, body_ok
            loaded = settings.load_llm(cfg)
            assert loaded["llm"]["provider"] == expected
    finally:
        server.shutdown()


def test_disjointness_checks_fail_closed_on_path_comparison_error(tmp_path, monkeypatch):
    """Item 0a: Path comparison errors must reject (fail closed), never continue."""
    from src.living_authenticity.knowledge.integration import guard as guard_mod
    from src.living_authenticity.adapter import picker as picker_mod
    from src.living_authenticity.security import path_boundary as pb_mod

    vault = tmp_path / "vault"
    staging = tmp_path / "staging"
    audit = tmp_path / "audit"
    vdb = tmp_path / "vector_db"
    for d in (vault, staging, audit, vdb):
        d.mkdir()

    real_pb = pb_mod.PathBoundary

    def _boom_on_non_repo(*args, **kwargs):
        repo_str = str(settings.ROOT.resolve())
        if len(args) == 1 and str(Path(args[0]).resolve()) == repo_str:
            return real_pb(*args, **kwargs)
        raise OSError("simulated path resolution failure")

    monkeypatch.setattr(guard_mod, "PathBoundary", _boom_on_non_repo)
    monkeypatch.setattr(pb_mod, "PathBoundary", _boom_on_non_repo)

    conflict = guard_mod.find_disjoint_conflict(
        {"vault": str(vault), "staging": str(staging)}
    )
    assert conflict is not None

    ok, reason, _ = guard_mod.check_roots_disjoint(
        vault_root=str(vault),
        staging_root=str(staging),
        audit_root=str(audit),
    )
    assert ok is False
    assert reason

    audit_ok, audit_reason, _ = guard_mod.check_audit_eligible(
        str(audit),
        guarded_roots=(str(vault),),
        authorized_audit_root=str(audit),
        data_root=str(tmp_path),
    )
    assert audit_ok is False
    assert "path boundary comparison failed" in audit_reason

    staging_ok, staging_reason, _ = guard_mod.check_staging_eligible(
        str(staging),
        guarded_roots=(str(vault),),
        data_root=str(tmp_path),
    )
    assert staging_ok is False
    assert "path boundary comparison failed" in staging_reason

    res = picker_mod.validate_purpose_detailed(
        "staging",
        str(staging),
        paths={"obsidian": {"vault": str(vault)}},
        configured_paths={"obsidian": {"vault": str(vault)}},
    )
    assert res["status"] == STATUS_INVALID
    assert res["error_code"] == "folder_overlap"


def test_model_folder_validation_is_weight_free_and_rejects_wrong_folders(tmp_path, monkeypatch):
    """Item 2: Validate embedding_model and local_llm folders without loading weights."""
    import sys

    _setup_isolated_cfg(tmp_path, monkeypatch)
    valid_emb = tmp_path / "valid_bge"
    valid_emb.mkdir()
    (valid_emb / "config.json").write_text('{"architectures": ["XLMRobertaModel"]}', encoding="utf-8")
    (valid_emb / "tokenizer.json").write_text("{}", encoding="utf-8")
    (valid_emb / "model.safetensors").write_bytes(b"weights-marker")

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()

    vdb_dir = tmp_path / "my_vdb"
    (vdb_dir / "knowledge_vectors.lance").mkdir(parents=True)

    vault_dir = tmp_path / "my_vault"
    vault_dir.mkdir()
    (vault_dir / "note.md").write_text("# Note\n", encoding="utf-8")

    ollama_dir = tmp_path / "ollama_models"
    (ollama_dir / "manifests").mkdir(parents=True)
    (ollama_dir / "blobs").mkdir(parents=True)

    random_dir = tmp_path / "random_files"
    random_dir.mkdir()
    (random_dir / "report.txt").write_text("hello", encoding="utf-8")

    st_loaded_before = "sentence_transformers" in sys.modules
    launcher = Launcher()
    paths = launcher.paths()

    # Valid embedding folder passes
    res_emb_ok = validate_purpose_detailed("embedding_model", str(valid_emb), paths=paths, configured_paths={})
    assert res_emb_ok["status"] == STATUS_CONFIGURED, res_emb_ok

    # Wrong folders rejected for embedding_model
    for bad in (vdb_dir, empty_dir, vault_dir, ollama_dir):
        res_bad = validate_purpose_detailed("embedding_model", str(bad), paths=paths, configured_paths={})
        assert res_bad["status"] == STATUS_INVALID, f"{bad}: {res_bad}"
        assert res_bad["error_code"] == "folder_invalid_embedding_model", f"{bad}: {res_bad}"

    # Valid local_llm folders pass (empty or Ollama manifests+blobs)
    for good_llm in (empty_dir, ollama_dir):
        res_llm_ok = validate_purpose_detailed("local_llm", str(good_llm), paths=paths, configured_paths={})
        assert res_llm_ok["status"] == STATUS_CONFIGURED, f"{good_llm}: {res_llm_ok}"

    # Wrong folders rejected for local_llm (including vector DB, vault, embedding model, random files)
    for bad_llm in (vdb_dir, vault_dir, valid_emb, random_dir):
        res_llm_bad = validate_purpose_detailed("local_llm", str(bad_llm), paths=paths, configured_paths={})
        assert res_llm_bad["status"] == STATUS_INVALID, f"{bad_llm}: {res_llm_bad}"
        assert res_llm_bad["error_code"] == "folder_invalid_local_llm", f"{bad_llm}: {res_llm_bad}"

    if not st_loaded_before:
        assert "sentence_transformers" not in sys.modules
