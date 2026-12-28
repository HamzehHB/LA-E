"""Global pytest isolation for local configuration files.

Ensures no test can write, create, or mutate any real ``Config/*.local.yaml``
file while preserving tests that explicitly pass a temporary ``config_dir``
(e.g. ``tmp_path``) to ``Config.settings.save_*_local``.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import pytest

from Config import settings

_REAL_CONFIG_DIR = settings.CONFIG_DIR.resolve()
_ORIG_SAVE_PATHS = settings.save_paths_local
_ORIG_SAVE_LLM = settings.save_llm_local
_ORIG_SAVE_LOC = settings.save_localization_local

_TEMPLATE_FILES = (
    settings.PATHS_EXAMPLE_FILE,
    settings.LLM_EXAMPLE_FILE,
    settings.LOCALIZATION_EXAMPLE_FILE,
    settings.MODELS_FILE,
)


def _snapshot_real_local_configs() -> dict[str, str]:
    """Return ``{filename: sha256_hex}`` for every ``*.local.yaml`` in real Config/."""
    snapshot: dict[str, str] = {}
    if not _REAL_CONFIG_DIR.is_dir():
        return snapshot
    for path in sorted(_REAL_CONFIG_DIR.glob("*.local.yaml")):
        if path.is_file():
            snapshot[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


@pytest.fixture(scope="session", autouse=True)
def _guard_real_local_config_files():
    """Fail the pytest session if any real ``Config/*.local.yaml`` file changes."""
    before = _snapshot_real_local_configs()
    yield
    after = _snapshot_real_local_configs()
    if after != before:
        changed = []
        for name in sorted(set(before) | set(after)):
            if name not in before:
                changed.append(f"created: {name}")
            elif name not in after:
                changed.append(f"deleted: {name}")
            elif before[name] != after[name]:
                changed.append(f"modified: {name} ({before[name][:12]} -> {after[name][:12]})")
        raise AssertionError(
            "Real Config/*.local.yaml file(s) changed during pytest run: "
            + ", ".join(changed)
        )


@pytest.fixture(autouse=True)
def _isolate_real_local_config_writes(tmp_path_factory, monkeypatch):
    """Redirect writes targeting real ``Config/`` into a per-test temp directory."""
    orig_paths = settings.PATHS
    orig_languages = settings.LANGUAGES
    orig_models = settings.MODELS

    isolated_dir: Path | None = None

    def _ensure_isolated_dir() -> Path:
        nonlocal isolated_dir
        if isolated_dir is None:
            isolated_dir = tmp_path_factory.mktemp("isolated_config")
            for name in _TEMPLATE_FILES:
                src = _REAL_CONFIG_DIR / name
                if src.is_file():
                    shutil.copy2(src, isolated_dir / name)
        return isolated_dir

    def _safe_config_dir(config_dir: Path | str | None) -> Path:
        effective = Path(config_dir) if config_dir is not None else Path(settings.CONFIG_DIR)
        try:
            resolved = effective.resolve()
        except OSError:
            resolved = effective
        if resolved == _REAL_CONFIG_DIR:
            return _ensure_isolated_dir()
        return effective

    def _wrapped_save_paths_local(updates: dict, config_dir: Path | str | None = None) -> dict:
        return _ORIG_SAVE_PATHS(updates, config_dir=_safe_config_dir(config_dir))

    def _wrapped_save_llm_local(updates: dict, config_dir: Path | str | None = None) -> dict:
        return _ORIG_SAVE_LLM(updates, config_dir=_safe_config_dir(config_dir))

    def _wrapped_save_localization_local(updates: dict, config_dir: Path | str | None = None) -> dict:
        return _ORIG_SAVE_LOC(updates, config_dir=_safe_config_dir(config_dir))

    monkeypatch.setattr(settings, "save_paths_local", _wrapped_save_paths_local)
    monkeypatch.setattr(settings, "save_llm_local", _wrapped_save_llm_local)
    monkeypatch.setattr(settings, "save_localization_local", _wrapped_save_localization_local)

    try:
        yield
    finally:
        settings.PATHS = orig_paths
        settings.LANGUAGES = orig_languages
        settings.MODELS = orig_models
