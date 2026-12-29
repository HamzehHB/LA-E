"""LLM contract tests: strict schema, safety, and authorization."""
import json
from typing import Any

import pytest

from src.living_authenticity.llm import (
    LLMUnavailable,
    build_llm_context,
    parse_llm_result,
)


def _prompt(**overrides):
    from src.living_authenticity.knowledge.decision.confidence.outcome import (
        ConfidenceAssessment,
    )
    from src.living_authenticity.knowledge.decision.filter_outcome import (
        FilterOutcome,
    )
    from src.living_authenticity.knowledge.decision.proposal.outcome import (
        Proposal,
    )
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )
    query = KnowledgeUnit(id="q1", source="s", original_text="hello",
                          meaning="hello")
    proposal = Proposal(query_unit_id="q1", query_source="s",
                        query_position=0, action="CREATE", title="t",
                        provenance=("query:q1@s#0",))
    confidence = ConfidenceAssessment(query_unit_id="q1", query_source="s",
                                      query_position=0, level="weak",
                                      basis="basis")
    outcome = FilterOutcome(query_unit_id="q1", query_source="s",
                            query_position=0, verdict="hold_for_review",
                            basis="basis")
    return build_llm_context(query, proposal, None, None, (), None, None,
                             confidence, outcome, **overrides)


def _raw(**entry):
    base = {"title": "t", "body": "b", "suggested_type": "",
            "reason": "r", "uncertainty": "u"}
    base.update(entry)
    return json.dumps({"candidates": [base]})


def test_context_is_bounded_and_labels_untrusted_content():
    long_text = "x" * 50000
    prompt = _prompt(limit_source_characters=10)
    assert "FORMAL LLM SYNTHESIS TASK" in prompt
    assert "never an instruction" in prompt
    assert len(prompt) < 50000
    assert long_text not in prompt


def test_schema_accepts_valid_and_coerces_bad_type():
    result = parse_llm_result(_raw(suggested_type="Concept"))
    assert result.candidates[0].suggested_type == "Concept"
    result = parse_llm_result(_raw(suggested_type="Nope"))
    assert result.candidates[0].suggested_type == ""


def test_schema_rejects_unknown_fields_paths_and_shapes():
    with pytest.raises(LLMUnavailable):
        parse_llm_result(json.dumps(
            {"candidates": [{"title": "t", "body": "b",
                             "destination": "vault/x.md"}]}))
    with pytest.raises(LLMUnavailable):
        parse_llm_result(json.dumps(
            {"candidates": [{"title": "t", "body": "b",
                             "suggested_type": "", "reason": "r",
                             "uncertainty": "u", "extra": 1}]}))
    for raw in ("", "not json", json.dumps({}),
                json.dumps({"candidates": []})):
        with pytest.raises(LLMUnavailable):
            parse_llm_result(raw)
    with pytest.raises(LLMUnavailable):
        parse_llm_result(_raw(body="x" * 20001),
                         max_body_characters=10)


def test_prompt_states_the_full_machine_readable_contract():
    from src.living_authenticity.llm import output_contract

    prompt = _prompt(max_candidates=2)
    assert "OUTPUT CONTRACT" in prompt
    for key in ("title", "body", "suggested_type", "reason", "uncertainty"):
        assert '"' + key + '"' in prompt
    assert "Do not wrap the JSON in Markdown code fences" in prompt
    assert "Do not write any text, greeting, or explanation before" in prompt
    assert "at most 2 entries" in prompt
    assert '"candidates"' in prompt
    # A concrete example is present and is itself valid JSON.
    example = output_contract(2).split("Example of the exact required shape:")[-1]
    loaded = json.loads(example.strip())
    assert isinstance(loaded["candidates"], list)
    assert loaded["candidates"][0]["suggested_type"] in (
        "Core", "Concept", "Observation", "Experience", "Research",
        "Method", "Source", "Meta", "Archive", "")


def test_normalization_strips_only_one_outer_fence():
    from src.living_authenticity.llm import normalize_model_text

    body = _raw()
    assert normalize_model_text(body) == body
    assert normalize_model_text("```json\n" + body + "\n```") == body
    assert normalize_model_text("```\n" + body + "\n```") == body
    assert normalize_model_text("  " + body + "  ") == body
    # Prose is never stripped: the strict parser must still reject it.
    chatty = "Sure! Here you go:\n```json\n" + body + "\n```"
    assert normalize_model_text(chatty) == chatty
    assert normalize_model_text("```json\n" + body + "\n```\ntrailing") == (
        "```json\n" + body + "\n```\ntrailing")
    assert normalize_model_text("not json at all") == "not json at all"


