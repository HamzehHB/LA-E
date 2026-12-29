"""Local Ollama runtime lifecycle manager (stdlib only, never uses a shell).

When the configured provider is ``ollama`` on a loopback endpoint:
- Probes ``GET {endpoint}/api/tags`` first (proxy-bypassed).
- If Ollama is already running: never starts a second process and never
  stops it on shutdown. Verifies the configured model exists; if the
  process was started externally, reports ``folder_verified=False`` with
  ``warning_code="ollama_folder_not_verified"``.
- If not running: rejects if the port is occupied by another service,
  locates ``ollama`` via ``shutil.which``, validates the selected local
  LLM folder exists, and spawns ``[ollama_bin, "serve"]`` with
  ``OLLAMA_MODELS`` set to the selected folder.
- Tracks ownership so ``stop_if_owned()`` terminates ONLY a process
  started by this application instance.
- Never falls back to a cloud provider or default model.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
from urllib.parse import urlparse
import urllib.request

from .locality import is_local_endpoint


@dataclass(frozen=True)
class OllamaRuntimeStatus:
    ok: bool
    status: str  # "already_running" | "started" | "failed"
    model: str
    model_available: bool
    started_by_app: bool
    folder_verified: bool
    warning_code: str = ""
    error_code: str = ""
    reason: str = ""
    runtime_context_length: int | None = None
    context_length_source: str = ""
    model_max_context_length: int | None = None


def _parse_host_port(endpoint: str) -> tuple[str, int]:
    text = endpoint.strip()
    if "://" not in text:
        text = "http://" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "127.0.0.1").strip()
    if parsed.port is not None:
        port = int(parsed.port)
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 80
    return host, port


def _model_matches(configured_model: str, available_names: list[str]) -> bool:
    want = configured_model.strip().lower()
    if not want:
        return False
    want_candidates = {want}
    if ":" not in want:
        want_candidates.add(want + ":latest")
    elif want.endswith(":latest"):
        want_candidates.add(want[:-7])
    for name in available_names:
        cand = name.strip().lower()
        if cand in want_candidates:
            return True
    return False


def _default_probe_tags(endpoint: str, timeout: float = 2.0) -> tuple[bool, list[str], str]:
    """Probe ``{endpoint}/api/tags`` bypassing HTTP proxies.

    Returns ``(is_ollama, model_names, detail)``.
    """
    url = endpoint.strip().rstrip("/") + "/api/tags"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        return (False, [], f"HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return (False, [], type(exc).__name__)
    if status_code != 200:
        return (False, [], f"HTTP {status_code}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return (False, [], "invalid JSON response")
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return (False, [], "unexpected response shape")
    names: list[str] = []
    for item in data["models"]:
        if isinstance(item, dict):
            m_name = item.get("name") or item.get("model")
            if isinstance(m_name, str) and m_name.strip():
                names.append(m_name.strip())
    return (True, names, "")


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _parse_num_ctx_from_parameters(parameters_text: Any) -> int | None:
    """Parse ``num_ctx <positive_int>`` from Ollama ``/api/show`` parameters text."""
    if not isinstance(parameters_text, str) or not parameters_text.strip():
        return None
    for line in parameters_text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[0].lower() == "num_ctx":
            try:
                parsed = int(parts[1])
            except ValueError:
                continue
            if parsed > 0:
                return parsed
    return None


def _extract_model_max_context(model_info: Any) -> int | None:
    """Extract architectural maximum context length from ``/api/show`` ``model_info``."""
    if not isinstance(model_info, dict):
        return None
    arch = model_info.get("general.architecture")
    if isinstance(arch, str) and arch.strip():
        arch_val = _positive_int_or_none(model_info.get(f"{arch.strip()}.context_length"))
        if arch_val is not None:
            return arch_val
    for key, val in model_info.items():
        if isinstance(key, str) and key.endswith(".context_length"):
            parsed = _positive_int_or_none(val)
            if parsed is not None:
                return parsed
    return None


def inspect_ollama_context_length(
    endpoint: str,
    model: str,
    timeout: float = 2.0,
) -> tuple[int | None, str, int | None]:
    """Strictly read-only probe of active Ollama context length and model maximum.

    Queries only ``GET /api/ps`` and non-verbose ``POST /api/show`` on local
    endpoints. Never sends ``/api/generate``, never preloads models, never sends
    ``num_ctx`` or user text, never writes, and bypasses HTTP proxies.

    Returns ``(runtime_context_length, source, model_max_context_length)`` where
    ``source`` distinguishes:
    - ``"runtime_ps"``: observed active runtime context reported by ``/api/ps``.
    - ``"modelfile_num_ctx"``: Modelfile ``num_ctx`` reported by ``/api/show``.
    - ``""``: unknown (callers must NOT treat unknown as an observed 4096 value).
    Explicit user-configured context is labeled ``"configured"`` by the caller.
    """
    clean_endpoint = (endpoint or "").strip().rstrip("/")
    clean_model = (model or "").strip()
    if not clean_endpoint or not clean_model or not is_local_endpoint(clean_endpoint):
        return (None, "", None)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    runtime_ctx: int | None = None
    source = ""
    model_max_ctx: int | None = None

    # 1. Observed active runtime context length via read-only GET /api/ps.
    try:
        req_ps = urllib.request.Request(clean_endpoint + "/api/ps", method="GET")
        with opener.open(req_ps, timeout=timeout) as resp:
            if getattr(resp, "status", 200) == 200:
                ps_data = json.loads(resp.read().decode("utf-8"))
                models = ps_data.get("models") if isinstance(ps_data, dict) else None
                if isinstance(models, list):
                    for item in models:
                        if not isinstance(item, dict):
                            continue
                        item_name = str(item.get("name") or item.get("model") or "").strip()
                        if item_name and _model_matches(clean_model, [item_name]):
                            ctx = _positive_int_or_none(item.get("context_length"))
                            if ctx is not None:
                                runtime_ctx = ctx
                                source = "runtime_ps"
                                break
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, UnicodeDecodeError, ValueError):
        pass

    # 2. Architectural max context & optional Modelfile num_ctx via non-verbose POST /api/show.
    try:
        show_body = json.dumps({"model": clean_model}).encode("utf-8")
        req_show = urllib.request.Request(
            clean_endpoint + "/api/show",
            data=show_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_show, timeout=timeout) as resp:
            if getattr(resp, "status", 200) == 200:
                show_data = json.loads(resp.read().decode("utf-8"))
                if isinstance(show_data, dict):
                    model_max_ctx = _extract_model_max_context(show_data.get("model_info"))
                    if runtime_ctx is None:
                        modelfile_ctx = _parse_num_ctx_from_parameters(show_data.get("parameters"))
                        if modelfile_ctx is not None:
                            runtime_ctx = modelfile_ctx
                            source = "modelfile_num_ctx"
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, UnicodeDecodeError, ValueError):
        pass

    return (runtime_ctx, source, model_max_ctx)


def _noop_context_probe(endpoint: str, model: str, timeout: float = 2.0) -> tuple[int | None, str, int | None]:
    return (None, "", None)


def _default_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _norm_dir(path_str: str) -> str:
    if not isinstance(path_str, str) or not path_str.strip():
        return ""
    try:
        return os.path.normcase(os.path.realpath(path_str.strip()))
    except OSError:
        return os.path.normcase(path_str.strip())


def _default_terminate_tree(pid: int) -> None:
    """Terminate a Windows process and all of its descendants."""
    if os.name != "nt" or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return
    creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
            creationflags=creationflags,
        )
    except Exception:
        pass


class OllamaRuntimeManager:
    """Manage local Ollama server startup/readiness with strict process ownership."""

    def __init__(
        self,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        popen_fn: Callable[..., Any] = subprocess.Popen,
        probe_fn: Callable[[str, float], tuple[bool, list[str], str]] = _default_probe_tags,
        port_open_fn: Callable[[str, int], bool] = _default_port_open,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        terminate_tree_fn: Callable[[int], None] = _default_terminate_tree,
        context_probe_fn: Callable[[str, str, float], tuple[int | None, str, int | None]] | None = None,
    ) -> None:
        self._which = which_fn
        self._popen = popen_fn
        self._probe = probe_fn
        self._port_open = port_open_fn
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._terminate_tree = terminate_tree_fn
        if context_probe_fn is not None:
            self._context_probe = context_probe_fn
        elif probe_fn is _default_probe_tags:
            self._context_probe = inspect_ollama_context_length
        else:
            # Keep mocked unit tests strictly isolated from any live local Ollama.
            self._context_probe = _noop_context_probe
        self._lock = threading.Lock()
        self._owned_proc: Any = None
        self._owned_models_dir: str = ""
        self._owned_endpoint: str = ""

    def inspect_context_length(
        self,
        endpoint: str,
        model: str,
        timeout: float = 2.0,
    ) -> tuple[int | None, str, int | None]:
        """Query context length using this manager's read-only (or isolated) probe."""
        try:
            return self._context_probe(endpoint, model, timeout)
        except Exception:
            return (None, "", None)

    def _is_owned_alive(self) -> bool:
        proc = self._owned_proc
        if proc is None:
            return False
        poll = getattr(proc, "poll", None)
        if not callable(poll):
            return True
        return poll() is None

    def ensure_ready(
        self,
        endpoint: str,
        model: str,
        models_dir: str = "",
        *,
        startup_timeout: float = 20.0,
        poll_interval: float = 0.25,
    ) -> OllamaRuntimeStatus:
        """Ensure local Ollama is running and serves ``model`` without cloud/default fallback."""
        clean_endpoint = (endpoint or "").strip().rstrip("/")
        clean_model = (model or "").strip()
        if not is_local_endpoint(clean_endpoint):
            return OllamaRuntimeStatus(
                ok=False,
                status="failed",
                model=clean_model,
                model_available=False,
                started_by_app=False,
                folder_verified=False,
                error_code="ollama_non_local_endpoint",
                reason="Refusing to manage Ollama for a non-local endpoint.",
            )
        if not clean_model:
            return OllamaRuntimeStatus(
                ok=False,
                status="failed",
                model="",
                model_available=False,
                started_by_app=False,
                folder_verified=False,
                error_code="ollama_model_not_found",
                reason="No Ollama model configured (llm.model is empty).",
            )

        host, port = _parse_host_port(clean_endpoint)
        with self._lock:
            is_ollama, models, _detail = self._probe(clean_endpoint, 2.0)
            if is_ollama:
                owned_alive = self._is_owned_alive()
                owned_matches = (
                    owned_alive
                    and self._owned_endpoint == clean_endpoint
                    and bool(models_dir)
                    and self._owned_models_dir == _norm_dir(models_dir)
                )
                has_model = _model_matches(clean_model, models)
                if not has_model:
                    return OllamaRuntimeStatus(
                        ok=False,
                        status="failed",
                        model=clean_model,
                        model_available=False,
                        started_by_app=owned_alive,
                        folder_verified=owned_matches,
                        warning_code="" if owned_matches else "ollama_folder_not_verified",
                        error_code="ollama_model_not_found",
                        reason=(
                            f"Ollama is running, but configured model '{clean_model}' was not found."
                            + (
                                ""
                                if owned_matches
                                else " Selected local LLM folder could not be verified for the existing Ollama process."
                            )
                        ),
                    )
                if owned_matches:
                    rt_ctx, ctx_src, max_ctx = self._context_probe(clean_endpoint, clean_model, 2.0)
                    return OllamaRuntimeStatus(
                        ok=True,
                        status="already_running",
                        model=clean_model,
                        model_available=True,
                        started_by_app=True,
                        folder_verified=True,
                        reason=f"Ollama is already running (started by app) with model '{clean_model}'.",
                        runtime_context_length=rt_ctx,
                        context_length_source=ctx_src,
                        model_max_context_length=max_ctx,
                    )
                rt_ctx, ctx_src, max_ctx = self._context_probe(clean_endpoint, clean_model, 2.0)
                return OllamaRuntimeStatus(
                    ok=True,
                    status="already_running",
                    model=clean_model,
                    model_available=True,
                    started_by_app=False,
                    folder_verified=False,
                    warning_code="ollama_folder_not_verified",
                    reason=(
                        f"Ollama is already running externally with model '{clean_model}'; "
                        "selected local LLM folder not verified."
                    ),
                    runtime_context_length=rt_ctx,
                    context_length_source=ctx_src,
                    model_max_context_length=max_ctx,
                )

            # Not answering as Ollama: check if port is occupied by another process.
            if self._port_open(host, port):
                return OllamaRuntimeStatus(
                    ok=False,
                    status="failed",
                    model=clean_model,
                    model_available=False,
                    started_by_app=False,
                    folder_verified=False,
                    error_code="ollama_port_busy",
                    reason=f"Port {host}:{port} is already in use by a non-Ollama process.",
                )

            ollama_bin = self._which("ollama")
            if not ollama_bin:
                return OllamaRuntimeStatus(
                    ok=False,
                    status="failed",
                    model=clean_model,
                    model_available=False,
                    started_by_app=False,
                    folder_verified=False,
                    error_code="ollama_not_installed",
                    reason="Ollama executable was not found on PATH.",
                )

            clean_dir = (models_dir or "").strip()
            if not clean_dir:
                return OllamaRuntimeStatus(
                    ok=False,
                    status="failed",
                    model=clean_model,
                    model_available=False,
                    started_by_app=False,
                    folder_verified=False,
                    error_code="ollama_models_folder_missing",
                    reason="No local LLM models folder is configured.",
                )
            dir_path = Path(clean_dir)
            if not dir_path.is_dir() or dir_path.is_symlink():
                return OllamaRuntimeStatus(
                    ok=False,
                    status="failed",
                    model=clean_model,
                    model_available=False,
                    started_by_app=False,
                    folder_verified=False,
                    error_code="ollama_models_folder_missing",
                    reason="Configured local LLM models folder is missing or is a symlink.",
                )

            env = dict(os.environ)
            env["OLLAMA_MODELS"] = clean_dir
            env["OLLAMA_HOST"] = f"{host}:{port}"
            creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                proc = self._popen(
                    [ollama_bin, "serve"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
            except OSError as exc:
                return OllamaRuntimeStatus(
                    ok=False,
                    status="failed",
                    model=clean_model,
                    model_available=False,
                    started_by_app=False,
                    folder_verified=False,
                    error_code="ollama_start_failed",
                    reason=f"Failed to start Ollama: {type(exc).__name__}",
                )

            self._owned_proc = proc
            self._owned_models_dir = _norm_dir(clean_dir)
            self._owned_endpoint = clean_endpoint

            deadline = self._monotonic() + max(0.0, float(startup_timeout))
            while True:
                if proc.poll() is not None:
                    exit_code = proc.returncode
                    self._owned_proc = None
                    self._owned_models_dir = ""
                    self._owned_endpoint = ""
                    return OllamaRuntimeStatus(
                        ok=False,
                        status="failed",
                        model=clean_model,
                        model_available=False,
                        started_by_app=False,
                        folder_verified=False,
                        error_code="ollama_start_failed",
                        reason=f"Ollama exited prematurely during startup (code {exit_code}).",
                    )

                ready, started_models, _d = self._probe(clean_endpoint, 1.0)
                if ready:
                    if not _model_matches(clean_model, started_models):
                        return OllamaRuntimeStatus(
                            ok=False,
                            status="failed",
                            model=clean_model,
                            model_available=False,
                            started_by_app=True,
                            folder_verified=True,
                            error_code="ollama_model_not_found",
                            reason=(
                                f"Ollama started with selected folder, but model '{clean_model}' was not found."
                            ),
                        )
                    rt_ctx, ctx_src, max_ctx = self._context_probe(clean_endpoint, clean_model, 2.0)
                    return OllamaRuntimeStatus(
                        ok=True,
                        status="started",
                        model=clean_model,
                        model_available=True,
                        started_by_app=True,
                        folder_verified=True,
                        reason=f"Ollama started with selected local LLM folder and model '{clean_model}'.",
                        runtime_context_length=rt_ctx,
                        context_length_source=ctx_src,
                        model_max_context_length=max_ctx,
                    )

                if self._monotonic() >= deadline:
                    self._stop_owned_unlocked()
                    return OllamaRuntimeStatus(
                        ok=False,
                        status="failed",
                        model=clean_model,
                        model_available=False,
                        started_by_app=False,
                        folder_verified=False,
                        error_code="ollama_start_timeout",
                        reason=f"Timed out waiting for Ollama to start ({int(startup_timeout)}s).",
                    )
                self._sleep(poll_interval)

    def _stop_owned_unlocked(self) -> bool:
        proc = self._owned_proc
        if proc is None:
            return False
        self._owned_proc = None
        self._owned_models_dir = ""
        self._owned_endpoint = ""
        try:
            if proc.poll() is None:
                pid = getattr(proc, "pid", None)
                if (
                    os.name == "nt"
                    and isinstance(pid, int)
                    and not isinstance(pid, bool)
                    and pid > 0
                ):
                    self._terminate_tree(pid)
                    try:
                        proc.wait(timeout=5.0)
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5.0)
                    except Exception:
                        proc.kill()
                        try:
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
        except Exception:
            return False
        return True

    def stop_if_owned(self) -> bool:
        """Stop Ollama ONLY if this manager instance started it."""
        with self._lock:
            return self._stop_owned_unlocked()


__all__ = (
    "OllamaRuntimeStatus",
    "OllamaRuntimeManager",
    "inspect_ollama_context_length",
)
