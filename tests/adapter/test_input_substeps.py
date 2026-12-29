"""Tests for Phase 4 — Increment 2: Input canonical substages and phased telemetry.

Verifies:
1. All 5 canonical Input substages emit phased events (started, completed).
2. Letter count check fails closed (< 50 letters) with phase="failed" and error_code="insufficient_letter_count".
3. Cooperative boundary cancellation stops before starting subsequent substage, emits zero false
   cancelled events for unstarted substages, and returns InputOutcome.STOPPED.
4. Launcher wires observer and should_cancel, maps InputOutcome.STOPPED to terminal_outcome="stopped_by_user",
   and skips _execute_run().
5. At-most-once substage lifecycle invariant holds for Input substages across retry and recovery
   (single forward pass per run_id, previous run sealed, late appends rejected, and zero cyclic re-executions).
"""
from pathlib import Path
import pytest

from src.living_authenticity.knowledge.input.processor import (
    process_input,
    InputOutcome,
    InputEvaluationResult,
)
from src.living_authenticity.adapter.app import Launcher


def test_input_emits_all_five_canonical_substages():
    """Valid input must sequentially execute all 5 canonical substages with phased telemetry."""
    events = []

    def sink(event):
        events.append(dict(event))

    text = (
        "Observation:\n"
        "Researchers working under cognitive compression require reliable traceability "
        "and clear verification milestones across all stages of data ingestion and governance.\n\n"
        "Relations:\n"
        "[[Traceability]]\n"
        "[[Autonomy]]\n"
    )

    result = process_input(
        text,
        source_type="chat_input",
        source_mode="examples",
        input_id="inp-test-5stages",
        run_id="run-input-5stages",
        observer=sink,
    )

    assert result.valid is True
    assert result.outcome == InputOutcome.ACCEPTED
    assert result.provenance is not None

    status_events = [e for e in events if e.get("kind") == "status" and e.get("stage") == "input"]
    operations = [e.get("operation") for e in status_events]

    expected_canonical_sequence = [
        "source_selection",
        "source_selection",
        "encoding_boundary",
        "encoding_boundary",
        "provenance_id",
        "provenance_id",
        "letter_count_check",
        "letter_count_check",
        "noise_defense",
        "noise_defense",
    ]
    assert operations == expected_canonical_sequence

    # Verify each substage emitted started followed by completed
    for op in ("source_selection", "encoding_boundary", "provenance_id", "letter_count_check", "noise_defense"):
        op_events = [e for e in status_events if e.get("operation") == op]
        assert len(op_events) == 2, f"Substage '{op}' must emit started and completed"
        assert op_events[0]["phase"] == "started"
        assert op_events[1]["phase"] == "completed"
        assert op_events[0]["run_id"] == "run-input-5stages"
        assert op_events[1]["run_id"] == "run-input-5stages"


def test_input_threshold_failure_emits_failed_phase():
    """Text below 50 letters must fail at letter_count_check with phase="failed"."""
    events = []

    def sink(event):
        events.append(dict(event))

    short_text = "Too short"  # 8 letters

    result = process_input(
        short_text,
        source_type="chat_input",
        source_mode="examples",
        run_id="run-short",
        observer=sink,
    )

    assert result.valid is False
    assert result.outcome == InputOutcome.NEEDS_CLARIFICATION
    assert result.error_code == "insufficient_letter_count"

    status_events = [e for e in events if e.get("kind") == "status" and e.get("stage") == "input"]
    check_events = [e for e in status_events if e.get("operation") == "letter_count_check"]

    assert len(check_events) == 2
    assert check_events[0]["phase"] == "started"
    assert check_events[1]["phase"] == "failed"
    assert check_events[1]["error_code"] == "insufficient_letter_count"

    # Crucially: subsequent substage (noise_defense) was never reached/started
    assert not any(e.get("operation") == "noise_defense" for e in status_events)


def test_cooperative_boundary_cancellation_emits_zero_false_cancelled_events():
    """Cancelling at substage boundary halts execution and emits NO false cancelled events for unstarted substages."""
    events = []

    def sink(event):
        events.append(dict(event))

    call_count = 0

    def cancel_after_substage_2():
        nonlocal call_count
        call_count += 1
        # Substage 1 check -> false; Substage 2 check -> false; Substage 3 check -> true
        return call_count >= 3

    text = (
        "Observation:\n"
        "Researchers working under cognitive compression require reliable traceability "
        "and clear verification milestones across all stages of data ingestion and governance.\n\n"
        "Relations:\n"
        "[[Traceability]]\n"
        "[[Autonomy]]\n"
    )

    result = process_input(
        text,
        source_type="chat_input",
        source_mode="examples",
        run_id="run-cancel-boundary",
        observer=sink,
        should_cancel=cancel_after_substage_2,
    )

    assert result.valid is False
    assert result.outcome == InputOutcome.STOPPED

    status_events = [e for e in events if e.get("kind") == "status" and e.get("stage") == "input"]

    # Substage 1 & 2 completed normally
    assert any(e.get("operation") == "source_selection" and e.get("phase") == "completed" for e in status_events)
    assert any(e.get("operation") == "encoding_boundary" and e.get("phase") == "completed" for e in status_events)

    # Substage 3, 4, 5 were NEVER started: NO started, NO completed, and NO false cancelled events
    assert not any(e.get("operation") in ("provenance_id", "letter_count_check", "noise_defense") for e in status_events)
    assert not any(e.get("phase") == "cancelled" for e in status_events)