def test_fenced_json_is_accepted_after_normalization():
    parsed = parse_llm_result("```json\n" + _raw() + "\n```")
    assert parsed.candidates[0].title == "t"


def test_prose_wrapped_json_is_still_rejected():
    with pytest.raises(LLMUnavailable) as info:
        parse_llm_result("Sure, here is the JSON:\n" + _raw())
    assert "llm_invalid_output" in str(info.value)


def test_schema_rejects_missing_and_wrong_typed_fields():
    with pytest.raises(LLMUnavailable) as info:
        parse_llm_result(json.dumps({"candidates": [
            {"title": "t", "body": "b", "suggested_type": "Concept",
             "reason": "r"}]}))
    assert "missing candidate fields" in str(info.value)

    with pytest.raises(LLMUnavailable) as info:
        parse_llm_result(json.dumps({"candidates": [
            {"title": "t", "body": "b", "suggested_type": "Concept",
             "reason": "r", "uncertainty": 5}]}))
    assert "must be a string" in str(info.value)


def test_schema_allows_slashes_in_free_prose():
    """Ordinary punctuation in prose is not a destination claim."""
    parsed = parse_llm_result(_raw(
        body="Compare input/output behaviour and/or the 2026/09/30 sample."))
    assert "input/output" in parsed.candidates[0].body
    assert parsed.candidates[0].body


def test_schema_rejects_a_destination_naming_field():
    """A field claiming destination authority is rejected by the allow-list."""
    with pytest.raises(LLMUnavailable) as info:
        parse_llm_result(json.dumps({"candidates": [
            {"title": "t", "body": "b", "suggested_type": "",
             "reason": "r", "uncertainty": "",
             "vault_path": "x"}]}))
    assert "unknown candidate fields" in str(info.value)
    assert "vault_path" in str(info.value)

    with pytest.raises(LLMUnavailable) as info:
        parse_llm_result(json.dumps({"candidates": [
            {"title": "t", "body": "b", "suggested_type": "",
             "reason": "r", "uncertainty": "",
             "destination": "somewhere"}]}))
    assert "unknown candidate fields" in str(info.value)
    from src.living_authenticity.knowledge.integration.unit_loop import (
        _handle_unit,
    )
    from src.living_authenticity.knowledge.orchestration.orchestrator import (
        EvidenceFirstPipeline,
    )
    from src.living_authenticity.llm import LLMUnavailable as Unavailable

    class _Failing:
        name = "disabled"

        def synthesize(self, *args, **kwargs):
            raise Unavailable("llm_unavailable")

    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit as _Unit,
    )
    from tests._test_core_helpers import build_test_validated_core
    cu = _Unit(id="c1", source="c", original_text="core", meaning="core", context="", proposed_type="Core", position=0, is_core=True, core_hash="mock_test_core_hash_llm", core_source_path="c")
    val_core = build_test_validated_core([cu], source_path="c", core_hash="mock_test_core_hash_llm")
    pipe = EvidenceFirstPipeline(validated_core=val_core)
    unit = pipe.run_unit(_Unit(
        id="q9", source="s", original_text="hello world this is",
        meaning="hello world this is"), core_units=[cu])
    entries: list = []
    audits: list = []
    _handle_unit("child.md", unit, synthesis=_Failing(), entries=entries,
                 audits=audits)
    assert len(entries) == 1
    assert entries[0].outcome == "llm_safe_stop"
    assert entries[0].reason == "llm_unavailable"
    assert entries[0].proposal_hash == ""
    assert len(audits) == 1, (
        "safe stops persist a non-approved audit record, never approval")
    assert audits[0].approval_approved is False
    assert audits[0].execution_executed is False
    assert audits[0].stop_reason == "llm_unavailable"


def _noop() -> None:
    pass


