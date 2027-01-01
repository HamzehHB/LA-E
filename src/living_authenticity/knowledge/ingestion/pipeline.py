from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import inspect
from pathlib import Path
import threading
from typing import Any, NoReturn

from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
    DEFAULT_MAX_CHUNK_CHARS,
    Chunk,
    ChunkingAuditSummary,
    ChunkingError,
    ChunkingResult,
    build_chunking_audit_summary,
    make_chunk_record,
    verify_chunking_preservation,
)
from src.living_authenticity.knowledge.ingestion.chunking.chunker_registry import (
    ChunkerRegistry,
)
from src.living_authenticity.knowledge.analysis.classification.base_classifier import (
    KnowledgeUnitClassifier,
)
from src.living_authenticity.knowledge.analysis.classification.result import (
    ClassificationResult,
)
from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
    Cleaner,
    CleaningError,
    CleaningResult,
    verify_cleaning_preservation,
)
from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
    NormalizationError,
    NormalizationResult,
    Normalizer,
    verify_normalization_preservation,
)
from src.living_authenticity.knowledge.ingestion.extraction.extractor_registry import (
    ExtractorRegistry,
)
from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
    KnowledgeUnit,
)
from src.living_authenticity.knowledge.ingestion.metadata.extractor import (
    MetadataAuditSummary,
    MetadataExtractionError,
    MetadataExtractor,
    MetadataResult,
    NoteMetadata,
    build_metadata_audit_summary,
    complete_metadata,
    sanitize_metadata_summary,
)
from src.living_authenticity.knowledge.ingestion.parser.base_parser import (
    BaseParser,
    ParsingError,
    ParsingResult,
)
from src.living_authenticity.knowledge.ingestion.parser.parsed_note import ParsedNote
from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
    BaseReader,
    ReaderExecutionError,
    ReaderSelectionError,
    ReaderSelectionResult,
    ReadingResult,
)
from src.living_authenticity.knowledge.ingestion.readers.reader_registry import ReaderRegistry


@dataclass
class IngestionResult:
    """Analysis-only output of one file or text source. No authoritative write."""

    file_path: str
    raw_text: str
    cleaned_text: str
    normalized_text: str | None
    chunks: list[str]
    knowledge_units: list[KnowledgeUnit]
    parsed: ParsedNote | None
    metadata: dict
    classifications: list[ClassificationResult] = field(default_factory=list)
    note_metadata: NoteMetadata | None = None
    chunk_records: list[Chunk] = field(default_factory=list)