def test_launcher_wires_cancellation_and_bypasses_execute_run(tmp_path):
    """Launcher must wire cancellation to input processor and skip _execute_run on STOPPED."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    launcher = Launcher(
        paths={
            "audit": {"root": str(audit_root), "passed": str(audit_root / "passed"), "failed": str(audit_root / "failed")},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    executed_run_called = False
    original_execute_run = launcher._execute_run

    def mock_execute_run(*args, **kwargs):
        nonlocal executed_run_called
        executed_run_called = True
        return original_execute_run(*args, **kwargs)

    launcher._execute_run = mock_execute_run

    run_id = "run-stopped-at-input"
    # Mark run as cancelled before execution
    with launcher._lock:
        launcher._cancel_flags.add(run_id)

    valid_text = (
        "Observation:\n"
        "Researchers working under cognitive compression require reliable traceability "
        "and clear verification milestones across all stages of data ingestion and governance.\n\n"
        "Relations:\n"
        "[[Traceability]]\n"
        "[[Autonomy]]\n"
    )

    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="examples",
    )

    events = launcher.events.since(0)

    # _execute_run was never reached
    assert executed_run_called is False

    # Check terminal report
    report = launcher._reports.get(run_id)
    assert report is not None
    assert report["outcome"] == "STOPPED"
    assert report["terminal_outcome"] == "stopped_by_user"

    # Stopped events emitted
    stopped_events = [e for e in events if e.get("kind") == "stopped"]
    assert len(stopped_events) >= 1
    assert stopped_events[0]["run_id"] == run_id


def test_at_most_once_substage_lifecycle_invariant_on_retry_and_recovery(tmp_path, monkeypatch):
    """Verifies that retry/recovery adheres to the at-most-once substage lifecycle invariant for Input substages:
    1. Initial run executes input substages at most once.
    2. Paused run creates a new run_id upon retry/recovery.
    3. Previous run is permanently sealed; late appends are rejected.
    4. Substage execution under new_run_id is single-pass (no duplicate started events).
    5. No substage re-executes under the previous run_id.
    """
    import time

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

    # 1. First run triggers transient error in _execute_run to pause the run
    fail_first = [True]

    def conditional_execute(*args, **kwargs):
        if fail_first[0]:
            raise RuntimeError("Simulated transient connection drop")
        return {"accepted": True, "executed": 1, "processed": 1, "held": 0, "proposals": []}

    monkeypatch.setattr(launcher, "_execute_run", conditional_execute)

    res1 = launcher.start_run(input_text=valid_text, source_mode="examples")
    run_id_1 = res1["run_id"]

    for _ in range(50):
        with launcher._lock:
            if run_id_1 in launcher._reports:
                break
        time.sleep(0.05)

    assert launcher._reports[run_id_1]["terminal_outcome"] == "infrastructure_error"
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == run_id_1
    assert launcher.events.is_sealed(run_id_1) is False

    # Verify run_id_1 events: all 6 input substages executed at most once
    events_1 = [e for e in launcher.events.since(0) if e.get("run_id") == run_id_1]
    input_status_1 = [e for e in events_1 if e.get("kind") == "status" and e.get("stage") == "input"]
    canonical_ops = ("source_selection", "encoding_boundary", "provenance_id", "letter_count_check", "noise_defense", "safety_checks")
    for op in canonical_ops:
        op_starts = [e for e in input_status_1 if e.get("operation") == op and e.get("phase") == "started"]
        assert len(op_starts) == 1, f"Operation {op} must have exactly one started event in first run"

    # 2. Clear failure flag and recover via fix_paused_run
    fail_first[0] = False

    res2 = launcher.fix_paused_run(run_id=run_id_1, input_text=valid_text)
    run_id_2 = res2["run_id"]

    assert run_id_2 != run_id_1
    assert res2["resumed_from_run_id"] == run_id_1

    # Invariant: run_id_1 is sealed and rejects late appends
    assert launcher.events.is_sealed(run_id_1) is True
    assert launcher.events.append({
        "kind": "status",
        "stage": "input",
        "run_id": run_id_1,
        "phase": "started",
        "operation": "source_selection",
    }) == 0

    # Wait for run_id_2 to complete
    for _ in range(50):
        with launcher._lock:
            if run_id_2 in launcher._reports:
                break
        time.sleep(0.05)

    assert run_id_2 in launcher._reports
    assert launcher.events.is_sealed(run_id_2) is True

    # 3. Comprehensive at-most-once lifecycle check across all events
    all_events = launcher.events.since(0)

    # Ensure zero late events were appended for run_id_1 after fix
    post_seal_1 = [e for e in all_events if e.get("run_id") == run_id_1]
    assert len(post_seal_1) == len(events_1), "No events must be appended to run_id_1 after sealing"

    # Under run_id_2, each canonical input substage executed exactly once
    input_status_2 = [e for e in all_events if e.get("run_id") == run_id_2 and e.get("kind") == "status" and e.get("stage") == "input"]
    for op in canonical_ops:
        starts_2 = [e for e in input_status_2 if e.get("operation") == op and e.get("phase") == "started"]
        completions_2 = [e for e in input_status_2 if e.get("operation") == op and e.get("phase") == "completed"]
        assert len(starts_2) == 1, f"Operation {op} in run 2 must have exactly one started event"
        assert len(completions_2) == 1, f"Operation {op} in run 2 must have exactly one completed event"

    # Global invariant: across ALL runs, no canonical substage under any single run_id
    # ever had multiple started events (no started -> completed -> started cycles)
    for r_id in (run_id_1, run_id_2):
        run_events = [e for e in all_events if e.get("run_id") == r_id]
        for op in canonical_ops:
            starts = [e for e in run_events if e.get("operation") == op and e.get("phase") == "started"]
            assert len(starts) <= 1, f"Run {r_id} violated at-most-once for {op}"


def test_source_selection_emits_flat_top_level_source_type_events():
    """source_selection completed/failed and input stage_completed carry flat top-level source_type."""
    from src.living_authenticity.knowledge.input.processor import process_input

    ok_events = []
    valid_text = (
        "Authentic qualitative observation describing lived meaning "
        "and reflective autonomy in everyday research practice."
    )
    res_ok = process_input(valid_text, source_type="chat_input", observer=ok_events.append)
    assert res_ok.valid is True
    sel_ok = [e for e in ok_events if e.get("operation") == "source_selection" and e.get("phase") == "completed"]
    assert len(sel_ok) == 1
    assert sel_ok[0]["source_type"] == "chat_input"

    bad_events = []
    res_bad = process_input(valid_text, source_type="pdf_upload", observer=bad_events.append)
    assert res_bad.valid is False
    sel_bad = [e for e in bad_events if e.get("operation") == "source_selection" and e.get("phase") == "failed"]
    assert len(sel_bad) == 1
    assert sel_bad[0]["source_type"] == "pdf_upload"
    assert sel_bad[0]["error_code"] == "unsupported_source_type"


def test_encoding_boundary_emits_flat_input_type_and_preserves_five_ops():
    """Input Type Detection lives inside encoding_boundary with flat input_type and 5 canonical ops."""
    from src.living_authenticity.knowledge.input.processor import process_input

    ok_events = []
    valid_text = (
        "Authentic qualitative observation describing lived meaning "
        "and reflective autonomy in everyday research practice."
    )
    res_ok = process_input(
        valid_text,
        source_type="chat_input",
        input_type="text",
        observer=ok_events.append,
    )
    assert res_ok.valid is True
    assert res_ok.provenance is not None
    assert res_ok.provenance.input_type == "text"
    ops_order = [e["operation"] for e in ok_events if e.get("phase") == "started"]
    assert ops_order == [
        "source_selection",
        "encoding_boundary",
        "provenance_id",
        "letter_count_check",
        "noise_defense",
    ]
    enc_ok = [e for e in ok_events if e.get("operation") == "encoding_boundary" and e.get("phase") == "completed"]
    assert len(enc_ok) == 1
    assert enc_ok[0]["input_type"] == "text"

    bad_events = []
    res_bad = process_input(
        valid_text,
        source_type="chat_input",
        input_type="pdf",
        observer=bad_events.append,
    )
    assert res_bad.valid is False
    enc_bad = [e for e in bad_events if e.get("operation") == "encoding_boundary" and e.get("phase") == "failed"]
    assert len(enc_bad) == 1
    assert enc_bad[0]["input_type"] == "pdf"
    assert enc_bad[0]["error_code"] == "unsupported_input_type"


def test_paused_run_recovery_provenance_matrix(tmp_path, monkeypatch):
    """Verify all 5 paused-run historical provenance matrix cases, Path 4 removal, and no duplicate audits."""
    import json
    import urllib.error
    import urllib.request
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.adapter.server import LauncherServer
    from tests._test_core_helpers import build_test_validated_core
    from tests.integration.test_run_governance import _core

    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher = Launcher(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    val_core = build_test_validated_core([_core()], source_path="core", core_hash="hash_matrix")
    monkeypatch.setattr(
        "src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core",
        lambda *args, **kwargs: val_core,
    )
    dispatched = []

    def fake_dispatch(self, **kwargs):
        dispatched.append(kwargs)
        self._active_run_id = ""
        return {
            "run_id": kwargs["run_id"],
            "accepted": True,
            "source_type": kwargs["source_type"],
            "input_type": kwargs["input_type"],
        }

    monkeypatch.setattr(Launcher, "_dispatch_run", fake_dispatch)

    # Case 1a: Valid historical (source_type, input_type, input_id) -> retry preserves all
    launcher._paused_run = {
        "run_id": "run-m-1a",
        "input_text": "Original text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-orig1234",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    launcher.retry_paused_run(run_id="run-m-1a")
    assert dispatched[-1]["source_type"] == "chat_input"
    assert dispatched[-1]["input_type"] == "text"
    assert dispatched[-1]["input_id"] == "inp-orig1234"

    # Case 1b: fix with unchanged text preserves all
    launcher._paused_run = {
        "run_id": "run-m-1b",
        "input_text": "Original text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-orig1234",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    launcher.fix_paused_run(run_id="run-m-1b", input_text="Original text")
    assert dispatched[-1]["source_type"] == "chat_input"
    assert dispatched[-1]["input_type"] == "text"
    assert dispatched[-1]["input_id"] == "inp-orig1234"

    # Case 1c: fix with modified text preserves source_type/input_type and clears input_id (generates fresh ID)
    launcher._paused_run = {
        "run_id": "run-m-1c",
        "input_text": "Original text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-orig1234",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    launcher.fix_paused_run(run_id="run-m-1c", input_text="Modified text")
    assert dispatched[-1]["source_type"] == "chat_input"
    assert dispatched[-1]["input_type"] == "text"
    assert dispatched[-1]["input_id"] is None

    # Case 2: input_id=None allowed ONLY when input_provenance_stage == "pre_input_dispatch"
    launcher._paused_run = {
        "run_id": "run-m-2",
        "input_text": "Pre-dispatch text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": None,
        "input_provenance_stage": "pre_input_dispatch",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    launcher.retry_paused_run(run_id="run-m-2")
    assert dispatched[-1]["source_type"] == "chat_input"
    assert dispatched[-1]["input_type"] == "text"
    assert dispatched[-1]["input_id"] is None

    # Cases 3, 4, 5, 6 (D4): invalid/missing historical provenance fails closed on BOTH retry and fix
    # (no orphan SSE, no failed/audit.jsonl record, recovering reset to False, Path 4 removed)
    invalid_cases = [
        ("run-m-3", {"source_type": "chat_input", "input_type": "text", "input_id": None, "input_provenance_stage": "post_input_validated"}, "invalid_input_provenance"),
        ("run-m-4a", {"source_type": "chat_input", "input_type": "text", "input_id": "", "input_provenance_stage": "post_input_validated"}, "invalid_input_provenance"),
        ("run-m-4b", {"source_type": "chat_input", "input_type": "text", "input_id": "inp-invalid", "input_provenance_stage": "post_input_validated"}, "invalid_input_provenance"),
        ("run-m-4c", {"source_type": "chat_input", "input_type": "text", "input_id": "inp-" + "a" * 61, "input_provenance_stage": "post_input_validated"}, "invalid_input_provenance"),
        ("run-m-5a", {"source_type": "pdf_upload", "input_type": "text", "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_source_type"),
        ("run-m-5b", {"input_type": "text", "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_source_type"),
        ("run-m-6a", {"source_type": "chat_input", "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_input_type"),
        ("run-m-6b", {"source_type": "chat_input", "input_type": None, "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_input_type"),
        ("run-m-6c", {"source_type": "chat_input", "input_type": "", "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_input_type"),
        ("run-m-6d", {"source_type": "chat_input", "input_type": 123, "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_input_type"),
        ("run-m-6e", {"source_type": "chat_input", "input_type": "pdf", "input_id": "inp-orig1234", "input_provenance_stage": "post_input_validated"}, "unsupported_input_type"),
    ]
    before_events = len(launcher.events.since(0))
    for rid, prov_fields, expected_code in invalid_cases:
        launcher._paused_run = {
            "run_id": rid,
            "input_text": "Historical text",
            "source_mode": "examples",
            "retrieval_mode": "lexical",
            **prov_fields,
        }
        with pytest.raises(AdapterError) as exc_r:
            launcher.retry_paused_run(run_id=rid)
        assert exc_r.value.error_code == expected_code
        assert launcher._paused_run is not None
        assert launcher._paused_run.get("recovering") is False

        # Path 4 removed: even supplying new input_text, source_type="chat_input", and input_type="text" fails closed
        with pytest.raises(AdapterError) as exc_f:
            launcher.fix_paused_run(
                run_id=rid,
                input_text="Brand new text",
                source_type="chat_input",
                input_type="text",
            )
        assert exc_f.value.error_code == expected_code
        assert launcher._paused_run is not None
        assert launcher._paused_run.get("recovering") is False

    assert len(launcher.events.since(0)) == before_events
    assert not (audit_root / "failed" / "audit.jsonl").exists()

    # stop_paused_run safely terminates malformed paused run (missing input_type)
    stop_res = launcher.stop_paused_run(run_id="run-m-6e")
    assert stop_res["stopped"] is True
    assert launcher._paused_run is None

    # POST /api/run/fix rejects explicit unsupported source_type and input_type on valid paused run
    failed_log = audit_root / "failed" / "audit.jsonl"
    failed_lines_before = (
        failed_log.read_text(encoding="utf-8").splitlines()
        if failed_log.exists()
        else []
    )
    launcher._paused_run = {
        "run_id": "run-m-http-fix",
        "input_text": "Original text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-orig9999",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    server = LauncherServer(launcher)
    server.serve_in_thread()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/run/fix",
            data=json.dumps({
                "run_id": "run-m-http-fix",
                "input_text": "Updated text",
                "source_type": "voice_note",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-LAE-Token": launcher.token},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as http_err:
            urllib.request.urlopen(req, timeout=5)
        assert http_err.value.code == 400
        err_payload = json.loads(http_err.value.read().decode("utf-8"))
        assert err_payload["error"]["error_code"] == "unsupported_source_type"
        assert launcher._paused_run is not None
        assert launcher._paused_run.get("recovering") is False

        for bad_type in ("pdf", None):
            req_t = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/run/fix",
                data=json.dumps({
                    "run_id": "run-m-http-fix",
                    "input_text": "Updated text",
                    "input_type": bad_type,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-LAE-Token": launcher.token},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as http_err_t:
                urllib.request.urlopen(req_t, timeout=5)
            assert http_err_t.value.code == 400
            err_payload_t = json.loads(http_err_t.value.read().decode("utf-8"))
            assert err_payload_t["error"]["error_code"] == "unsupported_input_type"
            assert launcher._paused_run is not None
            assert launcher._paused_run.get("recovering") is False

        failed_lines_after = (
            failed_log.read_text(encoding="utf-8").splitlines()
            if failed_log.exists()
            else []
        )
        # F-02: synchronous /api/run/fix rejections (voice_note, pdf, None) are audited without raw text
        assert len(failed_lines_after) == len(failed_lines_before) + 3
        new_audit_recs = [json.loads(line) for line in failed_lines_after[len(failed_lines_before):]]
        assert [r.get("validation_result") for r in new_audit_recs] == [
            "unsupported_source_type",
            "unsupported_input_type",
            "unsupported_input_type",
        ]
        assert all("Updated text" not in line for line in failed_lines_after[len(failed_lines_before):])
    finally:
        server.shutdown()


def test_needs_clarification_emits_truthful_sse_messages_and_consistent_report(tmp_path):
    """NEEDS_CLARIFICATION emits truthful clarification messages distinct from REJECTED."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher = Launcher(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    clar_run_id = "run-truthful-clar"
    launcher._run_thread(
        run_id=clar_run_id,
        input_text="Too brief research note.",
        mode_value="examples",
        audit_language="fa",
    )
    events_clar = [e for e in launcher.events.since(0) if e.get("run_id") == clar_run_id]
    stopped_clar = [e for e in events_clar if e.get("kind") == "stopped"]
    rejected_clar = [e for e in events_clar if e.get("kind") == "run_rejected"]
    assert len(stopped_clar) == 1
    assert len(rejected_clar) == 1
    assert stopped_clar[0]["outcome"] == "NEEDS_CLARIFICATION"
    assert rejected_clar[0]["outcome"] == "NEEDS_CLARIFICATION"
    assert "input requires clarification:" in stopped_clar[0]["message"]
    assert "input requires clarification:" in rejected_clar[0]["message"]
    assert "input rejected:" not in rejected_clar[0]["message"]
    assert "input validation failed:" not in stopped_clar[0]["message"]

    report_clar = launcher.run_status(clar_run_id)
    assert report_clar["outcome"] == "NEEDS_CLARIFICATION"
    assert report_clar["terminal_outcome"] == "input_clarification_required"
    assert report_clar["recovery_options"] == rejected_clar[0]["recovery_options"]
    assert not any(e.get("stage") == "ingestion" for e in events_clar)
    assert launcher._paused_run is None

    # Verify REJECTED still emits truthful rejection wording
    rej_run_id = "run-truthful-rej"
    launcher._run_thread(
        run_id=rej_run_id,
        input_text="???!...---",
        mode_value="examples",
        audit_language="en",
    )
    events_rej = [e for e in launcher.events.since(0) if e.get("run_id") == rej_run_id]
    rejected_rej = [e for e in events_rej if e.get("kind") == "run_rejected"]
    assert len(rejected_rej) == 1
    assert rejected_rej[0]["outcome"] == "REJECTED"
    assert "input rejected:" in rejected_rej[0]["message"]
    assert launcher.run_status(rej_run_id)["recovery_options"] == rejected_rej[0]["recovery_options"]

    # Verify 5 canonical operation keys remain strictly intact
    ops_seen = [e.get("operation") for e in events_clar if e.get("phase") == "started" and e.get("stage") == "input"]
    assert ops_seen == ["source_selection", "encoding_boundary", "provenance_id", "letter_count_check"]