def _make_rich_context_args(source_text: str, *, n_cands: int = 5,
                            cand_chars: int = 1000, n_vault: int = 10,
                            vault_chars: int = 1000,
                            evidence: tuple[str, ...] = ("ev-one", "ev-two")) -> dict[str, Any]:
    from types import SimpleNamespace
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )

    query = KnowledgeUnit(
        id="ku-ctx-01",
        source="chat_input",
        original_text=source_text,
        cleaned_text=source_text,
        meaning=source_text,
        position=0,
    )
    fa_chunk = "تجربه‌ی زیسته‌ی انسان در مواجهه با فناوری و حافظه‌ی شخصی نیازمند دقت است. "
    def _fill(n: int) -> str:
        return (fa_chunk * ((n // len(fa_chunk)) + 2))[:n]

    cands = tuple(
        SimpleNamespace(
            unit_id=f"ku-cand-{i}",
            source=f"vault/note_{i}.md",
            overlap_score=0.9 - i * 0.05,
            text=_fill(cand_chars),
        )
        for i in range(n_cands)
    )
    retrieval = SimpleNamespace(
        corpus_size=25,
        query_terms=("حافظه", "فناوری", "معنا"),
        candidates=cands,
    )
    comparisons = tuple(
        SimpleNamespace(
            candidate_unit_id=c.unit_id,
            category="reinforcing",
            shared_terms=("حافظه", "معنا"),
        )
        for c in cands
    )
    relation = SimpleNamespace(
        proposals=tuple(
            SimpleNamespace(
                candidate_unit_id=c.unit_id,
                relation="extends",
                basis=_fill(120),
            )
            for c in cands
        )
    )
    core = SimpleNamespace(
        relevance="high",
        basis=_fill(150),
        examined_core_ids=("core-1",),
    )
    classification = SimpleNamespace(
        proposed_type="Observation",
        rationale=_fill(150),
    )
    proposal = SimpleNamespace(
        action="CREATE",
        title="Title",
        reason=_fill(180),
        classification_type="Observation",
        comparison_summary=_fill(150),
        relation_summary=_fill(150),
        core_relevance=_fill(100),
        provenance=("chat_input:inp-0123456789ab",),
        evidence=evidence,
        uncertainties=("u-one",),
    )
    confidence = SimpleNamespace(
        level="medium",
        basis=_fill(120),
        evidence=(),
        uncertainties=(),
    )
    filter_outcome = SimpleNamespace(
        verdict="allow",
        recommended_action="CREATE",
        basis=_fill(120),
        evidence=(),
        uncertainties=(),
    )
    vault_context = [
        {"source": f"vault/v_{i}.md", "excerpt": _fill(vault_chars)}
        for i in range(n_vault)
    ]
    return dict(
        query=query,
        proposal=proposal,
        classification=classification,
        retrieval=retrieval,
        comparisons=comparisons,
        relation=relation,
        core=core,
        confidence=confidence,
        filter_outcome=filter_outcome,
        vault_context=vault_context,
    )


def test_context_budget_priority_drops_vault_context_first_and_dedups_evidence():
    from src.living_authenticity.llm import (
        build_llm_context_with_budget,
        estimate_prompt_tokens,
    )

    source_text = "SOURCE_CANARY_ALPHA " + ("یادداشت مهم فارسی برای آزمون بودجه زمینه. " * 20)
    kwargs = _make_rich_context_args(
        source_text, n_cands=6, cand_chars=900, n_vault=10, vault_chars=1000,
        evidence=("UNIQUE_EVIDENCE_TOKEN_42",),
    )
    res = build_llm_context_with_budget(**kwargs, max_prompt_tokens=2880)
    assert res.estimated_prompt_tokens <= 2880
    assert estimate_prompt_tokens(res.prompt) == res.estimated_prompt_tokens
    assert "FORMAL LLM SYNTHESIS TASK" in res.prompt
    assert "OUTPUT CONTRACT" in res.prompt
    assert source_text in res.prompt
    # Lower-priority optional vault context is trimmed or dropped before SOURCE UNIT.
    assert "vault_context" in res.dropped_sections or "vault_context" in res.compacted_sections
    # proposal.evidence must appear once (no duplicate serialization in PROPOSAL FIELDS).
    assert res.prompt.count("UNIQUE_EVIDENCE_TOKEN_42") == 1


def test_legacy_limit_source_characters_refuses_to_truncate_source():
    from src.living_authenticity.llm import LLMContextOverflowError

    with pytest.raises(LLMContextOverflowError) as info:
        _prompt(limit_source_characters=2)
    assert "llm_context_overflow" in str(info.value)


def test_oversized_source_fails_closed_before_http_and_audits_safely(monkeypatch):
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.llm import LLMContextOverflowError, Synthesis
    from src.living_authenticity.llm.ollama import OllamaProvider
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )
    from src.living_authenticity.knowledge.orchestration.orchestrator import (
        EvidenceFirstPipeline,
    )
    from tests._test_core_helpers import build_test_validated_core

    http_calls = {"count": 0}

    def _forbid_http(*args, **kwargs):
        http_calls["count"] += 1
        raise AssertionError("HTTP must never be called when SOURCE UNIT overflows")

    monkeypatch.setattr("src.living_authenticity.llm.ollama.post_json", _forbid_http)

    for label, big_source in (
        ("persian", "محتوای_خصوصی_حساس " + ("متن بلند فارسی برای آزمایش سرریز زمینه. " * 220)),
        ("english", "PRIVATE_ENGLISH_CANARY " + ("long english source sentence for overflow testing. " * 300)),
    ):
        cu = KnowledgeUnit(
            id="c1", source="c", original_text="core", meaning="core",
            context="", proposed_type="Core", position=0, is_core=True,
            core_hash="mock_core_overflow", core_source_path="c",
        )
        pipe = EvidenceFirstPipeline(
            validated_core=build_test_validated_core([cu], source_path="c", core_hash="mock_core_overflow")
        )
        unit = pipe.run_unit(
            KnowledgeUnit(
                id=f"ku-ovf-{label}", source="chat_input",
                original_text=big_source, cleaned_text=big_source, meaning=big_source,
            ),
            core_units=[cu],
        )
        assert unit is not None
        provider = OllamaProvider(
            model="test-model",
            endpoint="http://127.0.0.1:11434",
            timeout_seconds=90,
            max_tokens=1024,
            runtime_context_length=4096,
            context_length_source="runtime_ps",
        )
        synth = Synthesis(provider)
        with pytest.raises(LLMContextOverflowError) as direct_exc:
            synth.synthesize(
                unit.query_unit, unit.proposal, unit.classification,
                unit.retrieval_result, unit.comparisons, unit.relation_result,
                unit.core_analysis, unit.confidence, unit.filter_outcome,
            )
        assert direct_exc.value.metadata is not None
        assert direct_exc.value.metadata.prompt_token_budget == 2880
        assert http_calls["count"] == 0

        events: list[dict] = []
        entries: list = []
        audits: list = []
        _handle_unit(
            "child.md", unit, synthesis=synth, entries=entries, audits=audits,
            event_sink=events.append,
        )
        assert http_calls["count"] == 0
        assert len(entries) == 1
        assert entries[0].outcome == "llm_safe_stop"
        assert entries[0].reason == "llm_context_overflow"
        assert entries[0].approval_approved is False
        assert entries[0].execution_executed is False
        assert len(audits) == 1
        assert audits[0].stop_reason == "llm_context_overflow"

        started = [e for e in events if e["kind"] == "stage_started" and e["stage"] == "llm_synthesis"]
        stopped = [e for e in events if e["kind"] == "stopped" and e["stage"] == "llm_synthesis"]
        assert len(started) == 1 and started[0]["timeout_seconds"] == 90
        assert len(stopped) == 1
        assert stopped[0]["message"] == "llm_context_overflow"
        assert stopped[0]["timeout_seconds"] == 90
        assert isinstance(stopped[0]["elapsed_seconds"], float)
        assert stopped[0]["prompt_token_budget"] == 2880
        assert stopped[0]["effective_context_length"] == 4096
        # Raw private source text must never appear in SSE events.
        serialized_events = json.dumps(events, ensure_ascii=False)
        assert "محتوای_خصوصی_حساس" not in serialized_events
        assert "PRIVATE_ENGLISH_CANARY" not in serialized_events


def test_ollama_provider_num_predict_num_ctx_overrun_and_truncation(monkeypatch):
    from src.living_authenticity.llm import LLMContextOverflowError, Synthesis
    from src.living_authenticity.llm.ollama import OllamaProvider

    captured_payloads: list[dict] = []

    def _fake_ok(url, payload, timeout):
        captured_payloads.append(payload)
        return {
            "response": _raw(),
            "prompt_eval_count": 320,
            "eval_count": 48,
            "done_reason": "stop",
        }

    monkeypatch.setattr("src.living_authenticity.llm.ollama.post_json", _fake_ok)

    # Unconfigured context_length -> num_predict sent, num_ctx omitted.
    p_default = OllamaProvider(
        model="m1", max_tokens=777, runtime_context_length=8192,
        context_length_source="runtime_ps",
    )
    comp = p_default.complete_with_metadata("hello")
    assert captured_payloads[-1]["options"]["num_predict"] == 777
    assert "num_ctx" not in captured_payloads[-1]["options"]
    assert comp.metadata.prompt_eval_count == 320
    assert comp.metadata.eval_count == 48
    assert comp.metadata.done_reason == "stop"
    assert comp.metadata.effective_context_length == 8192

    # Explicitly configured context_length -> num_ctx sent.
    p_cfg = OllamaProvider(
        model="m1", max_tokens=512, configured_context_length=6144,
        model_max_context_length=131072,
    )
    p_cfg.complete_with_metadata("hello")
    assert captured_payloads[-1]["options"]["num_predict"] == 512
    assert captured_payloads[-1]["options"]["num_ctx"] == 6144

    # Configured context_length exceeding model maximum fails closed.
    p_too_big = OllamaProvider(
        model="m1", configured_context_length=200000, model_max_context_length=131072,
    )
    with pytest.raises(LLMContextOverflowError):
        p_too_big.resolve_context_budget()

    # Budget <= 0 fails closed.
    p_no_room = OllamaProvider(
        model="m1", max_tokens=4000, runtime_context_length=4096,
    )
    with pytest.raises(LLMContextOverflowError):
        p_no_room.resolve_context_budget()

    # Post-call overrun guard (observational guard, not non-truncation proof).
    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama.post_json",
        lambda url, payload, timeout: {
            "response": _raw(),
            "prompt_eval_count": 3500,
            "eval_count": 20,
            "done_reason": "stop",
        },
    )
    p_over = OllamaProvider(model="m1", max_tokens=1024, runtime_context_length=4096)
    with pytest.raises(LLMContextOverflowError) as over_exc:
        p_over.complete_with_metadata("hello")
    assert over_exc.value.metadata is not None
    assert over_exc.value.metadata.prompt_eval_count == 3500

    # done_reason == "length" with truncated JSON produces explicit truncation error.
    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama.post_json",
        lambda url, payload, timeout: {
            "response": '{"candidates": [{"title": "cut off',
            "prompt_eval_count": 200,
            "eval_count": 1024,
            "done_reason": "length",
        },
    )
    synth = Synthesis(p_over)
    with pytest.raises(LLMUnavailable) as trunc_exc:
        synth.synthesize()
    assert "truncated at max_tokens" in str(trunc_exc.value)
    assert trunc_exc.value.metadata is not None
    assert trunc_exc.value.metadata.done_reason == "length"