class IngestionPipeline:
    """Pipeline: Reader Selection -> Reading -> Cleaning -> Normalization -> Parsing -> Metadata Extraction -> Chunking -> Knowledge Unit Extraction & Provenance Recording.

    Reader Selection
        ↓
    Reading
        ↓
    Cleaning
        ↓
    Normalization (optional)
        ↓
    Parsing (optional)
        ↓
    Metadata Extraction
        ↓
    Chunking
        ↓
    Knowledge Unit Extraction & Provenance Recording

    The contractual runtime order places parsing and chunking over the
    cleaned and normalized representation so that chunking operates on parsed
    structure and extraction consumes that parsed structure to preserve semantic
    boundaries. Classification is NOT part
    of ingestion ordering in the integrated runtime: ``EvidenceFirstPipeline``
    constructs this pipeline with ``classifier=None`` and classifies each unit
    only after retrieval, comparison, relation analysis, and Core analysis.
    The optional ``classifier`` hook exists only for backward compatibility
    with pre-integration tests and must not be used to gate retrieval.

    This pipeline is strictly analysis-only: it never writes to staging,
    never mutates the vault, and never executes authoritative changes.
    """

    def __init__(
        self,
        reader_registry: ReaderRegistry,
        chunker_registry: ChunkerRegistry,
        extractor_registry: ExtractorRegistry,
        cleaner: Cleaner,
        metadata_extractor: MetadataExtractor,
        parser: BaseParser | None = None,
        normalizer: Normalizer | None = None,
        classifier: KnowledgeUnitClassifier | None = None,
        stage_observer: Callable | None = None,
        phased: bool = False,
        max_chunk_chars: int | None = None,
    ):
        self.reader_registry = reader_registry
        self.chunker_registry = chunker_registry
        self.extractor_registry = extractor_registry
        self.cleaner = cleaner
        self.metadata_extractor = metadata_extractor
        self.parser = parser
        self.normalizer = normalizer
        self.classifier = classifier
        self.stage_observer = stage_observer
        self.phased = phased
        if max_chunk_chars is None:
            try:
                from Config.settings import get_max_chunk_chars
                self.max_chunk_chars = get_max_chunk_chars(default=DEFAULT_MAX_CHUNK_CHARS)
            except Exception:
                self.max_chunk_chars = DEFAULT_MAX_CHUNK_CHARS
        elif type(max_chunk_chars) is int and max_chunk_chars > 0:
            self.max_chunk_chars = max_chunk_chars
        else:
            raise ValueError("max_chunk_chars must be a positive integer")
        self._local = threading.local()
        self._last_observer_errors: list[dict] = []
        self._lock = threading.Lock()

    @property
    def observer_errors(self) -> list[dict]:
        local_errs = getattr(self._local, "observer_errors", None)
        if local_errs is not None:
            return local_errs
        with self._lock:
            return list(self._last_observer_errors)

    @observer_errors.setter
    def observer_errors(self, value: list[dict]) -> None:
        self._local.observer_errors = value
        with self._lock:
            self._last_observer_errors = list(value)

    def _emit(
        self,
        observer: Callable | None,
        kind: str,
        message: str,
        operation: str = "",
        extra: dict | None = None,
        run_id: str = "",
        errors_collector: list[dict] | None = None,
        phase: str = "completed",
    ) -> bool:
        obs = observer if observer is not None else self.stage_observer
        if obs is None:
            return False
        from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

        payload = {
            "kind": kind,
            "stage": "ingestion",
            "operation": operation,
            "phase": phase,
            "message": sanitize_diagnostic_text(message),
        }
        if run_id:
            payload["run_id"] = run_id
        if extra:
            for k, v in extra.items():
                if k not in payload:
                    payload[k] = (
                        sanitize_diagnostic_text(v) if isinstance(v, str) else v
                    )
        try:
            obs(payload)
            return True
        except Exception as exc:
            err = {
                "operation": operation,
                "kind": kind,
                "phase": phase,
                "run_id": run_id,
                "error": sanitize_diagnostic_text(str(exc)) or type(exc).__name__,
            }
            if errors_collector is not None:
                errors_collector.append(err)
            else:
                self.observer_errors.append(err)
            return False

    def _execute_reading(
        self,
        selection: ReaderSelectionResult,
        *,
        source: str,
        text: str | None = None,
        file_path: str | None = None,
        interactive_only: bool = False,
        observer: Callable | None = None,
        is_phased: bool = False,
        prov_run_id: str = "",
        base_prov_extra: dict[str, Any] | None = None,
        run_errors: list[dict] | None = None,
    ) -> ReadingResult:
        """Execute Stage 2 Reading (content acquisition only) fail-closed.

        Privacy: never interpolates arbitrary ``str(exc)`` from reader exceptions
        and never emits local filesystem paths or raw input text in telemetry.
        """
        reader = selection.reader
        reader_name = selection.reader_class
        reader_id = selection.reader_id
        source_type = selection.source_type
        prov_extra = dict(base_prov_extra or {})
        is_text_mode = text is not None
        prov_input_id = str(prov_extra.get("input_id", "") or "")
        prov_input_hash = str(prov_extra.get("input_hash", "") or "")

        if is_phased:
            self._emit(
                observer,
                "status",
                "Reading text input" if is_text_mode else "Reading file input",
                operation="reading",
                phase="started",
                extra={
                    "reader": reader_name,
                    "reader_id": reader_id,
                    "source_type": source_type,
                    **prov_extra,
                },
                run_id=prov_run_id,
                errors_collector=run_errors,
            )

        def _fail_reading(message: str) -> NoReturn:
            exec_err = ReaderExecutionError(
                message,
                error_code="reader_execution_failed",
                source_type=source_type,
                reader_id=reader_id,
                reader_class=reader_name,
            )
            if is_phased:
                self._emit(
                    observer,
                    "status",
                    f"Reading failed: {exec_err}",
                    operation="reading",
                    phase="failed",
                    extra={
                        "error": str(exec_err),
                        "error_code": exec_err.error_code,
                        "reader": reader_name,
                        "reader_id": reader_id,
                        "source_type": source_type,
                        **prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise exec_err

        # Pipeline-detected pre-invocation contract check
        if is_text_mode:
            read_fn = getattr(reader, "read_text", None)
            if not callable(read_fn):
                _fail_reading(
                    f"Selected reader '{reader_name}' does not implement callable read_text()"
                )
        else:
            read_fn = getattr(reader, "read", None)
            if not callable(read_fn):
                _fail_reading(
                    f"Selected reader '{reader_name}' does not implement callable read()"
                )

        # Strict exception boundary around the actual Reader invocation:
        # every Reader-originated exception (including ReaderExecutionError) is
        # reduced to its class name only and re-raised OUTSIDE the except block
        # so neither __cause__ nor __context__ retains the original exception.
        raw_text: Any = None
        reader_exc_type_name: str | None = None
        try:
            if is_text_mode:
                raw_text = read_fn(text)
            else:
                raw_text = read_fn(file_path)
        except Exception as exc:
            reader_exc_type_name = type(exc).__name__

        if reader_exc_type_name is not None:
            _fail_reading(
                f"Reader '{reader_name}' failed during reading ({reader_exc_type_name})"
            )

        # Pipeline-detected post-invocation output contract checks
        if not isinstance(raw_text, str):
            _fail_reading(
                f"Selected reader '{reader_name}' returned non-string output ({type(raw_text).__name__})"
            )

        if interactive_only and not raw_text.strip():
            _fail_reading(
                f"Selected reader '{reader_name}' produced empty content"
            )

        bom_stripped: bool | None = (
            (text.startswith("\ufeff") and not raw_text.startswith("\ufeff"))
            if is_text_mode and text is not None
            else None
        )
        reading_result = ReadingResult(
            raw_text=raw_text,
            source=source,
            source_type=source_type,
            reader_id=reader_id,
            reader_class=reader_name,
            char_count=len(raw_text),
            bom_stripped=bom_stripped,
            input_id=prov_input_id,
            input_hash=prov_input_hash,
        )
        completed_msg = (
            f"Reading completed: {reading_result.char_count} characters received"
            if is_text_mode
            else f"Reading completed: {reading_result.char_count} characters read"
        )
        self._emit(
            observer,
            "status",
            completed_msg,
            operation="reading",
            phase="completed",
            extra={
                "raw_length": reading_result.char_count,
                "reader": reader_name,
                "reader_id": reader_id,
                "source_type": source_type,
                **prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )
        return reading_result

    def _execute_cleaning(
        self,
        reading: ReadingResult,
        *,
        interactive_only: bool = False,
        observer: Callable | None = None,
        is_phased: bool = False,
        prov_run_id: str = "",
        base_prov_extra: dict[str, Any] | None = None,
        run_errors: list[dict] | None = None,
    ) -> CleaningResult:
        """Execute Stage 2 Cleaning with deterministic content & structural preservation.

        Privacy: never interpolates arbitrary ``str(exc)`` from cleaner exceptions,
        raises fresh sanitized ``CleaningError`` outside the ``except`` block so
        neither ``__cause__`` nor ``__context__`` retains the original exception,
        and never emits local filesystem paths or raw input text in telemetry.
        """
        raw_text = reading.raw_text
        reader_name = reading.reader_class
        reader_id = reading.reader_id
        source_type = reading.source_type
        prov_extra: dict[str, Any] = dict(base_prov_extra or {})
        if reading.input_id and "input_id" not in prov_extra:
            prov_extra["input_id"] = reading.input_id
        if reading.input_hash and "input_hash" not in prov_extra:
            prov_extra["input_hash"] = reading.input_hash

        if is_phased:
            self._emit(
                observer,
                "status",
                "Cleaning raw text",
                operation="cleaning",
                phase="started",
                extra={
                    "reader": reader_name,
                    "reader_id": reader_id,
                    "source_type": source_type,
                    **prov_extra,
                },
                run_id=prov_run_id,
                errors_collector=run_errors,
            )

        def _fail_cleaning(message: str, *, error_code: str = "cleaning_failed") -> NoReturn:
            clean_err = CleaningError(
                message,
                error_code=error_code,
                source_type=source_type,
                reader_id=reader_id,
                reader_class=reader_name,
            )
            if is_phased:
                self._emit(
                    observer,
                    "status",
                    f"Cleaning failed: {clean_err}",
                    operation="cleaning",
                    phase="failed",
                    extra={
                        "error": str(clean_err),
                        "error_code": clean_err.error_code,
                        "reader": reader_name,
                        "reader_id": reader_id,
                        "source_type": source_type,
                        **prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise clean_err

        cleaner_name = type(self.cleaner).__name__
        clean_fn = getattr(self.cleaner, "clean", None)
        if not callable(clean_fn):
            _fail_cleaning(
                f"Configured cleaner '{cleaner_name}' does not implement callable clean()",
                error_code="cleaning_failed",
            )

        # Strict exception boundary around the actual Cleaner invocation:
        # every Cleaner-originated exception (including forged CleaningError)
        # is reduced to its class name only and raised OUTSIDE the except block
        # so neither __cause__ nor __context__ retains the original exception.
        cleaned_text: Any = None
        cleaner_exc_type_name: str | None = None
        try:
            cleaned_text = clean_fn(raw_text)
        except Exception as exc:
            cleaner_exc_type_name = type(exc).__name__

        if cleaner_exc_type_name is not None:
            _fail_cleaning(
                f"Cleaner '{cleaner_name}' failed during cleaning ({cleaner_exc_type_name})",
                error_code="cleaning_failed",
            )

        if not isinstance(cleaned_text, str):
            _fail_cleaning(
                f"Configured cleaner '{cleaner_name}' returned non-string output ({type(cleaned_text).__name__})",
                error_code="cleaning_failed",
            )

        if interactive_only and not cleaned_text.strip():
            _fail_cleaning(
                f"Configured cleaner '{cleaner_name}' produced empty content",
                error_code="cleaning_content_loss",
            )

        if not verify_cleaning_preservation(raw_text, cleaned_text):
            _fail_cleaning(
                f"Configured cleaner '{cleaner_name}' violated deterministic content and structural preservation",
                error_code="cleaning_content_loss",
            )

        cleaning_result = CleaningResult(
            reading=reading,
            cleaned_text=cleaned_text,
            cleaned_char_count=len(cleaned_text),
            preservation_verified=True,
        )
        self._emit(
            observer,
            "status",
            f"Cleaning completed: line endings and whitespace normalized ({cleaning_result.cleaned_char_count} characters)",
            operation="cleaning",
            phase="completed",
            extra={
                "cleaned_length": cleaning_result.cleaned_char_count,
                "reader": reader_name,
                "reader_id": reader_id,
                "source_type": source_type,
                **prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )
        return cleaning_result

    def _execute_normalization(
        self,
        cleaning: CleaningResult,
        *,
        interactive_only: bool,
        observer: Callable | None,
        is_phased: bool,
        prov_run_id: str,
        base_prov_extra: dict[str, Any] | None = None,
        run_errors: list[dict] | None = None,
    ) -> NormalizationResult:
        """Execute Stage 2 Normalization with directional conformance verification.

        Privacy: never interpolates arbitrary ``str(exc)`` from normalizer exceptions,
        raises fresh sanitized ``NormalizationError`` outside the ``except`` block so
        neither ``__cause__`` nor ``__context__`` retains the original exception,
        and never emits local filesystem paths or raw input text in telemetry.
        """
        cleaned_text = cleaning.cleaned_text
        reading = cleaning.reading
        reader_name = reading.reader_class
        reader_id = reading.reader_id
        source_type = reading.source_type
        prov_extra: dict[str, Any] = dict(base_prov_extra or {})
        if reading.input_id and "input_id" not in prov_extra:
            prov_extra["input_id"] = reading.input_id
        if reading.input_hash and "input_hash" not in prov_extra:
            prov_extra["input_hash"] = reading.input_hash

        if is_phased:
            self._emit(
                observer,
                "status",
                "Normalizing cleaned text",
                operation="normalization",
                phase="started",
                extra={
                    "reader": reader_name,
                    "reader_id": reader_id,
                    "source_type": source_type,
                    **prov_extra,
                },
                run_id=prov_run_id,
                errors_collector=run_errors,
            )

        def _fail_normalization(
            message: str, *, error_code: str = "normalization_failed"
        ) -> NoReturn:
            norm_err = NormalizationError(
                message,
                error_code=error_code,
                source_type=source_type,
                reader_id=reader_id,
                reader_class=reader_name,
            )
            if is_phased:
                self._emit(
                    observer,
                    "status",
                    f"Normalization failed: {norm_err}",
                    operation="normalization",
                    phase="failed",
                    extra={
                        "error": str(norm_err),
                        "error_code": norm_err.error_code,
                        "reader": reader_name,
                        "reader_id": reader_id,
                        "source_type": source_type,
                        **prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise norm_err

        normalizer_name = type(self.normalizer).__name__
        normalize_fn: Any = None
        attr_exc_type_name: str | None = None
        try:
            normalize_fn = getattr(self.normalizer, "normalize", None)
        except Exception as exc:
            attr_exc_type_name = type(exc).__name__

        if attr_exc_type_name is not None:
            _fail_normalization(
                f"Normalizer '{normalizer_name}' failed during normalization ({attr_exc_type_name})",
                error_code="normalization_failed",
            )

        if not callable(normalize_fn):
            _fail_normalization(
                f"Configured normalizer '{normalizer_name}' does not implement callable normalize()",
                error_code="normalization_failed",
            )

        # Strict exception boundary around the actual Normalizer invocation:
        # every Normalizer-originated exception (including forged NormalizationError)
        # is reduced to its class name only and raised OUTSIDE the except block
        # so neither __cause__ nor __context__ retains the original exception.
        normalized_text: Any = None
        normalizer_exc_type_name: str | None = None
        try:
            normalized_text = normalize_fn(cleaned_text)
        except Exception as exc:
            normalizer_exc_type_name = type(exc).__name__

        if normalizer_exc_type_name is not None:
            _fail_normalization(
                f"Normalizer '{normalizer_name}' failed during normalization ({normalizer_exc_type_name})",
                error_code="normalization_failed",
            )

        if not isinstance(normalized_text, str):
            _fail_normalization(
                f"Configured normalizer '{normalizer_name}' returned non-string output ({type(normalized_text).__name__})",
                error_code="normalization_failed",
            )

        if interactive_only and not normalized_text.strip():
            _fail_normalization(
                f"Configured normalizer '{normalizer_name}' produced empty content",
                error_code="normalization_content_loss",
            )

        if not verify_normalization_preservation(cleaned_text, normalized_text):
            _fail_normalization(
                f"Configured normalizer '{normalizer_name}' violated deterministic normalization conformance",
                error_code="normalization_content_loss",
            )

        normalization_result = NormalizationResult(
            cleaning=cleaning,
            normalized_text=normalized_text,
            normalized_char_count=len(normalized_text),
            preservation_verified=True,
        )
        self._emit(
            observer,
            "status",
            f"Normalization completed: intra-line spaces refined ({normalization_result.normalized_char_count} characters)",
            operation="normalization",
            phase="completed",
            extra={
                "normalized_length": normalization_result.normalized_char_count,
                "reader": reader_name,
                "reader_id": reader_id,
                "source_type": source_type,
                **prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )
        return normalization_result

    def _execute_parsing(
        self,
        reading: ReadingResult,
        text_for_analysis: str,
        *,
        observer: Callable | None,
        is_phased: bool,
        prov_run_id: str,
        base_prov_extra: dict[str, Any] | None = None,
        run_errors: list[dict] | None = None,
    ) -> ParsingResult:
        """Execute Stage 2 Parsing with strict exception isolation and output validation.

        Privacy: never interpolates arbitrary ``str(exc)`` from parser exceptions,
        raises fresh sanitized ``ParsingError`` outside the ``except`` block so
        neither ``__cause__`` nor ``__context__`` retains the original exception,
        uses authentic upstream provenance only, and never emits local filesystem
        paths or raw input text in telemetry.
        """
        reader_name = reading.reader_class
        reader_id = reading.reader_id
        source_type = reading.source_type
        prov_extra: dict[str, Any] = dict(base_prov_extra or {})
        if reading.input_id and "input_id" not in prov_extra:
            prov_extra["input_id"] = reading.input_id
        if reading.input_hash and "input_hash" not in prov_extra:
            prov_extra["input_hash"] = reading.input_hash

        if is_phased:
            self._emit(
                observer,
                "status",
                "Parsing structural note components",
                operation="parsing",
                phase="started",
                extra={
                    "reader": reader_name,
                    "reader_id": reader_id,
                    "source_type": source_type,
                    **prov_extra,
                },
                run_id=prov_run_id,
                errors_collector=run_errors,
            )

        def _fail_parsing(
            message: str, *, error_code: str = "parsing_failed"
        ) -> NoReturn:
            parse_err = ParsingError(
                message,
                error_code=error_code,
                source_type=source_type,
                reader_id=reader_id,
                reader_class=reader_name,
            )
            if is_phased:
                self._emit(
                    observer,
                    "status",
                    f"Parsing failed: {parse_err}",
                    operation="parsing",
                    phase="failed",
                    extra={
                        "error": str(parse_err),
                        "error_code": parse_err.error_code,
                        "reader": reader_name,
                        "reader_id": reader_id,
                        "source_type": source_type,
                        **prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise parse_err

        parser_name = type(self.parser).__name__
        parse_fn: Any = None
        attr_exc_type_name: str | None = None
        try:
            parse_fn = getattr(self.parser, "parse", None)
        except Exception as exc:
            attr_exc_type_name = type(exc).__name__

        if attr_exc_type_name is not None:
            _fail_parsing(
                f"Parser '{parser_name}' failed during parsing ({attr_exc_type_name})",
                error_code="parsing_failed",
            )

        if not callable(parse_fn):
            _fail_parsing(
                f"Configured parser '{parser_name}' does not implement callable parse()",
                error_code="parsing_failed",
            )

        # Strict exception boundary around parser invocation:
        # every parser-originated exception (including forged ParsingError)
        # is reduced to its class name only and raised OUTSIDE the except block
        # so neither __cause__ nor __context__ retains the original exception.
        parsed: Any = None
        parser_exc_type_name: str | None = None
        try:
            parsed = parse_fn(text_for_analysis)
        except Exception as exc:
            parser_exc_type_name = type(exc).__name__

        if parser_exc_type_name is not None:
            _fail_parsing(
                f"Parser '{parser_name}' failed during parsing ({parser_exc_type_name})",
                error_code="parsing_failed",
            )

        if not isinstance(parsed, ParsedNote):
            _fail_parsing(
                f"Configured parser '{parser_name}' returned non-ParsedNote output ({type(parsed).__name__})",
                error_code="parsing_invalid_output",
            )

        # Validate runtime types and minimal structural contract of every
        # ParsedNote field used for Parsing telemetry and downstream handoff.
        # Exact built-in type checks prevent subclass __len__/__bool__/__iter__
        # hooks from raising or masking invalid structures, and any exception
        # during attribute lookup or validation is captured cleanly and converted
        # OUTSIDE the except block so neither __cause__ nor __context__ leaks.
        invalid_output_reason: str | None = None
        note_type = ""
        rel_count = 0
        tag_count = 0
        headings_count = 0
        has_frontmatter = False
        issues_count = 0
        try:
            raw_note_type = parsed.note_type
            raw_title = parsed.title
            raw_body = parsed.body
            raw_relations = parsed.relations
            raw_tags = parsed.tags
            raw_headings = parsed.headings
            raw_frontmatter = parsed.frontmatter
            raw_issues = parsed.structural_issues
            raw_related_concepts = parsed.related_concepts
            raw_alt_title = parsed.alternative_title
            raw_reg_date = parsed.registration_date
            raw_open_questions = parsed.open_questions

            if type(raw_note_type) is not str:
                invalid_output_reason = "invalid note_type"
            elif type(raw_title) is not str:
                invalid_output_reason = "invalid title"
            elif type(raw_body) is not str:
                invalid_output_reason = "invalid body"
            elif type(raw_relations) not in (list, tuple) or not all(
                type(item) is str for item in raw_relations
            ):
                invalid_output_reason = "invalid relations"
            elif type(raw_tags) not in (list, tuple) or not all(
                type(item) is str for item in raw_tags
            ):
                invalid_output_reason = "invalid tags"
            elif type(raw_headings) not in (list, tuple) or not all(
                type(item) is tuple
                and len(item) == 2
                and type(item[0]) is int
                and item[0] >= 1
                and type(item[1]) is str
                for item in raw_headings
            ):
                invalid_output_reason = "invalid headings"
            elif type(raw_frontmatter) is not dict:
                invalid_output_reason = "invalid frontmatter"
            elif type(raw_issues) not in (list, tuple) or not all(
                type(item) is str for item in raw_issues
            ):
                invalid_output_reason = "invalid structural_issues"
            elif type(raw_related_concepts) not in (list, tuple) or not all(
                type(item) is str for item in raw_related_concepts
            ):
                invalid_output_reason = "invalid related_concepts"
            elif type(raw_alt_title) is not str:
                invalid_output_reason = "invalid alternative_title"
            elif type(raw_reg_date) is not str:
                invalid_output_reason = "invalid registration_date"
            elif type(raw_open_questions) not in (list, tuple) or not all(
                type(item) is str for item in raw_open_questions
            ):
                invalid_output_reason = "invalid open_questions"
            else:
                note_type = raw_note_type
                rel_count = len(raw_relations)
                tag_count = len(raw_tags)
                headings_count = len(raw_headings)
                has_frontmatter = bool(raw_frontmatter)
                issues_count = len(raw_issues)
        except Exception:
            invalid_output_reason = "contract validation error"

        if invalid_output_reason is not None:
            _fail_parsing(
                f"Configured parser '{parser_name}' returned invalid ParsedNote ({invalid_output_reason})",
                error_code="parsing_invalid_output",
            )

        parsing_result = ParsingResult(
            reading=reading,
            parsed=parsed,
            headings_count=headings_count,
            relations_count=rel_count,
            tags_count=tag_count,
            has_frontmatter=has_frontmatter,
            structural_issues_count=issues_count,
        )
        self._emit(
            observer,
            "status",
            f"Parsing completed: note structure identified (type: {note_type}, relations: {rel_count}, tags: {tag_count})",
            operation="parsing",
            phase="completed",
            extra={
                "note_type": note_type,
                "relations_count": rel_count,
                "tags_count": tag_count,
                "headings_count": headings_count,
                "has_frontmatter": has_frontmatter,
                "structural_issues_count": issues_count,
                "reader": reader_name,
                "reader_id": reader_id,
                "source_type": source_type,
                **prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )
        return parsing_result

    def _execute_metadata_extraction(
        self,
        reading: ReadingResult,
        parsed: ParsedNote | None,
        *,
        reader: BaseReader | None = None,
        reader_id: str = "",
        input_provenance: object | None = None,
        registration_date: str | None = None,
        interactive_only: bool = False,
        observer: Callable | None = None,
        is_phased: bool = False,
        prov_run_id: str = "",
        run_errors: list[dict] | None = None,
    ) -> MetadataResult:
        """Execute Stage 2 Metadata Extraction with fail-closed provenance and strict privacy.

        Privacy: never emits raw note text, titles, alternative titles, origin
        sources, relation targets, tag values, concept names, raw invalid dates,
        local filesystem paths, or arbitrary ``str(exc)`` from extractors.
        Fresh ``MetadataExtractionError`` instances are raised OUTSIDE ``except``
        blocks so neither ``__cause__`` nor ``__context__`` retains the original.
        """
        source = reading.source
        raw_text = reading.raw_text
        reader_name = type(reader).__name__ if reader is not None else reading.reader_class
        resolved_reader_id = (
            reader_id
            or reading.reader_id
            or (getattr(reader, "reader_id", "") if reader is not None else "")
            or reader_name
        )
        source_type = reading.source_type
        prov_source_type = (
            getattr(input_provenance, "source_type", "") if input_provenance is not None else ""
        )
        prov_input_type = (
            getattr(input_provenance, "input_type", "") if input_provenance is not None else ""
        )
        raw_input_id = (
            getattr(input_provenance, "input_id", "") if input_provenance is not None else ""
        )
        raw_input_hash = (
            getattr(input_provenance, "input_hash", "") if input_provenance is not None else ""
        )
        input_id = raw_input_id.strip() if type(raw_input_id) is str else ""
        prov_input_hash = raw_input_hash.strip() if type(raw_input_hash) is str else ""

        base_prov_extra: dict[str, Any] = {}
        if input_id:
            base_prov_extra["input_id"] = input_id
        if prov_input_hash:
            base_prov_extra["input_hash"] = prov_input_hash

        if is_phased:
            self._emit(
                observer,
                "status",
                "Extracting note metadata",
                operation="metadata_extraction",
                phase="started",
                extra={
                    "reader": reader_name,
                    "reader_id": resolved_reader_id,
                    "source_type": source_type,
                    **base_prov_extra,
                },
                run_id=prov_run_id,
                errors_collector=run_errors,
            )

        def _fail_metadata(
            message: str, *, error_code: str = "metadata_extraction_failed"
        ) -> NoReturn:
            meta_err = MetadataExtractionError(
                message,
                error_code=error_code,
                source_type=source_type,
                reader_id=resolved_reader_id,
                reader_class=reader_name,
            )
            if is_phased:
                self._emit(
                    observer,
                    "status",
                    f"Metadata extraction failed: {meta_err}",
                    operation="metadata_extraction",
                    phase="failed",
                    extra={
                        "error": str(meta_err),
                        "error_code": meta_err.error_code,
                        "reader": reader_name,
                        "reader_id": resolved_reader_id,
                        "source_type": source_type,
                        **base_prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise meta_err

        require_provenance = interactive_only or (input_provenance is not None)
        if require_provenance and (not input_id or not prov_input_hash):
            missing: list[str] = []
            if not input_id:
                missing.append("input_id")
            if not prov_input_hash:
                missing.append("input_hash")
            _fail_metadata(
                f"Missing required provenance field(s): {', '.join(missing)}",
                error_code="missing_input_provenance",
            )

        input_hash = prov_input_hash
        input_hash_source = "input_provenance" if prov_input_hash else ""
        if not input_hash and raw_text:
            input_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()

        extra_meta: dict[str, Any] = {}
        if resolved_reader_id:
            extra_meta["reader_id"] = resolved_reader_id
        if prov_source_type:
            extra_meta["source_type"] = prov_source_type
        if isinstance(prov_input_type, str) and prov_input_type:
            extra_meta["input_type"] = prov_input_type
        if input_hash_source:
            extra_meta["input_hash_source"] = input_hash_source

        extractor_name = type(self.metadata_extractor).__name__
        extract_fn: Any = None
        attr_exc_type_name: str | None = None
        try:
            extract_fn = getattr(self.metadata_extractor, "extract", None)
        except Exception as exc:
            attr_exc_type_name = type(exc).__name__

        if attr_exc_type_name is not None:
            _fail_metadata(
                f"Metadata extractor '{extractor_name}' failed during metadata extraction ({attr_exc_type_name})",
                error_code="metadata_extraction_failed",
            )

        if not callable(extract_fn):
            _fail_metadata(
                f"Configured metadata extractor '{extractor_name}' does not implement callable extract()",
                error_code="metadata_extraction_failed",
            )

        call_kwargs: dict[str, Any] = {
            "reader": reader_name,
            "chunk_count": None,
            "input_id": input_id,
            "input_hash": input_hash,
            **extra_meta,
        }
        try:
            sig = inspect.signature(extract_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "parsed" in params or has_var_kw:
                call_kwargs["parsed"] = parsed
            if "registration_date" in params or has_var_kw:
                call_kwargs["registration_date"] = registration_date
            if "require_provenance" in params or has_var_kw:
                call_kwargs["require_provenance"] = require_provenance
        except (ValueError, TypeError):
            pass

        metadata: Any = None
        extract_exc_type_name: str | None = None
        is_missing_prov_err = False
        try:
            metadata = extract_fn(source, **call_kwargs)
        except Exception as exc:
            if (
                type(exc) is MetadataExtractionError
                and getattr(exc, "error_code", "") == "missing_input_provenance"
            ):
                is_missing_prov_err = True
            else:
                extract_exc_type_name = type(exc).__name__

        if is_missing_prov_err:
            _fail_metadata(
                "Missing required provenance field(s)",
                error_code="missing_input_provenance",
            )

        if extract_exc_type_name is not None:
            _fail_metadata(
                f"Metadata extractor '{extractor_name}' failed during metadata extraction ({extract_exc_type_name})",
                error_code="metadata_extraction_failed",
            )

        if type(metadata) is not dict:
            _fail_metadata(
                f"Configured metadata extractor '{extractor_name}' returned non-dict output ({type(metadata).__name__})",
                error_code="metadata_invalid_output",
            )

        invalid_reason: str | None = None
        try:
            if "metadata_summary" in metadata:
                raw_summary = metadata["metadata_summary"]
                if type(raw_summary) is not dict:
                    invalid_reason = "invalid metadata_summary"
                else:
                    sanitized_check = sanitize_metadata_summary(raw_summary)
                    if not sanitized_check or "origin_kind" not in sanitized_check:
                        invalid_reason = "invalid metadata_summary fields"
            if invalid_reason is None and "note_metadata" in metadata:
                if type(metadata["note_metadata"]) is not dict:
                    invalid_reason = "invalid note_metadata"
        except Exception:
            invalid_reason = "contract validation error"

        if invalid_reason is not None:
            _fail_metadata(
                f"Configured metadata extractor '{extractor_name}' returned invalid metadata ({invalid_reason})",
                error_code="metadata_invalid_output",
            )

        canonical_extractor = MetadataExtractor()
        canonical_note_meta = canonical_extractor.extract_structured(
            parsed=parsed,
            input_id=input_id,
            input_hash=input_hash,
            source_type=str(prov_source_type or source_type or ""),
            reader_id=resolved_reader_id,
            chunk_count=None,
            registration_date=registration_date,
            require_provenance=require_provenance,
        )
        summary: MetadataAuditSummary = build_metadata_audit_summary(canonical_note_meta)
        metadata["note_metadata"] = canonical_note_meta.to_dict()
        metadata["metadata_summary"] = summary.to_dict()

        if input_id and "input_id" not in base_prov_extra:
            base_prov_extra["input_id"] = input_id
        if input_hash and "input_hash" not in base_prov_extra:
            base_prov_extra["input_hash"] = input_hash

        self._emit(
            observer,
            "status",
            (
                f"Metadata extraction completed: origin={summary.origin_kind}, "
                f"relations={summary.relations_count}, tags={summary.tags_count}"
            ),
            operation="metadata_extraction",
            phase="completed",
            extra={
                "reader": reader_name,
                "reader_id": resolved_reader_id,
                "source_type": source_type,
                **summary.to_dict(),
                **base_prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )
        return MetadataResult(
            note_metadata=canonical_note_meta,
            metadata_dict=metadata,
            summary=summary,
        )

    def ingest(
        self,
        file_path: str,
        observer: Callable | None = None,
        input_provenance: object | None = None,
        phased: bool | None = None,
        *,
        registration_date: str | None = None,
    ) -> IngestionResult:
        obs = observer if observer is not None else self.stage_observer
        is_phased = self.phased if phased is None else bool(phased)
        run_errors: list[dict] = []
        self.observer_errors = run_errors
        prov_run_id = getattr(input_provenance, "run_id", "") if input_provenance else ""
        prov_input_id = getattr(input_provenance, "input_id", "") if input_provenance else ""
        prov_input_hash = getattr(input_provenance, "input_hash", "") if input_provenance else ""
        base_prov_extra: dict[str, Any] = {}
        if isinstance(prov_input_id, str) and prov_input_id:
            base_prov_extra["input_id"] = prov_input_id
        if isinstance(prov_input_hash, str) and prov_input_hash:
            base_prov_extra["input_hash"] = prov_input_hash
        file_name = Path(file_path).name

        # Sub-stage 1: Reader Selection
        if is_phased:
            self._emit(
                obs,
                "status",
                f"Selecting reader for '{file_name}'",
                operation="reader_selection",
                phase="started",
                extra={"source": file_path},
                run_id=prov_run_id,
                errors_collector=run_errors,
            )
        try:
            selection = self.reader_registry.select_reader(file_path, interactive_only=False)
            if not isinstance(selection, ReaderSelectionResult) or selection.reader is None:
                raise ReaderSelectionError(
                    "Reader selection returned an invalid result",
                    error_code="reader_selection_failed",
                    source_type=file_name,
                )
        except Exception as exc:
            from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

            safe_err = sanitize_diagnostic_text(str(exc)) or type(exc).__name__
            err_code = (
                exc.error_code
                if isinstance(exc, ReaderSelectionError)
                else (getattr(exc, "error_code", "") or "operational_error")
            )
            if is_phased:
                self._emit(
                    obs,
                    "status",
                    f"Reader selection failed: {safe_err}",
                    operation="reader_selection",
                    phase="failed",
                    extra={
                        "error": safe_err,
                        "error_code": err_code,
                        "source": file_path,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise
        reader = selection.reader
        reader_name = selection.reader_class
        reader_id = selection.reader_id
        self._emit(
            obs,
            "status",
            f"Reader selected: {reader_name} for '{file_name}'",
            operation="reader_selection",
            phase="completed",
            extra={"reader": reader_name, "reader_id": reader_id, "source": file_path},
            run_id=prov_run_id,
            errors_collector=run_errors,
        )

        # Sub-stage 2: Reading
        reading_result = self._execute_reading(
            selection,
            source=file_path,
            file_path=file_path,
            interactive_only=False,
            observer=obs,
            is_phased=is_phased,
            prov_run_id=prov_run_id,
            base_prov_extra=base_prov_extra,
            run_errors=run_errors,
        )

        return self._process(
            reading_result,
            kind=file_path,
            reader=reader,
            reader_id=reader_id,
            observer=obs,
            input_provenance=input_provenance,
            run_errors=run_errors,
            phased=is_phased,
            interactive_only=False,
            registration_date=registration_date,
        )

    def ingest_text(
        self,
        text: str,
        source: str = "<text-input>",
        kind: str = "chat_input",
        observer: Callable | None = None,
        input_provenance: object | None = None,
        phased: bool | None = None,
        *,
        interactive_only: bool = False,
        registration_date: str | None = None,
    ) -> IngestionResult:
        """Process already-available text through the same stages as a file.

        This keeps terminal text input on the single existing ingestion
        path (reader selection, reading, cleaning, normalization, parsing,
        metadata extraction, chunking, knowledge unit extraction & provenance recording)
        without creating a temporary file and without a second parsing/extraction implementation.
        ``source`` is the inert provenance label; ``kind`` selects the
        registered reader, chunker, and extractor. When ``interactive_only=True``,
        reader selection strictly enforces the Version 1 interactive policy
        (``chat_input`` -> ``ChatInputReader``) with no silent fallback.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

        obs = observer if observer is not None else self.stage_observer
        is_phased = self.phased if phased is None else bool(phased)
        run_errors: list[dict] = []
        self.observer_errors = run_errors
        prov_run_id = getattr(input_provenance, "run_id", "") if input_provenance else ""
        prov_input_id = getattr(input_provenance, "input_id", "") if input_provenance else ""
        prov_input_hash = getattr(input_provenance, "input_hash", "") if input_provenance else ""
        prov_source_type = getattr(input_provenance, "source_type", "") if input_provenance else ""

        base_prov_extra: dict[str, Any] = {}
        if isinstance(prov_input_id, str) and prov_input_id:
            base_prov_extra["input_id"] = prov_input_id
        if isinstance(prov_input_hash, str) and prov_input_hash:
            base_prov_extra["input_hash"] = prov_input_hash

        raw_kind_label = (
            sanitize_diagnostic_text(kind.strip(), max_length=64)
            if isinstance(kind, str) and kind.strip()
            else ""
        )

        # Sub-stage 1: Reader Selection (fail-closed, zero silent fallback)
        if is_phased:
            self._emit(
                obs,
                "status",
                f"Selecting reader for format '{raw_kind_label}'",
                operation="reader_selection",
                phase="started",
                extra={"format": raw_kind_label, "source_type": raw_kind_label, **base_prov_extra},
                run_id=prov_run_id,
                errors_collector=run_errors,
            )
        try:
            if not isinstance(kind, str) or not kind.strip():
                raise ReaderSelectionError(
                    "source_type is missing or empty",
                    error_code="missing_source_type",
                    source_type="",
                )
            if isinstance(prov_source_type, str) and prov_source_type.strip():
                if kind.strip().lower() != prov_source_type.strip().lower():
                    safe_prov_src = sanitize_diagnostic_text(prov_source_type.strip(), max_length=64)
                    raise ReaderSelectionError(
                        f"source_type mismatch: kind '{raw_kind_label}' does not match provenance source_type '{safe_prov_src}'",
                        error_code="source_type_mismatch",
                        source_type=raw_kind_label,
                    )
            selection = self.reader_registry.select_reader(
                kind,
                interactive_only=interactive_only,
            )
            if (
                not isinstance(selection, ReaderSelectionResult)
                or selection.reader is None
                or (
                    interactive_only
                    and (not isinstance(selection.reader_id, str) or not selection.reader_id.strip())
                )
            ):
                raise ReaderSelectionError(
                    "Reader selection returned an invalid result",
                    error_code="reader_selection_failed",
                    source_type=raw_kind_label,
                )
        except ReaderSelectionError as sel_err:
            safe_err = sanitize_diagnostic_text(str(sel_err)) or type(sel_err).__name__
            if is_phased:
                self._emit(
                    obs,
                    "status",
                    f"Reader selection failed: {safe_err}",
                    operation="reader_selection",
                    phase="failed",
                    extra={
                        "error": safe_err,
                        "error_code": sel_err.error_code,
                        "format": raw_kind_label,
                        "source_type": raw_kind_label,
                        **base_prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise
        except Exception as exc:
            safe_err = sanitize_diagnostic_text(str(exc)) or type(exc).__name__
            if is_phased:
                self._emit(
                    obs,
                    "status",
                    f"Reader selection failed: {safe_err}",
                    operation="reader_selection",
                    phase="failed",
                    extra={
                        "error": safe_err,
                        "error_code": getattr(exc, "error_code", "") or "operational_error",
                        "format": raw_kind_label,
                        "source_type": raw_kind_label,
                        **base_prov_extra,
                    },
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise

        reader = selection.reader
        reader_name = selection.reader_class
        reader_id = selection.reader_id
        self._emit(
            obs,
            "status",
            f"Reader selected: {reader_name} for format '{selection.source_type}'",
            operation="reader_selection",
            phase="completed",
            extra={
                "reader": reader_name,
                "reader_id": reader_id,
                "format": selection.source_type,
                "source_type": selection.source_type,
                **base_prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )

        # Sub-stage 2: Reading (fail-closed, zero silent fallback)
        reading_result = self._execute_reading(
            selection,
            source=source,
            text=text,
            interactive_only=interactive_only,
            observer=obs,
            is_phased=is_phased,
            prov_run_id=prov_run_id,
            base_prov_extra=base_prov_extra,
            run_errors=run_errors,
        )

        return self._process(
            reading_result,
            kind=kind,
            reader=reader,
            reader_id=reader_id,
            observer=obs,
            input_provenance=input_provenance,
            run_errors=run_errors,
            phased=is_phased,
            interactive_only=interactive_only,
            registration_date=registration_date,
        )

    def _execute_chunking(
        self,
        reading: ReadingResult,
        text_for_analysis: str,
        parsed: ParsedNote | None,
        note_metadata: NoteMetadata,
        *,
        kind: str,
        reader: BaseReader | None = None,
        reader_id: str = "",
        interactive_only: bool = False,
        observer: Callable | None = None,
        is_phased: bool = False,
        prov_run_id: str = "",
        run_errors: list[dict] | None = None,
    ) -> ChunkingResult:
        """Execute Stage 2 Chunking with strict privacy, exception isolation, and zero-loss check."""
        from src.living_authenticity.knowledge.ingestion.chunking.markdown_chunker import (
            MarkdownChunker,
        )
        from src.living_authenticity.knowledge.ingestion.chunking.paragraph_chunker import (
            ParagraphChunker,
        )

        reader_name = type(reader).__name__ if reader is not None else reading.reader_class
        resolved_reader_id = reader_id or reading.reader_id
        source_type = reading.source_type
        prov_extra: dict[str, Any] = {}
        if note_metadata.input_id:
            prov_extra["input_id"] = note_metadata.input_id
        if note_metadata.input_hash:
            prov_extra["input_hash"] = note_metadata.input_hash

        if is_phased:
            self._emit(
                observer,
                "status",
                "Splitting content into bounded structural chunks",
                operation="chunking",
                phase="started",
                extra={
                    "reader": reader_name,
                    "reader_id": resolved_reader_id,
                    "source_type": source_type,
                    **prov_extra,
                },
                run_id=prov_run_id,
                errors_collector=run_errors,
            )

        def _fail_chunking(
            message: str,
            *,
            error_code: str = "chunking_failed",
            chunker_name: str = "",
        ) -> NoReturn:
            err = ChunkingError(
                message,
                error_code=error_code,
                source_type=source_type,
                reader_id=resolved_reader_id,
                reader_class=reader_name,
            )
            if is_phased:
                extra_err: dict[str, Any] = {
                    "error": str(err),
                    "error_code": err.error_code,
                    "reader": reader_name,
                    "reader_id": resolved_reader_id,
                    "source_type": source_type,
                    **prov_extra,
                }
                if chunker_name:
                    extra_err["chunker"] = chunker_name
                self._emit(
                    observer,
                    "status",
                    f"Chunking failed: {err}",
                    operation="chunking",
                    phase="failed",
                    extra=extra_err,
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise err

        try:
            chunker = self.chunker_registry.get(kind)
        except Exception as exc:
            if is_phased:
                self._emit(
                    observer,
                    "status",
                    f"Chunking failed: {exc}",
                    operation="chunking",
                    phase="failed",
                    extra={"error": str(exc), "error_code": "chunking_failed", **prov_extra},
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise

        chunker_name = type(chunker).__name__
        is_builtin = isinstance(chunker, (MarkdownChunker, ParagraphChunker))
        chunk_records: list[Chunk] = []

        if is_builtin:
            chunk_exc_type: str | None = None
            raw_records: Any = None
            try:
                raw_records = chunker.chunk(
                    text_for_analysis,
                    parsed=parsed,
                    note_metadata=note_metadata,
                    max_chunk_chars=self.max_chunk_chars,
                )
            except Exception as exc:
                chunk_exc_type = type(exc).__name__
            if chunk_exc_type is not None:
                _fail_chunking(
                    f"Chunker '{chunker_name}' failed during chunking ({chunk_exc_type})",
                    error_code="chunking_failed",
                    chunker_name=chunker_name,
                )
            if not isinstance(raw_records, list) or not all(
                isinstance(c, Chunk) for c in raw_records
            ):
                _fail_chunking(
                    f"Chunker '{chunker_name}' returned invalid chunk output",
                    error_code="chunking_invalid_output",
                    chunker_name=chunker_name,
                )
            chunk_records = raw_records
            if not verify_chunking_preservation(text_for_analysis, chunk_records):
                _fail_chunking(
                    f"Chunker '{chunker_name}' failed deterministic preservation check",
                    error_code="chunking_content_loss",
                    chunker_name=chunker_name,
                )
        else:
            split_fn: Any = None
            attr_exc_type: str | None = None
            try:
                split_fn = getattr(chunker, "split", None)
            except Exception as exc:
                attr_exc_type = type(exc).__name__
            if attr_exc_type is not None:
                _fail_chunking(
                    f"Chunker '{chunker_name}' failed during chunking ({attr_exc_type})",
                    error_code="chunking_failed",
                    chunker_name=chunker_name,
                )
            if not callable(split_fn):
                _fail_chunking(
                    f"Configured chunker '{chunker_name}' does not implement callable split()",
                    error_code="chunking_failed",
                    chunker_name=chunker_name,
                )
            accepts_parsed = False
            try:
                sig = inspect.signature(split_fn)
                params = sig.parameters
                accepts_parsed = "parsed" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except (ValueError, TypeError):
                accepts_parsed = False

            raw_pieces: Any = None
            call_exc_type: str | None = None
            try:
                if accepts_parsed:
                    raw_pieces = split_fn(text_for_analysis, parsed=parsed)
                else:
                    raw_pieces = split_fn(text_for_analysis)
            except Exception as exc:
                if not interactive_only:
                    if is_phased:
                        self._emit(
                            observer,
                            "status",
                            f"Chunking failed: {exc}",
                            operation="chunking",
                            phase="failed",
                            extra={"error": str(exc), "chunker": chunker_name, **prov_extra},
                            run_id=prov_run_id,
                            errors_collector=run_errors,
                        )
                    raise
                call_exc_type = type(exc).__name__
            if call_exc_type is not None:
                _fail_chunking(
                    f"Chunker '{chunker_name}' failed during chunking ({call_exc_type})",
                    error_code="chunking_failed",
                    chunker_name=chunker_name,
                )
            if not isinstance(raw_pieces, (list, tuple)) or not all(
                type(p) is str for p in raw_pieces
            ):
                _fail_chunking(
                    f"Chunker '{chunker_name}' returned non-string chunk output",
                    error_code="chunking_invalid_output",
                    chunker_name=chunker_name,
                )
            cursor = 0
            for piece in raw_pieces:
                if not piece.strip():
                    continue
                pos_idx = text_for_analysis.find(piece, cursor)
                if pos_idx == -1:
                    start_off = cursor
                    end_off = min(len(text_for_analysis), cursor + len(piece))
                else:
                    start_off = pos_idx
                    end_off = pos_idx + len(piece)
                    cursor = end_off
                chunk_records.append(
                    make_chunk_record(
                        text=piece,
                        start_offset=start_off,
                        end_offset=end_off,
                        position=len(chunk_records),
                        section="",
                        input_id=note_metadata.input_id,
                        input_hash=note_metadata.input_hash,
                    )
                )

        if interactive_only and not chunk_records:
            _fail_chunking(
                "Chunking stopped because the main text is empty.",
                error_code="chunking_empty_content",
                chunker_name=chunker_name,
            )

        summary: ChunkingAuditSummary = build_chunking_audit_summary(
            chunk_records,
            max_chunk_chars_limit=self.max_chunk_chars,
        )
        self._emit(
            observer,
            "status",
            f"Chunking completed: {summary.chunk_count} structural chunk(s) formed via {chunker_name}",
            operation="chunking",
            phase="completed",
            extra={
                "chunker": chunker_name,
                "reader": reader_name,
                "reader_id": resolved_reader_id,
                "source_type": source_type,
                **summary.to_dict(),
                **prov_extra,
            },
            run_id=prov_run_id,
            errors_collector=run_errors,
        )
        return ChunkingResult(chunks=tuple(chunk_records), summary=summary)

    def _process(
        self,
        reading: ReadingResult,
        kind: str,
        reader: BaseReader | None = None,
        reader_id: str = "",
        observer: Callable | None = None,
        input_provenance: object | None = None,
        run_errors: list[dict] | None = None,
        phased: bool = False,
        interactive_only: bool = False,
        registration_date: str | None = None,
    ) -> IngestionResult:
        """Shared ingestion body over a structured ReadingResult (analysis-only, no writes)."""
        raw_text = reading.raw_text
        source = reading.source
        if not reader_id:
            reader_id = reading.reader_id
        obs = observer if observer is not None else self.stage_observer
        is_phased = phased
        if run_errors is None:
            run_errors = []
            self.observer_errors = run_errors
        prov_run_id = getattr(input_provenance, "run_id", "") if input_provenance else ""

        # Sub-stage 3: Cleaning (deterministic content & structural preservation)
        cleaning_result = self._execute_cleaning(
            reading,
            interactive_only=interactive_only,
            observer=obs,
            is_phased=is_phased,
            prov_run_id=prov_run_id,
            run_errors=run_errors,
        )
        cleaned_text = cleaning_result.cleaned_text
        raw_text = cleaning_result.reading.raw_text

        # Sub-stage 4: Normalization (deterministic intra-line ASCII-space collapsing)
        if self.normalizer is None:
            normalized_text = None
            text_for_analysis = cleaned_text
        else:
            normalization_result = self._execute_normalization(
                cleaning_result,
                interactive_only=interactive_only,
                observer=obs,
                is_phased=is_phased,
                prov_run_id=prov_run_id,
                run_errors=run_errors,
            )
            normalized_text = normalization_result.normalized_text
            text_for_analysis = normalized_text

        # Sub-stage 5: Parsing (deterministic structural parsing)
        if self.parser is None:
            parsed = None
        else:
            parsing_result = self._execute_parsing(
                reading,
                text_for_analysis,
                observer=obs,
                is_phased=is_phased,
                prov_run_id=prov_run_id,
                run_errors=run_errors,
            )
            parsed = parsing_result.parsed

        # Sub-stage 6: Metadata Extraction (before Chunking; chunk_count is None here)
        metadata_result = self._execute_metadata_extraction(
            reading,
            parsed,
            reader=reader,
            reader_id=reader_id,
            input_provenance=input_provenance,
            registration_date=registration_date,
            interactive_only=interactive_only,
            observer=obs,
            is_phased=is_phased,
            prov_run_id=prov_run_id,
            run_errors=run_errors,
        )
        metadata = metadata_result.metadata_dict
        note_metadata = metadata_result.note_metadata
        input_id = note_metadata.input_id
        input_hash = note_metadata.input_hash

        # Sub-stage 7: Chunking (separate, later substage; owns chunk_count completion)
        chunking_result = self._execute_chunking(
            reading,
            text_for_analysis,
            parsed,
            note_metadata,
            kind=kind,
            reader=reader,
            reader_id=reader_id,
            interactive_only=interactive_only,
            observer=obs,
            is_phased=is_phased,
            prov_run_id=prov_run_id,
            run_errors=run_errors,
        )
        chunk_records = list(chunking_result.chunks)
        chunks = [c.text for c in chunk_records]
        note_metadata = complete_metadata(
            note_metadata, "chunking", {"chunk_count": len(chunk_records)}
        )
        metadata["note_metadata"] = note_metadata.to_dict()
        metadata["metadata_summary"] = build_metadata_audit_summary(note_metadata).to_dict()
        metadata["chunking_summary"] = chunking_result.summary.to_dict()
        if len(chunk_records) > 0:
            metadata["chunk_count"] = len(chunk_records)

        # Sub-stage 8: Knowledge Unit Extraction & Provenance Recording (one splitting pass)
        if is_phased:
            self._emit(
                obs,
                "status",
                "Selecting extractor and extracting knowledge units with provenance",
                operation="extraction",
                phase="started",
                run_id=prov_run_id,
                errors_collector=run_errors,
            )
        try:
            extractor = self.extractor_registry.get(kind)
            accepts_extra = False
            accepts_parsed = True
            accepts_parser = True
            accepts_chunks = False
            try:
                sig = inspect.signature(extractor.extract)
                params = sig.parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                accepts_extra = (
                    "metadata" in params
                    or "input_provenance" in params
                    or has_var_kw
                )
                accepts_parsed = "parsed" in params or has_var_kw
                accepts_parser = "parser" in params or has_var_kw
                accepts_chunks = "chunks" in params or has_var_kw
            except (ValueError, TypeError):
                accepts_extra = False
                accepts_parsed = True
                accepts_parser = True
                accepts_chunks = False

            extract_kwargs: dict[str, Any] = {
                "source": source,
                "original_text": raw_text,
                "cleaned_text": cleaned_text,
                "normalized_text": normalized_text or cleaned_text,
            }
            if accepts_parsed:
                extract_kwargs["parsed"] = parsed
            if accepts_parser:
                extract_kwargs["parser"] = self.parser
            if accepts_extra:
                extract_kwargs["metadata"] = metadata
                extract_kwargs["input_provenance"] = input_provenance
            if accepts_chunks:
                from src.living_authenticity.knowledge.ingestion.chunking.markdown_chunker import (
                    MarkdownChunker,
                )
                from src.living_authenticity.knowledge.ingestion.chunking.paragraph_chunker import (
                    ParagraphChunker,
                )
                active_chunker = self.chunker_registry.get(kind)
                if isinstance(active_chunker, (MarkdownChunker, ParagraphChunker)):
                    extract_kwargs["chunks"] = chunk_records

            knowledge_units = extractor.extract(**extract_kwargs)

            for unit in knowledge_units:
                if not getattr(unit, "input_id", "") and input_id:
                    unit.input_id = input_id
                if not getattr(unit, "input_hash", "") and input_hash:
                    unit.input_hash = input_hash
                if getattr(unit, "note_metadata", None) is None:
                    unit.note_metadata = note_metadata

            unit_ids = [u.id for u in knowledge_units]
        except Exception as exc:
            if is_phased:
                self._emit(
                    obs,
                    "status",
                    f"Knowledge unit extraction failed: {exc}",
                    operation="extraction",
                    phase="failed",
                    extra={"error": str(exc)},
                    run_id=prov_run_id,
                    errors_collector=run_errors,
                )
            raise
        self._emit(
            obs,
            "status",
            f"Extraction completed: {len(knowledge_units)} knowledge unit(s) extracted with provenance",
            operation="extraction",
            phase="completed",
            extra={"unit_count": len(knowledge_units), "unit_ids": unit_ids},
            run_id=prov_run_id,
            errors_collector=run_errors,
        )

        classifications = []
        if self.classifier is not None:
            classifications = [
                self.classifier.classify(unit) for unit in knowledge_units
            ]

        if run_errors:
            metadata["observer_errors"] = list(run_errors)

        return IngestionResult(
            file_path=source,
            raw_text=raw_text,
            cleaned_text=cleaned_text,
            normalized_text=normalized_text,
            chunks=chunks,
            knowledge_units=knowledge_units,
            parsed=parsed,
            metadata=metadata,
            classifications=classifications,
            note_metadata=note_metadata,
            chunk_records=chunk_records,
        )
