"""Tests verifying global pytest isolation of real Config/*.local.yaml files."""
from __future__ import annotations

import hashlib
from pathlib import Path
import shutil

from Config import settings


def _snapshot_dir(config_dir: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for path in sorted(config_dir.glob("*.local.yaml")):
        if path.is_file():
            snapshot[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def test_default_and_explicit_real_config_saves_do_not_mutate_real_local_yaml(tmp_path):
    real_config_dir = settings.ROOT / "Config"
    before = _snapshot_dir(real_config_dir)

    settings.save_paths_local({"staging": {"root": str(tmp_path / "staging-default")}})
    settings.save_llm_local({"provider": "disabled"})
    settings.save_localization_local({"app": "fa"})

    settings.save_paths_local(
        {"staging": {"root": str(tmp_path / "staging-explicit")}},
        config_dir=real_config_dir,
    )
    settings.save_llm_local(
        {"provider": "disabled"},
        config_dir=real_config_dir,
    )
    settings.save_localization_local(
        {"app": "fa"},
        config_dir=real_config_dir,
    )

    after = _snapshot_dir(real_config_dir)
    assert after == before


def test_explicit_non_repo_config_dir_still_writes_local_yaml(tmp_path):
    real_config_dir = settings.ROOT / "Config"
    before = _snapshot_dir(real_config_dir)

    custom_cfg = tmp_path / "custom_config"
    custom_cfg.mkdir()
    for name in (
        settings.PATHS_EXAMPLE_FILE,
        settings.LLM_EXAMPLE_FILE,
        settings.LOCALIZATION_EXAMPLE_FILE,
        settings.MODELS_FILE,
    ):
        src = real_config_dir / name
        if src.is_file():
            shutil.copy2(src, custom_cfg / name)

    staging_target = str(tmp_path / "st")
    settings.save_paths_local(
        {"staging": {"root": staging_target}},
        config_dir=custom_cfg,
    )

    written = custom_cfg / settings.PATHS_LOCAL_FILE
    assert written.is_file()
    loaded = settings.load_paths(custom_cfg)
    assert loaded["staging"]["root"] == staging_target
    assert _snapshot_dir(real_config_dir) == before


def test_default_isolation_never_reads_poisoned_standin_local_yaml(tmp_path):
    """Prove via a temporary stand-in config with invalid *.local.yaml that default reads ignore local files."""
    from tests import conftest as cfg_conftest

    standin = tmp_path / "standin_config"
    standin.mkdir()
    real_config_dir = settings.ROOT / "Config"
    for name in (
        settings.PATHS_EXAMPLE_FILE,
        settings.LLM_EXAMPLE_FILE,
        settings.LOCALIZATION_EXAMPLE_FILE,
        settings.MODELS_FILE,
    ):
        src = real_config_dir / name
        if src.is_file():
            shutil.copy2(src, standin / name)

    # Poison every *.local.yaml inside the stand-in directory
    (standin / settings.PATHS_LOCAL_FILE).write_text("data: [unclosed", encoding="utf-8")
    (standin / settings.LLM_LOCAL_FILE).write_text(
        "llm:\n  provider: poison_invalid_provider\n", encoding="utf-8"
    )
    (standin / settings.LOCALIZATION_LOCAL_FILE).write_text(
        "language:\n  app: zz_invalid\n", encoding="utf-8"
    )

    isolated_target = tmp_path / "isolated_from_standin"
    isolated_cache: list[Path] = []

    def _ensure() -> Path:
        if not isolated_cache:
            isolated_cache.append(
                cfg_conftest.build_isolated_config_dir(standin, isolated_target)
            )
        return isolated_cache[0]

    resolver = cfg_conftest.make_safe_config_resolver(standin, _ensure)

    # Reading through the resolver never touches any poisoned *.local.yaml in standin
    safe_dir = resolver(standin)
    assert safe_dir.resolve() == isolated_target.resolve()
    assert cfg_conftest._ORIG_LOAD_PATHS_LOCAL_RAW(safe_dir) == {}
    loaded_paths = cfg_conftest._ORIG_LOAD_PATHS(safe_dir)
    assert "data" in loaded_paths
    loaded_llm = cfg_conftest._ORIG_LOAD_LLM(safe_dir)
    assert loaded_llm["llm"]["provider"] == "disabled"
    loaded_langs = cfg_conftest._ORIG_LOAD_LANGS(safe_dir)
    assert loaded_langs["language"]["app"] == "en"

    # Confirm the default pytest session itself is not reading real Config/*.local.yaml
    assert settings.load_paths_local_raw() == {}
    assert Path(settings.CONFIG_DIR).resolve() != real_config_dir.resolve()