def test_fix_paused_run_end_to_end_recomputes_input_id_on_text_change(tmp_path):
    """Real fix_paused_run() keeps input_id for same text and derives a new hash-matched ID for changed text."""
    import hashlib
    import time

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir()
    staging_root.mkdir()

    launcher = Launcher(
        paths={"staging": {"root": str(staging_root)}, "audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    orig_text = "Original brief note"
    orig_hash = hashlib.sha256(orig_text.encode("utf-8")).hexdigest()
    orig_id = f"inp-{orig_hash[:12]}"

    changed_text = "Modified brief note with updated wording"
    changed_hash = hashlib.sha256(changed_text.encode("utf-8")).hexdigest()
    changed_id = f"inp-{changed_hash[:12]}"
    assert changed_id != orig_id

    def _wait_for_run(rid: str):
        deadline = time.time() + 5.0
        while time.time() < deadline:
            rep = launcher.run_status(rid)
            if not rep.get("active", False) and rep.get("run_id"):
                return rep
            time.sleep(0.05)
        raise AssertionError(f"run {rid} did not settle in time")

    # 1. Fix with SAME text keeps exact same input_id and input_hash
    launcher._paused_run = {
        "run_id": "run-e2e-fix-same",
        "input_text": orig_text,
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": orig_id,
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    res_same = launcher.fix_paused_run(run_id="run-e2e-fix-same", input_text=orig_text)
    same_rid = res_same["run_id"]
    _wait_for_run(same_rid)
    same_events = [e for e in launcher.events.since(0) if e.get("run_id") == same_rid]
    same_prov = next(
        e for e in same_events
        if e.get("kind") == "status" and e.get("operation") == "provenance_id" and e.get("phase") == "completed"
    )
    assert same_prov["input_id"] == orig_id
    assert same_prov["input_hash"] == orig_hash

    # 2. Fix with CHANGED text derives new input_id and input_hash (never keeps old ID)
    launcher._paused_run = {
        "run_id": "run-e2e-fix-changed",
        "input_text": orig_text,
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": orig_id,
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    res_changed = launcher.fix_paused_run(run_id="run-e2e-fix-changed", input_text=changed_text)
    changed_rid = res_changed["run_id"]
    _wait_for_run(changed_rid)
    changed_events = [e for e in launcher.events.since(0) if e.get("run_id") == changed_rid]
    changed_prov = next(
        e for e in changed_events
        if e.get("kind") == "status" and e.get("operation") == "provenance_id" and e.get("phase") == "completed"
    )
    assert changed_prov["input_id"] == changed_id
    assert changed_prov["input_hash"] == changed_hash
    assert changed_prov["input_id"] != orig_id


def test_retry_paused_run_end_to_end_not_rejected_and_preserves_hash_matched_input_id(tmp_path):
    """Real retry_paused_run() never triggers client_input_id_not_allowed and preserves inp-<sha256[:12]>."""
    import hashlib
    import time

    vault_dir = tmp_path / "vault_retry_e2e"
    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    vault_dir.mkdir()
    staging_dir.mkdir()
    audit_dir.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        llm_config={"llm": {"provider": "disabled"}},
        is_test_mode=True,
    )
    launcher._session_destinations["vault"] = str(vault_dir)
    launcher._session_destinations["staging"] = str(staging_dir)
    launcher._session_destinations["audit"] = str(audit_dir)

    input_text = (
        "Observation: Reading short summaries reduces context switching and cognitive "
        "fatigue across structured qualitative research workflows."
    )
    expected_hash = hashlib.sha256(input_text.encode("utf-8")).hexdigest()
    expected_id = f"inp-{expected_hash[:12]}"

    def _wait_until_paused(rid: str):
        deadline = time.time() + 10.0
        while time.time() < deadline:
            with launcher._lock:
                paused = launcher._paused_run
                if paused and paused.get("run_id") == rid and not launcher._active_run_id:
                    return dict(paused)
            time.sleep(0.05)
        raise AssertionError(f"run {rid} did not pause on missing Core in time")

    def _wait_for_input_or_terminal(rid: str):
        deadline = time.time() + 10.0
        while time.time() < deadline:
            evs = [e for e in launcher.events.since(0) if e.get("run_id") == rid]
            if any(
                e.get("kind") == "stage_completed" and e.get("stage") == "input"
                for e in evs
            ):
                return evs
            if any(e.get("kind") in ("run_rejected", "stopped", "run_completed") for e in evs):
                return evs
            time.sleep(0.05)
        raise AssertionError(f"retried run {rid} did not complete input stage in time")

    # 1. Start a real run via start_run() with missing Core so it pauses cleanly
    start_res = launcher.start_run(input_text, source_mode="personal_vault")
    initial_run_id = start_res["run_id"]
    paused = _wait_until_paused(initial_run_id)
    assert paused["input_id"] == expected_id
    assert paused["source_type"] == "chat_input"
    assert paused["input_type"] == "text"

    # 2. Provide a valid Core note so Core revalidation succeeds
    core_dir = vault_dir / "01 Core"
    core_dir.mkdir()
    (core_dir / "core.md").write_text(
        "---\ntitle: Valid Core\ncanonical_type: Core\ndraft: false\n---\n\nEmpirical research anchor.",
        encoding="utf-8",
    )

    # 3. Call real retry_paused_run() with zero mocks
    retry_res = launcher.retry_paused_run(run_id=initial_run_id)
    assert retry_res["accepted"] is True
    assert retry_res["resumed_from_run_id"] == initial_run_id
    retry_run_id = retry_res["run_id"]
    assert retry_run_id != initial_run_id

    retry_events = _wait_for_input_or_terminal(retry_run_id)

    # Must NOT be rejected with client_input_id_not_allowed
    assert not any(
        e.get("kind") == "run_rejected" and e.get("error_code") == "client_input_id_not_allowed"
        for e in retry_events
    )

    # Both provenance_id and stage_completed (input) must carry inp-<sha256[:12]> and matching input_hash
    prov_ev = next(
        e for e in retry_events
        if e.get("kind") == "status"
        and e.get("stage") == "input"
        and e.get("operation") == "provenance_id"
        and e.get("phase") == "completed"
    )
    assert prov_ev["input_id"] == expected_id
    assert prov_ev["input_hash"] == expected_hash

    stage_ev = next(
        e for e in retry_events
        if e.get("kind") == "stage_completed" and e.get("stage") == "input"
    )
    assert stage_ev["input_id"] == expected_id
    assert stage_ev["input_hash"] == expected_hash

    # Cleanly cancel if the background thread is still awaiting review/finishing
    launcher.request_cancel(retry_run_id)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if not launcher._active_run_id:
                break
        time.sleep(0.05)


def test_paused_run_invalid_source_mode_and_active_run_guard(tmp_path):
    """retry_paused_run and fix_paused_run reject missing/invalid source_mode and active-run conflicts."""
    from src.living_authenticity.adapter.app import AdapterError

    launcher = Launcher(
        paths={"staging": {"root": ""}, "audit": {"root": ""}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    for bad_mode in (None, "", "invalid_mode", 123):
        launcher._paused_run = {
            "run_id": "run-bad-mode",
            "input_text": "Historical text",
            "source_type": "chat_input",
            "input_type": "text",
            "input_id": "inp-orig1234",
            "input_provenance_stage": "post_input_validated",
            "source_mode": bad_mode,
            "retrieval_mode": "lexical",
        }
        with pytest.raises(AdapterError) as exc_r:
            launcher.retry_paused_run(run_id="run-bad-mode")
        assert exc_r.value.error_code == "invalid_source_mode"
        assert launcher._paused_run is not None
        assert launcher._paused_run.get("recovering") is False

        with pytest.raises(AdapterError) as exc_f:
            launcher.fix_paused_run(run_id="run-bad-mode", input_text="New text")
        assert exc_f.value.error_code == "invalid_source_mode"
        assert launcher._paused_run is not None
        assert launcher._paused_run.get("recovering") is False

    # Missing source_mode key also fails closed
    launcher._paused_run = {
        "run_id": "run-missing-mode",
        "input_text": "Historical text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-orig1234",
        "input_provenance_stage": "post_input_validated",
        "retrieval_mode": "lexical",
    }
    with pytest.raises(AdapterError) as exc_mr:
        launcher.retry_paused_run(run_id="run-missing-mode")
    assert exc_mr.value.error_code == "invalid_source_mode"

    # Active-run guard blocks retry and fix while another run is active
    launcher._paused_run = {
        "run_id": "run-conflict-paused",
        "input_text": "Historical text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-orig1234",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
    }
    launcher._active_run_id = "run-already-running"
    with pytest.raises(AdapterError) as exc_cr:
        launcher.retry_paused_run(run_id="run-conflict-paused")
    assert exc_cr.value.kind == "processing_error"
    with pytest.raises(AdapterError) as exc_cf:
        launcher.fix_paused_run(run_id="run-conflict-paused", input_text="Updated")
    assert exc_cf.value.kind == "processing_error"
    launcher._active_run_id = ""


@pytest.mark.parametrize("case,expected_code", [
    ("missing_audit", "missing_audit_root"),
    ("missing_staging", "missing_staging_root"),
    ("overlap_audit_staging", "unsafe_path_boundary"),
])
def test_safety_checks_run_before_stage_completed_input_and_block_input_accepted(
    tmp_path, case, expected_code
):
    """Failing path checks emit safety_checks(failed) and NEVER emit stage_completed(input)."""
    import time

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"

    if case == "missing_audit":
        staging_dir.mkdir()
        audit_cfg = {"root": "", "passed": "", "failed": ""}
        staging_cfg = {"root": str(staging_dir)}
    elif case == "missing_staging":
        audit_dir.mkdir()
        (audit_dir / "passed").mkdir()
        (audit_dir / "failed").mkdir()
        audit_cfg = {"root": str(audit_dir), "passed": str(audit_dir / "passed"), "failed": str(audit_dir / "failed")}
        staging_cfg = {"root": ""}
    else:
        staging_dir.mkdir()
        audit_cfg = {"root": str(staging_dir), "passed": str(staging_dir / "passed"), "failed": str(staging_dir / "failed")}
        staging_cfg = {"root": str(staging_dir)}

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "vault": {"root": str(vault_dir)},
            "staging": staging_cfg,
            "audit": audit_cfg,
        },
        llm_config={"llm": {"provider": "disabled"}},
        is_test_mode=True,
    )
    res = launcher.start_run(
        "Observation: Valid length research text used to verify safety checks run before input acceptance.",
        source_mode="personal_vault",
        source_type="chat_input",
        input_type="text",
    )
    run_id = res["run_id"]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if run_id in launcher._reports:
                break
        time.sleep(0.05)

    evs = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    sc_evs = [e for e in evs if e.get("stage") == "input" and e.get("operation") == "safety_checks"]
    assert [e.get("phase") for e in sc_evs] == ["started", "failed"]
    assert sc_evs[1].get("error_code") == expected_code

    # Crucially: stage_completed(input) / "input accepted" and ingestion NEVER emitted
    assert not any(e.get("kind") == "stage_completed" and e.get("stage") == "input" for e in evs)
    assert not any("input accepted" in str(e.get("message", "")).lower() for e in evs)
    assert not any(e.get("stage") == "ingestion" for e in evs)
    assert launcher._reports[run_id].get("error_code") == expected_code


def test_execute_run_keeps_defensive_safety_guard_before_ingestion(tmp_path):
    """Direct _execute_run() calls still fail closed on unsafe/missing paths before ingestion."""
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.input.processor import process_input
    from tests.vault.test_vault_mode_e2e import create_synthetic_obsidian_vault

    vault_dir = tmp_path / "vault"
    create_synthetic_obsidian_vault(vault_dir)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "vault": {"root": str(vault_dir)},
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(staging_dir), "passed": str(staging_dir / "p"), "failed": str(staging_dir / "f")},
        },
        llm_config={"llm": {"provider": "disabled"}},
        is_test_mode=True,
    )
    valid_text = "Observation: Valid length research text verifying defensive guard inside _execute_run."
    inp = process_input(valid_text, source_type="chat_input", source_mode="personal_vault")
    assert inp.valid and inp.provenance is not None

    with pytest.raises(AdapterError) as exc:
        launcher._execute_run(
            "run-def-guard",
            valid_text,
            "personal_vault",
            input_provenance=inp.provenance,
        )
    assert exc.value.error_code == "unsafe_path_boundary"
    evs = launcher.events.since(0)
    assert not any(e.get("stage") == "ingestion" for e in evs)


