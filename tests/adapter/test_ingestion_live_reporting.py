"""Tests for live Ingestion process event reporting, timeline consistency, and audit continuity."""
import json
from pathlib import Path

import pytest

from src.living_authenticity.adapter import Launcher
from src.living_authenticity.knowledge.ingestion.pipeline import IngestionPipeline


def test_live_run_emits_granular_ingestion_events(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root), "passed": str(audit_root / "passed"), "failed": str(audit_root / "failed")},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    valid_text = (
        "Observation:\n"
        "Researchers working under cognitive compression require reliable traceability "
        "and clear verification milestones across all stages of data ingestion and governance.\n\n"
        "Relations:\n"
        "[[Traceability]]\n"
        "[[Autonomy]]\n"
    )

    run_id = "run-ingestion-report-test"
    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="examples",
    )

    events = launcher.events.since(0)
    ingestion_events = [e for e in events if e.get("stage") == "ingestion"]

    assert len(ingestion_events) >= 8

    # First and last ingestion events are lifecycle boundary milestones
    assert ingestion_events[0]["kind"] == "stage_started"
    assert ingestion_events[-1]["kind"] == "stage_completed"

    # Middle events are granular, structured operational status events
    status_events = [e for e in ingestion_events if e["kind"] == "status"]
    operations = [e.get("operation") for e in status_events]

    expected_ops = [
        "reader_selection",
        "reading",
        "cleaning",
        "normalization",
        "parsing",
        "metadata_extraction",
        "chunking",
        "extraction",
    ]
    distinct_ops = list(dict.fromkeys(operations))
    assert distinct_ops == expected_ops

    # Verify phased telemetry: each canonical substage emits started then completed (at most once)
    for op in expected_ops:
        op_events = [e for e in status_events if e.get("operation") == op]
        assert len(op_events) == 2, f"Substage '{op}' must emit exactly started and completed phases"
        assert op_events[0]["phase"] == "started"
        assert op_events[1]["phase"] == "completed"

    assert operations.index("parsing") < operations.index("metadata_extraction")
    assert operations.index("metadata_extraction") < operations.index("chunking")

    # Verify that all events have run_id stamped
    for ev in ingestion_events:
        assert ev.get("run_id") == run_id

    # Verify real counts and descriptions on completed events
    reader_ev = next(e for e in status_events if e.get("operation") == "reader_selection" and e.get("phase") == "completed")
    assert "reader" in reader_ev
    assert reader_ev["reader"] == "ChatInputReader"

    reading_ev = next(e for e in status_events if e.get("operation") == "reading" and e.get("phase") == "completed")
    assert reading_ev["raw_length"] == len(valid_text)

    chunking_ev = next(e for e in status_events if e.get("operation") == "chunking" and e.get("phase") == "completed")
    assert chunking_ev["chunk_count"] >= 1

    parsing_ev = next(e for e in status_events if e.get("operation") == "parsing" and e.get("phase") == "completed")
    assert parsing_ev["note_type"] == "Observation"

    extraction_ev = next(e for e in status_events if e.get("operation") == "extraction" and e.get("phase") == "completed")
    assert extraction_ev["unit_count"] >= 1
    assert len(extraction_ev["unit_ids"]) >= 1


def test_unsupported_input_format_does_not_emit_ingestion_completion(tmp_path):
    launcher = Launcher(
        llm_config={"llm": {"provider": "disabled"}},
    )

    # Calling with unsupported source type fails at input boundary
    with pytest.raises(Exception):
        launcher.start_run(
            "Some valid text meeting minimum length boundaries for test.",
            source_type="file_upload",  # Unsupported source type
        )

    events = launcher.events.since(0)
    assert not any(e.get("stage") == "ingestion" for e in events)


