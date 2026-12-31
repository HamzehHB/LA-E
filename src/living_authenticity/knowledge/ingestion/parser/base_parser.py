from abc import ABC, abstractmethod
from dataclasses import dataclass

from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
    ReadingResult,
)

from .parsed_note import ParsedNote


class ParsingError(RuntimeError):
    """Typed error for Stage 2 Parsing execution and contract failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "parsing_failed",
        stage: str = "ingestion",
        operation: str = "parsing",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "parsing_failed")
        self.stage = str(stage or "ingestion")
        self.operation = str(operation or "parsing")
        self.source_type = str(source_type or "")
        self.reader_id = str(reader_id or "")
        self.reader_class = str(reader_class or "")


@dataclass(frozen=True)
class ParsingResult:
    """Immutable handoff container from Stage 2 Parsing to Chunking.

    The wrapper dataclass is frozen; contained ``ParsedNote`` and its
    collections remain mutable (no defensive copying or deep-freezing).
    """

    reading: ReadingResult
    parsed: ParsedNote
    headings_count: int
    relations_count: int
    tags_count: int
    has_frontmatter: bool
    structural_issues_count: int


class BaseParser(ABC):

    @abstractmethod
    def parse(self, text: str) -> ParsedNote:
        """
        Parse raw text into a structured ParsedNote.
        """