def test_stage1_live_trace_fields_privacy_and_no_overclaim():
    """All Stage 1 substep events carry real runtime fields, zero raw text, no over-claim, and short hash."""
    from src.living_authenticity.knowledge.input.processor import process_input

    secret_phrase = "UltraSecretQualitativeObservationPhraseXYZ"
    valid_text = (
        f"Research entry containing {secret_phrase} about longitudinal reflective autonomy "
        "and structured empirical journaling across repeated weekly cycles."
    )
    evs: list[dict] = []
    res = process_input(valid_text, source_type="chat_input", input_type="text", observer=evs.append)
    assert res.valid is True
    assert res.provenance is not None
    short_hash = res.provenance.input_hash[:12]

    completed_required_fields = ("checked", "observed", "rule", "result", "reason", "next_step", "trace_key")
    for ev in evs:
        assert ev.get("stage") == "input"
        if ev.get("phase") == "started":
            assert ev.get("checked"), f"missing checked on {ev.get('operation')} started"
            assert ev.get("trace_key"), f"missing trace_key on {ev.get('operation')} started"
            assert ev.get("next_step", "") == "", f"started event must not point next_step to itself: {ev}"
        else:
            for field in completed_required_fields:
                assert ev.get(field), f"missing {field} on {ev.get('operation')} {ev.get('phase')}"
            assert ev.get("next_step") != ev.get("operation")
        # Privacy: raw input phrase must NEVER appear in any trace field
        assert secret_phrase not in str(ev)
        # Normal observed metrics must not be falsely redacted by diagnostic sanitizer
        assert "<redacted>" not in str(ev.get("observed", ""))

    # provenance_id displays short hash
    prov_done = next(e for e in evs if e.get("operation") == "provenance_id" and e.get("phase") == "completed")
    assert short_hash in prov_done["message"]
    assert short_hash in prov_done["observed"]
    assert prov_done["trace_data"]["short_hash"] == short_hash

    # noise_defense over-claim removed and reports actual max_char_run
    noise_done = next(e for e in evs if e.get("operation") == "noise_defense" and e.get("phase") == "completed")
    assert "authentic research text structure confirmed" not in noise_done["message"].lower()
    assert "no repeated-character or repeated-fragment noise detected" in noise_done["message"].lower()
    assert "max_char_run=" in noise_done["observed"]
    assert isinstance(noise_done["trace_data"]["max_char_run"], int)

    # empty_input failure must NOT claim UTF-8, control-char, or size checks ran
    empty_evs: list[dict] = []
    empty_res = process_input("   ", source_type="chat_input", input_type="text", observer=empty_evs.append)
    assert empty_res.valid is False
    enc_fail = next(e for e in empty_evs if e.get("operation") == "encoding_boundary" and e.get("phase") == "failed")
    assert enc_fail["checked"] == "non_empty_text"
    assert enc_fail["observed"] == "empty_or_whitespace"
    assert "utf" not in enc_fail["observed"].lower()
    assert "control" not in enc_fail["observed"].lower()
    assert "bytes" not in enc_fail["observed"].lower()


