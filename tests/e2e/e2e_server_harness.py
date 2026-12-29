"""E2E Server Harness for Playwright Browser Tests.

Launches the real loopback Python LauncherServer with genuine:
- Bootstrap injection into index.html
- Token authentication
- Live SSE stream (/api/events)
- Real pipeline with deterministic synthesis factory
- Workspace-confined isolated staging and audit directories
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time

# Ensure workspace root is in sys.path
WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

import Config.settings as _cfg_settings

# Isolate local config files so E2E runs deterministically in EN and never mutates Config/*.local.yaml.
# Individual runs redirect CONFIG_DIR into their own data_dir/_e2e_config and enable real saves there.
_REAL_CONFIG_DIR = (WORKSPACE_ROOT / "Config").resolve()
_ORIG_SAVE_PATHS_LOCAL = _cfg_settings.save_paths_local
_ORIG_SAVE_LLM_LOCAL = _cfg_settings.save_llm_local
_ORIG_SAVE_LOC_LOCAL = _cfg_settings.save_localization_local
_cfg_settings.load_languages = lambda *a, **k: {"language": {"app": "en", "staging": "en", "audit": "en"}}
_cfg_settings.save_localization_local = lambda *a, **k: None
_cfg_settings.save_paths_local = lambda *a, **k: None
_cfg_settings.save_llm_local = lambda *a, **k: None

from src.living_authenticity.adapter.app import Launcher
from src.living_authenticity.adapter.server import LauncherServer
from src.living_authenticity.llm import parse_llm_result
from tests._synthetic_synthesis import synthetic_raw
from tests._test_authorizer import issue_test_authorizer
from tests.vault.test_vault_mode_e2e import create_synthetic_obsidian_vault


class DynamicE2ESynthesis:
    """Deterministic synthesis for E2E testing matching pipeline heuristics."""

    name = "dynamic_e2e"

    def __init__(self) -> None:
        self.calls = 0

    def synthesize(self, query=None, proposal=None, classification=None,
                   retrieval=None, comparisons=None, relation=None,
                   core=None, confidence=None, filter_outcome=None,
                   vault_context=None):
        self.calls += 1
        source_text = (
            getattr(query, "original_text", "")
            or getattr(query, "cleaned_text", "")
            or getattr(query, "normalized_text", "")
            or getattr(query, "meaning", "")
            or getattr(query, "source_text", "")
            or ""
        )
        if "bicyclists" in source_text.lower():
            title = "Urban Bicyclist Commutes"
            body = "Bicyclists navigate green corridors swiftly during evening commutes."
        elif "calm morning rituals" in source_text.lower():
            # Matches CREATE proposal path
            title = "Observed Calm Morning Rituals"
            body = "People often share calm morning rituals and the pattern repeats daily."
        else:
            # Matches non-CREATE (NEEDS_REVIEW) proposal path
            title = "Autonomous Deliberation"
            body = "Synthesizing empirical notes."

        raw = synthetic_raw(title=title, body=body)
        result = parse_llm_result(raw)
        return (result, "synthetic prompt", "0" * 64)


class _E2EDummyEmbedder:
    """Deterministic embedder for E2E Vault Sync authorization tests."""

    dimension = 1024
    provider_name = "e2e_dummy_provider"
    model_name = "e2e_dummy_model"
    model_version = "1.0.0"

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.01 * (i + 1)] * self.dimension for i in range(len(texts))]

    def embed(self, text: str) -> list[float]:
        return [0.01] * self.dimension


def _wait_for_stdin_eof() -> None:
    """Wait until stdin closes without holding a blocking Windows pipe read lock.

    On Windows, a blocking ``sys.stdin.read()`` on an anonymous pipe deadlocks
    with OpenBLAS/Fortran CRT init when LanceDB cold-imports scipy/sklearn in a
    worker thread. Polling via ``PeekNamedPipe`` avoids holding that lock.
    """
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        try:
            fd = sys.stdin.fileno()
            handle = msvcrt.get_osfhandle(fd)
            file_type = ctypes.windll.kernel32.GetFileType(handle)
            FILE_TYPE_PIPE = 3
            if file_type != FILE_TYPE_PIPE:
                sys.stdin.read()
                return
            avail = ctypes.c_ulong(0)
            while ctypes.windll.kernel32.PeekNamedPipe(
                handle, None, 0, None, ctypes.byref(avail), None
            ):
                if avail.value > 0:
                    os.read(fd, avail.value)
                time.sleep(0.05)
            return
        except (AttributeError, OSError, ValueError):
            pass
    sys.stdin.read()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run LauncherServer for E2E tests")
    parser.add_argument("--web-root", type=str, default="frontend/dist",
                        help="Path to built frontend dist directory")
    parser.add_argument("--data-dir", type=str, default="",
                        help="Path to temporary data directory for staging and audit")
    parser.add_argument("--unconfigured", action="store_true",
                        help="Boot Launcher from isolated _e2e_config/paths.local.yaml only")
    args = parser.parse_args()

    web_root = Path(args.web_root).resolve()
    if not web_root.is_dir():
        print(f"ERROR: web-root not found: {web_root}", file=sys.stderr)
        sys.exit(1)

    authorized_output_dir = Path(os.path.realpath(WORKSPACE_ROOT / "tests" / "output"))
    if args.data_dir:
        data_dir = Path(args.data_dir)
    else:
        data_dir = authorized_output_dir / "playwright_e2e" / ".e2e_data"

    # Enforce lexical path containment within authorized workspace test output directory
    resolved_data_dir = data_dir.resolve()
    try:
        resolved_data_dir.relative_to(authorized_output_dir)
    except ValueError:
        print(
            f"ERROR: data-dir '{data_dir}' is outside authorized test directory '{authorized_output_dir}'",
            file=sys.stderr,
        )
        sys.exit(1)

    # Enforce canonical realpath containment against symlinks and Windows NTFS junctions
    real_data_dir = Path(os.path.realpath(resolved_data_dir))
    try:
        real_data_dir.relative_to(authorized_output_dir)
    except ValueError:
        print(
            f"ERROR: data-dir '{data_dir}' resolves via symlink/junction to '{real_data_dir}' outside authorized test directory '{authorized_output_dir}'",
            file=sys.stderr,
        )
        sys.exit(1)

    data_dir = real_data_dir
    data_dir.mkdir(parents=True, exist_ok=True)

    # Create an isolated Config directory inside data_dir so real saves work
    # in E2E tests (including restart persistence) without ever touching Config/*.local.yaml.
    e2e_config_dir = data_dir / "_e2e_config"
    e2e_config_dir.mkdir(parents=True, exist_ok=True)
    assert e2e_config_dir.resolve() != _REAL_CONFIG_DIR, "Refusing to use real Config dir in E2E"
    for tmpl in (
        _cfg_settings.PATHS_EXAMPLE_FILE,
        _cfg_settings.LLM_EXAMPLE_FILE,
        _cfg_settings.LOCALIZATION_EXAMPLE_FILE,
        _cfg_settings.MODELS_FILE,
    ):
        src = _REAL_CONFIG_DIR / tmpl
        dst = e2e_config_dir / tmpl
        if src.is_file() and not dst.is_file():
            shutil.copy2(src, dst)
    _cfg_settings.CONFIG_DIR = e2e_config_dir
    _cfg_settings.save_paths_local = lambda updates, config_dir=None: _ORIG_SAVE_PATHS_LOCAL(
        updates, config_dir=e2e_config_dir
    )
    _cfg_settings.save_llm_local = lambda updates, config_dir=None: _ORIG_SAVE_LLM_LOCAL(
        updates, config_dir=e2e_config_dir
    )
    _cfg_settings.save_localization_local = lambda updates, config_dir=None: _ORIG_SAVE_LOC_LOCAL(
        updates, config_dir=e2e_config_dir
    )

    staging_dir = data_dir / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir = data_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    passed_dir = audit_dir / "passed"
    passed_dir.mkdir(parents=True, exist_ok=True)
    failed_dir = audit_dir / "failed"
    failed_dir.mkdir(parents=True, exist_ok=True)

    vault_dir = data_dir / "synthetic_vault"
    create_synthetic_obsidian_vault(vault_dir)

    vector_db_dir = data_dir / "vector_db"
    vector_db_dir.mkdir(parents=True, exist_ok=True)
    embedding_model_dir = data_dir / "embedding_model"
    embedding_model_dir.mkdir(parents=True, exist_ok=True)
    (embedding_model_dir / "config.json").write_text(
        json.dumps({"architectures": ["XLMRobertaModel"], "hidden_size": 1024}),
        encoding="utf-8",
    )
    (embedding_model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    (embedding_model_dir / "model.safetensors").write_bytes(b"e2e-dummy")

    def test_picker(purpose: str):
        if purpose == "vault":
            return ("configured", str(vault_dir), "")
        if purpose == "staging":
            return ("configured", str(staging_dir), "")
        if purpose == "audit":
            return ("configured", str(audit_dir), "")
        if purpose == "vector_db":
            return ("configured", str(vector_db_dir), "")
        if purpose == "embedding_model":
            return ("configured", str(embedding_model_dir), "")
        return ("cancelled", "", "cancelled")

    launcher_paths = None if args.unconfigured else {
        "staging": {"root": str(staging_dir)},
        "audit": {
            "root": str(audit_dir),
            "passed": str(passed_dir),
            "failed": str(failed_dir),
        },
        "vector_db": {"lancedb": str(vector_db_dir)},
        "models": {"bge_m3": str(embedding_model_dir)},
    }

    launcher = Launcher(
        web_root=str(web_root),
        paths=launcher_paths,
        pipeline_factory=None,
        synthesis_factory=lambda confirm=None, config=None: DynamicE2ESynthesis(),
        picker=test_picker,
        open_browser=False,
        is_test_mode=True,
        test_authorizer_factory=issue_test_authorizer,
    )
    launcher._embedder = _E2EDummyEmbedder()

    server = LauncherServer(launcher, port=0, web_root=str(web_root))
    server.serve_in_thread()

    info = {
        "url": server.url,
        "port": server.port,
        "token": launcher.token,
        "instance_id": launcher.instance_id,
        "staging_dir": str(staging_dir),
        "audit_dir": str(audit_dir),
        "vault_dir": str(vault_dir),
        "vector_db_dir": str(vector_db_dir),
        "config_dir": str(e2e_config_dir),
    }
    # Print unambiguous ready signal to stdout for Playwright runner
    print("READY:" + json.dumps(info), flush=True)

    try:
        # Wait until stdin is closed by test harness
        _wait_for_stdin_eof()
    except (KeyboardInterrupt, Exception):
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
