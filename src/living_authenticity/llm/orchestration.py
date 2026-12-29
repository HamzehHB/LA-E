"""Mandatory driver-level synthesis behind the AI synthesis capability."""
import hashlib
from typing import cast

from .base import LLMCallMetadata, LLMContextOverflowError, LLMUnavailable, ProviderCompletion
from .context import (
    DEFAULT_RESERVED_OUTPUT_TOKENS,
    DEFAULT_TEMPLATE_SAFETY_TOKENS,
    PromptBudgetResult,
    build_llm_context,
    build_llm_context_with_budget,
    estimate_prompt_tokens,
)
from .registry import provider_limits
from .schema import LLMResult, parse_llm_result

_DEFAULT_BUILD_LLM_CONTEXT = build_llm_context


def _merge_call_metadata(
    budget_res: PromptBudgetResult,
    provider_meta: LLMCallMetadata | None,
    *,
    effective_context_length: int | None,
    context_length_source: str,
    reserved_output_tokens: int | None,
) -> LLMCallMetadata:
    pm = provider_meta if isinstance(provider_meta, LLMCallMetadata) else LLMCallMetadata()
    return LLMCallMetadata(
        prompt_eval_count=pm.prompt_eval_count,
        eval_count=pm.eval_count,
        done_reason=pm.done_reason,
        estimated_prompt_tokens=budget_res.estimated_prompt_tokens,
        prompt_token_budget=budget_res.prompt_token_budget,
        effective_context_length=(
            pm.effective_context_length
            if pm.effective_context_length is not None
            else effective_context_length
        ),
        context_length_source=(
            pm.context_length_source or context_length_source
        ),
        reserved_output_tokens=(
            pm.reserved_output_tokens
            if pm.reserved_output_tokens is not None
            else reserved_output_tokens
        ),
        compacted_sections=budget_res.compacted_sections,
        dropped_sections=budget_res.dropped_sections,
    )