def test_input_to_ingestion_handoff_emitted_only_when_ingestion_starts(tmp_path):
    """Explicit INPUT->INGESTION handoff event fires strictly before ingestion, never on blocked runs."""
    import time
    from tests.vault.test_vault_mode_e2e import create_synthetic_obsidian_vault

    vault_dir = tmp_path / "vault"
    create_synthetic_obsidian_vault(vault_dir)
    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir()
    audit_dir.mkdir()
    (audit_dir / "passed").mkdir()
    (audit_dir / "failed").mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "vault": {"root": str(vault_dir)},
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir), "passed": str(audit_dir / "passed"), "failed": str(audit_dir / "failed")},
        },
        llm_config={"llm": {"provider": "disabled"}},
        is_test_mode=True,
    )

    # 1) Short input -> NO handoff event
    r_short = launcher.start_run("Too short note", source_mode="personal_vault", source_type="chat_input", input_type="text")
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if r_short["run_id"] in launcher._reports:
                break
        time.sleep(0.05)
    short_evs = [e for e in launcher.events.since(0) if e.get("run_id") == r_short["run_id"]]
    assert not any(e.get("operation") == "handoff" for e in short_evs)
    assert not any(e.get("stage") == "ingestion" for e in short_evs)

    # 2) Valid input -> handoff fires immediately before stage_started(ingestion) with safety_checks before stage_completed(input)
    r_ok = launcher.start_run(
        "Observation: People often share calm morning rituals and daily sequence repeats across community notes.",
        source_mode="personal_vault",
        source_type="chat_input",
        input_type="text",
    )
    deadline = time.time() + 5.0
    while time.time() < deadline:
        evs_now = [e for e in launcher.events.since(0) if e.get("run_id") == r_ok["run_id"]]
        if any(e.get("stage") == "ingestion" and e.get("kind") == "stage_started" for e in evs_now):
            break
        time.sleep(0.05)
    ok_evs = [e for e in launcher.events.since(0) if e.get("run_id") == r_ok["run_id"]]
    handoff_idxs = [i for i, e in enumerate(ok_evs) if e.get("stage") == "input" and e.get("operation") == "handoff"]
    ing_idxs = [i for i, e in enumerate(ok_evs) if e.get("stage") == "ingestion" and e.get("kind") == "stage_started"]
    sc_idxs = [i for i, e in enumerate(ok_evs) if e.get("stage") == "input" and e.get("operation") == "safety_checks" and e.get("phase") == "completed"]
    acc_idxs = [i for i, e in enumerate(ok_evs) if e.get("stage") == "input" and e.get("kind") == "stage_completed"]
    assert len(handoff_idxs) == 1
    assert len(ing_idxs) == 1
    assert len(sc_idxs) == 1
    assert len(acc_idxs) == 1
    assert sc_idxs[0] < acc_idxs[0] < handoff_idxs[0] < ing_idxs[0]
    assert ok_evs[handoff_idxs[0]]["trace_key"] == "handoff.input_to_ingestion"
    assert ok_evs[handoff_idxs[0]]["next_step"] == "ingestion"
    launcher.request_cancel(r_ok["run_id"])
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if not launcher._active_run_id:
                break
        time.sleep(0.05)


