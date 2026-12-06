"""Focused regression tests for Dependency B: structured query_unit_id attribution
on post-Retrieval analytical stage events in orchestrator.py and unit_loop.py.
"""
from dataclasses import dataclass

from src.living_authenticity.adapter.events import RunEventLog
from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
    KnowledgeUnit,
)
from src.living_authenticity.knowledge.ingestion.pipeline import IngestionResult
from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
from src.living_authenticity.knowledge.orchestration.orchestrator import (
    EvidenceFirstPipeline,
)
from tests._test_core_helpers import build_test_validated_core


def _make_unit(uid: str, text: str) -> KnowledgeUnit:
    return KnowledgeUnit(
        id=uid,
        source="notes/sample.md",
        position=0,
        original_text=text,
        cleaned_text=text,
        normalized_text=text,
        meaning=text,
    )


def _make_test_core():
    core_u = KnowledgeUnit(
        id="ku-00000000core",
        source="core.md",
        original_text="Core thesis on cognitive continuity.",
        meaning="Core thesis on cognitive continuity.",
        cleaned_text="Core thesis on cognitive continuity.",
        normalized_text="core thesis on cognitive continuity.",
        context="",
        proposed_type="Core",
        position=0,
        is_core=True,
        core_hash="mock_test_core_hash_attr",
        core_source_path="core.md",
    )
    val_core = build_test_validated_core(
        [core_u], source_path="core.md", core_hash="mock_test_core_hash_attr"
    )
    return core_u, val_core


def test_orchestrator_analytical_stages_emit_structured_query_unit_id():
    """All 8 orchestrator analytical stages + retrieval carry structured query_unit_id,
    while preserving existing seq, run_seq, timestamp, and strict execution order.
    """
    log = RunEventLog()
    uid = "ku-111111111111"
    run_id = "run-attr-8stages"
    core_u, val_core = _make_test_core()

    pipe = EvidenceFirstPipeline(stage_observer=log.append, validated_core=val_core)
    unit = _make_unit(uid, "Observation about cognitive compression and traceability.")
    corpus = [_make_unit("ku-999999999999", "Corpus observation about traceability.")]
    ingestion = IngestionResult(
        file_path="notes/sample.md",
        raw_text=unit.original_text,
        cleaned_text=unit.cleaned_text,
        normalized_text=unit.normalized_text,
        chunks=[],
        knowledge_units=[unit],
        parsed=None,
        classifications=[],
        metadata={},
    )

    result = pipe.run_ingestion(
        ingestion, corpus=corpus, core_units=[core_u], run_id=run_id, validated_core=val_core
    )
    assert len(result.units) == 1

    events = log.since(0)
    expected_stages = (
        "retrieval",
        "comparison",
        "relation",
        "core",
        "classification",
        "proposal",
        "confidence",
        "knowledge_filter",
        "representation",
    )
    prev_seq = 0
    prev_run_seq = 0
    for stage in expected_stages:
        started = [e for e in events if e.get("kind") == "stage_started" and e.get("stage") == stage]
        completed = [e for e in events if e.get("kind") == "stage_completed" and e.get("stage") == stage]
        assert len(started) == 1, f"Expected 1 stage_started for {stage}"
        assert len(completed) == 1, f"Expected 1 stage_completed for {stage}"
        assert started[0].get("query_unit_id") == uid
        assert completed[0].get("query_unit_id") == uid
        assert started[0].get("run_id") == run_id
        assert completed[0].get("run_id") == run_id
        assert isinstance(started[0].get("timestamp"), str) and started[0]["timestamp"]
        assert isinstance(completed[0].get("timestamp"), str) and completed[0]["timestamp"]
        assert prev_seq < started[0]["seq"] < completed[0]["seq"]
        assert prev_run_seq < started[0]["run_seq"] < completed[0]["run_seq"]
        prev_seq = completed[0]["seq"]
        prev_run_seq = completed[0]["run_seq"]


def test_two_units_maintain_distinct_query_unit_id_even_with_similar_text():
    """Two Query Units with identical/similar text never conflate structured query_unit_id."""
    log = RunEventLog()
    uid_a = "ku-aaaaaaaaaaaa"
    uid_b = "ku-bbbbbbbbbbbb"
    run_id = "run-attr-two-units"
    core_u, val_core = _make_test_core()

    pipe = EvidenceFirstPipeline(stage_observer=log.append, validated_core=val_core)
    u_a = _make_unit(uid_a, "Identical analytical body text.")
    u_b = _make_unit(uid_b, "Identical analytical body text.")
    ingestion = IngestionResult(
        file_path="notes/two.md",
        raw_text="Identical analytical body text.",
        cleaned_text="Identical analytical body text.",
        normalized_text="Identical analytical body text.",
        chunks=[],
        knowledge_units=[u_a, u_b],
        parsed=None,
        classifications=[],
        metadata={},
    )

    result = pipe.run_ingestion(
        ingestion, corpus=[], core_units=[core_u], run_id=run_id, validated_core=val_core
    )
    assert len(result.units) == 2

    events = log.since(0)
    comp_starts = [e for e in events if e.get("kind") == "stage_started" and e.get("stage") == "comparison"]
    assert [e.get("query_unit_id") for e in comp_starts] == [uid_a, uid_b]


class _OkSynthesis:
    provider_name = "stub"
    model_name = "stub-model"

    def synthesize(self, *args, **kwargs):
        @dataclass
        class _Cand:
            title: str = "T"
            body: str = "B"
            suggested_type: str = "Observation"
            reason: str = "R"
            uncertainty: str = "U"

        @dataclass
        class _Res:
            candidates: tuple = (_Cand(),)

        return _Res(), "prompt", "a" * 64


