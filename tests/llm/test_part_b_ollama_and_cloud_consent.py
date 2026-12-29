"""Part B Items 3, 4 & 5 tests: Ollama runtime lifecycle (mocked) and per-request cloud consent."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from Config import settings
from src.living_authenticity.adapter.app import Launcher
from src.living_authenticity.adapter.server import LauncherServer
from src.living_authenticity.llm.base import LLMUnavailable
from src.living_authenticity.llm.cloud import CloudProvider
from src.living_authenticity.llm.ollama_runtime import (
    OllamaRuntimeManager,
    OllamaRuntimeStatus,
)
from src.living_authenticity.llm.orchestration import Synthesis
from tests.adapter.test_launcher_transport import _request


class _FakeProc:
    def __init__(self, *, exit_code: int | None = None) -> None:
        self.returncode = exit_code
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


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


def test_ollama_autostarts_with_selected_models_dir_and_stops_only_when_owned(tmp_path):
    llm_dir = tmp_path / "ollama_models"
    llm_dir.mkdir()
    calls: list[tuple[list[str], dict]] = []
    procs: list[_FakeProc] = []
    probes = [
        (False, [], "conn refused"),  # initial check: not running
        (False, [], "starting"),      # poll 1: slow start
        (False, [], "starting"),      # poll 2: slow start
        (True, ["llama3.1:8b"], ""),  # poll 3: ready!
    ]
    probe_idx = {"i": 0}
    clock = {"t": 0.0}

    def fake_popen(cmd, **kwargs):
        assert "shell" not in kwargs or not kwargs["shell"]
        calls.append((list(cmd), dict(kwargs)))
        p = _FakeProc()
        procs.append(p)
        return p

    def fake_probe(endpoint, timeout=2.0):
        idx = min(probe_idx["i"], len(probes) - 1)
        probe_idx["i"] += 1
        return probes[idx]

    def fake_sleep(dt):
        clock["t"] += dt

    mgr = OllamaRuntimeManager(
        which_fn=lambda _: "/fake/ollama",
        popen_fn=fake_popen,
        probe_fn=fake_probe,
        port_open_fn=lambda h, p: False,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: clock["t"],
    )

    rt = mgr.ensure_ready(
        endpoint="http://127.0.0.1:11434",
        model="llama3.1:8b",
        models_dir=str(llm_dir),
        startup_timeout=5.0,
        poll_interval=0.25,
    )
    assert rt.ok is True
    assert rt.status == "started"
    assert rt.started_by_app is True
    assert rt.folder_verified is True
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["/fake/ollama", "serve"]
    assert kwargs["env"]["OLLAMA_MODELS"] == str(llm_dir)
    assert kwargs["env"]["OLLAMA_HOST"] == "127.0.0.1:11434"

    # Owned process is stopped on shutdown; second call is a no-op
    assert mgr.stop_if_owned() is True
    assert procs[0].terminated is True
    assert mgr.stop_if_owned() is False


def test_ollama_already_running_external_warns_unverified_and_never_stops(tmp_path):
    llm_dir = tmp_path / "ollama_models"
    llm_dir.mkdir()
    popen_called = False

    def fake_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        return _FakeProc()

    mgr = OllamaRuntimeManager(
        which_fn=lambda _: "/fake/ollama",
        popen_fn=fake_popen,
        probe_fn=lambda ep, timeout=2.0: (True, ["llama3.1:8b"], ""),
        port_open_fn=lambda h, p: True,
    )
    rt = mgr.ensure_ready(
        endpoint="http://127.0.0.1:11434",
        model="llama3.1:8b",
        models_dir=str(llm_dir),
    )
    assert rt.ok is True
    assert rt.status == "already_running"
    assert rt.started_by_app is False
    assert rt.folder_verified is False
    assert rt.warning_code == "ollama_folder_not_verified"
    assert popen_called is False
    assert mgr.stop_if_owned() is False


def test_ollama_already_running_missing_model_fails_closed(tmp_path):
    popen_called = False

    def fake_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        return _FakeProc()

    mgr = OllamaRuntimeManager(
        which_fn=lambda _: "/fake/ollama",
        popen_fn=fake_popen,
        probe_fn=lambda ep, timeout=2.0: (True, ["other-model:7b"], ""),
        port_open_fn=lambda h, p: True,
    )
    rt = mgr.ensure_ready(
        endpoint="http://127.0.0.1:11434",
        model="llama3.1:8b",
        models_dir=str(tmp_path),
    )
    assert rt.ok is False
    assert rt.status == "failed"
    assert rt.error_code == "ollama_model_not_found"
    assert popen_called is False


def test_ollama_not_installed_port_busy_timeout_and_premature_exit(tmp_path):
    llm_dir = tmp_path / "ollama_models"
    llm_dir.mkdir()
    popen_calls = 0

    def _no_popen(*args, **kwargs):
        nonlocal popen_calls
        popen_calls += 1
        return _FakeProc()

    # Not installed
    mgr_missing = OllamaRuntimeManager(
        which_fn=lambda _: None,
        popen_fn=_no_popen,
        probe_fn=lambda ep, timeout=2.0: (False, [], "refused"),
        port_open_fn=lambda h, p: False,
    )
    rt_missing = mgr_missing.ensure_ready("http://127.0.0.1:11434", "llama3.1:8b", str(llm_dir))
    assert rt_missing.ok is False
    assert rt_missing.error_code == "ollama_not_installed"
    assert popen_calls == 0

    # Port busy
    mgr_busy = OllamaRuntimeManager(
        which_fn=lambda _: "/fake/ollama",
        popen_fn=_no_popen,
        probe_fn=lambda ep, timeout=2.0: (False, [], "non-ollama"),
        port_open_fn=lambda h, p: True,
    )
    rt_busy = mgr_busy.ensure_ready("http://127.0.0.1:11434", "llama3.1:8b", str(llm_dir))
    assert rt_busy.ok is False
    assert rt_busy.error_code == "ollama_port_busy"
    assert popen_calls == 0

    # Timeout terminates owned process
    timeout_proc = _FakeProc()
    clock = {"t": 0.0}
    mgr_to = OllamaRuntimeManager(
        which_fn=lambda _: "/fake/ollama",
        popen_fn=lambda *a, **k: timeout_proc,
        probe_fn=lambda ep, timeout=2.0: (False, [], "still starting"),
        port_open_fn=lambda h, p: False,
        sleep_fn=lambda dt: clock.__setitem__("t", clock["t"] + dt),
        monotonic_fn=lambda: clock["t"],
    )
    rt_to = mgr_to.ensure_ready(
        "http://127.0.0.1:11434",
        "llama3.1:8b",
        str(llm_dir),
        startup_timeout=0.5,
        poll_interval=0.25,
    )
    assert rt_to.ok is False
    assert rt_to.error_code == "ollama_start_timeout"
    assert timeout_proc.terminated is True

    # Premature exit
    dead_proc = _FakeProc(exit_code=1)
    mgr_dead = OllamaRuntimeManager(
        which_fn=lambda _: "/fake/ollama",
        popen_fn=lambda *a, **k: dead_proc,
        probe_fn=lambda ep, timeout=2.0: (False, [], "refused"),
        port_open_fn=lambda h, p: False,
    )
    rt_dead = mgr_dead.ensure_ready("http://127.0.0.1:11434", "llama3.1:8b", str(llm_dir))
    assert rt_dead.ok is False
    assert rt_dead.error_code == "ollama_start_failed"


def test_launcher_execute_run_emits_ollama_runtime_event_and_stops_safely(tmp_path, monkeypatch):
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    settings.save_llm_local(
        {
            "provider": "ollama",
            "model": "llama3.1:8b",
            "endpoint": "http://127.0.0.1:11434",
        },
        config_dir=cfg,
    )
    staging = tmp_path / "staging"
    audit = tmp_path / "audit"
    staging.mkdir()
    audit.mkdir()

    stopped_called = {"count": 0}

    class _FailingRuntime:
        def ensure_ready(self, endpoint, model, models_dir=""):
            return OllamaRuntimeStatus(
                ok=False,
                status="failed",
                model=model,
                model_available=False,
                started_by_app=False,
                folder_verified=False,
                error_code="ollama_not_installed",
                reason="Ollama executable was not found on PATH.",
            )

        def stop_if_owned(self):
            stopped_called["count"] += 1
            return False

    launcher = Launcher(
        paths={
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
        },
        open_browser=False,
    )
    launcher._ollama_runtime = _FailingRuntime()

    from src.living_authenticity.knowledge.input import process_input

    valid_text = (
        "This is a sufficiently long empirical observation note about daily study routines "
        "and careful reflection in a calm quiet room."
    )
    processed = process_input(valid_text, source_type="chat_input", input_type="text")
    assert processed.valid and processed.can_proceed

    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()
    try:
        launcher._execute_run(
            run_id="run-ollama-fail-01",
            input_text=valid_text,
            mode_value="examples",
            retrieval_mode="lexical",
            input_provenance=processed.provenance,
        )
        events = list(launcher.events._events)
        rt_events = [e for e in events if e.get("operation") == "ollama_runtime"]
        assert len(rt_events) == 1
        assert rt_events[0]["runtime_status"] == "failed"
        assert rt_events[0]["error_code"] == "ollama_not_installed"
        assert rt_events[0]["model"] == "llama3.1:8b"
        # Stopped safely with the real reason — no fallback to cloud
        joined = json.dumps(events)
        assert "ollama_not_installed" in joined
        assert "cloud" not in rt_events[0].get("reason", "").lower()
    finally:
        server.shutdown()
    assert stopped_called["count"] == 1


def test_launcher_execute_run_emits_unverified_warning_when_already_running(tmp_path, monkeypatch):
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    settings.save_llm_local(
        {
            "provider": "ollama",
            "model": "llama3.1:8b",
            "endpoint": "http://127.0.0.1:11434",
        },
        config_dir=cfg,
    )
    staging = tmp_path / "staging"
    audit = tmp_path / "audit"
    staging.mkdir()
    audit.mkdir()

    class _ExternalRuntime:
        def ensure_ready(self, endpoint, model, models_dir=""):
            return OllamaRuntimeStatus(
                ok=True,
                status="already_running",
                model=model,
                model_available=True,
                started_by_app=False,
                folder_verified=False,
                warning_code="ollama_folder_not_verified",
                reason="Ollama is already running externally; selected local LLM folder not verified.",
            )

        def stop_if_owned(self):
            return False

    launcher = Launcher(
        paths={
            "staging": {"root": str(staging)},
            "audit": {"root": str(audit)},
        },
        open_browser=False,
    )
    launcher._ollama_runtime = _ExternalRuntime()

    from src.living_authenticity.knowledge.input import process_input

    valid_text = (
        "This is a sufficiently long empirical observation note about daily study routines "
        "and careful reflection in a calm quiet room."
    )
    processed = process_input(valid_text, source_type="chat_input", input_type="text")

    # Avoid real HTTP call during synthesis by short-circuiting after runtime check
    def _no_http(*args, **kwargs):
        raise LLMUnavailable("test_stop_after_runtime_check")

    monkeypatch.setattr("src.living_authenticity.llm.ollama.post_json", _no_http)

    launcher._execute_run(
        run_id="run-ollama-ext-01",
        input_text=valid_text,
        mode_value="examples",
        retrieval_mode="lexical",
        input_provenance=processed.provenance,
    )
    rt_events = [e for e in launcher.events._events if e.get("operation") == "ollama_runtime"]
    assert len(rt_events) == 1
    assert rt_events[0]["runtime_status"] == "already_running"
    assert rt_events[0]["folder_verified"] is False
    assert rt_events[0]["warning_code"] == "ollama_folder_not_verified"


def test_cloud_provider_requires_per_request_consent_and_never_caches(monkeypatch):
    """Item 5: Nothing is sent to a remote cloud provider without fresh consent per request."""
    monkeypatch.setenv("LAE_TEST_CLOUD_KEY", "dummy-secret-for-test-only")
    http_calls = {"count": 0}

    def fake_post_json(url, payload, timeout, headers=None):
        http_calls["count"] += 1
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "candidates": [
                                    {
                                        "title": "Sample",
                                        "body": "Sample body.",
                                        "confidence": "medium",
                                    }
                                ]
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("src.living_authenticity.llm.cloud.post_json", fake_post_json)
    monkeypatch.setattr(
        "src.living_authenticity.llm.orchestration.build_llm_context",
        lambda *a, **k: "bounded test prompt",
    )

    provider = CloudProvider(
        model="example-cloud-model",
        endpoint="https://api.example.invalid",
        credential_env="LAE_TEST_CLOUD_KEY",
    )
    assert provider.requires_privacy_confirmation is True

    # Case A: Denied -> 0 HTTP calls
    synth_deny = Synthesis(provider, confirm=lambda q, p: False)
    with pytest.raises(LLMUnavailable, match="llm_privacy_declined"):
        synth_deny.synthesize()
    assert http_calls["count"] == 0

    # Case B: Approve request 1 -> 1 call; deny request 2 -> STILL 1 call (never cached)
    decisions = iter([True, False])
    synth_once = Synthesis(provider, confirm=lambda q, p: next(decisions))
    try:
        synth_once.synthesize()
    except Exception:
        # Schema validation error on stub JSON is irrelevant if HTTP call was already gated
        pass
    assert http_calls["count"] == 1

    with pytest.raises(LLMUnavailable, match="llm_privacy_declined"):
        synth_once.synthesize()
    assert http_calls["count"] == 1


def test_translate_text_blocks_cloud_and_default_cloud_config_fails_closed(tmp_path, monkeypatch):
    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    http_calls = {"count": 0}

    def fake_post_json(*args, **kwargs):
        http_calls["count"] += 1
        raise AssertionError("post_json must never be called without consent and credential")

    monkeypatch.setattr("src.living_authenticity.llm.cloud.post_json", fake_post_json)

    launcher = Launcher(open_browser=False)
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()
    try:
        # Save provider="cloud" via POST /api/config (default llm.example.yaml has credential_env="")
        st, body = _request(
            server,
            "POST",
            "/api/config",
            body={"llm": {"provider": "cloud", "endpoint": "https://api.example.invalid", "model": "test-cloud"}},
            token=launcher.token,
        )
        assert st == 200, body
        assert settings.load_llm(cfg)["llm"]["provider"] == "cloud"

        # translate_text must block remote cloud outright
        res = launcher.translate_text("Untranslated unique research phrase.", target_lang="fa", source_lang="en")
        assert res["status"] == "unavailable"
        assert res["translator"] == "cloud-privacy-blocked"
        assert http_calls["count"] == 0

        # Direct CloudProvider with default empty credential_env also fails closed before post_json
        cfg_loaded = settings.load_llm(cfg)["llm"]
        assert cfg_loaded.get("credential_env", "") == ""
        p = CloudProvider(
            model=cfg_loaded["model"],
            endpoint=cfg_loaded["endpoint"],
            credential_env=cfg_loaded.get("credential_env", ""),
        )
        with pytest.raises(LLMUnavailable, match="credential_env"):
            p.complete("hello")
        assert http_calls["count"] == 0
    finally:
        server.shutdown()


def test_ollama_runtime_handles_large_stderr_over_1mb_without_blocking(tmp_path):
    """Item 1: Child process writing >1 MB to stderr must not block on an unread pipe."""
    import subprocess
    import sys

    llm_dir = tmp_path / "ollama_models"
    llm_dir.mkdir()
    done_flag = tmp_path / "stderr_done.flag"
    child_script = (
        "import sys, time, pathlib; "
        "sys.stderr.write('E' * 1_200_000); "
        "sys.stderr.flush(); "
        f"pathlib.Path({str(done_flag)!r}).write_text('ok', encoding='utf-8'); "
        "time.sleep(30)"
    )

    seen_stderr: list[object] = []

    def real_popen_wrapper(cmd, **kwargs):
        seen_stderr.append(kwargs.get("stderr"))
        return subprocess.Popen([sys.executable, "-c", child_script], **kwargs)

    mgr = OllamaRuntimeManager(
        which_fn=lambda _: sys.executable,
        popen_fn=real_popen_wrapper,
        probe_fn=lambda ep, timeout=1.0: (
            (True, ["test-model"], "") if done_flag.is_file() else (False, [], "starting")
        ),
        port_open_fn=lambda h, p: False,
    )
    try:
        rt = mgr.ensure_ready(
            endpoint="http://127.0.0.1:11434",
            model="test-model",
            models_dir=str(llm_dir),
            startup_timeout=10.0,
            poll_interval=0.05,
        )
        assert rt.ok is True, rt
        assert rt.status == "started"
        assert done_flag.is_file()
        assert seen_stderr == [subprocess.DEVNULL]
    finally:
        mgr.stop_if_owned()


def test_windows_stop_if_owned_terminates_child_process_tree(tmp_path):
    """Item 5: On Windows, stop_if_owned() terminates both parent and descendant child processes."""
    import os
    import subprocess
    import sys
    import time

    if os.name != "nt":
        pytest.skip("Windows process-tree termination test runs on Windows only")

    def _pid_alive(pid: int) -> bool:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        return f" {pid} " in f" {out} " or f"\t{pid}\t" in out

    llm_dir = tmp_path / "ollama_models"
    llm_dir.mkdir()
    child_pid_file = tmp_path / "grandchild.pid"
    parent_script = (
        "import pathlib, subprocess, sys, time; "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )

    spawned: list[subprocess.Popen] = []

    def real_popen_wrapper(cmd, **kwargs):
        p = subprocess.Popen([sys.executable, "-c", parent_script], **kwargs)
        spawned.append(p)
        return p

    mgr = OllamaRuntimeManager(
        which_fn=lambda _: sys.executable,
        popen_fn=real_popen_wrapper,
        probe_fn=lambda ep, timeout=1.0: (
            (True, ["test-model"], "") if child_pid_file.is_file() else (False, [], "starting")
        ),
        port_open_fn=lambda h, p: False,
    )
    grandchild_pid: int | None = None
    try:
        rt = mgr.ensure_ready(
            endpoint="http://127.0.0.1:11434",
            model="test-model",
            models_dir=str(llm_dir),
            startup_timeout=10.0,
            poll_interval=0.05,
        )
        assert rt.ok is True, rt
        parent_pid = spawned[0].pid
        grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _pid_alive(parent_pid) is True
        assert _pid_alive(grandchild_pid) is True

        assert mgr.stop_if_owned() is True

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (_pid_alive(parent_pid) or _pid_alive(grandchild_pid)):
            time.sleep(0.1)
        assert _pid_alive(parent_pid) is False, f"parent pid {parent_pid} still alive"
        assert _pid_alive(grandchild_pid) is False, f"grandchild pid {grandchild_pid} still alive"
    finally:
        mgr.stop_if_owned()
        if grandchild_pid is not None and _pid_alive(grandchild_pid):
            subprocess.run(["taskkill", "/F", "/PID", str(grandchild_pid)], check=False)


def test_inspect_ollama_context_length_ps_modelfile_and_fallback(monkeypatch):
    import io
    from src.living_authenticity.llm.ollama_runtime import inspect_ollama_context_length

    class _FakeResp:
        def __init__(self, body: dict, status: int = 200) -> None:
            self._buf = io.BytesIO(json.dumps(body).encode("utf-8"))
            self.status = status

        def read(self):
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def __init__(self, ps_body, show_body) -> None:
            self._ps = ps_body
            self._show = show_body

        def open(self, req, timeout=2.0):
            url = req.full_url
            if url.endswith("/api/ps"):
                return _FakeResp(self._ps)
            if url.endswith("/api/show"):
                return _FakeResp(self._show)
            raise AssertionError(f"unexpected url: {url}")

    # 1. /api/ps runtime context length takes priority (works for 2048, 8192, etc.)
    for ctx_val in (2048, 4096, 8192):
        opener = _FakeOpener(
            {"models": [{"name": "my-model:latest", "context_length": ctx_val}]},
            {
                "parameters": 'stop "<|eot_id|>"',
                "model_info": {"general.architecture": "llama", "llama.context_length": 131072},
            },
        )
        monkeypatch.setattr(
            "src.living_authenticity.llm.ollama_runtime.urllib.request.build_opener",
            lambda *a, _o=opener, **k: _o,
        )
        rt_ctx, src, max_ctx = inspect_ollama_context_length("http://127.0.0.1:11434", "my-model:latest")
        assert (rt_ctx, src, max_ctx) == (ctx_val, "runtime_ps", 131072)

    # 2. Not loaded in /api/ps -> Modelfile num_ctx parsed from /api/show
    opener_modelfile = _FakeOpener(
        {"models": []},
        {
            "parameters": 'num_ctx 16384\nstop "<|eot_id|>"',
            "model_info": {"general.architecture": "llama", "llama.context_length": 131072},
        },
    )
    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama_runtime.urllib.request.build_opener",
        lambda *a, **k: opener_modelfile,
    )
    assert inspect_ollama_context_length("http://127.0.0.1:11434", "my-model:latest") == (
        16384, "modelfile_num_ctx", 131072
    )

    # 3. Unknown runtime context returns None cleanly
    opener_unknown = _FakeOpener(
        {"models": []},
        {"parameters": "", "model_info": {}},
    )
    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama_runtime.urllib.request.build_opener",
        lambda *a, **k: opener_unknown,
    )
    assert inspect_ollama_context_length("http://127.0.0.1:11434", "my-model:latest") == (
        None, "", None
    )


def test_launcher_passes_discovered_runtime_context_to_ollama_provider(tmp_path, monkeypatch):
    from src.living_authenticity.knowledge.input.processor import process_input
    from src.living_authenticity.llm.ollama import OllamaProvider

    cfg = _setup_isolated_cfg(tmp_path, monkeypatch)
    (cfg / settings.LLM_LOCAL_FILE).write_text(
        "llm:\n  provider: ollama\n  model: test-llama:latest\n  endpoint: http://127.0.0.1:11434\n  timeout_seconds: 150\n  max_tokens: 1024\n",
        encoding="utf-8",
    )
    launcher = Launcher(open_browser=False)
    launcher._ollama_runtime = OllamaRuntimeManager(
        probe_fn=lambda ep, timeout=2.0: (True, ["test-llama:latest"], ""),
        context_probe_fn=lambda ep, model, timeout=2.0: (8192, "runtime_ps", 131072),
    )

    seen_provider: list[OllamaProvider] = []
    orig_build = __import__(
        "src.living_authenticity.llm.orchestration", fromlist=["build_synthesis"]
    ).build_synthesis

    def _spy_build_synthesis(provider, confirm=None, config=None):
        if isinstance(provider, OllamaProvider):
            seen_provider.append(provider)
        return orig_build(provider, confirm=confirm, config=config)

    monkeypatch.setattr(
        "src.living_authenticity.llm.orchestration.build_synthesis",
        _spy_build_synthesis,
    )
    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama.post_json",
        lambda *a, **k: (_ for _ in ()).throw(LLMUnavailable("test_stop_after_context_wire")),
    )

    valid_text = "This is a sufficiently long English test message containing well over fifty alphabetical letters for Stage 1 validation."
    processed = process_input(valid_text)
    launcher._execute_run(
        run_id="run-ctx-wire-01",
        input_text=valid_text,
        mode_value="examples",
        retrieval_mode="lexical",
        input_provenance=processed.provenance,
    )
    assert len(seen_provider) == 1
    p = seen_provider[0]
    assert p.runtime_context_length == 8192
    assert p.context_length_source == "runtime_ps"
    assert p.model_max_context_length == 131072
    assert p.max_tokens == 1024
    assert p.timeout_seconds == 150
    assert p.configured_context_length is None


def test_inspect_ollama_context_length_is_strictly_readonly_on_cold_start(monkeypatch):
    import io
    from src.living_authenticity.llm.ollama_runtime import inspect_ollama_context_length

    class _FakeResp:
        def __init__(self, body: dict, status: int = 200) -> None:
            self._buf = io.BytesIO(json.dumps(body).encode("utf-8"))
            self.status = status

        def read(self):
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    paths_called: list[str] = []

    class _ReadOnlyColdOpener:
        def open(self, req, timeout=2.0):
            url = req.full_url
            paths_called.append(f"{req.get_method()} {url}")
            if url.endswith("/api/ps"):
                return _FakeResp({"models": []})
            if url.endswith("/api/show"):
                return _FakeResp({
                    "parameters": 'stop "<|eot_id|>"',
                    "model_info": {"general.architecture": "llama", "llama.context_length": 131072},
                })
            if url.endswith("/api/generate"):
                raise AssertionError("inspect_ollama_context_length must NEVER call /api/generate")
            raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama_runtime.urllib.request.build_opener",
        lambda *a, **k: _ReadOnlyColdOpener(),
    )
    assert inspect_ollama_context_length("http://127.0.0.1:11434", "cold:latest") == (
        None, "", 131072
    )
    assert any(p.endswith("/api/ps") for p in paths_called)
    assert any(p.endswith("/api/show") for p in paths_called)
    assert not any("/api/generate" in p for p in paths_called)