def test_safety_checks_reports_not_applicable_when_no_path_check_runs():
    """In examples mode with no configured roots, safety_checks must report not_applicable (never passed)."""
    import time

    launcher = Launcher(
        paths={
            "obsidian": {"vault": ""},
            "vault": {"root": ""},
            "staging": {"root": ""},
            "audit": {"root": "", "passed": "", "failed": ""},
            "vector_db": {"lancedb": "", "root": ""},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    res = launcher.start_run(
        "Observation: Valid length research text used to verify safety_checks reports not applicable when no roots exist.",
        source_mode="examples",
        source_type="chat_input",
        input_type="text",
    )
    run_id = res["run_id"]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        evs_now = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
        if any(e.get("operation") == "safety_checks" and e.get("phase") == "completed" for e in evs_now):
            break
        time.sleep(0.05)

    evs = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    sc_started = next(e for e in evs if e.get("operation") == "safety_checks" and e.get("phase") == "started")
    assert sc_started.get("next_step", "") == ""

    sc_done = next(e for e in evs if e.get("operation") == "safety_checks" and e.get("phase") == "completed")
    assert sc_done["result"] == "not_applicable"
    assert sc_done["trace_key"] == "safety_checks.not_applicable"
    assert "not applicable" in sc_done["message"].lower()
    assert "passed" not in sc_done["message"].lower()
    assert "checks_run=0" in sc_done["observed"]

    # Cleanly wait/cancel if still active
    try:
        launcher.request_cancel(run_id)
    except Exception:
        pass
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if not launcher._active_run_id:
                break
        time.sleep(0.05)


def test_safety_checks_pause_missing_audit_root_then_fix_config_and_retry_reaches_ingestion(tmp_path):
    """Run paused at safety_checks (missing audit.root) -> configure audit root -> Retry passes safety_checks & enters ingestion."""
    import time
    from tests.vault.test_vault_mode_e2e import create_synthetic_obsidian_vault

    vault_dir = tmp_path / "vault"
    create_synthetic_obsidian_vault(vault_dir)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "vault": {"root": str(vault_dir)},
            "staging": {"root": str(staging_dir)},
            "audit": {"root": "", "passed": "", "failed": ""},
        },
        llm_config={"llm": {"provider": "disabled"}},
        is_test_mode=True,
    )
    valid_text = (
        "Observation: Valid length research text verifying pause on missing audit root then retry into ingestion."
    )
    # 1) Start run -> fails at safety_checks with missing_audit_root
    r1 = launcher.start_run(valid_text, source_mode="personal_vault", source_type="chat_input", input_type="text")
    paused_run_id = r1["run_id"]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if paused_run_id in launcher._reports and not launcher._active_run_id:
                break
        time.sleep(0.05)

    evs_1 = [e for e in launcher.events.since(0) if e.get("run_id") == paused_run_id]
    sc_fail = [e for e in evs_1 if e.get("operation") == "safety_checks" and e.get("phase") == "failed"]
    assert len(sc_fail) == 1
    assert sc_fail[0].get("error_code") == "missing_audit_root"
    assert not any(e.get("kind") == "stage_completed" and e.get("stage") == "input" for e in evs_1)
    assert not any(e.get("stage") == "ingestion" for e in evs_1)
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == paused_run_id
    orig_input_id = launcher._paused_run["input_id"]

    # 2) Fix config by creating and authorizing an isolated audit root
    audit_dir = tmp_path / "audit"
    (audit_dir / "passed").mkdir(parents=True)
    (audit_dir / "failed").mkdir(parents=True)
    launcher._session_destinations["audit"] = str(audit_dir)

    # 3) Retry paused run -> must pass safety_checks, emit stage_completed(input), handoff, and reach ingestion
    r2 = launcher.retry_paused_run(run_id=paused_run_id)
    retry_run_id = r2["run_id"]
    assert retry_run_id != paused_run_id
    assert r2["resumed_from_run_id"] == paused_run_id

    deadline = time.time() + 5.0
    while time.time() < deadline:
        evs_now = [e for e in launcher.events.since(0) if e.get("run_id") == retry_run_id]
        if any(e.get("stage") == "ingestion" and e.get("kind") == "stage_started" for e in evs_now):
            break
        time.sleep(0.05)

    evs_2 = [e for e in launcher.events.since(0) if e.get("run_id") == retry_run_id]
    sc_done = [i for i, e in enumerate(evs_2) if e.get("operation") == "safety_checks" and e.get("phase") == "completed"]
    acc_idx = [i for i, e in enumerate(evs_2) if e.get("kind") == "stage_completed" and e.get("stage") == "input"]
    handoff_idx = [i for i, e in enumerate(evs_2) if e.get("stage") == "input" and e.get("operation") == "handoff"]
    ing_idx = [i for i, e in enumerate(evs_2) if e.get("stage") == "ingestion" and e.get("kind") == "stage_started"]

    assert len(sc_done) == 1
    assert evs_2[sc_done[0]]["result"] == "passed"
    assert len(acc_idx) == 1
    assert evs_2[acc_idx[0]]["input_id"] == orig_input_id
    assert isinstance(evs_2[acc_idx[0]].get("byte_length"), int)
    assert len(handoff_idx) == 1
    assert len(ing_idx) == 1
    assert sc_done[0] < acc_idx[0] < handoff_idx[0] < ing_idx[0]

    # Cleanly cancel/finish active run
    try:
        launcher.request_cancel(retry_run_id)
    except Exception:
        pass
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with launcher._lock:
            if not launcher._active_run_id:
                break
        time.sleep(0.05)


def test_validated_input_payload_seal_immutability_and_invariants(tmp_path):
    """PathSafetyCheckResult is immutable; ValidatedInputPayload rejects unsealed, dict, wrong-token, and inconsistent results."""
    from dataclasses import FrozenInstanceError
    import hashlib
    import pytest
    from src.living_authenticity.knowledge.input.processor import (
        InputEvaluationResult,
        InputOutcome,
        PathSafetyCheckResult,
        SafetyCheckStatus,
        ValidatedInputPayload,
        build_validated_input_payload,
        process_input,
    )

    valid_text = (
        "Observation: Sufficient authentic English text used to verify sealed payload invariants "
        "and safety-check token verification."
    )
    ev_examples = process_input(valid_text, source_type="chat_input", source_mode="examples", run_id="run-inv-ex")
    assert ev_examples.valid and ev_examples.provenance is not None
    ev_vault = process_input(valid_text, source_type="chat_input", source_mode="personal_vault", run_id="run-inv-pv")
    assert ev_vault.valid and ev_vault.provenance is not None

    tok = object()
    other_tok = object()
    ok_safety = PathSafetyCheckResult(
        operating_mode="examples",
        status=SafetyCheckStatus.PASSED,
        configured_roles=("audit", "staging"),
        disjoint_status=SafetyCheckStatus.PASSED,
        audit_status=SafetyCheckStatus.PASSED,
        staging_status=SafetyCheckStatus.PASSED,
        _authority_token=tok,
    )

    # 1. PathSafetyCheckResult is immutable
    with pytest.raises(FrozenInstanceError):
        ok_safety.operating_mode = "personal_vault"  # type: ignore[misc]

    # 2. Direct unsealed ValidatedInputPayload construction fails closed
    with pytest.raises(ValueError, match="build_validated_input_payload"):
        ValidatedInputPayload(
            text=valid_text,
            provenance=ev_examples.provenance,
            validation_status="valid",
            safety_check=ok_safety,
            _seal=object(),
        )

    # 3. Ordinary dict/Mapping rejected
    with pytest.raises(TypeError, match="PathSafetyCheckResult"):
        build_validated_input_payload(
            valid_text,
            ev_examples,
            {  # type: ignore[arg-type]
                "operating_mode": "examples",
                "configured_roles": ("audit", "staging"),
                "disjoint_checked": True,
                "audit_checked": True,
                "staging_checked": True,
            },
            expected_safety_token=tok,
        )

    # 4. Missing or wrong authority token rejected
    with pytest.raises(ValueError, match="authority token"):
        build_validated_input_payload(valid_text, ev_examples, ok_safety, expected_safety_token=None)
    with pytest.raises(ValueError, match="authority token"):
        build_validated_input_payload(valid_text, ev_examples, ok_safety, expected_safety_token=other_tok)

    # 5. Non-ACCEPTED evaluation rejected
    short_ev = process_input("too short", source_type="chat_input", source_mode="examples", run_id="run-short")
    with pytest.raises(ValueError, match="ACCEPTED"):
        build_validated_input_payload("too short", short_ev, ok_safety, expected_safety_token=tok)

    # 6. Mismatched text SHA-256 rejected
    with pytest.raises(ValueError, match="SHA-256"):
        build_validated_input_payload(valid_text + " tampered", ev_examples, ok_safety, expected_safety_token=tok)

    # 7. Unknown or duplicate roles rejected
    bad_role = PathSafetyCheckResult(
        operating_mode="examples",
        status=SafetyCheckStatus.PASSED,
        configured_roles=("audit", "unknown_role"),
        disjoint_status=SafetyCheckStatus.PASSED,
        audit_status=SafetyCheckStatus.PASSED,
        staging_status=SafetyCheckStatus.NOT_APPLICABLE,
        _authority_token=tok,
    )
    with pytest.raises(ValueError, match="invalid role"):
        build_validated_input_payload(valid_text, ev_examples, bad_role, expected_safety_token=tok)

    dup_role = PathSafetyCheckResult(
        operating_mode="examples",
        status=SafetyCheckStatus.PASSED,
        configured_roles=("audit", "audit"),
        disjoint_status=SafetyCheckStatus.PASSED,
        audit_status=SafetyCheckStatus.PASSED,
        staging_status=SafetyCheckStatus.NOT_APPLICABLE,
        _authority_token=tok,
    )
    with pytest.raises(ValueError, match="duplicate"):
        build_validated_input_payload(valid_text, ev_examples, dup_role, expected_safety_token=tok)

    # 8. Inconsistent check-vs-role statuses rejected
    inconsistent_audit = PathSafetyCheckResult(
        operating_mode="examples",
        status=SafetyCheckStatus.PASSED,
        configured_roles=("audit", "staging"),
        disjoint_status=SafetyCheckStatus.PASSED,
        audit_status=SafetyCheckStatus.NOT_APPLICABLE,
        staging_status=SafetyCheckStatus.PASSED,
        _authority_token=tok,
    )
    with pytest.raises(ValueError, match="audit_status"):
        build_validated_input_payload(valid_text, ev_examples, inconsistent_audit, expected_safety_token=tok)

    false_passed = PathSafetyCheckResult(
        operating_mode="examples",
        status=SafetyCheckStatus.PASSED,
        configured_roles=(),
        disjoint_status=SafetyCheckStatus.NOT_APPLICABLE,
        audit_status=SafetyCheckStatus.NOT_APPLICABLE,
        staging_status=SafetyCheckStatus.NOT_APPLICABLE,
        _authority_token=tok,
    )
    with pytest.raises(ValueError, match="status is inconsistent"):
        build_validated_input_payload(valid_text, ev_examples, false_passed, expected_safety_token=tok)

    # 9. personal_vault rejects missing audit/staging or any NOT_APPLICABLE check
    pv_no_audit = PathSafetyCheckResult(
        operating_mode="personal_vault",
        status=SafetyCheckStatus.PASSED,
        configured_roles=("vault", "staging"),
        disjoint_status=SafetyCheckStatus.PASSED,
        audit_status=SafetyCheckStatus.NOT_APPLICABLE,
        staging_status=SafetyCheckStatus.PASSED,
        _authority_token=tok,
    )
    with pytest.raises(ValueError, match="personal_vault"):
        build_validated_input_payload(valid_text, ev_vault, pv_no_audit, expected_safety_token=tok)

    # 10. Valid payload delegates properties to InputProvenance without duplicating fields
    payload = build_validated_input_payload(valid_text, ev_examples, ok_safety, expected_safety_token=tok)
    assert payload.input_hash == hashlib.sha256(valid_text.encode("utf-8")).hexdigest()
    assert payload.input_id == f"inp-{payload.input_hash[:12]}"
    assert payload.source_type == "chat_input"
    assert payload.input_type == "text"
    assert payload.operating_mode == "examples"
    assert payload.run_id == "run-inv-ex"
    assert payload.configured_roles == ("audit", "staging")