class _FailSynthesis:
    provider_name = "stub"
    model_name = "stub-model"

    def synthesize(self, *args, **kwargs):
        raise RuntimeError("llm_timeout")


class _RejectGate:
    def request_approval(self, query, proposal, confidence, reader=None, note=None):
        raise AssertionError("Should not reach approval for NEEDS_REVIEW / safe-stop")


def test_unit_loop_llm_synthesis_emits_query_unit_id_on_start_complete_and_stopped(tmp_path):
    """llm_synthesis stage_started, stage_completed, and stopped carry structured query_unit_id and explicit stage."""
    uid = "ku-cccccccccccc"
    run_id = "run-llm-attr"
    core_u, val_core = _make_test_core()
    pipe = EvidenceFirstPipeline(validated_core=val_core)
    unit = _make_unit(uid, "Observation for llm_synthesis attribution verification.")
    ingestion = IngestionResult(
        file_path="notes/synth.md",
        raw_text=unit.original_text,
        cleaned_text=unit.cleaned_text,
        normalized_text=unit.normalized_text,
        chunks=[],
        knowledge_units=[unit],
        parsed=None,
        classifications=[],
        metadata={},
    )
    integrated = pipe.run_ingestion(
        ingestion, corpus=[], core_units=[core_u], run_id=run_id, validated_core=val_core
    )
    unit_res = integrated.units[0]

    # 1. Success path: stage_started + stage_completed
    ok_log = RunEventLog()
    entries: list = []
    audits: list = []
    _handle_unit(
        tmp_path / "synth.md",
        unit_res,
        gate=_RejectGate(),
        entries=entries,
        audits=audits,
        authorized_staging=str(tmp_path / "staging"),
        synthesis=_OkSynthesis(),
        run_id=run_id,
        event_sink=ok_log.append,
        allow_test_output=True,
    )
    ok_events = ok_log.since(0)
    synth_start = [e for e in ok_events if e.get("kind") == "stage_started" and e.get("stage") == "llm_synthesis"]
    synth_comp = [e for e in ok_events if e.get("kind") == "stage_completed" and e.get("stage") == "llm_synthesis"]
    assert len(synth_start) == 1
    assert len(synth_comp) == 1
    assert synth_start[0].get("query_unit_id") == uid
    assert synth_comp[0].get("query_unit_id") == uid

    # 2. Safe-stop path: stopped carries query_unit_id and explicit stage="llm_synthesis"
    stop_log = RunEventLog()
    _handle_unit(
        tmp_path / "synth.md",
        unit_res,
        gate=_RejectGate(),
        entries=[],
        audits=[],
        authorized_staging=str(tmp_path / "staging"),
        synthesis=_FailSynthesis(),
        run_id=run_id,
        event_sink=stop_log.append,
        allow_test_output=True,
    )
    stop_events = stop_log.since(0)
    synth_stopped = [e for e in stop_events if e.get("kind") == "stopped"]
    assert len(synth_stopped) == 1
    assert synth_stopped[0].get("stage") == "llm_synthesis"
    assert synth_stopped[0].get("query_unit_id") == uid


def test_producer_stopped_event_uses_kind_not_phase_and_docs_match(tmp_path):
    """Backend safe-stop uses kind='stopped' without phase, and docs/input-workflow.md matches."""
    from pathlib import Path
    import re

    uid = "ku-dddddddddddd"
    run_id = "run-kind-vs-phase"
    core_u, val_core = _make_test_core()
    pipe = EvidenceFirstPipeline(validated_core=val_core)
    unit = _make_unit(uid, "Observation for kind vs phase verification.")
    ingestion = IngestionResult(
        file_path="notes/stop.md",
        raw_text=unit.original_text,
        cleaned_text=unit.cleaned_text,
        normalized_text=unit.normalized_text,
        chunks=[],
        knowledge_units=[unit],
        parsed=None,
        classifications=[],
        metadata={},
    )
    integrated = pipe.run_ingestion(
        ingestion, corpus=[], core_units=[core_u], run_id=run_id, validated_core=val_core
    )

    stop_log = RunEventLog()
    _handle_unit(
        tmp_path / "stop.md",
        integrated.units[0],
        gate=_RejectGate(),
        entries=[],
        audits=[],
        authorized_staging=str(tmp_path / "staging"),
        synthesis=_FailSynthesis(),
        run_id=run_id,
        event_sink=stop_log.append,
        allow_test_output=True,
    )
    stop_events = [e for e in stop_log.since(0) if e.get("kind") == "stopped"]
    assert len(stop_events) == 1
    assert stop_events[0].get("kind") == "stopped"
    assert "phase" not in stop_events[0]

    docs_path = Path(__file__).resolve().parents[2] / "docs" / "input-workflow.md"
    doc_text = docs_path.read_text(encoding="utf-8")

    # Zero CP-number checkpoint labels
    assert re.search(r"\bCP-\d+\b", doc_text) is None

    # Accurate kind="stopped" vs phase documentation
    assert 'kind="stopped"' in doc_text
    assert 'Backend producers do not emit `phase="stopped"`' in doc_text

    # Accurately narrows retry/fix sealing condition (only after validation succeeds)
    assert "Only if that revalidation/pre-validation succeeds" in doc_text
    assert "remains **unsealed**" in doc_text

    # Explicitly documents fail-closed structural_inference and missing Run finalization
    assert "no authoritative Run-finalization" in doc_text
    assert "without emitting `structural_inference` as a confirmed missing-event conclusion" in doc_text