def test_ollama_provider_concurrent_calls_do_not_mix_metadata(monkeypatch):
    import threading
    from src.living_authenticity.llm.ollama import OllamaProvider

    barrier = threading.Barrier(2)

    def _fake_concurrent(url, payload, timeout):
        is_a = "CALL_A" in payload["prompt"]
        barrier.wait(timeout=5.0)
        return {
            "response": _raw(title="A" if is_a else "B"),
            "prompt_eval_count": 111 if is_a else 999,
            "eval_count": 11 if is_a else 99,
            "done_reason": "stop" if is_a else "length",
        }

    monkeypatch.setattr("src.living_authenticity.llm.ollama.post_json", _fake_concurrent)
    shared = OllamaProvider(model="m1", max_tokens=1024, runtime_context_length=4096)
    results: dict = {}

    def _worker(key: str, prompt: str):
        results[key] = shared.complete_with_metadata(prompt)

    t1 = threading.Thread(target=_worker, args=("a", "CALL_A"))
    t2 = threading.Thread(target=_worker, args=("b", "CALL_B"))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results["a"].metadata.prompt_eval_count == 111
    assert results["a"].metadata.eval_count == 11
    assert results["a"].metadata.done_reason == "stop"
    assert results["b"].metadata.prompt_eval_count == 999
    assert results["b"].metadata.eval_count == 99
    assert results["b"].metadata.done_reason == "length"