def test_option_a_safety_check_applicability_examples_and_personal_vault(tmp_path):
    """Option A: examples preserves NOT_APPLICABLE when no roots configured, executes PASSED when configured, and never turns failed checks into NOT_APPLICABLE."""
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.input.processor import (
        SafetyCheckStatus,
        build_validated_input_payload,
        process_input,
    )
    from tests.vault.test_vault_mode_e2e import create_synthetic_obsidian_vault

    valid_text = (
        "Observation: Option A applicability test verifying explicit distinction between PASSED "
        "and NOT_APPLICABLE safety checks across operating modes."
    )

    # 1) examples with NO configured roots -> explicit NOT_APPLICABLE
    ex_empty = Launcher(
        paths={
            "obsidian": {"vault": ""},
            "vault": {"root": ""},
            "staging": {"root": ""},
            "audit": {"root": "", "passed": "", "failed": ""},
            "vector_db": {"lancedb": "", "root": ""},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    sr_empty = ex_empty._run_path_boundary_safety_checks("examples", ex_empty.paths())
    assert sr_empty.status == SafetyCheckStatus.NOT_APPLICABLE
    assert sr_empty.disjoint_status == SafetyCheckStatus.NOT_APPLICABLE
    assert sr_empty.audit_status == SafetyCheckStatus.NOT_APPLICABLE
    assert sr_empty.staging_status == SafetyCheckStatus.NOT_APPLICABLE
    assert sr_empty.disjoint_checked is False
    assert sr_empty.audit_checked is False
    assert sr_empty.staging_checked is False
    ev_ex_empty = process_input(valid_text, source_mode="examples", run_id="run-ex-na")
    payload_na = build_validated_input_payload(
        valid_text,
        ev_ex_empty,
        sr_empty,
        expected_safety_token=ex_empty._safety_check_token,
    )
    assert payload_na.safety_check.status == SafetyCheckStatus.NOT_APPLICABLE

    # 2) examples with configured disjoint staging + audit -> checks ACTUALLY execute and return PASSED
    ex_audit = tmp_path / "ex_audit"
    ex_staging = tmp_path / "ex_staging"
    ex_audit.mkdir()
    ex_staging.mkdir()
    ex_cfg = Launcher(
        paths={"audit": {"root": str(ex_audit)}, "staging": {"root": str(ex_staging)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    sr_cfg = ex_cfg._run_path_boundary_safety_checks("examples", ex_cfg.paths())
    assert sr_cfg.status == SafetyCheckStatus.PASSED
    assert sr_cfg.disjoint_status == SafetyCheckStatus.PASSED
    assert sr_cfg.audit_status == SafetyCheckStatus.PASSED
    assert sr_cfg.staging_status == SafetyCheckStatus.PASSED

    # 3) examples with overlapping configured roots -> FAILS CLOSED (never NOT_APPLICABLE)
    ov_dir = tmp_path / "ex_overlap"
    ov_dir.mkdir()
    ex_ov = Launcher(
        paths={"audit": {"root": str(ov_dir)}, "staging": {"root": str(ov_dir)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    with pytest.raises(AdapterError) as exc_ov:
        ex_ov._run_path_boundary_safety_checks("examples", ex_ov.paths())
    assert exc_ov.value.error_code == "unsafe_path_boundary"

    # 4) personal_vault with missing audit or staging root -> FAILS CLOSED before Stage 2
    vault_dir = tmp_path / "pv_vault"
    create_synthetic_obsidian_vault(vault_dir)
    pv_missing = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "staging": {"root": ""},
            "audit": {"root": ""},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    with pytest.raises(AdapterError) as exc_pv:
        pv_missing._run_path_boundary_safety_checks("personal_vault", pv_missing.paths())
    assert exc_pv.value.error_code == "missing_audit_root"

    pv_missing._run_thread("run-pv-missing", valid_text, "personal_vault")
    pv_evs = [e for e in pv_missing.events.since(0) if e.get("run_id") == "run-pv-missing"]
    assert not any(e.get("kind") == "stage_completed" and e.get("stage") == "input" for e in pv_evs)
    assert not any(e.get("stage") == "ingestion" for e in pv_evs)


def test_execute_validated_run_token_mode_spoof_and_toctou_reverification(tmp_path):
    """Cross-instance tokens, mode mismatches, spoofed payloads, mismatched text, and TOCTOU overlaps fail closed before Stage 2."""
    from types import SimpleNamespace
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.input.processor import (
        build_validated_input_payload,
        process_input,
    )

    audit_a = tmp_path / "a_audit"
    staging_a = tmp_path / "a_staging"
    audit_b = tmp_path / "b_audit"
    staging_b = tmp_path / "b_staging"
    for d in (audit_a, staging_a, audit_b, staging_b):
        d.mkdir()

    launcher_a = Launcher(
        paths={"audit": {"root": str(audit_a)}, "staging": {"root": str(staging_a)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    launcher_b = Launcher(
        paths={"audit": {"root": str(audit_b)}, "staging": {"root": str(staging_b)}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    valid_text = (
        "Observation: Valid research statement verifying cross-instance token rejection, "
        "operating-mode mismatch, and live TOCTOU safety re-check before ingestion."
    )
    ev = process_input(valid_text, source_mode="examples", run_id="run-xinst")
    sr_a = launcher_a._run_path_boundary_safety_checks("examples", launcher_a.paths())
    payload_a = build_validated_input_payload(
        valid_text, ev, sr_a, expected_safety_token=launcher_a._safety_check_token
    )

    # 1. Cross-instance token rejected
    with pytest.raises(AdapterError) as exc_xinst:
        launcher_b._execute_validated_run(payload_a, run_id="run-xinst", mode_value="examples")
    assert exc_xinst.value.error_code == "invalid_input_provenance"

    # 2. Operating-mode mismatch rejected
    with pytest.raises(AdapterError) as exc_mode:
        launcher_a._execute_validated_run(payload_a, run_id="run-xinst", mode_value="personal_vault")
    assert exc_mode.value.error_code == "invalid_input_provenance"

    # 3. Duck-typed fake object rejected
    fake_payload = SimpleNamespace(
        text=valid_text,
        provenance=ev.provenance,
        safety_check=sr_a,
        _seal=object(),
    )
    with pytest.raises(AdapterError) as exc_fake:
        launcher_a._execute_validated_run(fake_payload, run_id="run-xinst", mode_value="examples")
    assert exc_fake.value.error_code == "invalid_input_provenance"

    # 4. Mismatched text passed alongside genuine validated_payload fails closed
    with pytest.raises(AdapterError) as exc_txt:
        launcher_a._execute_run(
            "run-xinst",
            valid_text + " swapped",
            "examples",
            input_provenance=payload_a.provenance,
            validated_payload=payload_a,
            emit_localization_status=False,
        )
    assert exc_txt.value.error_code == "invalid_input_provenance"

    # 5. Live TOCTOU path re-verification: overlap introduced after payload mint still blocks Stage 2
    launcher_a._session_destinations["staging"] = str(audit_a)
    with pytest.raises(AdapterError) as exc_toctou:
        launcher_a._execute_validated_run(payload_a, run_id="run-toctou", mode_value="examples")
    assert exc_toctou.value.error_code == "unsafe_path_boundary"
    evs_toctou = [e for e in launcher_a.events.since(0) if e.get("run_id") == "run-toctou"]
    assert not any(e.get("stage") == "ingestion" for e in evs_toctou)


def test_retry_paused_run_core_failure_preserves_provenance_narrative_and_privacy(tmp_path):
    """Core failure during retry_paused_run preserves historical provenance, generates localized narrative, leaks no raw text, and is not misclassified as Stage 1 failure."""
    import hashlib
    import json
    from types import SimpleNamespace
    import pytest
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.governance.audit.narrative import _is_stage1_input_audit

    vault_dir = tmp_path / "vault_no_core"
    vault_dir.mkdir()
    staging_dir = tmp_path / "staging_retry_core"
    audit_dir = tmp_path / "audit_retry_core"
    staging_dir.mkdir()
    audit_dir.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    launcher._audit_language = "fa"

    canary = "RETRY_CORE_PRIVATE_CANARY_9517"
    valid_text = (
        f"Observation: Private research reflection containing {canary} that completes Stage 1 "
        "and then pauses on missing Core to verify Retry audit provenance and narrative."
    )
    expected_hash = hashlib.sha256(valid_text.encode("utf-8")).hexdigest()
    expected_id = f"inp-{expected_hash[:12]}"
    run_id = "run-retry-core-prov-1"

    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="personal_vault",
        source_type="chat_input",
        audit_language="fa",
    )
    assert launcher._paused_run is not None
    assert launcher._paused_run["input_provenance_stage"] == "stage1_completed"
    first_err_rec_id = launcher._paused_run["error_record_id"]
    assert first_err_rec_id

    # Keep Core missing and retry -> must fail with Core error and preserve provenance + FA narrative
    with pytest.raises(AdapterError) as exc_info:
        launcher.retry_paused_run(run_id=run_id)
    assert exc_info.value.error_code == "core_directory_missing"

    err_log = audit_dir / "errors" / "audit.jsonl"
    raw_log = err_log.read_text(encoding="utf-8")
    assert canary not in raw_log
    assert canary not in json.dumps(launcher.events.since(0), ensure_ascii=False)

    recs = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
    retry_recs = [
        r for r in recs
        if r.get("resumed_from_run_id") == run_id and r.get("resumed_from_record_id") == first_err_rec_id
    ]
    assert len(retry_recs) == 1
    rrec = retry_recs[0]
    assert rrec["input_hash"] == expected_hash
    assert rrec["input_hash_source"] == "input_provenance"
    assert rrec["query_source"] == f"chat_input:{expected_id}"
    assert f"input_id:{expected_id}" in rrec["provenance"]
    assert "source_type:chat_input" in rrec["provenance"]
    assert "input_type:text" in rrec["provenance"]
    assert rrec["narrative_language"] == "fa"
    assert "گزارش حسابرسی پیوسته و شفاف" in rrec["narrative"]
    assert "گزارش حسابرسی مرحله ۱ ورودی" not in rrec["narrative"]
    assert _is_stage1_input_audit(SimpleNamespace(**rrec)) is False


def test_paused_run_superseded_by_new_run_preserves_audit_and_clears_state(tmp_path):
    """Real backend supersession flow: R1 pauses on missing Core (writes privacy-safe error audit), invalid R2 fails without clearing R1, restoring Core and submitting valid R2 seals R1, clears paused_run in state(), rejects late R1 events, and keeps R1's audit record intact."""
    import json
    import time
    import pytest
    from src.living_authenticity.adapter.app import AdapterError

    vault_dir = tmp_path / "vault_sup"
    vault_dir.mkdir()
    staging_dir = tmp_path / "staging_sup"
    audit_dir = tmp_path / "audit_sup"
    staging_dir.mkdir()
    audit_dir.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(vault_dir)},
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )

    canary_r1 = "SUPERSEDE_R1_CANARY_6184"
    text_r1 = (
        f"Observation: Private draft {canary_r1} that pauses because Core directory is missing "
        "and must remain preserved in errors audit after supersession."
    )
    res_r1 = launcher.start_run(text_r1, source_mode="personal_vault")
    r1_id = res_r1["run_id"]

    deadline = time.time() + 10.0
    while time.time() < deadline:
        st = launcher.state()
        if not st["active_run_id"] and st["paused_run"]:
            break
        time.sleep(0.05)

    st_r1 = launcher.state()
    assert st_r1["paused_run"] is not None
    assert st_r1["paused_run"]["run_id"] == r1_id
    assert launcher.events.is_sealed(r1_id) is False

    err_log = audit_dir / "errors" / "audit.jsonl"
    assert err_log.is_file()
    r1_err_before = err_log.read_text(encoding="utf-8")
    assert canary_r1 not in r1_err_before
    r1_recs_before = [json.loads(line) for line in r1_err_before.splitlines() if line.strip()]
    assert any(r.get("run_id") == r1_id for r in r1_recs_before)

    # Invalid start_run must not clear or seal R1
    with pytest.raises(AdapterError) as exc_bad:
        launcher.start_run(
            "Observation: Invalid client input_id attempt must fail closed without touching R1.",
            source_mode="personal_vault",
            input_id="inp-0123456789ab",
        )
    assert exc_bad.value.error_code == "client_input_id_not_allowed"
    assert launcher.state()["paused_run"] is not None
    assert launcher.state()["paused_run"]["run_id"] == r1_id
    assert launcher.events.is_sealed(r1_id) is False

    # Restore Core, submit brand-new valid R2, let it finish cleanly (LLM=disabled stops safely in report)
    core_dir = vault_dir / "01 Core"
    core_dir.mkdir()
    (core_dir / "core.md").write_text(
        "---\ntitle: Test Core\ncanonical_type: Core\n---\n\n# Test Core\n\nCalm reflective research anchor.\n",
        encoding="utf-8",
    )
    text_r2 = (
        "Observation: Brand-new valid research observation submitted directly after Core restoration "
        "to supersede the earlier paused run cleanly."
    )
    res_r2 = launcher.start_run(text_r2, source_mode="personal_vault")
    r2_id = res_r2["run_id"]
    assert r2_id != r1_id
    assert launcher.events.is_sealed(r1_id) is True
    assert launcher.events.append({"kind": "status", "stage": "input", "run_id": r1_id}) == 0

    deadline = time.time() + 15.0
    while time.time() < deadline:
        st_now = launcher.state()
        if not st_now["active_run_id"]:
            break
        time.sleep(0.05)

    st_final = launcher.state()
    assert st_final["active_run_id"] == ""
    assert st_final["paused_run"] is None
    assert launcher.events.is_sealed(r1_id) is True

    # Historical R1 error audit record remains intact with zero raw canary text
    r1_err_after = err_log.read_text(encoding="utf-8")
    assert canary_r1 not in r1_err_after
    r1_recs_after = [json.loads(line) for line in r1_err_after.splitlines() if line.strip()]
    r1_before_match = [r for r in r1_recs_before if r.get("run_id") == r1_id]
    r1_after_match = [r for r in r1_recs_after if r.get("run_id") == r1_id]
    assert r1_after_match == r1_before_match
    assert not any(r.get("terminal_outcome") == "stopped_by_user" and r.get("run_id") == r1_id for r in r1_recs_after)
