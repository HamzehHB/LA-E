from dataclasses import dataclass
import re

from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
    CleaningResult,
)


class NormalizationError(RuntimeError):
    """Typed error for Stage 2 Normalization execution and conformance failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "normalization_failed",
        stage: str = "ingestion",
        operation: str = "normalization",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "normalization_failed")
        self.stage = str(stage or "ingestion")
        self.operation = str(operation or "normalization")
        self.source_type = str(source_type or "")
        self.reader_id = str(reader_id or "")
        self.reader_class = str(reader_class or "")


@dataclass(frozen=True)
class NormalizationResult:
    """Immutable internal handoff from Stage 2 Normalization to Parsing."""

    cleaning: CleaningResult
    normalized_text: str
    normalized_char_count: int
    preservation_verified: bool


def _canonicalize_for_normalization(text: str) -> str:
    """Apply the exact authorized deterministic Normalizer transformation.

    Collapses consecutive ASCII spaces occurring inside a line after a
    non-whitespace character, while preserving leading indentation, line and
    paragraph boundaries, tabs, Markdown/wiki-links, hashtags, and Persian
    ZWNJ (\\u200c). Unicode NFC normalization belongs exclusively to Cleaning.
    """
    return "\n".join(re.sub(r"(?<=\S) {2,}", " ", line) for line in text.split("\n"))


def verify_normalization_preservation(
    cleaned_text: str, normalized_text: str
) -> bool:
    """Deterministic conformance verification for Stage 2 Normalization.

    Verifies that ``normalized_text`` matches the exact canonical output
    produced by applying the authorized intra-line ASCII-space collapsing
    transformation to ``cleaned_text``. Does not canonicalize
    ``normalized_text`` and does not claim semantic equivalence.
    """
    if not isinstance(cleaned_text, str) or not isinstance(normalized_text, str):
        return False
    return normalized_text == _canonicalize_for_normalization(cleaned_text)


class Normalizer:
    """
    Normalizes cleaned text via deterministic intra-line ASCII-space collapsing.

    Unicode NFC normalization belongs exclusively to Cleaning. Normalization
    preserves leading indentation, line and paragraph boundaries, tabs,
    Markdown/wiki-links, hashtags, and Persian ZWNJ (\\u200c).
    """

    def normalize(self, text: str) -> str:
        """
        Normalize cleaned text.

        Collapses runs of multiple ASCII spaces after a non-whitespace
        character into a single space within each line, preserving line
        structure, paragraph boundaries, leading indentation, tabs, and
        Persian ZWNJ (\\u200c).
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        return _canonicalize_for_normalization(text)
