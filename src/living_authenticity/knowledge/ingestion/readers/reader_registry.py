from pathlib import Path

from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

from .base_reader import BaseReader, ReaderSelectionError, ReaderSelectionResult
from .chat_input_reader import ChatInputReader
from .markdown_reader import MarkdownReader
from .txt_reader import TXTReader

INTERACTIVE_V1_SOURCE_TYPES: frozenset[str] = frozenset({"chat_input"})


class ReaderRegistry:
    """
    Returns the correct reader based on file extension or source type.

    One shared registry serves both internal read-only file ingestion
    (``.md`` / ``.txt``) and interactive V1 chat ingestion (strictly
    ``chat_input`` -> ``ChatInputReader`` when ``interactive_only=True``).
    """

    def __init__(self):
        self._readers: dict[str, BaseReader] = {
            ".txt": TXTReader(),
            ".md": MarkdownReader(),
            "chat_input": ChatInputReader(),
            "text": TXTReader(),
        }

    def register(self, identifier: str, reader: BaseReader) -> None:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("identifier must be a non-empty string")
        if not isinstance(reader, BaseReader):
            raise TypeError("reader must be an instance of BaseReader")
        self._readers[identifier.strip().lower()] = reader

    def select_reader(
        self,
        source_type: object,
        *,
        interactive_only: bool = False,
    ) -> ReaderSelectionResult:
        """Deterministically resolve a reader for ``source_type``.

        When ``interactive_only=True``, enforces the Version 1 chat-only
        policy: exact normalized lookup against ``INTERACTIVE_V1_SOURCE_TYPES``
        with no extension probing and no silent fallback.
        """
        if not isinstance(source_type, str):
            raise ReaderSelectionError(
                "source_type must be a non-empty string",
                error_code="missing_source_type",
                source_type="",
            )

        normalized_raw = source_type.strip()
        if not normalized_raw:
            raise ReaderSelectionError(
                "source_type is missing or empty",
                error_code="missing_source_type",
                source_type="",
            )

        safe_label = sanitize_diagnostic_text(normalized_raw, max_length=64)

        if interactive_only:
            lowered = normalized_raw.lower()
            if lowered not in INTERACTIVE_V1_SOURCE_TYPES:
                raise ReaderSelectionError(
                    f"Unsupported interactive source_type '{safe_label}': only 'chat_input' is supported in V1",
                    error_code="unsupported_reader_source_type",
                    source_type=safe_label,
                )
            reader = self._readers.get(lowered)
            if reader is None:
                raise ReaderSelectionError(
                    f"No reader registered for '{safe_label}'",
                    error_code="reader_not_registered",
                    source_type=safe_label,
                )
            if not isinstance(reader, BaseReader) or not callable(getattr(reader, "read_text", None)):
                raise ReaderSelectionError(
                    f"Invalid reader registered for '{safe_label}'",
                    error_code="reader_selection_failed",
                    source_type=safe_label,
                )
            supported = getattr(reader, "supported_source_types", None)
            if not isinstance(supported, (tuple, list, set, frozenset)):
                raise ReaderSelectionError(
                    f"Registered reader '{type(reader).__name__}' does not declare support for interactive source_type '{safe_label}'",
                    error_code="reader_selection_failed",
                    source_type=safe_label,
                )
            declared_types = {
                s.strip().lower()
                for s in supported
                if isinstance(s, str) and s.strip()
            }
            if lowered not in declared_types:
                raise ReaderSelectionError(
                    f"Registered reader '{type(reader).__name__}' does not declare support for interactive source_type '{safe_label}'",
                    error_code="reader_selection_failed",
                    source_type=safe_label,
                )
            raw_reader_id = getattr(reader, "reader_id", None)
            if not isinstance(raw_reader_id, str) or not raw_reader_id.strip():
                raise ReaderSelectionError(
                    f"Registered reader '{type(reader).__name__}' is missing a valid stable reader_id",
                    error_code="reader_selection_failed",
                    source_type=safe_label,
                )
            resolved_id = raw_reader_id.strip()
            return ReaderSelectionResult(
                source_type=lowered,
                reader_id=resolved_id,
                reader_class=type(reader).__name__,
                reader=reader,
            )

        extension = Path(normalized_raw).suffix.lower()
        matched_key = ""
        reader: BaseReader | None = None
        if extension and extension in self._readers:
            matched_key = extension
            reader = self._readers[extension]
        else:
            lowered = normalized_raw.lower()
            if lowered in self._readers:
                matched_key = lowered
                reader = self._readers[lowered]
            elif f".{lowered}" in self._readers:
                matched_key = f".{lowered}"
                reader = self._readers[matched_key]

        if reader is None:
            err_key = extension if extension else normalized_raw
            safe_err_key = sanitize_diagnostic_text(err_key, max_length=64)
            raise ReaderSelectionError(
                f"No reader registered for '{safe_err_key}'",
                error_code="reader_not_registered",
                source_type=safe_err_key,
            )

        if not isinstance(reader, BaseReader):
            raise ReaderSelectionError(
                f"Invalid reader registered for '{safe_label}'",
                error_code="reader_selection_failed",
                source_type=safe_label,
            )

        resolved_id = (getattr(reader, "reader_id", "") or type(reader).__name__).strip()
        return ReaderSelectionResult(
            source_type=matched_key,
            reader_id=resolved_id,
            reader_class=type(reader).__name__,
            reader=reader,
        )

    def get(self, file_path_or_identifier: str) -> BaseReader:
        if not isinstance(file_path_or_identifier, str):
            raise TypeError("file_path_or_identifier must be a string")
        return self.select_reader(file_path_or_identifier, interactive_only=False).reader

    @property
    def supported_formats(self) -> tuple[str, ...]:
        return tuple(sorted(self._readers.keys()))