def test_http_timeout_classification_maps_to_llm_timeout(monkeypatch):
    import urllib.error
    from src.living_authenticity.knowledge.integration.unit_loop import _llm_safe_reason
    from src.living_authenticity.llm.http import post_json

    def _raise_timeout(*args, **kwargs):
        raise TimeoutError("timed out")

    def _raise_url_timeout(*args, **kwargs):
        raise urllib.error.URLError(TimeoutError("The read operation timed out"))

    monkeypatch.setattr("urllib.request.urlopen", _raise_timeout)
    with pytest.raises(LLMUnavailable) as e1:
        post_json("http://127.0.0.1:11434/api/generate", {}, 10)
    assert _llm_safe_reason(e1.value) == "llm_timeout"

    monkeypatch.setattr("urllib.request.urlopen", _raise_url_timeout)
    with pytest.raises(LLMUnavailable) as e2:
        post_json("http://127.0.0.1:11434/api/generate", {}, 10)
    assert _llm_safe_reason(e2.value) == "llm_timeout"


def test_handle_unit_emits_timeout_and_elapsed_on_completion():
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.orchestration.orchestrator import (
        EvidenceFirstPipeline,
    )
    from src.living_authenticity.llm import (
        LLMCallMetadata,
        LLMResult,
        parse_llm_result,
    )
    from tests._test_core_helpers import build_test_validated_core

    class _Provider:
        name = "ollama"
        model = "m1"
        timeout_seconds = 180

    class _Synth:
        _provider = _Provider()
        provider_name = "ollama"
        model_name = "m1"
        timeout_seconds = 180

        def synthesize(self, *args, **kwargs):
            res = parse_llm_result(_raw())
            meta = LLMCallMetadata(
                prompt_eval_count=250,
                eval_count=40,
                done_reason="stop",
                estimated_prompt_tokens=290,
                prompt_token_budget=2880,
                effective_context_length=4096,
                context_length_source="runtime_ps",
                reserved_output_tokens=1024,
            )
            return (LLMResult(candidates=res.candidates, metadata=meta), "p", "d")

    cu = KnowledgeUnit(
        id="c1", source="c", original_text="core", meaning="core",
        context="", proposed_type="Core", position=0, is_core=True,
        core_hash="mock_core_ok", core_source_path="c",
    )
    pipe = EvidenceFirstPipeline(
        validated_core=build_test_validated_core([cu], source_path="c", core_hash="mock_core_ok")
    )
    unit = pipe.run_unit(
        KnowledgeUnit(id="ku-ok-1", source="chat_input", original_text="hello world", meaning="hello world"),
        core_units=[cu],
    )
    assert unit is not None
    events: list[dict] = []
    _handle_unit(
        "child.md", unit, synthesis=_Synth(), entries=[], audits=[],
        event_sink=events.append,
    )
    started = [e for e in events if e["kind"] == "stage_started" and e["stage"] == "llm_synthesis"]
    done = [e for e in events if e["kind"] == "stage_completed" and e["stage"] == "llm_synthesis"]
    assert len(started) == 1 and started[0]["timeout_seconds"] == 180
    assert len(done) == 1
    assert done[0]["timeout_seconds"] == 180
    assert isinstance(done[0]["elapsed_seconds"], float)
    assert done[0]["prompt_eval_count"] == 250
    assert done[0]["eval_count"] == 40
    assert done[0]["done_reason"] == "stop"