def test_multi_unit_input_preserves_independent_provenance(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    multi_unit_text = (
        "Observation:\n"
        "First distinct knowledge observation regarding cognitive continuity and empirical observation in research.\n\n"
        "Concept:\n"
        "Second independent knowledge concept describing structural stability in knowledge governance systems.\n"
    )

    run_id = "run-multi-unit-test"
    launcher._run_thread(
        run_id=run_id,
        input_text=multi_unit_text,
        mode_value="examples",
    )

    events = launcher.events.since(0)
    extraction_ev = next(e for e in events if e.get("operation") == "extraction" and e.get("phase") == "completed")
    assert extraction_ev["unit_count"] == 2
    assert len(extraction_ev["unit_ids"]) == 2
    assert extraction_ev["unit_ids"][0] != extraction_ev["unit_ids"][1]


def test_audit_records_capture_ingestion_provenance(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    valid_text = (
        "Observation:\n"
        "Verifying that audit traceability connects query units to their original chat input source correctly.\n\n"
        "Relations:\n"
        "[[Traceability]]\n"
    )

    run_id = "run-audit-continuity-test"
    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="examples",
    )

    failed_log = audit_root / "failed" / "audit.jsonl"
    passed_log = audit_root / "passed" / "audit.jsonl"
    errors_log = audit_root / "errors" / "audit.jsonl"
    candidates = (errors_log, failed_log, passed_log)
    log_path = next((c for c in candidates if c.is_file()), None)
    assert log_path is not None, "At least one audit log candidate must exist"
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    matching = [r for r in records if r.get("run_id") == run_id]
    assert len(matching) >= 1
    record = matching[0]

    import hashlib
    assert record["query_source"].startswith("chat_input:inp-")
    assert record["query_unit_id"].startswith("ku-")
    expected_hash = hashlib.sha256(valid_text.encode("utf-8")).hexdigest()
    assert record["input_hash"] == expected_hash
    assert record["input_hash_source"] == "input_provenance"
    assert record["query_source"] == f"chat_input:inp-{expected_hash[:12]}"
    assert any("query:ku-" in p for p in record.get("provenance", []))


def test_audit_trace_distinguishes_unit_fallback_hash():
    import hashlib
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.integration.unit_loop import _trace_for_audit

    unit_with_prov = KnowledgeUnit(
        id="ku-withprov",
        source="chat_input:inp-12345",
        position=0,
        original_text="Some text",
        cleaned_text="Some text",
        meaning="Some text",
        input_id="inp-12345",
        input_hash="hash-full-input-sha256",
    )
    trace_prov = _trace_for_audit(query=unit_with_prov)
    assert trace_prov["input_hash"] == "hash-full-input-sha256"
    assert trace_prov["input_hash_source"] == "input_provenance"

    unit_without_prov = KnowledgeUnit(
        id="ku-noprov",
        source="test.txt",
        position=0,
        original_text="Standalone text without provenance",
        cleaned_text="Standalone text without provenance",
        meaning="Standalone text without provenance",
    )
    trace_fallback = _trace_for_audit(query=unit_without_prov)
    expected_unit_hash = hashlib.sha256("Standalone text without provenance".encode("utf-8")).hexdigest()
    assert trace_fallback["input_hash"] == expected_unit_hash
    assert len(trace_fallback["input_hash"]) == 64
    assert trace_fallback["input_hash_source"] == "unit_content_fallback"


def test_live_run_emits_single_run_started_and_ordered_ingestion_before_retrieval(tmp_path):
    """Phase 5 Task 3: Single run_started, single ingestion lifecycle pair, ingestion strictly before retrieval, and stage_failed run-scoped."""
    from src.living_authenticity.adapter.events import RUN_SCOPED_EVENT_KINDS

    assert "stage_failed" in RUN_SCOPED_EVENT_KINDS

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    valid_text = (
        "Observation:\n"
        "Authentic qualitative notes must progress sequentially through input and ingestion "
        "before any retrieval validation or candidate search event is emitted to observers.\n"
    )

    run_id = "run-event-ordering-check"
    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="examples",
        retrieval_mode="lexical",
    )

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    run_starts = [e for e in events if e.get("kind") == "run_started"]
    assert len(run_starts) == 1

    ing_starts = [e for e in events if e.get("kind") == "stage_started" and e.get("stage") == "ingestion"]
    ing_completes = [e for e in events if e.get("kind") == "stage_completed" and e.get("stage") == "ingestion"]
    assert len(ing_starts) == 1
    assert len(ing_completes) == 1

    ing_complete_idx = events.index(ing_completes[0])
    retrieval_indices = [i for i, e in enumerate(events) if e.get("stage") == "retrieval"]
    assert retrieval_indices, "Expected retrieval events in orchestrated run"
    assert min(retrieval_indices) > ing_complete_idx


def test_downstream_run_ingestion_exception_not_misattributed_to_ingestion(tmp_path):
    """Downstream pipe.run_ingestion failures with pre-ingested input emit stage='analysis' and not stage='ingestion'."""
    from src.living_authenticity.knowledge.integration.runner import run_bounded_integration
    from src.living_authenticity.knowledge.ingestion.pipeline import IngestionResult
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
    from src.living_authenticity.knowledge.vault.core_validator import validate_and_load_core

    staging_root = tmp_path / "staging"
    audit_root = tmp_path / "audit"
    staging_root.mkdir()
    audit_root.mkdir()

    val_core = validate_and_load_core("examples", pipeline=EvidenceFirstPipeline())
    ing = EvidenceFirstPipeline().ingestion.ingest_text(
        "Authentic researcher reflection containing well over fifty alphabetical letters for pipeline checks.",
        source="<text-input>",
        kind="chat_input",
    )
    assert isinstance(ing, IngestionResult)

    class _FailingAnalysisPipe:
        def __init__(self):
            self.validated_core = val_core

        def set_validated_core(self, c):
            self.validated_core = c

        def run_ingestion(self, ingestion_res, **kwargs):
            raise RuntimeError("boom during downstream analysis")

    emitted: list[dict] = []
    report = run_bounded_integration(
        "",
        str(staging_root),
        pipeline=_FailingAnalysisPipe(),
        core_units=list(val_core.units),
        validated_core=val_core,
        ingestion=ing,
        llm_config={"llm": {"provider": "disabled"}},
        allow_test_output=True,
        authorized_staging_root=str(staging_root),
        audit_root=str(audit_root),
        authorized_audit_root=str(audit_root),
        run_id="run-downstream-err",
        event_sink=emitted.append,
        emit_run_started=False,
    )
    assert not any(e.get("kind") == "run_started" for e in emitted)
    assert not any(e.get("stage") == "ingestion" for e in emitted)
    failed_events = [e for e in emitted if e.get("kind") == "stage_failed"]
    assert len(failed_events) == 1
    assert failed_events[0]["stage"] == "analysis"
    assert report.accepted is False or getattr(report, "files_failed_operational", 0) >= 1


