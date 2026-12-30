from abc import ABC, abstractmethod
from dataclasses import dataclass


class ReaderError(Exception):
    """Base typed exception for Stage 2 reader selection and execution failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "reader_error",
        stage: str = "ingestion",
        operation: str = "reader_selection",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "reader_error")
        self.stage = str(stage or "ingestion")
        self.operation = str(operation or "reader_selection")
        self.source_type = str(source_type or "")
        self.reader_id = str(reader_id or "")
        self.reader_class = str(reader_class or "")


class ReaderSelectionError(ReaderError, ValueError):
    """Raised when a source type cannot be deterministically resolved to a valid reader.

    Subclasses ``ValueError`` to preserve compatibility with existing callers
    and tests expecting ``ValueError`` on unknown/unregistered formats.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "reader_selection_failed",
        source_type: str = "",
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            stage="ingestion",
            operation="reader_selection",
            source_type=source_type,
            reader_id="",
            reader_class="",
        )


class ReaderExecutionError(ReaderError, RuntimeError):
    """Raised when a selected reader cannot execute reading or returns invalid output."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "reader_execution_failed",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            stage="ingestion",
            operation="reading",
            source_type=source_type,
            reader_id=reader_id,
            reader_class=reader_class,
        )


class BaseReader(ABC):
    """Base class for all knowledge readers."""

    reader_id: str = ""
    supported_source_types: tuple[str, ...] = ()

    @abstractmethod
    def read(self, file_path: str) -> str:
        """Read a file and return its raw text."""
        pass

    def read_text(self, text: str) -> str:
        """Read direct in-memory text without filesystem access.

        Strips only a leading UTF-8 BOM (``\\ufeff``) and preserves all
        remaining content verbatim.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if text.startswith("\ufeff"):
            return text[1:]
        return text


@dataclass(frozen=True)
class ReaderSelectionResult:
    """Immutable deterministic result of Stage 2 Reader Selection."""

    source_type: str
    reader_id: str
    reader_class: str
    reader: BaseReader


@dataclass(frozen=True)
class ReadingResult:
    """Immutable deterministic result of Stage 2 Reading (content acquisition only)."""

    raw_text: str
    source: str
    source_type: str
    reader_id: str
    reader_class: str
    char_count: int
    bom_stripped: bool | None = None
    input_id: str = ""
    input_hash: str = ""