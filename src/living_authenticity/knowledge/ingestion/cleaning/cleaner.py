from dataclasses import dataclass
import unicodedata

from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
    ReadingResult,
)


class CleaningError(RuntimeError):
    """Typed error for Stage 2 Cleaning execution and preservation failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "cleaning_failed",
        stage: str = "ingestion",
        operation: str = "cleaning",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "cleaning_failed")
        self.stage = str(stage or "ingestion")
        self.operation = str(operation or "cleaning")
        self.source_type = str(source_type or "")
        self.reader_id = str(reader_id or "")
        self.reader_class = str(reader_class or "")


@dataclass(frozen=True)
class CleaningResult:
    """Immutable internal handoff from Stage 2 Cleaning to Normalization."""

    reading: ReadingResult
    cleaned_text: str
    cleaned_char_count: int
    preservation_verified: bool


def _canonicalize_for_cleaning(text: str) -> str:
    """Apply the exact four authorized deterministic Cleaner transformations."""
    canonical = unicodedata.normalize("NFC", text)
    canonical = canonical.replace("\r\n", "\n").replace("\r", "\n")
    canonical = "\n".join(line.rstrip() for line in canonical.split("\n"))
    while "\n\n\n" in canonical:
        canonical = canonical.replace("\n\n\n", "\n\n")
    return canonical


def verify_cleaning_preservation(raw_text: str, cleaned_text: str) -> bool:
    """Deterministic Content & Structural Preservation Verification.

    Verifies that ``cleaned_text`` matches the exact canonical representation
    produced by applying the four authorized deterministic Cleaner
    transformations (Unicode NFC, CRLF/CR->LF, per-line trailing whitespace
    removal, and collapsing runs of 3+ newlines to 2) to ``raw_text``. Does not
    canonicalize ``cleaned_text`` and does not claim semantic equivalence.
    """
    if not isinstance(raw_text, str) or not isinstance(cleaned_text, str):
        return False
    return cleaned_text == _canonicalize_for_cleaning(raw_text)


class Cleaner:
    """
    Cleans raw text before normalization, parsing, chunking, and extraction.

    Cleaning normalizes representation without altering substantive meaning:
    - Unicode NFC normalization
    - Line ending normalization (CRLF/CR -> LF)
    - Trailing whitespace removal per line
    - Collapse of excessive blank lines (3+ -> 2)
    """

    def clean(self, text: str) -> str:
        """
        Clean raw text.

        Normalizes Unicode, line endings, and whitespace while
        preserving all meaningful content and structure.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")

        # Unicode NFC normalization
        text = unicodedata.normalize("NFC", text)

        # Normalize line endings to LF
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        # Remove trailing whitespace per line
        lines = [line.rstrip() for line in text.split("\n")]
        text = "\n".join(lines)

        # Collapse 3+ consecutive blank lines to 2
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")

        return text