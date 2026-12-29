"""Provider-independent AI synthesis capability contract.

The capability is invoked by the integration driver between the
Knowledge Filter and human review: it receives the real structured
pipeline results and produces candidate outputs for review. It never
decides, approves, executes, authorizes a destination, or changes
governance.

``LLM output != authorization`` — suggested actions, confidence, and
reasoning from any provider are analysis material only.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class LLMCallMetadata:
    """Immutable per-call safe telemetry and budget metadata.

    Contains only numeric counts, short fixed enum strings, and section
    names — never raw prompt text, model response text, or secrets.
    """

    prompt_eval_count: int | None = None
    eval_count: int | None = None
    done_reason: str = ""
    estimated_prompt_tokens: int | None = None
    prompt_token_budget: int | None = None
    effective_context_length: int | None = None
    context_length_source: str = ""
    reserved_output_tokens: int | None = None
    compacted_sections: tuple[str, ...] = ()
    dropped_sections: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderCompletion:
    """Immutable provider response paired with per-call metadata."""

    text: str
    metadata: LLMCallMetadata = LLMCallMetadata()


class LLMUnavailable(RuntimeError):
    """The provider could not produce a usable completion.

    Callers must treat this as a safe failure: the mandatory synthesis
    capability produces no candidates for the affected unit, nothing is
    displayed for human review, no approval is requested, and nothing
    executes. The unit stops with an explicit audited safe-failure reason
    (``llm_unavailable``, ``llm_timeout``, ``llm_invalid_output``,
    ``llm_context_overflow``).
    A disabled or unavailable provider never turns the mandatory
    synthesis step into an invisible bypass.
    """

    def __init__(self, *args, metadata: LLMCallMetadata | None = None) -> None:
        super().__init__(*args)
        self.metadata = metadata


class LLMContextOverflowError(LLMUnavailable):
    """Complete source or prompt exceeded the safe context token budget."""


class LLMProvider(ABC):
    """One replaceable implementation behind the AI synthesis capability."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable provider identifier recorded on synthesis results."""
        raise NotImplementedError

    @property
    @abstractmethod
    def model(self) -> str:
        """Configured model name (never a filesystem path)."""
        raise NotImplementedError

    @property
    @abstractmethod
    def endpoint(self) -> str:
        """Configured endpoint this provider would transmit to."""
        raise NotImplementedError

    @property
    def is_local(self) -> bool:
        """Locality is resolved from the endpoint host, never the name."""
        from .locality import is_local_endpoint

        return is_local_endpoint(self.endpoint)

    @property
    def requires_privacy_confirmation(self) -> bool:
        """True when data would leave the machine (endpoint-based)."""
        return not self.is_local

    @abstractmethod
    def complete(self, prompt: str) -> str:
        """Return raw model text for ``prompt`` or raise LLMUnavailable."""
        raise NotImplementedError

    def complete_with_metadata(self, prompt: str) -> ProviderCompletion:
        """Return raw model text paired with immutable per-call metadata."""
        return ProviderCompletion(text=self.complete(prompt))

    def complete_text(self, prompt: str) -> str:
        """Return plain-text output for ``prompt`` without synthesis JSON schema constraints."""
        return self.complete(prompt)