def test_live_run_propagates_stable_reader_id_to_events_and_audit(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    secret_phrase = "PRIVATE_MARKER_READER_IDENTITY_77"
    valid_text = (
        f"Observation:\n{secret_phrase} researchers require stable reader identity "
        "in audit records without leaking raw private text into events.\n"
    )

    run_id = "run-reader-id-audit"
    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="examples",
    )

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    sel_started = next(
        e for e in events if e.get("operation") == "reader_selection" and e.get("phase") == "started"
    )
    sel_completed = next(
        e for e in events if e.get("operation") == "reader_selection" and e.get("phase") == "completed"
    )
    assert sel_started["source_type"] == "chat_input"
    assert sel_started["input_id"].startswith("inp-")
    assert len(sel_started["input_hash"]) == 64
    assert sel_completed["reader"] == "ChatInputReader"
    assert sel_completed["reader_id"] == "chat_input_reader"
    assert sel_completed["source_type"] == "chat_input"
    assert sel_completed["input_id"] == sel_started["input_id"]
    assert sel_completed["input_hash"] == sel_started["input_hash"]
    for ev in events:
        if ev.get("stage") == "ingestion":
            assert secret_phrase not in json.dumps(ev, ensure_ascii=False)

    log_path = next(
        c for c in (audit_root / "failed" / "audit.jsonl", audit_root / "passed" / "audit.jsonl", audit_root / "errors" / "audit.jsonl")
        if c.is_file()
    )
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    matching = [r for r in records if r.get("run_id") == run_id]
    assert matching
    assert matching[0]["selected_reader"] == "chat_input_reader"
    assert secret_phrase not in json.dumps(matching[0], ensure_ascii=False)


