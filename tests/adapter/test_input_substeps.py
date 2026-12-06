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

    # Verify run_id_1 events: all 5 input substages executed at most once
    events_1 = [e for e in launcher.events.since(0) if e.get("run_id") == run_id_1]
    input_status_1 = [e for e in events_1 if e.get("kind") == "status" and e.get("stage") == "input"]
    canonical_ops = ("source_selection", "encoding_boundary", "provenance_id", "letter_count_check", "noise_defense")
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
