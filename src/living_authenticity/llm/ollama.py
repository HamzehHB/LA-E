"""Local Ollama provider (standard library HTTP, no new dependency)."""
from typing import Callable

from .base import (
    LLMCallMetadata,
    LLMContextOverflowError,
    LLMProvider,
    LLMUnavailable,
    ProviderCompletion,
)
from .context import DEFAULT_TEMPLATE_SAFETY_TOKENS
from .http import post_json
from .ollama_runtime import inspect_ollama_context_length
from .schema import candidate_response_schema

DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
_DEFAULT_CONTEXT_PROBE = object()


def _non_negative_int_or_none(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class OllamaProvider(LLMProvider):
    """Completion through a locally running Ollama server.

    The endpoint is configuration, so a "local" provider pointed at a
    remote host still triggers the endpoint-based privacy gate.
    """

    def __init__(
        self,
        model: str,
        endpoint: str = DEFAULT_ENDPOINT,
        timeout_seconds: int = 120,
        temperature: float = 0.0,
        max_candidates: int = 3,
        max_tokens: int = 1024,
        configured_context_length: int | None = None,
        runtime_context_length: int | None = None,
        context_length_source: str = "",
        model_max_context_length: int | None = None,
        context_probe_fn: Callable[[str, str, float], tuple[int | None, str, int | None]] | None | object = _DEFAULT_CONTEXT_PROBE,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ValueError("endpoint must be a non-empty string")
        if isinstance(timeout_seconds, bool) or not isinstance(
                timeout_seconds, int) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a positive integer")
        if isinstance(max_tokens, bool) or not isinstance(
                max_tokens, int) or max_tokens <= 0:
            raise ValueError("max_tokens must be a positive integer")
        if configured_context_length is not None and (
            isinstance(configured_context_length, bool)
            or not isinstance(configured_context_length, int)
            or configured_context_length <= 0
        ):
            raise ValueError("configured_context_length must be a positive integer")
        if runtime_context_length is not None and (
            isinstance(runtime_context_length, bool)
            or not isinstance(runtime_context_length, int)
            or runtime_context_length <= 0
        ):
            runtime_context_length = None
        if model_max_context_length is not None and (
            isinstance(model_max_context_length, bool)
            or not isinstance(model_max_context_length, int)
            or model_max_context_length <= 0
        ):
            model_max_context_length = None
        self._model = model.strip()
        self._endpoint = endpoint.strip().rstrip("/")
        self._timeout = timeout_seconds
        self._temperature = float(temperature)
        self._max_candidates = max_candidates
        self._max_tokens = max_tokens
        self._configured_context_length = configured_context_length
        self._runtime_context_length = runtime_context_length
        self._context_length_source = (
            context_length_source.strip()
            if isinstance(context_length_source, str) else ""
        )
        self._model_max_context_length = model_max_context_length
        if context_probe_fn is _DEFAULT_CONTEXT_PROBE:
            self._context_probe_fn: Callable[[str, str, float], tuple[int | None, str, int | None]] | None = inspect_ollama_context_length
        elif callable(context_probe_fn):
            self._context_probe_fn = context_probe_fn  # type: ignore[assignment]
        else:
            self._context_probe_fn = None

    @property
    def name(self) -> str:
        return "ollama"

    @property
    def model(self) -> str:
        return self._model

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def temperature(self) -> float:
        return self._temperature

    @property
    def timeout_seconds(self) -> int:
        return self._timeout

    @property
    def max_candidates(self) -> int:
        return self._max_candidates

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    @property
    def configured_context_length(self) -> int | None:
        return self._configured_context_length

    @property
    def runtime_context_length(self) -> int | None:
        return self._runtime_context_length

    @property
    def context_length_source(self) -> str:
        return self._context_length_source

    @property
    def model_max_context_length(self) -> int | None:
        return self._model_max_context_length

    def resolve_context_budget(
        self,
        template_safety_tokens: int = DEFAULT_TEMPLATE_SAFETY_TOKENS,
    ) -> tuple[int, str, int, int]:
        """Return ``(effective_context_length, source, reserved_output_tokens, prompt_token_budget)``.

        Context sources:
        - ``"configured"``: explicit user-configured ``llm.context_length``.
        - ``"runtime_ps"``: observed active runtime context reported by ``/api/ps``.
        - ``"modelfile_num_ctx"``: Modelfile ``num_ctx`` reported by ``/api/show``.
        - ``"unknown"``: none of the above is available; fails closed with
          :class:`LLMContextOverflowError` before any synthesis HTTP request.
        """
        model_max_ctx = self._model_max_context_length
        if self._configured_context_length is not None:
            if (
                model_max_ctx is not None
                and self._configured_context_length > model_max_ctx
            ):
                raise LLMContextOverflowError(
                    "llm_context_overflow: configured context_length "
                    f"({self._configured_context_length}) exceeds model maximum "
                    f"({model_max_ctx})",
                    metadata=LLMCallMetadata(
                        effective_context_length=self._configured_context_length,
                        context_length_source="configured",
                        reserved_output_tokens=self._max_tokens,
                    ),
                )
            eff = self._configured_context_length
            src = "configured"
        elif self._runtime_context_length is not None:
            eff = self._runtime_context_length
            src = self._context_length_source or "runtime_ps"
        else:
            # Strictly read-only pre-synthesis probe (/api/ps + /api/show only;
            # local endpoints only; zero /api/generate, zero model preloading,
            # zero mutation of shared provider state).
            probed_ctx: int | None = None
            probed_src = ""
            if self.is_local and callable(self._context_probe_fn):
                try:
                    raw_ctx, raw_src, _raw_max = self._context_probe_fn(
                        self._endpoint,
                        self._model,
                        2.0,
                    )
                except Exception:
                    raw_ctx, raw_src = (None, "")
                if isinstance(raw_ctx, int) and not isinstance(raw_ctx, bool) and raw_ctx > 0:
                    probed_ctx = raw_ctx
                    probed_src = (
                        raw_src.strip()
                        if isinstance(raw_src, str) and raw_src.strip()
                        else "runtime_ps"
                    )
            if probed_ctx is None:
                raise LLMContextOverflowError(
                    "llm_context_overflow: Ollama effective context length is unknown "
                    "(not observed in /api/ps, no Modelfile num_ctx in /api/show, "
                    "and no explicit llm.context_length configured); refusing to submit synthesis",
                    metadata=LLMCallMetadata(
                        effective_context_length=None,
                        context_length_source="unknown",
                        reserved_output_tokens=self._max_tokens,
                    ),
                )
            eff = probed_ctx
            src = probed_src
        budget = eff - self._max_tokens - template_safety_tokens
        if budget <= 0:
            raise LLMContextOverflowError(
                "llm_context_overflow: context_length leaves no prompt token budget "
                f"after reserving max_tokens ({self._max_tokens})",
                metadata=LLMCallMetadata(
                    prompt_token_budget=budget,
                    effective_context_length=eff,
                    context_length_source=src,
                    reserved_output_tokens=self._max_tokens,
                ),
            )
        return (eff, src, self._max_tokens, budget)

    def _build_options(self) -> dict:
        options: dict = {
            "temperature": self._temperature,
            "num_predict": self._max_tokens,
        }
        # Only send num_ctx when explicitly configured by the user so we never
        # silently alter VRAM/RAM allocation or force a model reload.
        if self._configured_context_length is not None:
            options["num_ctx"] = self._configured_context_length
        return options

    def complete_with_metadata(self, prompt: str) -> ProviderCompletion:
        """Complete ``prompt`` and return immutable per-call telemetry metadata."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise LLMUnavailable("prompt must be a non-empty string")
        if self._configured_context_length is not None:
            eff_ctx: int | None = self._configured_context_length
            ctx_src = "configured"
        elif self._runtime_context_length is not None:
            eff_ctx = self._runtime_context_length
            ctx_src = self._context_length_source or "runtime_ps"
        else:
            eff_ctx = None
            ctx_src = "unknown"
        reserved_out = self._max_tokens
        payload = {
            "model": self._model,
            "prompt": prompt,
            "stream": False,
            # Constrain decoding to the synthesis contract so this server
            # cannot emit free text or a differently shaped object. The
            # schema is the shared contract, not an Ollama-specific one;
            # servers that ignore ``format`` simply decode unconstrained,
            # and the strict parser still decides.
            "format": candidate_response_schema(self._max_candidates),
            "options": self._build_options(),
        }
        data = post_json(
            self._endpoint + "/api/generate", payload, self._timeout)
        if not isinstance(data, dict):
            raise LLMUnavailable("unexpected Ollama response shape")

        prompt_eval_count = _non_negative_int_or_none(data.get("prompt_eval_count"))
        eval_count = _non_negative_int_or_none(data.get("eval_count"))
        raw_done_reason = data.get("done_reason")
        done_reason = raw_done_reason if isinstance(raw_done_reason, str) else ""

        meta = LLMCallMetadata(
            prompt_eval_count=prompt_eval_count,
            eval_count=eval_count,
            done_reason=done_reason,
            effective_context_length=eff_ctx,
            context_length_source=ctx_src,
            reserved_output_tokens=reserved_out,
        )

        # Observational post-call overrun guard (NOT independent proof that
        # Ollama did not silently truncate the original prompt).
        if (
            prompt_eval_count is not None
            and eff_ctx is not None
            and prompt_eval_count + reserved_out > eff_ctx
        ):
            raise LLMContextOverflowError(
                "llm_context_overflow: Ollama prompt_eval_count exceeded safe context reserve "
                f"({prompt_eval_count} + {reserved_out} > {eff_ctx})",
                metadata=meta,
            )

        text = data.get("response")
        if not isinstance(text, str) or not text.strip():
            raise LLMUnavailable("Ollama returned an empty response", metadata=meta)
        return ProviderCompletion(text=text, metadata=meta)

    def complete(self, prompt: str) -> str:
        return self.complete_with_metadata(prompt).text

    def complete_text(self, prompt: str) -> str:
        """Complete ``prompt`` as plain text without forcing the synthesis JSON schema."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise LLMUnavailable("prompt must be a non-empty string")
        payload = {
            "model": self._model,
            "prompt": prompt,
            "stream": False,
            "options": self._build_options(),
        }
        data = post_json(
            self._endpoint + "/api/generate", payload, self._timeout)
        if not isinstance(data, dict):
            raise LLMUnavailable("unexpected Ollama response shape")
        text = data.get("response")
        if not isinstance(text, str) or not text.strip():
            raise LLMUnavailable("Ollama returned an empty response")
        return text