import pytest

from src.living_authenticity.knowledge.ingestion.chunking.chunker_registry import (
    ChunkerRegistry,
)
from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import Cleaner
from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import Normalizer
from src.living_authenticity.knowledge.ingestion.extraction.extractor_registry import (
    ExtractorRegistry,
)
from src.living_authenticity.knowledge.ingestion.metadata.extractor import MetadataExtractor
from src.living_authenticity.knowledge.ingestion.parser.obsidian_parser import ObsidianParser
from src.living_authenticity.knowledge.ingestion.pipeline import IngestionPipeline
from src.living_authenticity.knowledge.ingestion.readers.reader_registry import ReaderRegistry


def _pipeline(stage_observer=None) -> IngestionPipeline:
    return IngestionPipeline(
        reader_registry=ReaderRegistry(),
        chunker_registry=ChunkerRegistry(),
        extractor_registry=ExtractorRegistry(),
        cleaner=Cleaner(),
        metadata_extractor=MetadataExtractor(),
        parser=ObsidianParser(),
        normalizer=Normalizer(),
        stage_observer=stage_observer,
    )


class TestPipelineSubstages:
    def test_ingest_text_executes_all_substages_in_order(self):
        events = []

        def observer(ev):
            events.append(ev)

        pipe = _pipeline(stage_observer=observer)
        text = (
            "Observation:\n"
            "Individuals experiencing sustained environmental pressure may lose "
            "the intuitive capability to appreciate simple calmness.\n\n"
            "Relations:\n"
            "[[Peace]]\n"
            "[[Survival]]\n"
        )
        result = pipe.ingest_text(
            text,
            source="chat_input:inp-test001",
            kind="text-input.md",
        )

        assert result.raw_text == text
        assert "Individuals experiencing sustained" in result.cleaned_text
        assert result.normalized_text is not None
        assert len(result.chunks) >= 1
        assert result.parsed is not None
        assert result.parsed.note_type == "Observation"
        assert len(result.knowledge_units) >= 1
        assert result.metadata["reader"] == "MarkdownReader"
        assert result.metadata["chunk_count"] == len(result.chunks)

        # Check emitted operations sequence
        operations = [e.get("operation") for e in events if e.get("stage") == "ingestion"]
        expected_sequence = [
            "reader_selection",
            "reading",
            "cleaning",
            "normalization",
            "parsing",
            "metadata_extraction",
            "chunking",
            "extraction",
        ]
        assert operations == expected_sequence
        assert operations.index("parsing") < operations.index("metadata_extraction")
        assert operations.index("metadata_extraction") < operations.index("chunking")

        # Verify real counts, no fake monologues
        reading_ev = next(e for e in events if e.get("operation") == "reading")
        assert reading_ev["raw_length"] == len(text)
        assert "characters received" in reading_ev["message"]

        chunking_ev = next(e for e in events if e.get("operation") == "chunking")
        assert chunking_ev["chunk_count"] == len(result.chunks)

        parsing_ev = next(e for e in events if e.get("operation") == "parsing")
        assert parsing_ev["note_type"] == "Observation"

        extraction_ev = next(e for e in events if e.get("operation") == "extraction")
        assert extraction_ev["unit_count"] == len(result.knowledge_units)
        assert len(extraction_ev["unit_ids"]) == len(result.knowledge_units)

    def test_ingest_file_executes_substages_and_emits_events(self, tmp_path):
        events = []

        def observer(ev):
            events.append(ev)

        pipe = _pipeline(stage_observer=observer)
        note_file = tmp_path / "research_note.md"
        note_file.write_text(
            "Observation:\n"
            "Cognitive load accumulates significantly during context switches.\n\n"
            "Tags:\n"
            "#focus\n",
            encoding="utf-8",
        )

        result = pipe.ingest(str(note_file))
        assert result.metadata["file_name"] == "research_note.md"
        assert result.metadata["reader"] == "MarkdownReader"

        operations = [e.get("operation") for e in events if e.get("stage") == "ingestion"]
        assert operations == [
            "reader_selection",
            "reading",
            "cleaning",
            "normalization",
            "parsing",
            "metadata_extraction",
            "chunking",
            "extraction",
        ]
        assert operations.index("parsing") < operations.index("metadata_extraction")
        assert operations.index("metadata_extraction") < operations.index("chunking")

    def test_unsupported_kind_fails_at_reader_selection_without_bypassing(self):
        events = []
        pipe = _pipeline(stage_observer=lambda ev: events.append(ev))

        with pytest.raises(ValueError, match="No reader registered"):
            pipe.ingest_text("Some text", source="chat_input:inp-bad", kind="unsupported.pdf")

        # Zero stages beyond reader selection executed
        operations = [e.get("operation") for e in events if e.get("stage") == "ingestion"]
        assert operations == []

    def test_provenance_linkage_in_metadata_and_units(self):
        pipe = _pipeline()
        text = "Observation:\nClarity emerges through rigorous verification.\n"
        source = "chat_input:inp-prov123"
        result = pipe.ingest_text(text, source=source, kind="text-input.md")

        assert result.metadata["source"] == source
        assert result.metadata["input_hash"] != ""
        for unit in result.knowledge_units:
            assert unit.source == source
            assert unit.id.startswith("ku-")
            assert "Clarity emerges" in unit.original_text

    def test_observer_failure_is_observable_without_halting_pipeline(self):
        """Observer failures are non-fatal telemetry events that must be recorded without altering execution."""
        def broken_observer(ev):
            raise RuntimeError("SSE client disconnected unexpectedly")

        pipe = _pipeline(stage_observer=broken_observer)
        text = "Observation:\nRobustness in the presence of observer failure.\n"
        result = pipe.ingest_text(text, source="chat_input:inp-obsfail", kind="chat_input")

        # Ingestion succeeds completely despite observer exceptions
        assert len(result.knowledge_units) == 1
        assert len(result.chunks) >= 1
        assert result.parsed is not None

        # Observer errors are recorded and observable
        assert len(pipe.observer_errors) >= 1
        assert any(e["operation"] == "reader_selection" for e in pipe.observer_errors)
        assert any("SSE client disconnected unexpectedly" in e["error"] for e in pipe.observer_errors)
        assert "observer_errors" in result.metadata
        assert len(result.metadata["observer_errors"]) == len(pipe.observer_errors)

    def test_knowledge_unit_preserves_input_provenance_and_metadata(self):
        """InputProvenance (input_id, input_hash) is preserved faithfully on KnowledgeUnits and metadata."""
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        prov = InputProvenance(
            input_id="inp-exact-prov-456",
            input_hash="hash-exact-sha256-abcdef",
            source_type="chat_input",
            resolved_type="research_note",
            byte_length=120,
            char_length=100,
            timestamp="2026-10-19T05:00:00Z",
            operating_mode="examples",
            run_id="run-exact-789",
        )

        pipe = _pipeline()
        text = (
            "Observation:\n"
            "First unit regarding empirical testing and verification.\n\n"
            "Observation:\n"
            "Second unit regarding provenance propagation across layers.\n"
        )
        source = f"{prov.source_type}:{prov.input_id}"
        result = pipe.ingest_text(
            text,
            source=source,
            kind="chat_input",
            input_provenance=prov,
        )

        # Metadata records input provenance; Stage 2 resolved_type="research_note" does NOT leak into input_type
        assert result.metadata["input_id"] == "inp-exact-prov-456"
        assert result.metadata["input_hash"] == "hash-exact-sha256-abcdef"
        assert result.metadata["source"] == "chat_input:inp-exact-prov-456"
        assert "input_type" not in result.metadata

        # Every extracted KnowledgeUnit preserves the exact input_id and input_hash
        assert len(result.knowledge_units) == 2
        for unit in result.knowledge_units:
            assert unit.input_id == "inp-exact-prov-456"
            assert unit.input_hash == "hash-exact-sha256-abcdef"
            assert unit.source == "chat_input:inp-exact-prov-456"
            assert unit.id.startswith("ku-")

    def test_observer_errors_concurrent_and_run_scoped(self):
        """Observer errors are isolated per run and per thread without cross-contamination."""
        import concurrent.futures

        pipe = _pipeline()

        def worker(thread_idx: int):
            def custom_broken_observer(ev):
                raise RuntimeError(f"Observer error from thread {thread_idx}")

            text = f"Observation:\nNote from thread {thread_idx}.\n"
            result = pipe.ingest_text(
                text,
                source=f"chat_input:inp-{thread_idx}",
                kind="chat_input",
                observer=custom_broken_observer,
            )
            return thread_idx, result

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(worker, i) for i in (1, 2)]
            results = [f.result() for f in futures]

        for thread_idx, res in results:
            errors = res.metadata.get("observer_errors", [])
            assert len(errors) >= 1
            # All errors in this result must strictly originate from thread_idx
            for err in errors:
                assert f"thread {thread_idx}" in err["error"]
                assert f"thread {3 - thread_idx}" not in err["error"]

    def test_legacy_extractor_without_kwargs_works_and_populates_provenance(self):
        """Extractors with minimal legacy signatures extract cleanly and receive provenance."""
        from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        class LegacyMinimalExtractor:
            """Legacy extractor that only accepts core positional arguments without kwargs."""
            def extract(self, source, original_text, cleaned_text, normalized_text):
                return [
                    KnowledgeUnit(
                        id="ku-legacy-001",
                        source=source,
                        position=0,
                        original_text=original_text,
                        cleaned_text=cleaned_text,
                        normalized_text=normalized_text,
                        meaning=cleaned_text,
                    )
                ]

        pipe = _pipeline()
        pipe.extractor_registry.register("legacy_format", LegacyMinimalExtractor())
        pipe.reader_registry.register("legacy_format", pipe.reader_registry.get("text"))
        pipe.chunker_registry.register("legacy_format", pipe.chunker_registry.get("text"))

        prov = InputProvenance(
            input_id="inp-legacy-123",
            input_hash="hash-legacy-sha256-456",
            source_type="legacy_format",
            resolved_type="research_note",
            byte_length=50,
            char_length=40,
            timestamp="2026-10-19T05:00:00Z",
            operating_mode="examples",
            run_id="run-legacy-789",
        )

        result = pipe.ingest_text(
            "Observation:\nTesting legacy extractor compatibility.",
            source="legacy_format:inp-legacy-123",
            kind="legacy_format",
            input_provenance=prov,
        )

        assert len(result.knowledge_units) == 1
        unit = result.knowledge_units[0]
        assert unit.input_id == "inp-legacy-123"
        assert unit.input_hash == "hash-legacy-sha256-456"

    def test_extractor_failure_propagates_unsuppressed(self):
        """Genuine exceptions during extraction are not swallowed by signature inspect blocks."""
        class FailingExtractor:
            def extract(self, **kwargs):
                raise ValueError("Genuine semantic extraction parser syntax error")

        pipe = _pipeline()
        pipe.extractor_registry.register("fail_fmt", FailingExtractor())
        pipe.reader_registry.register("fail_fmt", pipe.reader_registry.get("text"))
        pipe.chunker_registry.register("fail_fmt", pipe.chunker_registry.get("text"))

        with pytest.raises(ValueError, match="Genuine semantic extraction parser syntax error"):
            pipe.ingest_text("Some note", kind="fail_fmt")

    def test_in_memory_text_with_path_syntax_never_touches_filesystem(self):
        """In-memory text containing Windows/Unix paths is processed in-memory without filesystem calls."""
        pipe = _pipeline()
        path_text = "C:\\Windows\\System32\\drivers\\etc\\hosts\n/etc/passwd\nObservation:\nIn-memory path text.\n"
        result_chat = pipe.ingest_text(path_text, kind="chat_input")
        assert len(result_chat.knowledge_units) >= 1
        assert "C:\\Windows\\System32" in result_chat.raw_text

        result_txt = pipe.ingest_text(path_text, kind="text")
        assert len(result_txt.knowledge_units) >= 1
        assert "C:\\Windows\\System32" in result_txt.raw_text

    def test_readers_strip_bom_in_memory(self):
        """BaseReader and derived readers strip leading UTF-8 BOM in-memory without filesystem access."""
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import BaseReader
        from src.living_authenticity.knowledge.ingestion.readers.chat_input_reader import ChatInputReader
        from src.living_authenticity.knowledge.ingestion.readers.markdown_reader import MarkdownReader
        from src.living_authenticity.knowledge.ingestion.readers.txt_reader import TXTReader

        class ConcreteBaseReader(BaseReader):
            def read(self, file_path: str) -> str:
                return ""

        raw = "\ufeffObservation:\nBOM check.\n"
        expected = "Observation:\nBOM check.\n"
        for reader in (ConcreteBaseReader(), ChatInputReader(), TXTReader(), MarkdownReader()):
            assert reader.read_text(raw) == expected

    def test_chunking_and_extraction_registry_failures_emit_failed_phase(self):
        """Lookup failures in chunker_registry or extractor_registry emit phase='failed' under phased telemetry."""
        events_chunk = []
        pipe_chunk = _pipeline(stage_observer=events_chunk.append)
        pipe_chunk.reader_registry.register("missing_chunker", pipe_chunk.reader_registry.get("text"))
        pipe_chunk.extractor_registry.register("missing_chunker", pipe_chunk.extractor_registry.get("text"))

        with pytest.raises(ValueError, match="No chunker"):
            pipe_chunk.ingest_text("Observation:\nCheck chunker lookup.", kind="missing_chunker", phased=True)

        assert any(
            e.get("operation") == "chunking" and e.get("phase") == "started" for e in events_chunk
        )
        assert any(
            e.get("operation") == "chunking" and e.get("phase") == "failed" for e in events_chunk
        )

        events_ext = []
        pipe_ext = _pipeline(stage_observer=events_ext.append)
        pipe_ext.reader_registry.register("missing_ext", pipe_ext.reader_registry.get("text"))
        pipe_ext.chunker_registry.register("missing_ext", pipe_ext.chunker_registry.get("text"))

        with pytest.raises(ValueError, match="No knowledge unit extractor"):
            pipe_ext.ingest_text("Observation:\nCheck extractor lookup.", kind="missing_ext", phased=True)

        assert any(
            e.get("operation") == "extraction" and e.get("phase") == "started" for e in events_ext
        )
        assert any(
            e.get("operation") == "extraction" and e.get("phase") == "failed" for e in events_ext
        )

    def test_metadata_propagates_or_omits_input_provenance_honestly(self):
        """With input_provenance, all four provenance fields propagate; without it, they are omitted honestly."""
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        pipe = _pipeline()
        prov = InputProvenance(
            input_id="inp-exact-prov-456",
            input_hash="f" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=42,
            char_length=42,
            timestamp="2026-12-27T00:00:00Z",
            operating_mode="examples",
            run_id="run-meta-1",
            input_type="text",
        )
        res_prov = pipe.ingest_text(
            "Observation:\nProvenance propagation verification note.\n",
            source="chat_input:inp-exact-prov-456",
            kind="chat_input",
            input_provenance=prov,
        )
        assert res_prov.metadata["source_type"] == "chat_input"
        assert res_prov.metadata["input_type"] == "text"
        assert res_prov.metadata["input_id"] == "inp-exact-prov-456"
        assert res_prov.metadata["input_hash"] == "f" * 64
        assert res_prov.metadata["input_hash_source"] == "input_provenance"

        res_unprov = pipe.ingest_text(
            "Observation:\nUnprovenanced text ingestion note.\n",
            source="<text-input>",
            kind="chat_input",
            input_provenance=None,
        )
        assert "source_type" not in res_unprov.metadata
        assert "input_type" not in res_unprov.metadata
        assert "input_id" not in res_unprov.metadata
        assert "input_hash_source" not in res_unprov.metadata
        assert len(res_unprov.metadata["input_hash"]) == 64

    def test_pipeline_has_zero_stage1_knowledge_input_imports(self):
        """Approach B boundary: Stage 2 pipeline.py must never import from knowledge.input."""
        import ast
        from pathlib import Path

        pipeline_path = Path("src/living_authenticity/knowledge/ingestion/pipeline.py")
        tree = ast.parse(pipeline_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "knowledge.input" not in node.module
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "knowledge.input" not in alias.name

    def test_ingest_text_missing_kind_fails_closed_without_fallback(self):
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            ReaderSelectionError,
        )

        events = []
        pipe = _pipeline(stage_observer=events.append)
        with pytest.raises(ReaderSelectionError) as exc_info:
            pipe.ingest_text("Observation:\nSome valid text.", kind="", phased=True)
        assert exc_info.value.error_code == "missing_source_type"
        ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
        assert ops == [("reader_selection", "started"), ("reader_selection", "failed")]

    def test_ingest_text_interactive_only_rejects_non_chat_input(self):
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            ReaderSelectionError,
        )

        events = []
        pipe = _pipeline(stage_observer=events.append)
        with pytest.raises(ReaderSelectionError) as exc_info:
            pipe.ingest_text(
                "Observation:\nSome valid text.",
                kind="text",
                phased=True,
                interactive_only=True,
            )
        assert exc_info.value.error_code == "unsupported_reader_source_type"
        ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
        assert ops == [("reader_selection", "started"), ("reader_selection", "failed")]

    def test_ingest_text_source_type_mismatch_fails_closed(self):
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            ReaderSelectionError,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        prov = InputProvenance(
            input_id="inp-mismatch-1",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=20,
            char_length=20,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-mismatch-1",
            input_type="text",
        )
        events = []
        pipe = _pipeline(stage_observer=events.append)
        with pytest.raises(ReaderSelectionError) as exc_info:
            pipe.ingest_text(
                "Observation:\nSome valid text.",
                kind="text",
                input_provenance=prov,
                phased=True,
            )
        assert exc_info.value.error_code == "source_type_mismatch"
        ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
        assert ops == [("reader_selection", "started"), ("reader_selection", "failed")]

    def test_ingest_text_reader_execution_failures_fail_closed(self):
        from typing import cast

        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            BaseReader,
            ReaderExecutionError,
        )

        class RaisingReader(BaseReader):
            reader_id = "raising_chat_reader"
            supported_source_types = ("chat_input",)
            def read(self, file_path: str) -> str:
                return ""
            def read_text(self, text: str) -> str:
                raise RuntimeError("boom reading secret-text-snippet")

        class NonStrReader(BaseReader):
            reader_id = "nonstr_chat_reader"
            supported_source_types = ("chat_input",)
            def read(self, file_path: str) -> str:
                return ""
            def read_text(self, text: str) -> str:
                return cast(str, 12345)

        class NonCallableReadTextReader(BaseReader):
            reader_id = "nocall_chat_reader"
            supported_source_types = ("chat_input",)
            def read(self, file_path: str) -> str:
                return ""

        for bad_reader, expected_id in (
            (RaisingReader(), "raising_chat_reader"),
            (NonStrReader(), "nonstr_chat_reader"),
        ):
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.reader_registry.register("chat_input", bad_reader)
            with pytest.raises(ReaderExecutionError) as exc_info:
                pipe.ingest_text(
                    "Observation:\nsecret-text-snippet",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            assert exc_info.value.error_code == "reader_execution_failed"
            assert exc_info.value.reader_id == expected_id
            ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
            assert ops == [
                ("reader_selection", "started"),
                ("reader_selection", "completed"),
                ("reading", "started"),
                ("reading", "failed"),
            ]
            assert not any(e.get("operation") == "cleaning" for e in events)

        # Missing callable read_text fails closed at selection or reading (never falls back to str(text))
        pipe_nc = _pipeline()
        nc_reader = NonCallableReadTextReader()
        setattr(nc_reader, "read_text", None)
        pipe_nc.reader_registry.register("chat_input", nc_reader)
        with pytest.raises(Exception) as exc_nc:
            pipe_nc.ingest_text("Observation:\nCheck.", kind="chat_input", phased=True, interactive_only=True)
        assert getattr(exc_nc.value, "error_code", "") in ("reader_selection_failed", "reader_execution_failed")

    def test_ingest_text_interactive_records_stable_reader_id_in_metadata(self):
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        events = []
        pipe = _pipeline(stage_observer=events.append)
        prov = InputProvenance(
            input_id="inp-v1",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=40,
            char_length=40,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-v1",
            input_type="text",
        )
        raw = "\ufeffObservation:\nLine with spaces   \r\n\r\n\r\n[[Link]]\r\n"
        result = pipe.ingest_text(
            raw,
            source="chat_input:inp-v1",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert result.metadata["reader"] == "ChatInputReader"
        assert result.metadata["reader_id"] == "chat_input_reader"
        assert result.raw_text == raw[1:]
        sel_ev = next(
            e for e in events
            if e.get("operation") == "reader_selection" and e.get("phase") == "completed"
        )
        assert sel_ev["reader"] == "ChatInputReader"
        assert sel_ev["reader_id"] == "chat_input_reader"
        assert sel_ev["source_type"] == "chat_input"

    def test_ingest_text_preserves_unexpected_selection_exceptions(self):
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            ReaderSelectionError,
        )

        # Normal unsupported interactive source still raises ReaderSelectionError
        pipe_unsupported = _pipeline()
        with pytest.raises(ReaderSelectionError) as unsup_info:
            pipe_unsupported.ingest_text(
                "Observation:\nUnsupported check.",
                kind="doc.pdf",
                phased=True,
                interactive_only=True,
            )
        assert unsup_info.value.error_code == "unsupported_reader_source_type"

        # Unexpected RuntimeError from select_reader must NOT be converted to ReaderSelectionError
        events = []
        pipe = _pipeline(stage_observer=events.append)

        def _boom_select(*args, **kwargs):
            raise RuntimeError("registry backend outage")

        pipe.reader_registry.select_reader = _boom_select  # type: ignore[method-assign]
        secret = "PRIVATE_UNEXPECTED_SEL_TEXT_99"
        with pytest.raises(RuntimeError, match="registry backend outage") as exc_info:
            pipe.ingest_text(
                f"Observation:\n{secret}",
                kind="chat_input",
                phased=True,
                interactive_only=True,
            )
        assert not isinstance(exc_info.value, ReaderSelectionError)
        ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
        assert ops == [("reader_selection", "started"), ("reader_selection", "failed")]
        failed_ev = next(e for e in events if e.get("operation") == "reader_selection" and e.get("phase") == "failed")
        assert failed_ev["error_code"] == "operational_error"
        assert not any(e.get("operation") in ("reading", "cleaning") for e in events)
        for ev in events:
            assert secret not in str(ev)

    def test_reading_produces_structured_reading_result_and_preserves_verbatim_content(self, tmp_path):
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            ReadingResult,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        captured: list[ReadingResult] = []
        pipe = _pipeline()
        orig_process = pipe._process

        def _spy_process(reading, *args, **kwargs):
            captured.append(reading)
            return orig_process(reading, *args, **kwargs)

        pipe._process = _spy_process  # type: ignore[method-assign]

        # Interactive text with leading UTF-8 BOM
        prov = InputProvenance(
            input_id="inp-read-01",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=50,
            char_length=50,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-read-01",
            input_type="text",
        )
        raw_bom = "\ufeffObservation:\nLine   \r\n\r\n\r\n[[Link]]\r\n"
        res_bom = pipe.ingest_text(
            raw_bom,
            source="chat_input:inp-read-01",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert not hasattr(res_bom, "reading")
        assert len(captured) == 1
        rr_bom = captured[0]
        assert isinstance(rr_bom, ReadingResult)
        assert rr_bom.raw_text == raw_bom[1:]
        assert rr_bom.char_count == len(raw_bom[1:])
        assert rr_bom.bom_stripped is True
        assert rr_bom.reader_id == "chat_input_reader"
        assert rr_bom.reader_class == "ChatInputReader"
        assert rr_bom.source_type == "chat_input"
        assert rr_bom.input_id == "inp-read-01"
        assert rr_bom.input_hash == "a" * 64

        # Interactive text without BOM
        prov_plain = InputProvenance(
            input_id="inp-read-02",
            input_hash="b" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=40,
            char_length=40,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-read-02",
            input_type="text",
        )
        raw_plain = "Observation:\nPlain text without BOM.\n"
        pipe.ingest_text(
            raw_plain,
            source="chat_input:inp-read-02",
            kind="chat_input",
            input_provenance=prov_plain,
            phased=True,
            interactive_only=True,
        )
        rr_plain = captured[1]
        assert rr_plain.bom_stripped is False
        assert rr_plain.raw_text == raw_plain

        # File-based reading: bom_stripped is honestly None
        note_file = tmp_path / "note.md"
        note_file.write_text("Observation:\nFile note content.\n", encoding="utf-8")
        pipe.ingest(str(note_file), phased=True)
        rr_file = captured[2]
        assert rr_file.bom_stripped is None
        assert rr_file.reader_class == "MarkdownReader"
        assert rr_file.char_count == len(rr_file.raw_text)

    def test_reading_empty_and_whitespace_interactive_fails_closed_while_file_empty_preserved(self, tmp_path):
        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            ReaderExecutionError,
        )

        for empty_input in ("", "\ufeff", "   \r\n\t  "):
            events = []
            pipe = _pipeline(stage_observer=events.append)
            with pytest.raises(ReaderExecutionError) as exc_info:
                pipe.ingest_text(
                    empty_input,
                    source="chat_input:inp-empty",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert err.error_code == "reader_execution_failed"
            assert err.operation == "reading"
            assert err.reader_id == "chat_input_reader"
            ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
            assert ops == [
                ("reader_selection", "started"),
                ("reader_selection", "completed"),
                ("reading", "started"),
                ("reading", "failed"),
            ]
            assert not any(e.get("operation") == "cleaning" for e in events)

        # Valid interactive input with surrounding whitespace is NOT stripped during Reading
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        prov_spaced = InputProvenance(
            input_id="inp-spaced",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=45,
            char_length=45,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-spaced",
            input_type="text",
        )
        spaced = "  Observation:\nValid content kept verbatim.  "
        res = _pipeline().ingest_text(
            spaced,
            source="chat_input:inp-spaced",
            kind="chat_input",
            input_provenance=prov_spaced,
            phased=True,
            interactive_only=True,
        )
        assert res.raw_text == spaced

        # Internal file ingestion preserves empty Markdown compatibility (e.g. Vault empty-draft.md)
        empty_md = tmp_path / "empty-draft.md"
        empty_md.write_text("", encoding="utf-8")
        res_empty = _pipeline().ingest(str(empty_md), phased=True)
        assert res_empty.raw_text == ""

    def test_reading_exception_privacy_blocks_raw_input_in_message_cause_traceback_and_events(self, tmp_path):
        import traceback

        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            BaseReader,
            ReaderExecutionError,
        )
        from src.living_authenticity.knowledge.ingestion.readers.chat_input_reader import (
            ChatInputReader,
        )

        marker = "reading-privacy-sentinel-42"

        class EchoRuntimeErrorReader(ChatInputReader):
            def read_text(self, text: str) -> str:
                raise RuntimeError(f"boom near {marker}")

        class EchoReaderExecutionErrorReader(ChatInputReader):
            def read_text(self, text: str) -> str:
                raise ReaderExecutionError(
                    f"leaked {marker}",
                    error_code="custom_bad_code",
                    reader_id="forged_id",
                    reader_class="ForgedClass",
                    source_type="forged",
                )

        class EchoFileReaderExecutionErrorReader(BaseReader):
            reader_id = "echo_file_reader"
            supported_source_types = (".md",)

            def read(self, file_path: str) -> str:
                raise ReaderExecutionError(
                    f"file leaked {marker}",
                    error_code="custom_file_code",
                    reader_id="forged_file_id",
                    reader_class="ForgedFileClass",
                    source_type="forged_file",
                )

        # 1. Interactive text mode: RuntimeError and ReaderExecutionError
        for reader_inst, exc_type_name in (
            (EchoRuntimeErrorReader(), "RuntimeError"),
            (EchoReaderExecutionErrorReader(), "ReaderExecutionError"),
        ):
            cls_name = type(reader_inst).__name__
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.reader_registry.register("chat_input", reader_inst)

            with pytest.raises(ReaderExecutionError) as exc_info:
                pipe.ingest_text(
                    f"Observation:\n{marker} should never appear in diagnostics.",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )

            err = exc_info.value
            assert str(err) == f"Reader '{cls_name}' failed during reading ({exc_type_name})"
            assert marker not in str(err)
            assert marker not in repr(err)
            assert err.__cause__ is None
            assert err.__context__ is None
            assert err.error_code == "reader_execution_failed"
            assert err.operation == "reading"
            assert err.reader_id == "chat_input_reader"
            assert err.reader_class == cls_name
            assert err.source_type == "chat_input"
            tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            assert marker not in tb_text
            for ev in events:
                assert marker not in str(ev)
                assert "forged" not in str(ev)
            for obs_err in pipe.observer_errors:
                assert marker not in str(obs_err)

        # 2. File mode: ReaderExecutionError raised by file reader is also sanitized
        note_file = tmp_path / "echo_file.md"
        note_file.write_text(f"Observation:\n{marker}\n", encoding="utf-8")
        file_events = []
        file_pipe = _pipeline(stage_observer=file_events.append)
        file_pipe.reader_registry.register(".md", EchoFileReaderExecutionErrorReader())
        with pytest.raises(ReaderExecutionError) as file_exc_info:
            file_pipe.ingest(str(note_file), phased=True)

        f_err = file_exc_info.value
        assert str(f_err) == "Reader 'EchoFileReaderExecutionErrorReader' failed during reading (ReaderExecutionError)"
        assert marker not in str(f_err)
        assert marker not in repr(f_err)
        assert f_err.__cause__ is None
        assert f_err.__context__ is None
        assert f_err.error_code == "reader_execution_failed"
        assert f_err.operation == "reading"
        assert f_err.reader_id == "echo_file_reader"
        assert f_err.reader_class == "EchoFileReaderExecutionErrorReader"
        assert f_err.source_type == ".md"
        file_tb = "".join(traceback.format_exception(type(f_err), f_err, f_err.__traceback__))
        assert marker not in file_tb
        for ev in file_events:
            assert marker not in str(ev)
            assert "forged" not in str(ev)

    def test_ingest_file_reading_validates_str_output_and_omits_local_paths_from_reading_events(self, tmp_path):
        from typing import cast

        from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
            BaseReader,
            ReaderExecutionError,
        )

        note_file = tmp_path / "telemetry_note.md"
        note_file.write_text("Observation:\nChecking file reading telemetry privacy.\n", encoding="utf-8")
        events = []
        pipe = _pipeline(stage_observer=events.append)
        pipe.ingest(str(note_file), phased=True)

        reading_events = [e for e in events if e.get("operation") == "reading"]
        assert [(e.get("phase")) for e in reading_events] == ["started", "completed"]
        completed_ev = reading_events[1]
        assert completed_ev["reader"] == "MarkdownReader"
        assert completed_ev["source_type"] == ".md"
        assert completed_ev["raw_length"] == len("Observation:\nChecking file reading telemetry privacy.\n")
        for ev in reading_events:
            assert str(tmp_path) not in str(ev)
            assert "source" not in ev

        class NonStrFileReader(BaseReader):
            reader_id = "nonstr_file_reader"
            supported_source_types = (".md",)

            def read(self, file_path: str) -> str:
                return cast(str, 98765)

        bad_pipe = _pipeline()
        bad_pipe.reader_registry.register(".md", NonStrFileReader())
        with pytest.raises(ReaderExecutionError) as exc_info:
            bad_pipe.ingest(str(note_file), phased=True)
        assert exc_info.value.error_code == "reader_execution_failed"
        assert exc_info.value.__cause__ is None

    def test_cleaning_produces_minimal_cleaning_result_and_preserves_multi_concept_separation(self):
        from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
            CleaningResult,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        captured: list[CleaningResult] = []
        pipe = _pipeline()
        orig_clean_exec = pipe._execute_cleaning

        def _spy_exec_cleaning(*args, **kwargs):
            res = orig_clean_exec(*args, **kwargs)
            captured.append(res)
            return res

        pipe._execute_cleaning = _spy_exec_cleaning  # type: ignore[method-assign]

        prov = InputProvenance(
            input_id="inp-clean-01",
            input_hash="c" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=120,
            char_length=120,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-clean-01",
            input_type="text",
        )
        raw = (
            "Observation:   \r\n"
            "First independent observation about sustained pressure.\r\n\r\n\r\n"
            "Concept:\r\n"
            "Second independent concept defining calmness clearly.\r\n"
        )
        result = pipe.ingest_text(
            raw,
            source="chat_input:inp-clean-01",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert not hasattr(result, "cleaning")
        assert len(captured) == 1
        cr = captured[0]
        assert isinstance(cr, CleaningResult)
        assert cr.reading.raw_text == raw
        assert cr.cleaned_text == result.cleaned_text
        assert cr.cleaned_char_count == len(result.cleaned_text)
        assert cr.preservation_verified is True
        assert cr.reading.input_id == "inp-clean-01"
        assert cr.reading.input_hash == "c" * 64
        # Downstream multi-artifact separation preserved without merging
        assert len(result.knowledge_units) == 2
        assert "First independent observation" in result.knowledge_units[0].original_text
        assert "Second independent concept" in result.knowledge_units[1].original_text
        for unit in result.knowledge_units:
            assert unit.input_id == "inp-clean-01"
            assert unit.input_hash == "c" * 64

    def test_cleaning_contract_and_preservation_failures_fail_closed(self, tmp_path):
        from typing import cast

        from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
            Cleaner,
            CleaningError,
        )

        class DropContentCleaner(Cleaner):
            def clean(self, text: str) -> str:
                return "Observation:\n"

        class MergeBlocksCleaner(Cleaner):
            def clean(self, text: str) -> str:
                return text.replace("\n\n", "\n")

        class EmptyCleaner(Cleaner):
            def clean(self, text: str) -> str:
                return "   \n  "

        class NonStrCleaner(Cleaner):
            def clean(self, text: str) -> str:
                return cast(str, 12345)

        class NonCallableCleaner(Cleaner):
            pass

        nc = NonCallableCleaner()
        setattr(nc, "clean", None)

        sample = "Observation:\nFirst concept line.\n\nConcept:\nSecond concept line.\n"
        for bad_cleaner, expected_code in (
            (DropContentCleaner(), "cleaning_content_loss"),
            (MergeBlocksCleaner(), "cleaning_content_loss"),
            (EmptyCleaner(), "cleaning_content_loss"),
            (NonStrCleaner(), "cleaning_failed"),
            (nc, "cleaning_failed"),
        ):
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.cleaner = bad_cleaner
            with pytest.raises(CleaningError) as exc_info:
                pipe.ingest_text(
                    sample,
                    source="chat_input:inp-bad-clean",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert err.error_code == expected_code
            assert err.operation == "cleaning"
            assert err.reader_id == "chat_input_reader"
            ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
            assert ops == [
                ("reader_selection", "started"),
                ("reader_selection", "completed"),
                ("reading", "started"),
                ("reading", "completed"),
                ("cleaning", "started"),
                ("cleaning", "failed"),
            ]
            assert not any(e.get("operation") == "normalization" for e in events)

        # File-mode empty .md draft remains compatible and cleaning events omit local paths
        empty_md = tmp_path / "empty-draft.md"
        empty_md.write_text("", encoding="utf-8")
        file_events = []
        file_pipe = _pipeline(stage_observer=file_events.append)
        res_empty = file_pipe.ingest(str(empty_md), phased=True)
        assert res_empty.cleaned_text == ""
        cleaning_events = [e for e in file_events if e.get("operation") == "cleaning"]
        assert [e.get("phase") for e in cleaning_events] == ["started", "completed"]
        for ev in cleaning_events:
            assert str(tmp_path) not in str(ev)
            assert "source" not in ev

    def test_cleaning_exception_privacy_blocks_raw_input_and_forged_metadata(self):
        import traceback

        from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
            Cleaner,
            CleaningError,
        )

        marker = "cleaning-privacy-test-marker"

        class EchoRuntimeCleaner(Cleaner):
            def clean(self, text: str) -> str:
                raise RuntimeError(f"boom near {marker}")

        class EchoForgedCleaningErrorCleaner(Cleaner):
            def clean(self, text: str) -> str:
                raise CleaningError(
                    f"leaked {marker}",
                    error_code="forged_code",
                    reader_id="forged_id",
                    reader_class="ForgedClass",
                    source_type="forged_source",
                )

        for bad_cleaner, exc_type_name in (
            (EchoRuntimeCleaner(), "RuntimeError"),
            (EchoForgedCleaningErrorCleaner(), "CleaningError"),
        ):
            cls_name = type(bad_cleaner).__name__
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.cleaner = bad_cleaner
            with pytest.raises(CleaningError) as exc_info:
                pipe.ingest_text(
                    f"Observation:\n{marker} should never appear in diagnostics.",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert str(err) == f"Cleaner '{cls_name}' failed during cleaning ({exc_type_name})"
            assert marker not in str(err)
            assert marker not in repr(err)
            assert err.__cause__ is None
            assert err.__context__ is None
            assert err.error_code == "cleaning_failed"
            assert err.operation == "cleaning"
            assert err.reader_id == "chat_input_reader"
            assert err.reader_class == "ChatInputReader"
            assert err.source_type == "chat_input"
            tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            assert marker not in tb_text
            for ev in events:
                assert marker not in str(ev)
                assert "forged" not in str(ev)
            for obs_err in pipe.observer_errors:
                assert marker not in str(obs_err)


class TestNormalizationSubstage:
    """Focused tests for Stage 2 — Normalization contract, privacy, and handoff."""

    def test_normalization_order_handoff_telemetry_and_unchanged_public_result(self):
        from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
            NormalizationResult,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        events = []
        captured = []
        pipe = _pipeline(stage_observer=events.append)
        orig_norm_exec = pipe._execute_normalization

        def _spy_exec_normalization(*args, **kwargs):
            res = orig_norm_exec(*args, **kwargs)
            captured.append(res)
            return res

        pipe._execute_normalization = _spy_exec_normalization  # type: ignore[method-assign]

        parsed_inputs = []
        assert pipe.parser is not None
        orig_parse = pipe.parser.parse

        def _spy_parse(text: str):
            parsed_inputs.append(text)
            return orig_parse(text)

        pipe.parser.parse = _spy_parse  # type: ignore[method-assign]

        prov = InputProvenance(
            input_id="inp-norm-01",
            input_hash="d" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=90,
            char_length=90,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-norm-01",
            input_type="text",
        )
        marker = "norm-order-privacy-marker"
        raw = f"Observation:   \r\n{marker}   with   multiple   spaces.\r\n"
        result = pipe.ingest_text(
            raw,
            source="chat_input:inp-norm-01",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )

        # Public IngestionResult stays unchanged
        assert not hasattr(result, "normalization")
        assert result.raw_text == raw
        assert result.cleaned_text == f"Observation:\n{marker}   with   multiple   spaces.\n"
        assert result.normalized_text == f"Observation:\n{marker} with multiple spaces.\n"
        assert result.normalized_text is not None
        assert parsed_inputs == [result.normalized_text]

        # Internal NormalizationResult handoff
        assert len(captured) == 1
        nr = captured[0]
        assert isinstance(nr, NormalizationResult)
        assert nr.normalized_text == result.normalized_text
        assert nr.normalized_char_count == len(result.normalized_text)
        assert nr.preservation_verified is True
        assert nr.cleaning.reading.input_id == "inp-norm-01"
        assert nr.cleaning.reading.input_hash == "d" * 64

        ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
        assert ops[:10] == [
            ("reader_selection", "started"),
            ("reader_selection", "completed"),
            ("reading", "started"),
            ("reading", "completed"),
            ("cleaning", "started"),
            ("cleaning", "completed"),
            ("normalization", "started"),
            ("normalization", "completed"),
            ("parsing", "started"),
            ("parsing", "completed"),
        ]

        norm_done = next(
            e for e in events
            if e.get("stage") == "ingestion"
            and e.get("operation") == "normalization"
            and e.get("phase") == "completed"
        )
        assert norm_done["normalized_length"] == len(result.normalized_text)
        assert norm_done["reader_id"] == "chat_input_reader"
        assert norm_done["reader"] == "ChatInputReader"
        assert norm_done["source_type"] == "chat_input"
        assert norm_done["input_id"] == "inp-norm-01"
        assert norm_done["input_hash"] == "d" * 64
        assert "Unicode" not in norm_done["message"]
        assert "intra-line spaces refined" in norm_done["message"]
        assert marker not in str(norm_done)

    def test_normalizer_none_preserves_pass_through_and_emits_no_normalization_events(self):
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        events = []
        pipe = _pipeline(stage_observer=events.append)
        pipe.normalizer = None

        parsed_inputs = []
        assert pipe.parser is not None
        orig_parse = pipe.parser.parse

        def _spy_parse(text: str):
            parsed_inputs.append(text)
            return orig_parse(text)

        pipe.parser.parse = _spy_parse  # type: ignore[method-assign]
        prov = InputProvenance(
            input_id="inp-norm-none",
            input_hash="c" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=30,
            char_length=30,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-norm-none",
            input_type="text",
        )

        result = pipe.ingest_text(
            "Observation:\nAlpha   Beta.\n",
            source="chat_input:inp-norm-none",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert result.normalized_text is None
        assert parsed_inputs == [result.cleaned_text]
        assert not any(e.get("operation") == "normalization" for e in events)

    def test_normalization_contract_and_conformance_failures_fail_closed(self, tmp_path):
        from typing import cast

        from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
            NormalizationError,
            Normalizer,
        )

        class DropContentNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                return "Observation:\n"

        class UncollapsedNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                return text

        class ExpandSpacesNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                return text.replace("First concept", "First  concept")

        class EmptyNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                return "   \n  "

        class NonStrNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                return cast(str, 12345)

        class NonCallableNormalizer(Normalizer):
            pass

        nn = NonCallableNormalizer()
        setattr(nn, "normalize", None)

        sample = "Observation:\nFirst   concept   line.\n"
        for bad_normalizer, expected_code in (
            (DropContentNormalizer(), "normalization_content_loss"),
            (UncollapsedNormalizer(), "normalization_content_loss"),
            (ExpandSpacesNormalizer(), "normalization_content_loss"),
            (EmptyNormalizer(), "normalization_content_loss"),
            (NonStrNormalizer(), "normalization_failed"),
            (nn, "normalization_failed"),
        ):
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.normalizer = bad_normalizer
            with pytest.raises(NormalizationError) as exc_info:
                pipe.ingest_text(
                    sample,
                    source="chat_input:inp-bad-norm",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert err.error_code == expected_code
            assert err.operation == "normalization"
            assert err.reader_id == "chat_input_reader"
            ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
            assert ops == [
                ("reader_selection", "started"),
                ("reader_selection", "completed"),
                ("reading", "started"),
                ("reading", "completed"),
                ("cleaning", "started"),
                ("cleaning", "completed"),
                ("normalization", "started"),
                ("normalization", "failed"),
            ]
            assert not any(e.get("operation") == "parsing" for e in events)

        # File-mode empty .md draft remains compatible and normalization events omit local paths
        empty_md = tmp_path / "empty-draft.md"
        empty_md.write_text("", encoding="utf-8")
        file_events = []
        file_pipe = _pipeline(stage_observer=file_events.append)
        res_empty = file_pipe.ingest(str(empty_md), phased=True)
        assert res_empty.normalized_text == ""
        norm_events = [e for e in file_events if e.get("operation") == "normalization"]
        assert [e.get("phase") for e in norm_events] == ["started", "completed"]
        for ev in norm_events:
            assert str(tmp_path) not in str(ev)
            assert "source" not in ev

    def test_normalization_exception_privacy_blocks_raw_input_and_forged_metadata(self):
        import traceback

        from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
            NormalizationError,
            Normalizer,
        )

        marker = "normalization-privacy-test-marker"

        class EchoRuntimeNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                raise RuntimeError(f"boom near {marker}")

        class EchoCustomNormErrorNormalizer(Normalizer):
            def normalize(self, text: str) -> str:
                raise NormalizationError(
                    f"leaked {marker}",
                    error_code="forged_code",
                    reader_id="forged_id",
                    reader_class="ForgedClass",
                    source_type="forged_source",
                )

        for bad_normalizer, exc_type_name in (
            (EchoRuntimeNormalizer(), "RuntimeError"),
            (EchoCustomNormErrorNormalizer(), "NormalizationError"),
        ):
            cls_name = type(bad_normalizer).__name__
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.normalizer = bad_normalizer
            with pytest.raises(NormalizationError) as exc_info:
                pipe.ingest_text(
                    f"Observation:\n{marker} should never appear in diagnostics.",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert str(err) == f"Normalizer '{cls_name}' failed during normalization ({exc_type_name})"
            assert marker not in str(err)
            assert marker not in repr(err)
            assert err.__cause__ is None
            assert err.__context__ is None
            assert err.error_code == "normalization_failed"
            assert err.operation == "normalization"
            assert err.reader_id == "chat_input_reader"
            assert err.reader_class == "ChatInputReader"
            assert err.source_type == "chat_input"
            tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            assert marker not in tb_text
            for ev in events:
                assert marker not in str(ev)
                assert "forged_code" not in str(ev)
                assert "forged_id" not in str(ev)
                assert "ForgedClass" not in str(ev)
                assert "forged_source" not in str(ev)
            for obs_err in pipe.observer_errors:
                assert marker not in str(obs_err)

    def test_normalization_attribute_lookup_exceptions_are_sanitized_and_attributed(self):
        import traceback

        from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
            NormalizationError,
        )

        marker = "norm-attr-lookup-privacy-marker"

        class ThrowingPropertyNormalizer:
            @property
            def normalize(self):
                raise RuntimeError(f"property boom {marker}")

        class ThrowingGetAttrRuntimeNormalizer:
            def __getattr__(self, name: str):
                if name == "normalize":
                    raise RuntimeError(f"getattr boom {marker}")
                raise AttributeError(name)

        class ThrowingGetAttrNormErrorNormalizer:
            def __getattr__(self, name: str):
                if name == "normalize":
                    raise NormalizationError(
                        f"forged attr {marker}",
                        error_code="forged_code",
                        reader_id="forged_id",
                        reader_class="ForgedClass",
                        source_type="forged_source",
                    )
                raise AttributeError(name)

        for bad_obj, exc_type_name in (
            (ThrowingPropertyNormalizer(), "RuntimeError"),
            (ThrowingGetAttrRuntimeNormalizer(), "RuntimeError"),
            (ThrowingGetAttrNormErrorNormalizer(), "NormalizationError"),
        ):
            cls_name = type(bad_obj).__name__
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.normalizer = bad_obj  # type: ignore[assignment]
            with pytest.raises(NormalizationError) as exc_info:
                pipe.ingest_text(
                    f"Observation:\n{marker} should never escape attribute lookup.",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert str(err) == f"Normalizer '{cls_name}' failed during normalization ({exc_type_name})"
            assert marker not in str(err)
            assert marker not in repr(err)
            assert err.__cause__ is None
            assert err.__context__ is None
            assert err.error_code == "normalization_failed"
            assert err.operation == "normalization"
            assert err.reader_id == "chat_input_reader"
            assert err.reader_class == "ChatInputReader"
            assert err.source_type == "chat_input"
            tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            assert marker not in tb_text
            ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
            assert ops == [
                ("reader_selection", "started"),
                ("reader_selection", "completed"),
                ("reading", "started"),
                ("reading", "completed"),
                ("cleaning", "started"),
                ("cleaning", "completed"),
                ("normalization", "started"),
                ("normalization", "failed"),
            ]
            assert not any(e.get("operation") == "parsing" for e in events)
            for ev in events:
                assert marker not in str(ev)
                assert "forged_code" not in str(ev)
                assert "forged_id" not in str(ev)
                assert "ForgedClass" not in str(ev)
                assert "forged_source" not in str(ev)
            for obs_err in pipe.observer_errors:
                assert marker not in str(obs_err)


class TestParsingSubstage:
    """Focused tests for Stage 2 — Parsing lifecycle, privacy, and handoff."""

    def test_parsing_order_handoff_telemetry_and_unchanged_public_result(self):
        from src.living_authenticity.knowledge.ingestion.parser.base_parser import (
            ParsingResult,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        events = []
        captured = []
        pipe = _pipeline(stage_observer=events.append)
        orig_parse_exec = pipe._execute_parsing

        def _spy_exec_parsing(*args, **kwargs):
            res = orig_parse_exec(*args, **kwargs)
            captured.append(res)
            return res

        pipe._execute_parsing = _spy_exec_parsing  # type: ignore[method-assign]

        captured_chunker_parsed = []

        class SpyChunker:
            def split(self, text: str, parsed=None):
                captured_chunker_parsed.append(parsed)
                return [text]

        pipe.chunker_registry.register("chat_input", SpyChunker())

        prov = InputProvenance(
            input_id="inp-parse-01",
            input_hash="e" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=120,
            char_length=120,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-parse-01",
            input_type="text",
        )
        marker = "parsing-order-privacy-marker"
        raw = (
            "---\n"
            "canonical_type: Core\n"
            "---\n\n"
            "# Main Heading\n\n"
            "Observation:\n"
            f"{marker} references [[Peace]] and #calm.\n"
        )
        result = pipe.ingest_text(
            raw,
            source="chat_input:inp-parse-01",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )

        # Public IngestionResult stays unchanged
        assert not hasattr(result, "parsing")
        assert result.parsed is not None
        assert result.parsed.note_type == "Observation"
        assert result.parsed.frontmatter["canonical_type"] == "Core"
        assert result.parsed.headings == [(1, "Main Heading")]
        assert captured_chunker_parsed == [result.parsed]

        # Internal ParsingResult handoff
        assert len(captured) == 1
        pr = captured[0]
        assert isinstance(pr, ParsingResult)
        assert pr.parsed is result.parsed
        assert pr.has_frontmatter is True
        assert pr.headings_count == 1
        assert pr.relations_count == 1
        assert pr.tags_count == 1
        assert pr.structural_issues_count == 0
        assert pr.reading.input_id == "inp-parse-01"
        assert pr.reading.input_hash == "e" * 64

        ops = [(e.get("operation"), e.get("phase")) for e in events if e.get("stage") == "ingestion"]
        assert ops[:14] == [
            ("reader_selection", "started"),
            ("reader_selection", "completed"),
            ("reading", "started"),
            ("reading", "completed"),
            ("cleaning", "started"),
            ("cleaning", "completed"),
            ("normalization", "started"),
            ("normalization", "completed"),
            ("parsing", "started"),
            ("parsing", "completed"),
            ("metadata_extraction", "started"),
            ("metadata_extraction", "completed"),
            ("chunking", "started"),
            ("chunking", "completed"),
        ]

        parse_done = next(
            e for e in events
            if e.get("stage") == "ingestion"
            and e.get("operation") == "parsing"
            and e.get("phase") == "completed"
        )
        assert parse_done["note_type"] == "Observation"
        assert parse_done["relations_count"] == 1
        assert parse_done["tags_count"] == 1
        assert parse_done["headings_count"] == 1
        assert parse_done["has_frontmatter"] is True
        assert parse_done["structural_issues_count"] == 0
        assert parse_done["reader_id"] == "chat_input_reader"
        assert parse_done["reader"] == "ChatInputReader"
        assert parse_done["source_type"] == "chat_input"
        assert parse_done["input_id"] == "inp-parse-01"
        assert parse_done["input_hash"] == "e" * 64
        assert marker not in str(parse_done)

    def test_parser_none_preserves_pass_through_and_emits_no_parsing_events(self):
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        events = []
        pipe = _pipeline(stage_observer=events.append)
        pipe.parser = None
        prov = InputProvenance(
            input_id="inp-parse-none",
            input_hash="d" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=35,
            char_length=35,
            timestamp="2026-12-30T00:00:00Z",
            operating_mode="examples",
            run_id="run-parse-none",
            input_type="text",
        )

        result = pipe.ingest_text(
            "Observation:\nAlpha Beta paragraph.\n",
            source="chat_input:inp-parse-none",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert result.parsed is None
        assert len(result.knowledge_units) >= 1
        assert not any(e.get("operation") == "parsing" for e in events)

    def test_file_mode_empty_md_compatible_and_path_free_parsing_telemetry(self, tmp_path):
        empty_md = tmp_path / "empty-draft.md"
        empty_md.write_text("", encoding="utf-8")
        file_events = []
        file_pipe = _pipeline(stage_observer=file_events.append)
        res_empty = file_pipe.ingest(str(empty_md), phased=True)
        assert res_empty.parsed is not None
        assert res_empty.parsed.note_type == ""
        parse_events = [e for e in file_events if e.get("operation") == "parsing"]
        assert [e.get("phase") for e in parse_events] == ["started", "completed"]
        for ev in parse_events:
            assert str(tmp_path) not in str(ev)
            assert "source" not in ev

    def test_parsing_all_failure_modes_fail_closed_isolated_and_halt_before_chunking(self):
        import traceback
        from typing import cast

        from src.living_authenticity.knowledge.ingestion.parser.base_parser import (
            BaseParser,
            ParsingError,
        )
        from src.living_authenticity.knowledge.ingestion.parser.parsed_note import ParsedNote

        marker = "parsing-privacy-test-marker"

        class NonCallableParser:
            parse = None

        class InvalidOutputParser(BaseParser):
            def parse(self, text: str) -> ParsedNote:
                return cast(ParsedNote, {"not": "a parsed note"})

        class EchoRuntimeParser(BaseParser):
            def parse(self, text: str) -> ParsedNote:
                raise RuntimeError(f"parse boom {marker}")

        class EchoCustomParseErrorParser(BaseParser):
            def parse(self, text: str) -> ParsedNote:
                raise ParsingError(
                    f"forged parse leak {marker}",
                    error_code="forged_code",
                    reader_id="forged_id",
                    reader_class="ForgedClass",
                    source_type="forged_source",
                )

        class ThrowingPropertyParser:
            @property
            def parse(self):
                raise RuntimeError(f"property boom {marker}")

        class ThrowingGetAttrRuntimeParser:
            def __getattr__(self, name: str):
                if name == "parse":
                    raise RuntimeError(f"getattr boom {marker}")
                raise AttributeError(name)

        class ThrowingGetAttrParseErrorParser:
            def __getattr__(self, name: str):
                if name == "parse":
                    raise ParsingError(
                        f"forged attr leak {marker}",
                        error_code="forged_code",
                        reader_id="forged_id",
                        reader_class="ForgedClass",
                        source_type="forged_source",
                    )
                raise AttributeError(name)

        cases = [
            (NonCallableParser(), "parsing_failed", None),
            (InvalidOutputParser(), "parsing_invalid_output", None),
            (EchoRuntimeParser(), "parsing_failed", "RuntimeError"),
            (EchoCustomParseErrorParser(), "parsing_failed", "ParsingError"),
            (ThrowingPropertyParser(), "parsing_failed", "RuntimeError"),
            (ThrowingGetAttrRuntimeParser(), "parsing_failed", "RuntimeError"),
            (ThrowingGetAttrParseErrorParser(), "parsing_failed", "ParsingError"),
        ]

        for bad_parser, expected_code, exc_type_name in cases:
            cls_name = type(bad_parser).__name__
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.parser = bad_parser  # type: ignore[assignment]
            with pytest.raises(ParsingError) as exc_info:
                pipe.ingest_text(
                    f"Observation:\n{marker} must never escape parsing failures.",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            if exc_type_name is not None:
                assert str(err) == f"Parser '{cls_name}' failed during parsing ({exc_type_name})"
            assert err.error_code == expected_code
            assert err.operation == "parsing"
            assert err.reader_id == "chat_input_reader"
            assert err.reader_class == "ChatInputReader"
            assert err.source_type == "chat_input"
            assert err.__cause__ is None
            assert err.__context__ is None
            assert marker not in str(err)
            assert marker not in repr(err)
            tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            assert marker not in tb_text

            parse_failed_evs = [
                e for e in events
                if e.get("stage") == "ingestion"
                and e.get("operation") == "parsing"
                and e.get("phase") == "failed"
            ]
            assert len(parse_failed_evs) == 1
            assert parse_failed_evs[0]["error_code"] == expected_code
            assert not any(
                e.get("operation") == "parsing" and e.get("phase") == "completed"
                for e in events
            )
            assert not any(e.get("operation") == "chunking" for e in events)
            for ev in events:
                assert marker not in str(ev)
                assert "forged_code" not in str(ev)
                assert "forged_id" not in str(ev)
                assert "ForgedClass" not in str(ev)
                assert "forged_source" not in str(ev)
            for obs_err in pipe.observer_errors:
                assert marker not in str(obs_err)

    def test_parsing_malformed_parsed_note_fields_fail_closed_without_leak(self):
        import traceback
        from typing import cast

        from src.living_authenticity.knowledge.ingestion.parser.base_parser import (
            BaseParser,
            ParsingError,
        )
        from src.living_authenticity.knowledge.ingestion.parser.parsed_note import ParsedNote

        marker = "parsing-malformed-note-marker"

        class ExplodingLenBool:
            def __len__(self) -> int:
                raise RuntimeError(f"len boom {marker}")

            def __bool__(self) -> bool:
                raise RuntimeError(f"bool boom {marker}")

        class ExplodingList(list):
            def __len__(self) -> int:
                raise RuntimeError(f"list len boom {marker}")

            def __bool__(self) -> bool:
                raise RuntimeError(f"list bool boom {marker}")

        class ExplodingDict(dict):
            def __bool__(self) -> bool:
                raise RuntimeError(f"dict bool boom {marker}")

        class ThrowingFieldParsedNote(ParsedNote):
            @property
            def relations(self) -> list[str]:
                raise RuntimeError(f"prop boom {marker}")

            @relations.setter
            def relations(self, value: list[str]) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
                pass

        def _base_note(**overrides) -> ParsedNote:
            kwargs: dict[str, object] = {
                "note_type": "Observation",
                "title": "Sample",
                "body": "Body text.",
                "relations": [],
                "tags": [],
                "headings": [],
                "frontmatter": {},
                "structural_issues": [],
            }
            kwargs.update(overrides)
            return ParsedNote(**kwargs)  # type: ignore[arg-type]

        uninitialized = object.__new__(ParsedNote)
        malformed_notes: list[ParsedNote] = [
            _base_note(note_type=123),
            _base_note(title=None),
            _base_note(body=42),
            _base_note(relations=123),
            _base_note(relations="Peace"),
            _base_note(relations=[123]),
            _base_note(tags=None),
            _base_note(tags=42),
            _base_note(headings="not-a-list"),
            _base_note(headings=[(0, "bad-level")]),
            _base_note(headings=[(True, "bool-level")]),
            _base_note(headings=[(1, 999)]),
            _base_note(headings=[("1", "str-level")]),
            _base_note(frontmatter=["list", "not", "dict"]),
            _base_note(frontmatter=None),
            _base_note(structural_issues="unclosed_frontmatter"),
            _base_note(structural_issues=[None]),
            _base_note(relations=ExplodingLenBool()),
            _base_note(frontmatter=ExplodingLenBool()),
            _base_note(tags=ExplodingList(["ok"])),
            _base_note(structural_issues=ExplodingList(["ok"])),
            _base_note(frontmatter=ExplodingDict({"a": 1})),
            ThrowingFieldParsedNote(note_type="Observation", title="T", body="B"),
            cast(ParsedNote, uninitialized),
        ]

        class ReturningParser(BaseParser):
            def __init__(self, output: ParsedNote) -> None:
                self._output = output

            def parse(self, text: str) -> ParsedNote:
                return self._output

        for bad_note in malformed_notes:
            events = []
            pipe = _pipeline(stage_observer=events.append)
            pipe.parser = ReturningParser(bad_note)
            with pytest.raises(ParsingError) as exc_info:
                pipe.ingest_text(
                    f"Observation:\n{marker} malformed parsed note content.",
                    kind="chat_input",
                    phased=True,
                    interactive_only=True,
                )
            err = exc_info.value
            assert err.error_code == "parsing_invalid_output"
            assert err.operation == "parsing"
            assert err.reader_id == "chat_input_reader"
            assert err.reader_class == "ChatInputReader"
            assert err.source_type == "chat_input"
            assert err.__cause__ is None
            assert err.__context__ is None
            assert marker not in str(err)
            assert marker not in repr(err)
            tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            assert marker not in tb_text

            parse_failed_evs = [
                e for e in events
                if e.get("stage") == "ingestion"
                and e.get("operation") == "parsing"
                and e.get("phase") == "failed"
            ]
            assert len(parse_failed_evs) == 1
            assert parse_failed_evs[0]["error_code"] == "parsing_invalid_output"
            assert not any(
                e.get("operation") == "parsing" and e.get("phase") == "completed"
                for e in events
            )
            assert not any(e.get("operation") == "chunking" for e in events)
            for ev in events:
                assert marker not in str(ev)
            for obs_err in pipe.observer_errors:
                assert marker not in str(obs_err)

    def test_metadata_extraction_precedes_chunking_and_single_object_travels_to_units(self):
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        events = []
        pipe = _pipeline(stage_observer=events.append)
        prov = InputProvenance(
            input_id="inp-meta-order-1",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=120,
            char_length=120,
            timestamp="2026-12-31T00:00:00Z",
            operating_mode="examples",
            run_id="run-meta-order-1",
            input_type="text",
        )
        text = (
            "Observation:\n"
            "First distinct unit regarding metadata ordering and traceability.\n\n"
            "Observation:\n"
            "Second distinct unit verifying shared NoteMetadata reference.\n\n"
            "Origin:\nPersonal\n"
        )
        res = pipe.ingest_text(
            text,
            source="chat_input:inp-meta-order-1",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
            registration_date="2026-12-31",
        )

        # Event ordering: metadata_extraction completes BEFORE chunking starts
        op_phases = [
            (e.get("operation"), e.get("phase"))
            for e in events
            if e.get("stage") == "ingestion"
        ]
        meta_done_idx = op_phases.index(("metadata_extraction", "completed"))
        chunk_start_idx = op_phases.index(("chunking", "started"))
        assert meta_done_idx < chunk_start_idx

        # chunk_count is None when metadata_extraction completes, then filled by chunking
        meta_done_ev = next(
            e for e in events
            if e.get("operation") == "metadata_extraction" and e.get("phase") == "completed"
        )
        assert meta_done_ev["chunk_count"] is None
        assert "chunk_count" in meta_done_ev["pending_fields"]
        assert res.note_metadata is not None
        assert res.note_metadata.chunk_count == len(res.chunks)
        assert res.metadata["chunk_count"] == len(res.chunks)
        assert res.metadata["metadata_summary"]["chunk_count"] == len(res.chunks)
        assert "chunk_count" not in res.metadata["metadata_summary"]["pending_fields"]

        # One frozen NoteMetadata object travels unchanged to every KnowledgeUnit
        assert len(res.knowledge_units) == 2
        for unit in res.knowledge_units:
            assert unit.note_metadata is res.note_metadata
            assert unit.note_metadata.input_id == "inp-meta-order-1"

        # Date injection affects no ID or hash
        res_other_date = pipe.ingest_text(
            text,
            source="chat_input:inp-meta-order-1",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
            registration_date="2025-01-01",
        )
        assert res_other_date.note_metadata is not None
        assert res_other_date.note_metadata.registration_date == "2025-01-01"
        assert res_other_date.metadata["input_id"] == res.metadata["input_id"]
        assert res_other_date.metadata["input_hash"] == res.metadata["input_hash"]
        assert [u.id for u in res_other_date.knowledge_units] == [u.id for u in res.knowledge_units]

    def test_metadata_fail_closed_missing_provenance_and_exception_privacy(self):
        import traceback
        from typing import Any, cast

        from src.living_authenticity.knowledge.ingestion.metadata.extractor import (
            MetadataExtractionError,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        # 1. interactive_only=True without input_provenance stops with missing_input_provenance
        events = []
        pipe = _pipeline(stage_observer=events.append)
        with pytest.raises(MetadataExtractionError) as exc_info:
            pipe.ingest_text(
                "Observation:\nMissing provenance must fail closed in interactive mode.",
                kind="chat_input",
                phased=True,
                interactive_only=True,
            )
        assert exc_info.value.error_code == "missing_input_provenance"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert not any(e.get("operation") == "chunking" for e in events)
        assert not any(
            e.get("operation") == "metadata_extraction" and e.get("phase") == "completed"
            for e in events
        )

        # 2. Custom throwing extractor never leaks raw exception text or chains context
        marker = "meta-secret-exception-marker"
        prov = InputProvenance(
            input_id="inp-meta-err-1",
            input_hash="b" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=40,
            char_length=40,
            timestamp="2026-12-31T00:00:00Z",
            operating_mode="examples",
            run_id="run-meta-err-1",
            input_type="text",
        )

        class ThrowingMetaExtractor:
            def extract(self, *args, **kwargs):
                raise RuntimeError(f"leaked {marker}")

        events2 = []
        pipe2 = _pipeline(stage_observer=events2.append)
        pipe2.metadata_extractor = cast(Any, ThrowingMetaExtractor())
        with pytest.raises(MetadataExtractionError) as exc_info2:
            pipe2.ingest_text(
                f"Observation:\n{marker} body text.",
                kind="chat_input",
                input_provenance=prov,
                phased=True,
                interactive_only=True,
            )
        err2 = exc_info2.value
        assert err2.error_code == "metadata_extraction_failed"
        assert err2.__cause__ is None
        assert err2.__context__ is None
        assert marker not in str(err2)
        tb_text = "".join(traceback.format_exception(type(err2), err2, err2.__traceback__))
        assert marker not in tb_text
        for ev in events2:
            assert marker not in str(ev)

        # 3. Throwing attribute lookup on extractor fails closed & sanitized
        class ThrowingAttrMetaExtractor:
            @property
            def extract(self):
                raise RuntimeError(f"attr leak {marker}")

        pipe3 = _pipeline(stage_observer=[].append)
        pipe3.metadata_extractor = cast(Any, ThrowingAttrMetaExtractor())
        with pytest.raises(MetadataExtractionError) as exc_info3:
            pipe3.ingest_text(
                f"Observation:\n{marker} body text.",
                kind="chat_input",
                input_provenance=prov,
                phased=True,
                interactive_only=True,
            )
        assert exc_info3.value.error_code == "metadata_extraction_failed"
        assert exc_info3.value.__cause__ is None
        assert exc_info3.value.__context__ is None
        assert marker not in str(exc_info3.value)

        # 4. Non-dict return value fails closed with metadata_invalid_output
        class InvalidOutputMetaExtractor:
            def extract(self, *args, **kwargs):
                return f"bad-output-{marker}"

        pipe4 = _pipeline(stage_observer=[].append)
        pipe4.metadata_extractor = cast(Any, InvalidOutputMetaExtractor())
        with pytest.raises(MetadataExtractionError) as exc_info4:
            pipe4.ingest_text(
                f"Observation:\n{marker} body text.",
                kind="chat_input",
                input_provenance=prov,
                phased=True,
                interactive_only=True,
            )
        assert exc_info4.value.error_code == "metadata_invalid_output"
        assert marker not in str(exc_info4.value)

    def test_open_questions_create_no_knowledge_unit_and_count_only_in_summary(self):
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        pipe = _pipeline()
        prov = InputProvenance(
            input_id="inp-open-q-1",
            input_hash="c" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=100,
            char_length=100,
            timestamp="2026-12-31T00:00:00Z",
            operating_mode="examples",
            run_id="run-open-q-1",
            input_type="text",
        )
        question_marker = "private-question-never-a-unit"
        text = (
            "Observation:\n"
            "Sustained noise degrades short-term conceptual synthesis.\n\n"
            "پرسش‌های باز:\n"
            f"- {question_marker}?\n"
        )
        res = pipe.ingest_text(
            text,
            source="chat_input:inp-open-q-1",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert res.note_metadata is not None
        assert res.note_metadata.open_questions == (f"{question_marker}?",)
        assert res.metadata["metadata_summary"]["has_open_questions"] is True
        assert res.metadata["metadata_summary"]["open_questions_count"] == 1
        assert question_marker not in str(res.metadata["metadata_summary"])
        assert len(res.knowledge_units) == 1
        assert question_marker not in res.knowledge_units[0].original_text
        assert question_marker not in res.knowledge_units[0].meaning

        # Questions-only input:
        # - interactive_only=True fails closed with chunking_empty_content ("main text is empty")
        # - interactive_only=False preserves empty-content compatibility with zero units
        from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
            ChunkingError,
        )

        only_q_text = f"Open questions:\n{question_marker}?\n"
        with pytest.raises(ChunkingError) as q_exc:
            pipe.ingest_text(
                only_q_text,
                source="chat_input:inp-open-q-2",
                kind="chat_input",
                input_provenance=prov,
                phased=True,
                interactive_only=True,
            )
        assert q_exc.value.error_code == "chunking_empty_content"
        assert "main text is empty" in str(q_exc.value).lower()
        assert q_exc.value.__cause__ is None
        assert q_exc.value.__context__ is None

        res_only_q = pipe.ingest_text(
            only_q_text,
            source="chat_input:inp-open-q-2",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=False,
        )
        assert res_only_q.knowledge_units == []
        assert res_only_q.chunk_records == []
        assert res_only_q.note_metadata is not None
        assert res_only_q.note_metadata.chunk_count == 0
        assert res_only_q.note_metadata.open_questions == (f"{question_marker}?",)

    @pytest.mark.parametrize(
        "label,value,forbidden_marker",
        [
            ("Tags", "#awareness", "#awareness"),
            ("تگ‌ها", "#آگاهی", "#آگاهی"),
            ("Origin", "External: sample-source-marker", "sample-source-marker"),
            ("منشأ", "خارجی: منبع-آزمایشی", "منبع-آزمایشی"),
            ("Open questions", "Does this claim hold under noise?", "Does this claim hold under noise?"),
            ("پرسش‌های باز", "آیا این ادعا در شرایط فشار برقرار است؟", "آیا این ادعا در شرایط فشار برقرار است؟"),
        ],
    )
    def test_unlabeled_free_text_before_metadata_produces_knowledge_units(
        self, label, value, forbidden_marker
    ):
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        pipe = _pipeline()
        prov = InputProvenance(
            input_id="inp-unlabeled-meta-1",
            input_hash="d" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=120,
            char_length=120,
            timestamp="2026-12-31T00:00:00Z",
            operating_mode="examples",
            run_id="run-unlabeled-meta-1",
            input_type="text",
        )
        free_text = "Unlabeled empirical observation regarding sustained attention drift."
        text = f"{free_text}\n\n{label}:\n{value}\n"
        res = pipe.ingest_text(
            text,
            source="chat_input:inp-unlabeled-meta-1",
            kind="chat_input",
            input_provenance=prov,
            phased=True,
            interactive_only=True,
        )
        assert len(res.knowledge_units) >= 1
        assert any(free_text in u.meaning for u in res.knowledge_units)
        for u in res.knowledge_units:
            assert forbidden_marker not in u.meaning
            assert forbidden_marker not in u.original_text

    def test_chunking_custom_failure_isolated_and_summary_privacy(self):
        import traceback
        from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
            ChunkingError,
        )
        from src.living_authenticity.knowledge.input.processor import InputProvenance

        marker = "chunk-secret-exception-marker"
        prov = InputProvenance(
            input_id="inp-chunk-err-1",
            input_hash="e" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=50,
            char_length=50,
            timestamp="2026-12-31T00:00:00Z",
            operating_mode="examples",
            run_id="run-chunk-err-1",
            input_type="text",
        )

        class ThrowingChunker:
            def split(self, text: str) -> list[str]:
                raise RuntimeError(f"leaked {marker}")

        events = []
        pipe = _pipeline(stage_observer=events.append)
        pipe.chunker_registry.register("chat_input", ThrowingChunker())
        with pytest.raises(ChunkingError) as exc_info:
            pipe.ingest_text(
                f"Observation:\n{marker} body text.",
                kind="chat_input",
                input_provenance=prov,
                phased=True,
                interactive_only=True,
            )
        err = exc_info.value
        assert err.error_code == "chunking_failed"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert marker not in str(err)
        assert marker not in "".join(traceback.format_exception(type(err), err, err.__traceback__))
        assert not any(e.get("operation") == "extraction" for e in events)
        for ev in events:
            assert marker not in str(ev)