def test_reader_selection_error_persists_validation_failed_in_failed_partition(tmp_path):
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        del pipe.reader_registry._readers["chat_input"]
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    secret_phrase = "PRIVATE_SEL_FAIL_TEXT_99"
    text = f"Observation:\n{secret_phrase} validating that selection errors route to failed partition.\n"
    run_id = "run-sel-fail-partition"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    stage_failed = next(e for e in events if e.get("kind") == "stage_failed")
    assert stage_failed["stage"] == "ingestion"
    assert stage_failed["operation"] == "reader_selection"
    assert stage_failed["error_code"] == "reader_not_registered"

    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "failed"
    assert audit_ev["audit_partitions"] == ["failed"]

    rej_ev = next(e for e in events if e.get("kind") == "run_rejected")
    assert rej_ev["failed_stage"] == "ingestion"
    assert rej_ev["terminal_outcome"] == "validation_failed"
    assert rej_ev["error_code"] == "reader_not_registered"

    report = launcher._reports[run_id]
    assert report["terminal_outcome"] == "validation_failed"
    assert report["error_code"] == "reader_not_registered"
    assert report["failed_stage"] == "ingestion"

    failed_log = audit_root / "failed" / "audit.jsonl"
    assert failed_log.is_file()
    assert not (audit_root / "errors" / "audit.jsonl").exists()
    rec = json.loads(failed_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "validation_failed"
    assert rec["validation_result"] == "reader_not_registered"
    assert rec["selected_reader"] == ""
    assert rec["query_unit_id"] == ""
    assert "stage2_halt:reader_selection" in rec["provenance"]
    assert secret_phrase not in json.dumps(rec, ensure_ascii=False)
    for ev in events:
        assert secret_phrase not in json.dumps(ev, ensure_ascii=False)


def test_reader_execution_error_persists_errors_partition_and_retry_revalidates_stage1(tmp_path):
    from src.living_authenticity.knowledge.ingestion.readers.chat_input_reader import ChatInputReader
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    fail_once = [True]

    class _FlakyChatReader(ChatInputReader):
        def read_text(self, text: str) -> str:
            if fail_once[0]:
                raise RuntimeError("transient reader failure")
            return super().read_text(text)

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        pipe.reader_registry.register("chat_input", _FlakyChatReader())
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    secret_phrase = "PRIVATE_EXEC_FAIL_TEXT_88"
    text = f"Observation:\n{secret_phrase} verifying reader execution failure and retry revalidation.\n"
    run_id = "run-exec-fail-partition"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    assert any(e.get("operation") == "reader_selection" and e.get("phase") == "completed" for e in events)
    stage_failed = next(e for e in events if e.get("kind") == "stage_failed")
    assert stage_failed["stage"] == "ingestion"
    assert stage_failed["operation"] == "reading"
    assert stage_failed["error_code"] == "reader_execution_failed"
    assert stage_failed["reader_id"] == "chat_input_reader"

    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "errors"
    assert audit_ev["audit_partitions"] == ["errors"]

    rej_ev = next(e for e in events if e.get("kind") == "run_rejected")
    assert rej_ev["failed_stage"] == "ingestion"
    assert rej_ev["terminal_outcome"] == "infrastructure_error"
    assert rej_ev["error_code"] == "reader_execution_failed"

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    rec = json.loads(errors_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == "reader_execution_failed"
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:reading" in rec["provenance"]
    assert secret_phrase not in json.dumps(rec, ensure_ascii=False)

    # Restore healthy reader and retry via existing Stage 1 validated execution path
    fail_once[0] = False
    retry_res = launcher.retry_paused_run(run_id=run_id)
    new_run_id = retry_res["run_id"]
    assert new_run_id != run_id
    assert retry_res["resumed_from_run_id"] == run_id

    import time
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if new_run_id in launcher._reports:
            break
        time.sleep(0.05)
    assert new_run_id in launcher._reports
    retry_events = [e for e in launcher.events.since(0) if e.get("run_id") == new_run_id]
    assert any(e.get("kind") == "stage_completed" and e.get("stage") == "input" for e in retry_events)
    assert any(e.get("kind") == "stage_completed" and e.get("stage") == "ingestion" for e in retry_events)


def test_unexpected_selection_runtime_error_routes_to_errors_partition(tmp_path):
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)

        def _boom_select(*args, **kwargs):
            raise RuntimeError("unexpected registry outage")

        pipe.ingestion.reader_registry.select_reader = _boom_select  # type: ignore[method-assign]
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    secret_phrase = "reader-selection-runtime-test-marker"
    text = f"Observation:\n{secret_phrase} checking unexpected selection error.\n"
    run_id = "run-unexpected-sel-runtime-error"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    stage_failed = next(e for e in events if e.get("kind") == "stage_failed")
    assert stage_failed["stage"] == "ingestion"
    assert stage_failed["operation"] == "reader_selection"

    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "errors"
    assert audit_ev["audit_partitions"] == ["errors"]

    rej_ev = next(e for e in events if e.get("kind") == "run_rejected")
    assert rej_ev["terminal_outcome"] == "infrastructure_error"

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    assert not (audit_root / "failed" / "audit.jsonl").exists()
    rec = json.loads(errors_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["selected_reader"] == ""
    assert secret_phrase not in json.dumps(rec, ensure_ascii=False)
    for ev in events:
        assert secret_phrase not in json.dumps(ev, ensure_ascii=False)


@pytest.mark.parametrize("raise_kind", ["runtime_error", "reader_execution_error"])
def test_reading_exception_echoing_input_never_leaks_to_events_or_audit(tmp_path, raise_kind):
    from src.living_authenticity.knowledge.ingestion.readers.base_reader import ReaderExecutionError
    from src.living_authenticity.knowledge.ingestion.readers.chat_input_reader import ChatInputReader
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    class _EchoingRuntimeReader(ChatInputReader):
        def read_text(self, text: str) -> str:
            raise RuntimeError(f"reader failed while parsing: {text}")

    class _EchoingExecErrorReader(ChatInputReader):
        def read_text(self, text: str) -> str:
            raise ReaderExecutionError(
                f"reader execution leaked: {text}",
                error_code="forged_code",
                reader_id="forged_reader_id",
                reader_class="ForgedReaderClass",
                source_type="forged_source",
            )

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        reader_inst = (
            _EchoingRuntimeReader()
            if raise_kind == "runtime_error"
            else _EchoingExecErrorReader()
        )
        pipe.reader_registry.register("chat_input", reader_inst)
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "reading-audit-privacy-marker"
    text = f"Observation:\n{marker} ensuring echoed reader exceptions never leak.\n"
    run_id = f"run-reading-exception-privacy-{raise_kind}"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    stage_failed = next(e for e in events if e.get("kind") == "stage_failed")
    assert stage_failed["stage"] == "ingestion"
    assert stage_failed["operation"] == "reading"
    assert stage_failed["error_code"] == "reader_execution_failed"
    assert stage_failed["reader_id"] == "chat_input_reader"

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    assert not (audit_root / "failed" / "audit.jsonl").exists()
    rec = json.loads(errors_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == "reader_execution_failed"
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:reading" in rec["provenance"]
    assert marker not in json.dumps(rec, ensure_ascii=False)
    assert "forged" not in json.dumps(rec, ensure_ascii=False)
    for ev in events:
        assert marker not in json.dumps(ev, ensure_ascii=False)
        assert "forged" not in json.dumps(ev, ensure_ascii=False)


def test_reading_empty_interactive_output_routes_to_errors_partition(tmp_path):
    from src.living_authenticity.knowledge.ingestion.readers.chat_input_reader import ChatInputReader
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    class _WhitespaceReader(ChatInputReader):
        def read_text(self, text: str) -> str:
            return "   \n  "

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        pipe.reader_registry.register("chat_input", _WhitespaceReader())
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    text = "Observation:\nSufficient valid input text verifying empty reader output handling.\n"
    run_id = "run-reading-empty-output"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "errors"
    assert audit_ev["audit_partitions"] == ["errors"]

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    assert not (audit_root / "failed" / "audit.jsonl").exists()
    rec = json.loads(errors_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == "reader_execution_failed"
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:reading" in rec["provenance"]


@pytest.mark.parametrize(
    "failure_kind,expected_code",
    [
        ("runtime_error", "cleaning_failed"),
        ("forged_cleaning_error", "cleaning_failed"),
        ("content_loss", "cleaning_content_loss"),
    ],
)
def test_cleaning_failures_attributed_to_cleaning_and_persisted_to_errors_without_leak(
    tmp_path, failure_kind, expected_code
):
    from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
        Cleaner,
        CleaningError,
    )
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    class _RuntimeCleaner(Cleaner):
        def clean(self, text: str) -> str:
            raise RuntimeError(f"cleaner failed on: {text}")

    class _ForgedCleaner(Cleaner):
        def clean(self, text: str) -> str:
            raise CleaningError(
                f"forged cleaner leak: {text}",
                error_code="forged_code",
                reader_id="forged_reader",
                reader_class="ForgedReader",
                source_type="forged_source",
            )

    class _LossyCleaner(Cleaner):
        def clean(self, text: str) -> str:
            return "Observation:\n"

    cleaner_map = {
        "runtime_error": _RuntimeCleaner(),
        "forged_cleaning_error": _ForgedCleaner(),
        "content_loss": _LossyCleaner(),
    }

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        pipe.ingestion.cleaner = cleaner_map[failure_kind]
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "cleaning-audit-privacy-marker"
    text = f"Observation:\n{marker} verifying cleaning error attribution and privacy.\n"
    run_id = f"run-cleaning-fail-{failure_kind}"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    stage_failed = next(e for e in events if e.get("kind") == "stage_failed")
    assert stage_failed["stage"] == "ingestion"
    assert stage_failed["operation"] == "cleaning"
    assert stage_failed["error_code"] == expected_code
    assert stage_failed["reader_id"] == "chat_input_reader"

    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "errors"
    assert audit_ev["audit_partitions"] == ["errors"]

    rej_ev = next(e for e in events if e.get("kind") == "run_rejected")
    assert rej_ev["failed_stage"] == "ingestion"
    assert rej_ev["terminal_outcome"] == "infrastructure_error"
    assert rej_ev["error_code"] == expected_code
    assert rej_ev["recovery_options"] == ["retry", "stop"]

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    assert not (audit_root / "failed" / "audit.jsonl").exists()
    rec = json.loads(errors_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == expected_code
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:cleaning" in rec["provenance"]
    rec_json = json.dumps(rec, ensure_ascii=False)
    assert marker not in rec_json
    for forged_val in ("forged_code", "forged_reader", "ForgedReader", "forged_source", "forged cleaner leak"):
        assert forged_val not in rec_json
    for ev in events:
        ev_json = json.dumps(ev, ensure_ascii=False)
        assert marker not in ev_json
        for forged_val in ("forged_code", "forged_reader", "ForgedReader", "forged_source", "forged cleaner leak"):
            assert forged_val not in ev_json


def test_live_cleaning_completed_emits_cleaned_length_and_provenance(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "cleaning-completed-privacy-marker"
    text = f"Observation:   \r\n{marker} verifying live cleaning telemetry metadata.\r\n"
    run_id = "run-cleaning-completed-meta"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    cleaning_done = next(
        e for e in events
        if e.get("stage") == "ingestion"
        and e.get("operation") == "cleaning"
        and e.get("phase") == "completed"
    )
    assert isinstance(cleaning_done["cleaned_length"], int)
    assert cleaning_done["cleaned_length"] > 0
    assert cleaning_done["reader_id"] == "chat_input_reader"
    assert cleaning_done["source_type"] == "chat_input"
    assert cleaning_done["input_id"].startswith("inp-")
    assert len(cleaning_done["input_hash"]) == 64
    assert marker not in json.dumps(cleaning_done, ensure_ascii=False)


@pytest.mark.parametrize(
    ("failure_kind", "expected_code"),
    [
        ("runtime_error", "normalization_failed"),
        ("custom_norm_error", "normalization_failed"),
        ("content_loss", "normalization_content_loss"),
    ],
)
def test_normalization_failures_attributed_to_normalization_and_persisted_without_leak(
    tmp_path, failure_kind, expected_code
):
    from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
        NormalizationError,
        Normalizer,
    )
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    class _RuntimeNormalizer(Normalizer):
        def normalize(self, text: str) -> str:
            raise RuntimeError(f"normalizer failed on: {text}")

    class _CustomErrNormalizer(Normalizer):
        def normalize(self, text: str) -> str:
            raise NormalizationError(
                f"forged normalizer leak: {text}",
                error_code="forged_code",
                reader_id="forged_reader",
                reader_class="ForgedReader",
                source_type="forged_source",
            )

    class _LossyNormalizer(Normalizer):
        def normalize(self, text: str) -> str:
            return "Observation:\n"

    normalizer_map = {
        "runtime_error": _RuntimeNormalizer(),
        "custom_norm_error": _CustomErrNormalizer(),
        "content_loss": _LossyNormalizer(),
    }

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        pipe.ingestion.normalizer = normalizer_map[failure_kind]
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "normalization-audit-privacy-marker"
    text = f"Observation:\n{marker}   verifying   normalization error attribution.\n"
    run_id = f"run-norm-fail-{failure_kind}"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    stage_failed = next(e for e in events if e.get("kind") == "stage_failed")
    assert stage_failed["stage"] == "ingestion"
    assert stage_failed["operation"] == "normalization"
    assert stage_failed["error_code"] == expected_code
    assert stage_failed["reader_id"] == "chat_input_reader"

    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "errors"
    assert audit_ev["audit_partitions"] == ["errors"]

    rej_ev = next(e for e in events if e.get("kind") == "run_rejected")
    assert rej_ev["failed_stage"] == "ingestion"
    assert rej_ev["terminal_outcome"] == "infrastructure_error"
    assert rej_ev["error_code"] == expected_code
    assert rej_ev["recovery_options"] == ["retry", "stop"]

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    assert not (audit_root / "failed" / "audit.jsonl").exists()
    rec = json.loads(errors_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == expected_code
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:normalization" in rec["provenance"]
    rec_json = json.dumps(rec, ensure_ascii=False)
    assert marker not in rec_json
    for bad_val in ("forged_code", "forged_reader", "ForgedReader", "forged_source", "forged normalizer leak"):
        assert bad_val not in rec_json
    for ev in events:
        ev_json = json.dumps(ev, ensure_ascii=False)
        assert marker not in ev_json
        for bad_val in ("forged_code", "forged_reader", "ForgedReader", "forged_source", "forged normalizer leak"):
            assert bad_val not in ev_json


def test_live_normalization_completed_emits_normalized_length_and_provenance(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "normalization-completed-privacy-marker"
    text = f"Observation:   \r\n{marker}   verifying   live   normalization   telemetry.\r\n"
    run_id = "run-normalization-completed-meta"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    norm_done = next(
        e for e in events
        if e.get("stage") == "ingestion"
        and e.get("operation") == "normalization"
        and e.get("phase") == "completed"
    )
    assert isinstance(norm_done["normalized_length"], int)
    assert norm_done["normalized_length"] > 0
    assert norm_done["reader_id"] == "chat_input_reader"
    assert norm_done["source_type"] == "chat_input"
    assert norm_done["input_id"].startswith("inp-")
    assert len(norm_done["input_hash"]) == 64
    assert "Unicode" not in norm_done["message"]
    assert "intra-line spaces refined" in norm_done["message"]
    assert marker not in json.dumps(norm_done, ensure_ascii=False)


@pytest.mark.parametrize(
    ("failure_kind", "expected_code"),
    [
        ("runtime_error", "parsing_failed"),
        ("custom_parse_error", "parsing_failed"),
        ("invalid_output", "parsing_invalid_output"),
        ("malformed_parsed_note", "parsing_invalid_output"),
    ],
)
def test_parsing_failures_attributed_to_parsing_and_persisted_without_leak(
    tmp_path, failure_kind, expected_code
):
    from typing import cast

    from src.living_authenticity.knowledge.ingestion.parser.base_parser import (
        BaseParser,
        ParsingError,
    )
    from src.living_authenticity.knowledge.ingestion.parser.parsed_note import ParsedNote
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    class _RuntimeParser(BaseParser):
        def parse(self, text: str) -> ParsedNote:
            raise RuntimeError(f"parser failed on: {text}")

    class _CustomErrParser(BaseParser):
        def parse(self, text: str) -> ParsedNote:
            raise ParsingError(
                f"custom parser leak: {text}",
                error_code="forged_code",
                reader_id="forged_reader",
                reader_class="ForgedReader",
                source_type="forged_source",
            )

    class _InvalidOutParser(BaseParser):
        def parse(self, text: str) -> ParsedNote:
            return cast(ParsedNote, None)

    class _ExplodingBoolDict(dict):
        def __bool__(self) -> bool:
            raise RuntimeError(f"bool leak: {self.get('text', '')}")

    class _MalformedNoteParser(BaseParser):
        def parse(self, text: str) -> ParsedNote:
            return ParsedNote(
                note_type="Observation",
                title="Malformed",
                body="Body",
                frontmatter=_ExplodingBoolDict({"text": text}),
            )

    parser_map = {
        "runtime_error": _RuntimeParser(),
        "custom_parse_error": _CustomErrParser(),
        "invalid_output": _InvalidOutParser(),
        "malformed_parsed_note": _MalformedNoteParser(),
    }

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        pipe.ingestion.parser = parser_map[failure_kind]
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "parsing-audit-privacy-marker"
    text = f"Observation:\n{marker} verifying parsing error attribution and audit isolation.\n"
    run_id = f"run-parse-fail-{failure_kind}"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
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

    stage_failed = [e for e in events if e.get("kind") == "stage_failed"]
    assert len(stage_failed) == 1
    assert stage_failed[0]["stage"] == "ingestion"
    assert stage_failed[0]["operation"] == "parsing"
    assert stage_failed[0]["error_code"] == expected_code
    assert stage_failed[0]["reader_id"] == "chat_input_reader"

    audit_ev = next(e for e in events if e.get("kind") == "audit_persisted")
    assert audit_ev["audit_partition"] == "errors"
    assert audit_ev["audit_partitions"] == ["errors"]

    rej_ev = next(e for e in events if e.get("kind") == "run_rejected")
    assert rej_ev["failed_stage"] == "ingestion"
    assert rej_ev["terminal_outcome"] == "infrastructure_error"
    assert rej_ev["error_code"] == expected_code
    assert rej_ev["recovery_options"] == ["retry", "stop"]

    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file()
    assert not (audit_root / "failed" / "audit.jsonl").exists()
    lines = errors_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["run_id"] == run_id
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == expected_code
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:parsing" in rec["provenance"]
    rec_json = json.dumps(rec, ensure_ascii=False)
    assert marker not in rec_json
    for bad_val in ("forged_code", "forged_reader", "ForgedReader", "forged_source", "custom parser leak"):
        assert bad_val not in rec_json
    for ev in events:
        ev_json = json.dumps(ev, ensure_ascii=False)
        assert marker not in ev_json
        for bad_val in ("forged_code", "forged_reader", "ForgedReader", "forged_source", "custom parser leak"):
            assert bad_val not in ev_json


def test_live_parsing_completed_emits_structure_counts_and_provenance(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    marker = "parsing-completed-privacy-marker"
    text = (
        "---\n"
        "origin: \"live-test\"\n"
        "---\n\n"
        "# Heading One\n\n"
        "Observation:\n"
        f"{marker} verifying live parsing structure telemetry with [[Peace]] and #calm.\n"
    )
    run_id = "run-parsing-completed-meta"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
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
    assert parse_done["source_type"] == "chat_input"
    assert parse_done["input_id"].startswith("inp-")
    assert len(parse_done["input_hash"]) == 64
    assert marker not in json.dumps(parse_done, ensure_ascii=False)


def test_live_metadata_extraction_privacy_and_ordering(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    secret_title = "meta-live-secret-title"
    secret_alt = "meta-live-secret-alt-title"
    secret_origin = "meta-live-secret-external-source"
    text = (
        "Observation:\n"
        f"{secret_title}\n"
        "Body discussing deterministic metadata extraction and strict privacy guarantees.\n\n"
        "ارتباط‌ها:\n"
        "[[LinkedNote]]\n\n"
        "Origin:\n"
        f"External: {secret_origin}\n\n"
        "عنوان جایگزین احتمالی:\n"
        f"{secret_alt}\n"
    )
    run_id = "run-meta-live-privacy"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    meta_done = next(
        e for e in events
        if e.get("stage") == "ingestion"
        and e.get("operation") == "metadata_extraction"
        and e.get("phase") == "completed"
    )
    chunk_started = next(
        e for e in events
        if e.get("stage") == "ingestion"
        and e.get("operation") == "chunking"
        and e.get("phase") == "started"
    )
    assert events.index(meta_done) < events.index(chunk_started)
    assert meta_done["origin_kind"] == "External"
    assert meta_done["has_title"] is True
    assert meta_done["has_alternative_title"] is True
    assert meta_done["has_origin_source"] is True
    assert meta_done["chunk_count"] is None
    assert "chunk_count" in meta_done["pending_fields"]
    ev_json = json.dumps(meta_done, ensure_ascii=False)
    for forbidden in (secret_title, secret_alt, secret_origin, "LinkedNote"):
        assert forbidden not in ev_json


@pytest.mark.parametrize(
    "error_code,expected_partition,expected_outcome",
    [
        ("missing_input_provenance", "failed", "validation_failed"),
        ("metadata_extraction_failed", "errors", "infrastructure_error"),
        ("metadata_invalid_output", "errors", "infrastructure_error"),
    ],
)
def test_live_metadata_extraction_error_routing(
    tmp_path, error_code, expected_partition, expected_outcome
):
    from typing import Any, cast

    from src.living_authenticity.knowledge.ingestion.metadata.extractor import (
        MetadataExtractionError,
    )
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    class _MissingProvExtractor:
        def extract(self, *args, **kwargs):
            raise MetadataExtractionError(
                "missing provenance",
                error_code="missing_input_provenance",
            )

    class _FailingExtractor:
        def extract(self, *args, **kwargs):
            raise RuntimeError("secret-extractor-leak")

    class _InvalidExtractor:
        def extract(self, *args, **kwargs):
            return "not-a-dict"

    extractor_map: dict[str, Any] = {
        "missing_input_provenance": _MissingProvExtractor(),
        "metadata_extraction_failed": _FailingExtractor(),
        "metadata_invalid_output": _InvalidExtractor(),
    }

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)
        pipe.ingestion.metadata_extractor = cast(Any, extractor_map[error_code])
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )
    run_id = f"run-meta-route-{error_code}"
    launcher._run_thread(
        run_id=run_id,
        input_text="Observation:\nTesting adapter error routing for metadata extraction failures.",
        mode_value="examples",
    )

    audit_file = audit_root / expected_partition / "audit.jsonl"
    assert audit_file.exists()
    records = [
        json.loads(line)
        for line in audit_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rec = next(r for r in records if r.get("run_id") == run_id)
    assert rec["terminal_outcome"] == expected_outcome
    assert rec["validation_result"] == error_code
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:metadata_extraction" in rec["provenance"]
    assert "secret-extractor-leak" not in json.dumps(rec, ensure_ascii=False)


@pytest.mark.parametrize(
    "app_lang,staging_lang,expected_label,forbidden_label",
    [
        ("en", "fa", "منشأ:", "Origin:"),
        ("fa", "en", "Origin:", "منشأ:"),
    ],
)
def test_live_metadata_preview_follows_staging_language_and_stays_private(
    tmp_path, app_lang, staging_lang, expected_label, forbidden_label
):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    launcher.update_config({"app_language": app_lang, "staging_language": staging_lang})

    secret_source = "private-preview-source-xyz"
    secret_question = "private-preview-question-xyz?"
    text = (
        "Observation:\n"
        "Deterministic preview language separation under mismatched app and staging languages.\n\n"
        "Origin:\n"
        f"External: {secret_source}\n\n"
        "Open questions:\n"
        f"{secret_question}\n"
    )
    run_id = f"run-preview-{app_lang}-{staging_lang}"
    launcher._run_thread(
        run_id=run_id,
        input_text=text,
        mode_value="examples",
        staging_language=staging_lang,
    )

    state = launcher.state()
    preview = state["metadata_preview"]
    assert preview is not None
    assert preview["run_id"] == run_id
    assert preview["staging_language"] == staging_lang
    block = preview["rendered_block"]
    assert expected_label in block
    assert forbidden_label not in block
    assert secret_source in block
    assert secret_question in block

    # Strictly excluded from SSE events, audit files, and staging writes
    for ev in launcher.events.since(0):
        ev_json = json.dumps(ev, ensure_ascii=False)
        assert secret_source not in ev_json
        assert secret_question not in ev_json
        assert "rendered_block" not in ev_json
    for audit_file in audit_root.rglob("audit.jsonl"):
        content = audit_file.read_text(encoding="utf-8")
        assert secret_source not in content
        assert secret_question not in content
    assert list(staging_root.rglob("*.md")) == []


def test_live_chunking_summary_privacy_and_ephemeral_preview(tmp_path):
    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    secret_body = "private-chunk-preview-marker"
    text = (
        "Observation:\n"
        f"{secret_body} explains deterministic bounded chunking for retrieval readiness.\n"
    )
    run_id = "run-chunk-live-privacy"
    launcher._run_thread(run_id=run_id, input_text=text, mode_value="examples")

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    chunk_done = next(
        e for e in events
        if e.get("stage") == "ingestion"
        and e.get("operation") == "chunking"
        and e.get("phase") == "completed"
    )
    assert chunk_done["chunk_count"] == 1
    assert isinstance(chunk_done["chunk_sizes"], list)
    assert chunk_done["oversized_chunk_count"] == 0
    assert chunk_done["overlap_chars"] == 0
    assert secret_body not in json.dumps(chunk_done, ensure_ascii=False)
    for ev in events:
        assert secret_body not in json.dumps(ev, ensure_ascii=False)

    state = launcher.state()
    cp = state["chunk_preview"]
    assert cp is not None
    assert cp["run_id"] == run_id
    assert cp["chunk_count"] == 1
    assert secret_body in cp["items"][0]["text"]
    assert cp["items"][0]["dir"] == "ltr"
    assert list(staging_root.rglob("*.md")) == []


@pytest.mark.parametrize(
    "error_code,expected_partition,expected_outcome",
    [
        ("chunking_empty_content", "failed", "validation_failed"),
        ("chunking_failed", "errors", "infrastructure_error"),
        ("chunking_invalid_output", "errors", "infrastructure_error"),
        ("chunking_content_loss", "errors", "infrastructure_error"),
    ],
)
def test_live_chunking_error_routing(
    tmp_path, error_code, expected_partition, expected_outcome
):
    from typing import Any, cast

    from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
        ChunkingError,
    )
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    def _pipe_factory(sink):
        pipe = EvidenceFirstPipeline(stage_observer=sink)

        def _boom(*args, **kwargs):
            raise ChunkingError(
                "Chunking stopped because the main text is empty."
                if error_code == "chunking_empty_content"
                else "sanitized chunking error",
                error_code=error_code,
                source_type="chat_input",
                reader_id="chat_input_reader",
                reader_class="ChatInputReader",
            )

        pipe.ingestion._execute_chunking = cast(Any, _boom)
        return pipe

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
        pipeline_factory=_pipe_factory,
        llm_config={"llm": {"provider": "disabled"}},
    )
    run_id = f"run-chunk-route-{error_code}"
    launcher._run_thread(
        run_id=run_id,
        input_text="Observation:\nTesting adapter error routing for chunking failures.",
        mode_value="examples",
    )

    audit_file = audit_root / expected_partition / "audit.jsonl"
    assert audit_file.exists()
    records = [
        json.loads(line)
        for line in audit_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rec = next(r for r in records if r.get("run_id") == run_id)
    assert rec["terminal_outcome"] == expected_outcome
    assert rec["validation_result"] == error_code
    assert rec["selected_reader"] == "chat_input_reader"
    assert "stage2_halt:chunking" in rec["provenance"]