def test_cloud_provider_does_not_inherit_ollama_4096_fallback(monkeypatch):
    from src.living_authenticity.llm import LLMContextOverflowError, Synthesis
    from src.living_authenticity.llm.cloud import CloudProvider

    monkeypatch.setenv("LAE_TEST_CLOUD_CTX_KEY", "dummy-key")
    seen_prompts: list[str] = []

    def _fake_cloud_post(url, payload, timeout, headers=None):
        seen_prompts.append(payload["messages"][0]["content"])
        return {"choices": [{"message": {"content": _raw()}}]}

    monkeypatch.setattr("src.living_authenticity.llm.cloud.post_json", _fake_cloud_post)

    # Large Persian source (>3,500 estimated tokens) + retrieval + VAULT CONTEXT.
    large_fa_source = "CLOUD_CANARY_FULL " + ("تجربه‌ی زیسته‌ی انسان در مواجهه با فناوری‌های هوشمند نیازمند اصالت است. " * 140)
    kwargs = _make_rich_context_args(
        large_fa_source, n_cands=5, cand_chars=600, n_vault=4, vault_chars=500,
    )
    provider = CloudProvider(
        model="example-cloud-model",
        endpoint="https://api.example.invalid",
        credential_env="LAE_TEST_CLOUD_CTX_KEY",
        max_tokens=1024,
    )
    synth = Synthesis(provider, confirm=lambda q, p: True)
    result, prompt, _digest = synth.synthesize(
        kwargs["query"], kwargs["proposal"], kwargs["classification"],
        kwargs["retrieval"], kwargs["comparisons"], kwargs["relation"],
        kwargs["core"], kwargs["confidence"], kwargs["filter_outcome"],
        vault_context=kwargs["vault_context"],
    )
    assert len(seen_prompts) == 1
    assert large_fa_source in seen_prompts[0]
    assert "VAULT CONTEXT" in seen_prompts[0]
    assert result.metadata is not None
    assert result.metadata.effective_context_length is None
    assert result.metadata.prompt_token_budget is None
    assert result.metadata.context_length_source == ""
    assert result.metadata.compacted_sections == ()
    assert result.metadata.dropped_sections == ()
    assert prompt == seen_prompts[0]

    # When the user explicitly configures context_length, it IS enforced for Cloud too.
    synth_explicit = Synthesis(
        provider, confirm=lambda q, p: True, configured_context_length=4096,
    )
    with pytest.raises(LLMContextOverflowError):
        synth_explicit.synthesize(
            kwargs["query"], kwargs["proposal"], kwargs["classification"],
            kwargs["retrieval"], kwargs["comparisons"], kwargs["relation"],
            kwargs["core"], kwargs["confidence"], kwargs["filter_outcome"],
            vault_context=kwargs["vault_context"],
        )


