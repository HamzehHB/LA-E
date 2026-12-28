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