class Synthesis:
    """Invoke the configured provider once per unit; never bypass."""

    def __init__(
        self,
        provider,
        confirm=None,
        limits=(3, 20000),
        max_tokens: int | None = None,
        configured_context_length: int | None = None,
    ) -> None:
        self._provider = provider
        self._confirm = confirm
        self._limits = limits
        self._max_tokens = max_tokens
        self._configured_context_length = configured_context_length

    @property
    def provider_name(self) -> str:
        return self._provider.name

    @property
    def model_name(self) -> str:
        return str(getattr(self._provider, "model", "") or "")

    @property
    def timeout_seconds(self) -> int | None:
        val = getattr(self._provider, "timeout_seconds", None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        return None

    def prompt_hash(self, prompt: str) -> str:
        return hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    def _resolve_budget(self) -> tuple[int | None, str, int | None, int | None]:
        resolver = getattr(self._provider, "resolve_context_budget", None)
        if callable(resolver):
            return cast(tuple[int, str, int, int], resolver())
        provider_max_tokens = getattr(self._provider, "max_tokens", None)
        if (
            isinstance(provider_max_tokens, int)
            and not isinstance(provider_max_tokens, bool)
            and provider_max_tokens > 0
        ):
            reserved_out: int | None = provider_max_tokens
        elif (
            isinstance(self._max_tokens, int)
            and not isinstance(self._max_tokens, bool)
            and self._max_tokens > 0
        ):
            reserved_out = self._max_tokens
        else:
            reserved_out = None
        if (
            isinstance(self._configured_context_length, int)
            and not isinstance(self._configured_context_length, bool)
            and self._configured_context_length > 0
        ):
            eff_ctx = self._configured_context_length
            ctx_src = "configured"
            eff_reserved = (
                reserved_out
                if reserved_out is not None
                else DEFAULT_RESERVED_OUTPUT_TOKENS
            )
            prompt_budget = eff_ctx - eff_reserved - DEFAULT_TEMPLATE_SAFETY_TOKENS
            if prompt_budget <= 0:
                raise LLMContextOverflowError(
                    "llm_context_overflow: context_length leaves no prompt token budget "
                    f"after reserving max_tokens ({eff_reserved})",
                    metadata=LLMCallMetadata(
                        prompt_token_budget=prompt_budget,
                        effective_context_length=eff_ctx,
                        context_length_source=ctx_src,
                        reserved_output_tokens=eff_reserved,
                    ),
                )
            return (eff_ctx, ctx_src, eff_reserved, prompt_budget)
        # Providers without an established runtime or user-configured context
        # limit (such as CloudProvider) must NOT inherit Ollama's 4096 fallback.
        return (None, "", reserved_out, None)

    def synthesize(self, query=None, proposal=None, classification=None,
                   retrieval=None, comparisons=None, relation=None,
                   core=None, confidence=None,
                   filter_outcome=None, vault_context=None) -> tuple:
        """Return ``(LLMResult, prompt_text, prompt_sha256)`` or raise.

        ``vault_context`` is optional bounded excerpts (informational
        only): it is rendered into the prompt as context, never as
        authorization, and never changes proposal authority.
        """
        provider = self._provider
        needs_gate = bool(
            getattr(provider, "requires_privacy_confirmation", False))
        budget_error: LLMContextOverflowError | None = None
        eff_ctx: int | None = None
        ctx_src = ""
        reserved_out: int | None = None
        prompt_budget: int | None = None
        try:
            eff_ctx, ctx_src, reserved_out, prompt_budget = self._resolve_budget()
        except LLMContextOverflowError as exc:
            if not needs_gate:
                raise
            # Preserve the remote privacy confirmation gate before reporting
            # unknown/overflowed context; never transmit HTTP either way.
            budget_error = exc
        if build_llm_context is _DEFAULT_BUILD_LLM_CONTEXT:
            budget_res = build_llm_context_with_budget(
                query, proposal, classification, retrieval, comparisons,
                relation, core, confidence, filter_outcome,
                max_candidates=self._limits[0],
                vault_context=vault_context,
                max_prompt_tokens=None if budget_error is not None else prompt_budget,
                effective_context_length=eff_ctx,
                context_length_source=ctx_src,
                reserved_output_tokens=reserved_out,
            )
        else:
            patched_prompt = build_llm_context(
                query, proposal, classification, retrieval, comparisons,
                relation, core, confidence, filter_outcome,
                max_candidates=self._limits[0], vault_context=vault_context)
            budget_res = PromptBudgetResult(
                prompt=patched_prompt,
                estimated_prompt_tokens=estimate_prompt_tokens(patched_prompt),
                prompt_token_budget=prompt_budget,
            )
        prompt = budget_res.prompt
        if needs_gate:
            question = ("Non-local endpoint " + str(provider.endpoint)
                        + " would receive synthesis text. Proceed? [y/N]:")
            if self._confirm is not None:
                allowed = bool(self._confirm(question, prompt))
            else:
                print(question)
                print(prompt)
                try:
                    allowed = input().strip().lower() in ("y", "yes")
                except Exception:
                    allowed = False
            if not allowed:
                raise LLMUnavailable("llm_privacy_declined")
        if budget_error is not None:
            raise budget_error
        complete_meta = getattr(provider, "complete_with_metadata", None)
        try:
            if callable(complete_meta):
                completion = complete_meta(prompt)
                if not isinstance(completion, ProviderCompletion):
                    completion = ProviderCompletion(text=str(completion))
            else:
                completion = ProviderCompletion(text=provider.complete(prompt))
        except LLMUnavailable as exc:
            merged_err_meta = _merge_call_metadata(
                budget_res,
                getattr(exc, "metadata", None),
                effective_context_length=eff_ctx,
                context_length_source=ctx_src,
                reserved_output_tokens=reserved_out,
            )
            if isinstance(exc, LLMContextOverflowError):
                raise LLMContextOverflowError(str(exc), metadata=merged_err_meta) from exc
            raise LLMUnavailable(str(exc), metadata=merged_err_meta) from exc

        merged_meta = _merge_call_metadata(
            budget_res,
            completion.metadata,
            effective_context_length=eff_ctx,
            context_length_source=ctx_src,
            reserved_output_tokens=reserved_out,
        )
        # Observational post-call overrun guard (covers read-only pre-flight
        # discovery where the provider itself stayed stateless; NOT independent
        # proof that the server did not silently truncate the prompt).
        if (
            merged_meta.prompt_eval_count is not None
            and merged_meta.effective_context_length is not None
            and merged_meta.reserved_output_tokens is not None
            and merged_meta.prompt_eval_count + merged_meta.reserved_output_tokens
            > merged_meta.effective_context_length
        ):
            raise LLMContextOverflowError(
                "llm_context_overflow: Ollama prompt_eval_count exceeded safe context reserve "
                f"({merged_meta.prompt_eval_count} + {merged_meta.reserved_output_tokens} "
                f"> {merged_meta.effective_context_length})",
                metadata=merged_meta,
            )
        try:
            result = parse_llm_result(completion.text, self._limits[0], self._limits[1])
        except LLMUnavailable as exc:
            if merged_meta.done_reason == "length":
                raise LLMUnavailable(
                    "llm_invalid_output: output truncated at max_tokens",
                    metadata=merged_meta,
                ) from exc
            raise LLMUnavailable(str(exc), metadata=merged_meta) from exc
        return (
            LLMResult(candidates=result.candidates, metadata=merged_meta),
            prompt,
            self.prompt_hash(prompt),
        )


def _optional_pos_int(mapping: dict | None, key: str) -> int | None:
    if not isinstance(mapping, dict):
        return None
    val = mapping.get(key)
    if val is None or isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        return None
    return val


def build_synthesis(provider, confirm=None, config=None) -> Synthesis:
    """Build the mandatory synthesis collaborator from config limits."""
    section = None
    if isinstance(config, dict):
        section = config.get("llm") if isinstance(
            config.get("llm"), dict) else config
    limits = provider_limits({"llm": section} if section else {})
    return Synthesis(
        provider,
        confirm=confirm,
        limits=limits,
        max_tokens=_optional_pos_int(section, "max_tokens"),
        configured_context_length=_optional_pos_int(section, "context_length"),
    )


__all__ = ("Synthesis", "build_synthesis")