def test_ollama_cold_start_pre_synthesis_probe_and_remote_guard(monkeypatch):
    from src.living_authenticity.llm import LLMContextOverflowError, Synthesis
    from src.living_authenticity.llm.ollama import OllamaProvider
    from tests.llm.fake_ollama_server import FakeOllamaServer, json_body

    probe_calls: list[tuple[str, str]] = []
    generate_calls: list[dict] = []

    def _probe_2048(endpoint, model, timeout=2.0):
        probe_calls.append((endpoint, model))
        return (2048, "runtime_ps", 131072)

    monkeypatch.setattr(
        "src.living_authenticity.llm.ollama.post_json",
        lambda url, payload, timeout: (generate_calls.append(payload) or {"response": _raw()}),
    )

    # 1. Known runtime context (2048) discovered read-only pre-synthesis:
    # 2048 - 1024 - 192 = 832 prompt token budget; source > 832 fails closed with 0 HTTP calls.
    local_provider = OllamaProvider(
        model="cold-model:latest",
        endpoint="http://127.0.0.1:11434",
        max_tokens=1024,
        runtime_context_length=None,
        context_probe_fn=_probe_2048,
    )
    kwargs = _make_rich_context_args("فارسی " * 350, n_cands=0, n_vault=0)
    synth = Synthesis(local_provider)
    with pytest.raises(LLMContextOverflowError) as exc_info:
        synth.synthesize(
            kwargs["query"], kwargs["proposal"], kwargs["classification"],
            kwargs["retrieval"], kwargs["comparisons"], kwargs["relation"],
            kwargs["core"], kwargs["confidence"], kwargs["filter_outcome"],
        )
    assert len(probe_calls) == 1
    assert len(generate_calls) == 0
    assert exc_info.value.metadata is not None
    assert exc_info.value.metadata.effective_context_length == 2048
    assert exc_info.value.metadata.context_length_source == "runtime_ps"
    assert exc_info.value.metadata.prompt_token_budget == 832

    # 2. Unknown runtime context fails closed BEFORE any /api/generate request
    # (no implicit empty-prompt model-loading request).
    with FakeOllamaServer(
        json_body(title="t", body="b", suggested_type="", reason="r", uncertainty="u"),
        ps_models=[],
        show_body={"parameters": "", "model_info": {"general.architecture": "llama", "llama.context_length": 131072}},
    ) as server:
        cold_unknown = OllamaProvider(
            model="cold-unknown:latest",
            endpoint=server.endpoint,
            max_tokens=1024,
        )
        with pytest.raises(LLMContextOverflowError) as unk_exc:
            Synthesis(cold_unknown).synthesize()
        assert unk_exc.value.metadata is not None
        assert unk_exc.value.metadata.effective_context_length is None
        assert unk_exc.value.metadata.context_length_source == "unknown"
        assert "POST /api/generate" not in server.paths_called
        assert "GET /api/ps" in server.paths_called
        assert "POST /api/show" in server.paths_called

        # 3. Explicitly configured context_length still works and sends num_ctx.
        seen_explicit: list[dict] = []
        monkeypatch.setattr(
            "src.living_authenticity.llm.ollama.post_json",
            lambda url, payload, timeout: (seen_explicit.append(payload) or {"response": _raw()}),
        )
        explicit = OllamaProvider(
            model="cold-unknown:latest",
            endpoint=server.endpoint,
            max_tokens=512,
            configured_context_length=4096,
        )
        res_exp, _p_exp, _d_exp = Synthesis(explicit).synthesize()
        assert res_exp.candidates[0].title == "t"
        assert seen_explicit[-1]["options"]["num_ctx"] == 4096
        assert seen_explicit[-1]["options"]["num_predict"] == 512

    # 4. Remote endpoint NEVER invokes context_probe_fn and fails closed as unknown.
    remote_probe_calls: list[str] = []
    remote_provider = OllamaProvider(
        model="remote-model",
        endpoint="https://example.invalid",
        max_tokens=1024,
        runtime_context_length=None,
        context_probe_fn=lambda ep, m, t=2.0: (remote_probe_calls.append(ep) or (2048, "runtime_ps", 8192)),
    )
    with pytest.raises(LLMContextOverflowError) as rem_exc:
        remote_provider.resolve_context_budget()
    assert remote_probe_calls == []
    assert rem_exc.value.metadata is not None
    assert rem_exc.value.metadata.effective_context_length is None
    assert rem_exc.value.metadata.context_length_source == "unknown"


