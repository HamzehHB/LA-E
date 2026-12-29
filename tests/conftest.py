"""Global pytest isolation for local configuration files.

Ensures no default test can READ or WRITE any real ``Config/*.local.yaml``
file while preserving tests that explicitly pass a temporary ``config_dir``
(e.g. ``tmp_path``) to ``Config.settings`` functions.

When ``LIVINGAUTHENTICITY_RUN_LOCAL=1`` is set, opt-in ``tests/local/`` tests
may READ real ``Config/*.local.yaml`` while writes to real ``Config/`` remain
strictly redirected to an isolated temp directory.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import tempfile
from typing import Callable

import pytest

from Config import settings

_REAL_CONFIG_DIR = settings.CONFIG_DIR.resolve()
_ORIG_LOAD_PATHS = settings.load_paths
_ORIG_LOAD_PATHS_LOCAL_RAW = settings.load_paths_local_raw
_ORIG_LOAD_MODELS = settings.load_models
_ORIG_LOAD_LLM = settings.load_llm
_ORIG_LOAD_LANGS = settings.load_languages
_ORIG_RELOAD_SETTINGS = settings.reload_settings
_ORIG_SAVE_PATHS = settings.save_paths_local
_ORIG_SAVE_LLM = settings.save_llm_local
_ORIG_SAVE_LOC = settings.save_localization_local

_TEMPLATE_FILES = (
    settings.PATHS_EXAMPLE_FILE,
    settings.LLM_EXAMPLE_FILE,
    settings.LOCALIZATION_EXAMPLE_FILE,
    settings.MODELS_FILE,
)


def _is_local_opt_in() -> bool:
    return os.environ.get("LIVINGAUTHENTICITY_RUN_LOCAL", "").strip() == "1"


def build_isolated_config_dir(source_config_dir: Path, target_dir: Path) -> Path:
    """Copy ONLY tracked template files from ``source_config_dir`` into ``target_dir``."""
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in _TEMPLATE_FILES:
        src = source_config_dir / name
        if src.is_file():
            shutil.copy2(src, target_dir / name)
    return target_dir


def make_safe_config_resolver(
    real_config_dir: Path,
    ensure_isolated: Callable[[], Path],
) -> Callable[[Path | str | None], Path]:
    """Return a resolver redirecting ``None`` or ``real_config_dir`` to ``ensure_isolated()``."""
    real_resolved = real_config_dir.resolve()

    def _safe_config_dir(config_dir: Path | str | None) -> Path:
        effective = Path(config_dir) if config_dir is not None else Path(settings.CONFIG_DIR)
        try:
            resolved = effective.resolve()
        except OSError:
            resolved = effective
        if resolved == real_resolved:
            return ensure_isolated()
        return effective

    return _safe_config_dir


def _snapshot_real_local_configs() -> dict[str, str]:
    """Return ``{filename: sha256_hex}`` for every ``*.local.yaml`` in real Config/."""
    snapshot: dict[str, str] = {}
    if not _REAL_CONFIG_DIR.is_dir():
        return snapshot
    for path in sorted(_REAL_CONFIG_DIR.glob("*.local.yaml")):
        if path.is_file():
            snapshot[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


_SESSION_ISOLATED_CONFIG_DIR: Path | None = None
_SESSION_TEMP_CTX: tempfile.TemporaryDirectory[str] | None = None


def pytest_configure(config):
    """Redirect global Config.settings reads to template-only defaults for non-local runs."""
    global _SESSION_ISOLATED_CONFIG_DIR, _SESSION_TEMP_CTX
    if _is_local_opt_in():
        return
    if _SESSION_ISOLATED_CONFIG_DIR is None:
        _SESSION_TEMP_CTX = tempfile.TemporaryDirectory(prefix="lae_pytest_cfg_")
        _SESSION_ISOLATED_CONFIG_DIR = build_isolated_config_dir(
            _REAL_CONFIG_DIR,
            Path(_SESSION_TEMP_CTX.name),
        )
    settings.CONFIG_DIR = _SESSION_ISOLATED_CONFIG_DIR
    settings.PATHS = _ORIG_LOAD_PATHS(_SESSION_ISOLATED_CONFIG_DIR)
    settings.MODELS = _ORIG_LOAD_MODELS(_SESSION_ISOLATED_CONFIG_DIR)
    settings.LANGUAGES = _ORIG_LOAD_LANGS(_SESSION_ISOLATED_CONFIG_DIR)


def pytest_unconfigure(config):
    global _SESSION_ISOLATED_CONFIG_DIR, _SESSION_TEMP_CTX
    if _SESSION_TEMP_CTX is not None:
        try:
            _SESSION_TEMP_CTX.cleanup()
        except Exception:
            pass
        _SESSION_TEMP_CTX = None
        _SESSION_ISOLATED_CONFIG_DIR = None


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
def _isolate_real_local_config(tmp_path_factory, monkeypatch):
    """Redirect writes (and, unless local opt-in, reads) targeting real ``Config/``.

    Also prevents cross-test leakage into the shared session template dir and
    blocks accidental spawning of a real Ollama process in default tests.
    """
    orig_paths = settings.PATHS
    orig_languages = settings.LANGUAGES
    orig_models = settings.MODELS
    local_opt_in = _is_local_opt_in()

    isolated_dir: Path | None = None
    session_dir = _SESSION_ISOLATED_CONFIG_DIR
    protected_dirs: set[Path] = {_REAL_CONFIG_DIR}
    if session_dir is not None:
        protected_dirs.add(session_dir.resolve())

    def _is_protected(config_dir: Path | str | None) -> bool:
        effective = Path(config_dir) if config_dir is not None else Path(settings.CONFIG_DIR)
        try:
            resolved = effective.resolve()
        except OSError:
            resolved = effective
        return resolved in protected_dirs

    def _ensure_isolated_dir() -> Path:
        nonlocal isolated_dir
        if isolated_dir is None:
            isolated_dir = build_isolated_config_dir(
                _REAL_CONFIG_DIR,
                tmp_path_factory.mktemp("isolated_config"),
            )
            if not local_opt_in:
                monkeypatch.setattr(settings, "CONFIG_DIR", isolated_dir)
        return isolated_dir

    def _safe_read_dir(config_dir: Path | str | None) -> Path:
        if _is_protected(config_dir):
            if isolated_dir is not None:
                return isolated_dir
            return session_dir if session_dir is not None else _ensure_isolated_dir()
        return Path(config_dir) if config_dir is not None else Path(settings.CONFIG_DIR)

    def _safe_write_dir(config_dir: Path | str | None) -> Path:
        if _is_protected(config_dir):
            return _ensure_isolated_dir()
        return Path(config_dir) if config_dir is not None else Path(settings.CONFIG_DIR)

    if not local_opt_in:
        monkeypatch.setattr(settings, "CONFIG_DIR", session_dir or _ensure_isolated_dir())

        def _wrapped_load_paths(config_dir: Path | str | None = None) -> dict:
            return _ORIG_LOAD_PATHS(_safe_read_dir(config_dir))

        def _wrapped_load_paths_local_raw(config_dir: Path | str | None = None) -> dict:
            return _ORIG_LOAD_PATHS_LOCAL_RAW(_safe_read_dir(config_dir))

        def _wrapped_load_models(config_dir: Path | str | None = None) -> dict:
            return _ORIG_LOAD_MODELS(_safe_read_dir(config_dir))

        def _wrapped_load_llm(config_dir: Path | str | None = None) -> dict:
            return _ORIG_LOAD_LLM(_safe_read_dir(config_dir))

        def _wrapped_load_languages(config_dir: Path | str | None = None) -> dict:
            return _ORIG_LOAD_LANGS(_safe_read_dir(config_dir))

        def _wrapped_reload_settings(config_dir: Path | str | None = None) -> tuple:
            return _ORIG_RELOAD_SETTINGS(_safe_read_dir(config_dir))

        monkeypatch.setattr(settings, "load_paths", _wrapped_load_paths)
        monkeypatch.setattr(settings, "load_paths_local_raw", _wrapped_load_paths_local_raw)
        monkeypatch.setattr(settings, "load_models", _wrapped_load_models)
        monkeypatch.setattr(settings, "load_llm", _wrapped_load_llm)
        monkeypatch.setattr(settings, "load_languages", _wrapped_load_languages)
        monkeypatch.setattr(settings, "reload_settings", _wrapped_reload_settings)

        # Hard guard: automated tests must never spawn a real Ollama process.
        # Patch only OllamaRuntimeManager's default popen_fn (never global subprocess.Popen,
        # so legitimate tests invoking git/python/mklink continue to work).
        from src.living_authenticity.llm import ollama_runtime as _ollama_rt

        def _blocked_ollama_popen(*args, **kwargs):
            raise AssertionError(
                "Automated tests must never spawn a real Ollama process; "
                "inject popen_fn or a fake runtime."
            )

        kwdefaults = getattr(_ollama_rt.OllamaRuntimeManager.__init__, "__kwdefaults__", None)
        if isinstance(kwdefaults, dict) and "popen_fn" in kwdefaults:
            monkeypatch.setitem(kwdefaults, "popen_fn", _blocked_ollama_popen)

    def _wrapped_save_paths_local(updates: dict, config_dir: Path | str | None = None) -> dict:
        return _ORIG_SAVE_PATHS(updates, config_dir=_safe_write_dir(config_dir))

    def _wrapped_save_llm_local(updates: dict, config_dir: Path | str | None = None) -> dict:
        return _ORIG_SAVE_LLM(updates, config_dir=_safe_write_dir(config_dir))

    def _wrapped_save_localization_local(updates: dict, config_dir: Path | str | None = None) -> dict:
        return _ORIG_SAVE_LOC(updates, config_dir=_safe_write_dir(config_dir))

    monkeypatch.setattr(settings, "save_paths_local", _wrapped_save_paths_local)
    monkeypatch.setattr(settings, "save_llm_local", _wrapped_save_llm_local)
    monkeypatch.setattr(settings, "save_localization_local", _wrapped_save_localization_local)

    try:
        yield
    finally:
        settings.PATHS = orig_paths
        settings.LANGUAGES = orig_languages
        settings.MODELS = orig_models