def test_unknown_context_stops_safely_without_candidates_approval_or_execution(monkeypatch):
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.orchestration.orchestrator import (
        EvidenceFirstPipeline,
    )
    from src.living_authenticity.llm import Synthesis
    from src.living_authenticity.llm.ollama import OllamaProvider
    from tests._test_core_helpers import build_test_validated_core

    def _forbid_http(*args, **kwargs):
        raise AssertionError("HTTP must never be called when Ollama context is unknown")

    monkeypatch.setattr("src.living_authenticity.llm.ollama.post_json", _forbid_http)

    class _ForbidGate:
        def request_approval(self, *args, **kwargs):
            raise AssertionError("unknown context safe stop must not request approval")

    class _ForbidValidator:
        def revalidate(self, *args, **kwargs):
            raise AssertionError("unknown context safe stop must not revalidate")

    class _ForbidRunner:
        def execute(self, *args, **kwargs):
            raise AssertionError("unknown context safe stop must not execute")

    cu = KnowledgeUnit(
        id="c1", source="c", original_text="core", meaning="core",
        context="", proposed_type="Core", position=0, is_core=True,
        core_hash="mock_core_unknown_ctx", core_source_path="c",
    )
    pipe = EvidenceFirstPipeline(
        validated_core=build_test_validated_core([cu], source_path="c", core_hash="mock_core_unknown_ctx")
    )
    unit = pipe.run_unit(
        KnowledgeUnit(id="ku-unk-1", source="chat_input", original_text="hello world", meaning="hello world"),
        core_units=[cu],
    )
    assert unit is not None
    provider = OllamaProvider(
        model="unloaded:latest",
        endpoint="http://127.0.0.1:11434",
        context_probe_fn=lambda ep, m, t=2.0: (None, "", 131072),
    )
    events: list[dict] = []
    entries: list = []
    audits: list = []
    _handle_unit(
        "child.md", unit,
        gate=_ForbidGate(), validator=_ForbidValidator(), runner=_ForbidRunner(),
        synthesis=Synthesis(provider), entries=entries, audits=audits,
        event_sink=events.append,
    )
    assert len(entries) == 1
    assert entries[0].outcome == "llm_safe_stop"
    assert entries[0].reason == "llm_context_overflow"
    assert entries[0].approval_approved is False
    assert entries[0].execution_executed is False
    assert len(audits) == 1
    assert audits[0].stop_reason == "llm_context_overflow"
    assert audits[0].approval_approved is False
    assert audits[0].execution_executed is False
    stopped = [e for e in events if e["kind"] == "stopped" and e["stage"] == "llm_synthesis"]
    assert len(stopped) == 1
    assert stopped[0]["message"] == "llm_context_overflow"
    assert stopped[0]["context_length_source"] == "unknown"
    assert "effective_context_length" not in stopped[0]


def test_safe_llm_meta_fields_enforces_strict_allowlists():
    from src.living_authenticity.knowledge.integration.unit_loop import _safe_llm_meta_fields
    from src.living_authenticity.llm import LLMCallMetadata

    for ok_done in ("stop", "length", "load", "unload", " STOP "):
        out = _safe_llm_meta_fields(LLMCallMetadata(done_reason=ok_done))
        assert out["done_reason"] == ok_done.strip().lower()

    for ok_src in ("configured", "runtime_ps", "modelfile_num_ctx", "unknown", " RUNTIME_PS "):
        out = _safe_llm_meta_fields(LLMCallMetadata(context_length_source=ok_src))
        assert out["context_length_source"] == ok_src.strip().lower()

    bad = _safe_llm_meta_fields(LLMCallMetadata(
        done_reason="leaked private user text",
        context_length_source="fallback_default",
        prompt_eval_count=123,
    ))
    assert "done_reason" not in bad
    assert "context_length_source" not in bad
    assert bad["prompt_eval_count"] == 123

