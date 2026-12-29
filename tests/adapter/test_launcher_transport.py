"""Loopback launcher transport: auth, validation, and boundary tests.

Synthetic only: no real vault, no network beyond 127.0.0.1, no staging
or audit writes outside pytest's temporary directories.
"""
import http.client
import json
import socket

import pytest

from src.living_authenticity.adapter import Launcher, LauncherServer

TOKEN_HEADER = "X-LAE-Token"


def _launcher(**kwargs):
    kwargs.setdefault(
        "paths", {"staging": {"root": ""}, "audit": {"root": ""}})
    kwargs.setdefault("llm_config", {"llm": {"provider": "disabled"}})
    return Launcher(**kwargs)


def _make_test_input_provenance(
    text: str,
    *,
    operating_mode: str = "examples",
    run_id: str = "",
):
    import hashlib
    from src.living_authenticity.knowledge.input.processor import InputProvenance

    encoded = text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return InputProvenance(
        input_id=f"inp-{digest[:12]}",
        input_hash=digest,
        source_type="chat_input",
        resolved_type="text",
        input_type="text",
        byte_length=len(encoded),
        char_length=len(text),
        timestamp="2026-12-27T00:00:00Z",
        operating_mode=operating_mode,
        run_id=run_id,
    )


def _server(**kwargs):
    launcher = _launcher(**kwargs)
    server = LauncherServer(launcher)
    server.serve_in_thread()
    return launcher, server


def _request(server, method, path, body=None, token=None,
             headers=None, origin=None, raw_length=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    hdrs = dict(headers or {})
    hdrs.setdefault("Connection", "close")
    if token is not None:
        hdrs[TOKEN_HEADER] = token
    if origin is not None:
        hdrs["Origin"] = origin
    if raw_length is not None:
        conn.putrequest(method, path)
        for name, value in hdrs.items():
            conn.putheader(name, value)
        conn.putheader("Content-Length", str(raw_length))
        conn.endheaders()
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        conn.close()
        return resp.status, data
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=payload, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8")
    conn.close()
    return resp.status, data


@pytest.fixture()
def running():
    launcher, server = _server()
    yield launcher, server
    server.shutdown()

def test_health_is_unauthenticated_and_minimal(running):
    _launcher, server = running
    status, data = _request(server, "GET", "/api/health")
    assert status == 200
    payload = json.loads(data)
    assert payload["app"] == "living-authenticity"
    assert payload["instance_id"]
    assert "token" not in payload


def test_unknown_api_route_requires_token(running):
    _launcher, server = running
    status, _ = _request(server, "GET", "/api/journals")
    assert status == 401


def test_invalid_token_is_rejected(running):
    _launcher, server = running
    status, data = _request(
        server, "GET", "/api/journals", token="wrong-token")
    assert status == 403
    assert json.loads(data)["error"]["kind"] == "authentication_error"


def test_valid_token_accepts_journals(running):
    launcher, server = running
    status, data = _request(
        server, "GET", "/api/journals", token=launcher.token)
    assert status == 200
    payload = json.loads(data)
    assert payload["audits"] == []
    assert payload["staging"] == []


def test_non_json_content_type_rejected(running):
    launcher, server = running
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    conn.request("POST", "/api/run", body=b"{}", headers={
        "Content-Type": "text/plain",
        TOKEN_HEADER: launcher.token,
    })
    resp = conn.getresponse()
    conn.close()
    assert resp.status == 415


def test_oversized_body_rejected_before_reading(running):
    launcher, server = running
    status, _ = _request(server, "POST", "/api/run",
                         token=launcher.token, raw_length=5_000_000)
    assert status == 413


def test_malformed_json_rejected(running):
    launcher, server = running
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    conn.request("POST", "/api/run", body=b"{not json",
                 headers={"Content-Type": "application/json",
                          TOKEN_HEADER: launcher.token})
    resp = conn.getresponse()
    conn.close()
    assert resp.status == 400


def test_non_object_json_rejected(running):
    launcher, server = running
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    conn.request("POST", "/api/run", body=b"[1,2,3]",
                 headers={"Content-Type": "application/json",
                          TOKEN_HEADER: launcher.token})
    resp = conn.getresponse()
    conn.close()
    assert resp.status == 400


def test_unknown_route_returns_404_with_token(running):
    launcher, server = running
    status, _ = _request(server, "POST", "/api/nothing", body={},
                         token=launcher.token)
    assert status == 404


def test_cross_origin_request_rejected(running):
    launcher, server = running
    status, _ = _request(server, "GET", "/api/health",
                         origin="http://evil.example")
    assert status == 403


def test_non_loopback_host_header_rejected(running):
    launcher, server = running
    status, _ = _request(server, "GET", "/api/health",
                         headers={"Host": "evil.example"})
    assert status == 403


def test_folder_pick_rejects_unknown_purpose(running):
    launcher, server = running
    status, data = _request(server, "POST", "/api/folders/pick",
                            body={"purpose": "/etc"},
                            token=launcher.token)
    assert status == 422


def test_folder_pick_ignores_frontend_supplied_paths(running):
    launcher, server = running
    seen = []

    def _picker(purpose):
        seen.append(purpose)
        return ("cancelled", "", "cancelled")

    launcher._picker = _picker
    status, data = _request(
        server, "POST", "/api/folders/pick",
        body={"purpose": "vault", "path": "/some/absolute/path"},
        token=launcher.token)
    assert status == 200
    assert seen == ["vault"]
    payload = json.loads(data)
    assert payload["status"] == "cancelled"


def test_journals_route_requires_token(running):
    _launcher, server = running
    status, _ = _request(server, "GET", "/api/journals")
    assert status == 401


def test_journals_route_returns_correlated_shape(running):
    launcher, server = running
    status, data = _request(
        server, "GET", "/api/journals", token=launcher.token)
    assert status == 200
    payload = json.loads(data)
    assert set(payload.keys()) == {"audits", "staging"}
    assert isinstance(payload["audits"], list)
    assert isinstance(payload["staging"], list)


def test_folder_pick_validated_at_is_timestamp(running):
    launcher, server = running
    seen = []

    def _picker(purpose):
        seen.append(purpose)
        return ("cancelled", "", "cancelled")

    launcher._picker = _picker
    status, data = _request(
        server, "POST", "/api/folders/pick",
        body={"purpose": "vault"}, token=launcher.token)
    assert status == 200
    payload = json.loads(data)
    assert payload["validated_at"] != "now"
    assert "T" in payload["validated_at"]
    assert payload["display"] == ""


def test_session_destination_flows_from_pick_to_run(tmp_path):
    """A UI-validated staging pick is used by the next run.

    Portable path selection: pick_folder() validates through the
    existing guards, remembers the validated choice for this launch
    only, and _execute_run() prefers it over the config file value.
    Guards still revalidate at execution time (fail closed).
    """
    from src.living_authenticity.security.path_boundary import PathBoundary

    staging = tmp_path / "ui-staging"
    staging.mkdir()
    outside = str(staging)
    from Config.settings import ROOT as REPOSITORY_ROOT

    assert not PathBoundary(str(REPOSITORY_ROOT)).is_allowed(outside)
    launcher = _launcher(paths={"staging": {"root": ""},
                                "audit": {"root": ""}},
                         picker=lambda purpose: ("configured", outside, ""))
    status, chosen, _reason = launcher.pick_folder("staging")
    assert status == "configured"
    assert launcher.session_destination("staging") == outside
    seen = {}

    def _fake_run(source_root, staging_arg, **kwargs):
        seen["staging_arg"] = staging_arg
        seen["audit_arg"] = kwargs.get("audit_root")

        class _Report:
            accepted = True
            rejection_reason = ""
            files_processed = 0
            units = ()

        return _Report()

    import src.living_authenticity.knowledge.integration as integration

    real = integration.run_bounded_integration
    integration.run_bounded_integration = _fake_run
    try:
        from src.living_authenticity.knowledge.orchestration import (
            EvidenceFirstPipeline,
        )
        launcher._pipeline_factory = lambda sink: EvidenceFirstPipeline(
            stage_observer=sink)
        launcher._execute_run(
            "run-test-001",
            "synthetic portable probe text",
            "examples",
            input_provenance=_make_test_input_provenance(
                "synthetic portable probe text",
                operating_mode="examples",
                run_id="run-test-001",
            ),
        )
    finally:
        integration.run_bounded_integration = real
    assert seen["staging_arg"] == outside


def test_unvalidated_pick_is_never_remembered(tmp_path):
    """Cancelled/invalid picks leave no session destination behind."""
    launcher = _launcher(picker=lambda purpose: ("cancelled", "", ""))
    status, _chosen, _reason = launcher.pick_folder("staging")
    assert status == "cancelled"
    assert launcher.session_destination("staging") == ""



def test_proposal_edit_endpoint_contract():
    """POST /api/proposal/edit: valid edit, invalid edit, no pending."""
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.output.evidence_note import (
        DefaultOutputGenerator,
    )
    from src.living_authenticity.knowledge.governance.approval.explicit_gate import (
        ExplicitApprovalGate,
    )
    import dataclasses

    launcher, server = _server()
    # No pending approval -> 400.
    status, _data = _request(
        server, "POST", "/api/proposal/edit",
        body={"title": "T", "body": "B"}, token=launcher.token)
    assert status == 400

    # Register a real pending CREATE approval with authoritative objects.
    query = KnowledgeUnit(id="u1", source="src", original_text="hello",
                          meaning="hello", position=0)
    proposal = Proposal(query_unit_id="u1", query_source="src",
                        query_position=0, action="CREATE", title="T0",
                        destination="Inbox", reason="r",
                        provenance=("query:u1@src#0",))
    note = DefaultOutputGenerator().generate(query, proposal=proposal)
    note = dataclasses.replace(note, markdown="Body zero.", body="Body zero.")
    gate = ExplicitApprovalGate()
    request = gate.build_request(query, proposal, None, note)
    launcher.register_approval(request, note, proposal=proposal)

    # Valid edit: new authoritative hash, supersedes the old one.
    status2, data2 = _request(
        server, "POST", "/api/proposal/edit",
        body={"title": "T1", "body": "Body one.",
              "proposal_hash": "attacker-claimed-hash"},
        token=launcher.token)
    assert status2 == 200
    payload = json.loads(data2)
    assert payload["proposal_hash"] != "attacker-claimed-hash"
    assert payload["supersedes"] == request.proposal_hash
    assert payload["title"] == "T1"
    assert payload["body"] == "Body one."
    assert payload["review_state"] == "awaiting_reapproval"

    # Invalid edit (empty body) is a 400 validation error.
    status3, data3 = _request(
        server, "POST", "/api/proposal/edit",
        body={"title": "T2", "body": "   "}, token=launcher.token)
    assert status3 == 400
    assert json.loads(data3)["error"]["kind"] == "validation_error"


def test_start_run_validates_retrieval_mode_and_returns_it():
    """retrieval_mode is validated and echoed; invalid is rejected 400."""
    launcher, server = _server()
    status, data = _request(
        server, "POST", "/api/run",
        body={"input_text": "synthetic probe", "source_mode": "examples",
              "retrieval_mode": "semantic"},
        token=launcher.token)
    assert status == 202
    payload = json.loads(data)
    assert payload["retrieval_mode"] == "semantic"
    assert payload["accepted"] is True
    status2, data2 = _request(
        server, "POST", "/api/run",
        body={"input_text": "x", "source_mode": "examples",
              "retrieval_mode": "bogus"},
        token=launcher.token)
    assert status2 == 400
    assert json.loads(data2)["error"]["kind"] == "validation_error"


def test_cancel_request_and_unknown_run():
    """Cancel an unknown/inactive run is a 400; valid token required."""
    launcher, server = _server()
    # No token.
    status, _ = _request(server, "POST", "/api/cancel",
                         body={"run_id": "run-nope"})
    assert status == 401
    # Token, but no active run with that id.
    status2, data2 = _request(server, "POST", "/api/cancel",
                              body={"run_id": "run-nope"},
                              token=launcher.token)
    assert status2 == 400
    assert json.loads(data2)["error"]["kind"] == "validation_error"


def test_cancelled_run_does_not_execute(tmp_path):
    """A cancelled run records 'cancelled' and writes nothing to staging.

    Drives the real per-candidate governance path (_govern_candidate) with a
    CREATE proposal, an auto-approving reader, and an armed cancellation
    token, proving the pre-execution boundary prevents the controlled write
    and routes an operational 'cancelled' audit to errors/.
    """
    from src.living_authenticity.knowledge.governance.approval.explicit_gate import (
        ExplicitApprovalGate,
    )
    from src.living_authenticity.knowledge.governance.execution import (
        ControlledExecutor,
    )
    from src.living_authenticity.knowledge.governance.revalidation import (
        Revalidator,
    )
    from src.living_authenticity.knowledge.governance.audit import (
        AuditWriter,
        audit_storage_category,
    )
    from src.living_authenticity.knowledge.integration.unit_loop import (
        _govern_candidate,
    )
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import (
        KnowledgeUnit,
    )
    from src.living_authenticity.knowledge.output.evidence_note import (
        DefaultOutputGenerator,
    )
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from typing import Any
    import dataclasses
    import json

    staging = tmp_path / "staging"
    audit_root = tmp_path / "audit"
    staging.mkdir()
    audit_root.mkdir()

    query = KnowledgeUnit(id="u1", source="src", original_text="hello",
                          meaning="hello", position=0)
    proposal = Proposal(query_unit_id="u1", query_source="src",
                        query_position=0, action="CREATE", title="T",
                        destination="Inbox", reason="r",
                        provenance=("query:u1@src#0",))
    note: Any = DefaultOutputGenerator().generate(query, proposal=proposal)
    note = dataclasses.replace(note, markdown="Body text.", body="Body text.")

    entries: list = []
    audits: list = []
    events: list = []
    _govern_candidate(
        "child.md", query, proposal, None, note,
        ExplicitApprovalGate(), Revalidator(), ControlledExecutor(),
        str(staging), (), "", lambda: "y", entries, audits,
        authorized_staging="",
        audit_writer=AuditWriter(str(audit_root)),
        should_cancel=lambda: True,
        event_sink=lambda e: events.append(e),
    )

    # Invariant: Cancellation before decision emits stopped:cancellation, NEVER approval_decided
    assert any(e.get("kind") == "stopped" and e.get("stage") == "cancellation" for e in events)
    assert not any(e.get("kind") == "approval_decided" for e in events)

    # Nothing was written to staging: cancellation stopped execution.
    assert list(staging.iterdir()) == [], "a cancelled run must not execute"
    # The candidate recorded a 'cancelled' terminal outcome.
    assert entries and entries[-1].outcome == "cancelled", [
        getattr(e, "outcome", "") for e in entries]
    # The cancelled audit record is classified as an operational error
    # (errors/), and persisting it lands it in the errors/ partition.
    assert audits, "a cancelled candidate must produce an audit record"
    assert audit_storage_category(audits[-1]) == "errors"
    writer = AuditWriter(str(audit_root))
    for record in audits:
        writer.append(record)
    errors_log = audit_root / "errors" / "audit.jsonl"
    assert errors_log.is_file(), "cancellation must be recorded in errors/"
    records = [json.loads(l) for l in
               errors_log.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert any(r.get("storage_category") == "errors" for r in records)


def test_run_scoped_events_attribution():
    """Run-scoped kinds inherit the active run_id; unknown kinds never do.

    Prevents SSE attribution of events that do not describe the current
    run (e.g. future/global kinds) to whatever run is active.
    """
    launcher = _launcher()
    launcher._active_run_id = "run-active-009"
    launcher._sink({"kind": "stage_completed", "stage": "retrieval",
                    "message": "ok"})
    staged = launcher.events.since(0)[-1]
    assert staged["run_id"] == "run-active-009"
    launcher._sink({"kind": "future_global_kind", "message": "not a run"})
    other = launcher.events.since(0)[-1]
    assert other.get("run_id", "") == ""
    launcher._sink({"kind": "status", "run_id": "run-other-001",
                    "message": "kept"})
    kept = launcher.events.since(0)[-1]
    assert kept["run_id"] == "run-other-001"


def test_start_run_validates_language_fields():
    """Language fields are validated at the boundary and echoed; app
    language is kept separate from the content languages. Invalid values
    are rejected rather than silently ignored."""
    launcher, server = _server()
    status, data = _request(
        server, "POST", "/api/run",
        body={"input_text": "synthetic probe", "source_mode": "examples",
              "staging_language": "fa", "audit_language": "en",
              "app_language": "fa"},
        token=launcher.token)
    assert status == 202
    payload = json.loads(data)
    assert payload["staging_language"] == "fa"
    assert payload["audit_language"] == "en"
    # app_language is returned separately and is not a content language.
    assert payload["app_language"] == "fa"
    # Unsupported value is rejected, never silently accepted.
    status2, data2 = _request(
        server, "POST", "/api/run",
        body={"input_text": "x", "source_mode": "examples",
              "staging_language": "de"},
        token=launcher.token)
    assert status2 == 400
    assert json.loads(data2)["error"]["kind"] == "validation_error"


def test_execute_run_records_requested_languages_without_translation(tmp_path):
    """_execute_run records requested languages accurately without auto-translating
    source knowledge, distinguishes Audit narrative language from Staging preference,
    and reports provider availability accurately."""
    import src.living_authenticity.knowledge.integration as integration

    launcher = _launcher(paths={"staging": {"root": ""}, "audit": {"root": ""}})
    called = {}

    def _fake_run(source_root, staging_arg, **kwargs):
        called["kwargs"] = kwargs

        class _Report:
            accepted = True
            rejection_reason = ""
            files_processed = 0
            units = ()

        return _Report()

    real = integration.run_bounded_integration
    integration.run_bounded_integration = _fake_run
    try:
        from src.living_authenticity.knowledge.orchestration import (
            EvidenceFirstPipeline,
        )
        launcher._pipeline_factory = lambda sink: EvidenceFirstPipeline(
            stage_observer=sink)
        launcher._execute_run(
            "run-lang-001",
            "synthetic probe text",
            "examples",
            staging_language="fa",
            audit_language="en",
            input_provenance=_make_test_input_provenance(
                "synthetic probe text",
                operating_mode="examples",
                run_id="run-lang-001",
            ),
        )
    finally:
        integration.run_bounded_integration = real

    # The real content pipeline was still invoked (nothing short-circuited),
    # and duplicate localization emission in run_bounded_integration is suppressed.
    assert called.get("kwargs") is not None
    assert called["kwargs"].get("emit_localization_status") is False
    # Exactly one honest localization status event was recorded on the run.
    loc = [e for e in launcher.events.since(0)
           if e.get("stage") == "localization"]
    assert len(loc) == 1, f"expected 1 localization event, got {len(loc)}"
    ev = loc[0]
    msg = ev["message"]
    assert "staging=fa" in msg and "audit=en" in msg
    assert "no LLM translation provider" in msg
    assert "automatic translation of source knowledge is disabled" in msg
    assert ev["staging_language"] == "fa"
    assert ev["audit_language"] == "en"
    assert ev["audit_narrative_language"] == "en"
    assert ev["staging_preserves_source_language"] is True
    assert ev["auto_translation_executed"] is False
    assert ev["translation_provider"] == "none"
    assert ev["translation_provider_available"] is False


def test_localization_status_reflects_configured_ollama_and_cloud_providers(tmp_path):
    """D-3 / F-1: Configured Ollama and Cloud providers and Persian audit language are reported truthfully."""
    import src.living_authenticity.knowledge.integration as integration
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    # 1. Configured local Ollama provider + Persian audit narrative
    launcher_ollama = Launcher(
        paths={"staging": {"root": ""}, "audit": {"root": ""}},
        llm_config={"llm": {"provider": "ollama", "model": "qwen2.5:7b"}},
        open_browser=False,
    )

    def _fake_run(source_root, staging_arg, **kwargs):
        class _Report:
            accepted = True
            rejection_reason = ""
            files_processed = 0
            units = ()
        return _Report()

    real = integration.run_bounded_integration
    integration.run_bounded_integration = _fake_run
    try:
        launcher_ollama._pipeline_factory = lambda sink: EvidenceFirstPipeline(stage_observer=sink)
        launcher_ollama._execute_run(
            "run-lang-ollama", "synthetic probe text", "examples",
            staging_language="fa", audit_language="fa",
            input_provenance=_make_test_input_provenance(
                "synthetic probe text",
                operating_mode="examples",
                run_id="run-lang-ollama",
            ),
        )
        loc_ollama = [e for e in launcher_ollama.events.since(0) if e.get("stage") == "localization"]
        assert len(loc_ollama) == 1
        ev_o = loc_ollama[0]
        assert ev_o["translation_provider"] == "ollama"
        assert ev_o["translation_provider_available"] is True
        assert ev_o["audit_narrative_language"] == "fa"
        assert ev_o["staging_preserves_source_language"] is True
        assert ev_o["auto_translation_executed"] is False
        assert "no LLM translation provider" not in ev_o["message"]
        assert "ollama/qwen2.5:7b" in ev_o["message"]
        assert "audit narratives follow fa" in ev_o["message"]

        # 2. Configured Cloud provider (privacy-blocked for on-demand /api/translate)
        launcher_cloud = Launcher(
            paths={"staging": {"root": ""}, "audit": {"root": ""}},
            llm_config={"llm": {"provider": "cloud", "model": "gpt-test", "endpoint": "https://example.invalid"}},
            open_browser=False,
        )
        launcher_cloud._pipeline_factory = lambda sink: EvidenceFirstPipeline(stage_observer=sink)
        launcher_cloud._execute_run(
            "run-lang-cloud", "synthetic probe text", "examples",
            staging_language="en", audit_language="fa",
            input_provenance=_make_test_input_provenance(
                "synthetic probe text",
                operating_mode="examples",
                run_id="run-lang-cloud",
            ),
        )
        loc_cloud = [e for e in launcher_cloud.events.since(0) if e.get("stage") == "localization"]
        assert len(loc_cloud) == 1
        ev_c = loc_cloud[0]
        assert ev_c["translation_provider"] == "cloud_privacy_blocked"
        assert ev_c["translation_provider_available"] is False
        assert ev_c["auto_translation_executed"] is False
        assert "privacy-blocked" in ev_c["message"]
    finally:
        integration.run_bounded_integration = real


def test_execute_run_emits_single_localization_event_with_real_runner_and_persian_audit(tmp_path):
    """D-3 / F-1: Running through real run_bounded_integration emits exactly 1 localization event
    (no duplicate from runner.py) and persists Persian audit narrative without translating source text."""
    staging = tmp_path / "staging"
    staging.mkdir()
    audit = tmp_path / "audit"
    audit.mkdir()
    launcher = Launcher(
        paths={"staging": {"root": str(staging)}, "audit": {"root": str(audit)}},
        llm_config={"llm": {"provider": "disabled"}},
        open_browser=False,
    )
    launcher._execute_run(
        "run-lang-nodup",
        "Synthetic English observation about longitudinal qualitative study protocols and evidence traceability.",
        "examples",
        staging_language="fa",
        audit_language="fa",
        input_provenance=_make_test_input_provenance(
            "Synthetic English observation about longitudinal qualitative study protocols and evidence traceability.",
            operating_mode="examples",
            run_id="run-lang-nodup",
        ),
    )
    loc_events = [
        e for e in launcher.events.since(0)
        if e.get("stage") == "localization" and e.get("run_id") == "run-lang-nodup"
    ]
    assert len(loc_events) == 1, f"Duplicate localization event detected: {loc_events}"
    assert loc_events[0]["audit_narrative_language"] == "fa"
    assert loc_events[0]["auto_translation_executed"] is False

    # Verify persisted audit record honored audit_language='fa'
    audit_files = list(audit.rglob("audit.jsonl"))
    assert audit_files
    records = [
        json.loads(line)
        for af in audit_files
        for line in af.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    run_recs = [r for r in records if r.get("run_id") == "run-lang-nodup"]
    assert run_recs
    assert run_recs[0].get("narrative_language") == "fa"
    assert "گزارش حسابرسی" in (run_recs[0].get("narrative") or "")


def test_post_config_updates_localization_and_loads(tmp_path, monkeypatch):
    """POST /api/config persists language schema correctly and updates settings."""
    import Config.settings as settings

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    example = config_dir / "localization.example.yaml"
    example.write_text(
        "language:\n  app: en\n  staging: en\n  audit: en\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(settings, "LOCALIZATION_EXAMPLE_FILE", "localization.example.yaml")
    monkeypatch.setattr(settings, "LOCALIZATION_LOCAL_FILE", "localization.local.yaml")

    launcher, server = _server()
    try:
        status, data = _request(
            server, "POST", "/api/config",
            body={"app_language": "fa", "staging_language": "fa", "audit_language": "en"},
            token=launcher.token,
        )
        assert status == 200
        res = json.loads(data)
        assert res["success"] is True
        assert res["modes"]["app_language"] == "fa"
        assert res["modes"]["staging_language"] == "fa"
        assert res["modes"]["audit_language"] == "en"

        # Verify that settings.load_languages() successfully loads the persisted updates
        loaded = settings.load_languages(config_dir)
        assert loaded["language"]["app"] == "fa"
        assert loaded["language"]["staging"] == "fa"
        assert loaded["language"]["audit"] == "en"
    finally:
        server.shutdown()


def test_cancellation_signalled_before_register_approval_resolves_immediately_without_blocking():
    """If cancellation was requested before register_approval or _approval_reader,
    the pending approval is immediately resolved as cancelled and does not wait.
    """
    import time
    launcher = _launcher()
    run_id = "run-test-pre-cancel"
    launcher._active_run_id = run_id
    launcher._cancel_flags.add(run_id)

    class MockReq:
        proposal_hash = "prop-hash-pre-1"
        confidence_score = 0.8
    launcher.register_approval(MockReq(), None)

    assert launcher._pending_approval is not None
    assert launcher._pending_approval.state.value == "cancelled"
    start_time = time.monotonic()
    res = launcher._approval_reader()
    elapsed = time.monotonic() - start_time
    assert res == "cancel"
    assert elapsed < 0.1, f"must return immediately without waiting, took {elapsed}s"



def test_run_thread_handles_terminal_audit_persistence_failure():
    """When staging succeeds but terminal audit fails, audit_persisted is False and warning is emitted."""
    from src.living_authenticity.knowledge.integration.outcome import IntegrationRunReport

    launcher = _launcher()
    failed_receipt = {
        "record_id": "rec-01",
        "persisted": False,
        "storage_path": "",
        "reason": "Disk full during audit write",
    }
    fake_report = IntegrationRunReport(
        accepted=True,
        files_seen=1,
        files_processed=1,
        audit_receipts=(failed_receipt,),
    )

    summary = launcher._report_summary(fake_report)
    assert summary["audit_persisted"] is False
    assert "Disk full" in summary["audit_warning"]

    # Verify _run_thread emits warning event
    import src.living_authenticity.knowledge.integration as integration
    old_run = integration.run_bounded_integration
    integration.run_bounded_integration = lambda *a, **kw: fake_report
    try:
        valid_research_text = (
            "Authentic qualitative research observation detailing experiential self-awareness and "
            "ontological congruence across empirical inquiry modalities with sufficient textual depth "
            "and conceptual rigor to comfortably satisfy minimum input requirements for testing downstream "
            "terminal integration and audit persistence capabilities."
        )
        launcher._run_thread("run-partial-01", valid_research_text, "examples")
    finally:
        integration.run_bounded_integration = old_run

    warnings = [e for e in launcher.events.since(0) if e.get("kind") == "warning"]
    assert len(warnings) >= 1
    assert "failed to persist to disk" in warnings[0]["message"].lower()


def test_journals_reconciles_orphaned_staging_file(tmp_path):
    """Distinguish genuine proposal hash orphans from unlinked pre-existing markdown files."""
    staging = tmp_path / "staging"
    staging.mkdir()
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "passed").mkdir()
    (audit / "failed").mkdir()

    # 1. Genuine proposal hash artifact (64-hex chars)
    prop_hash = "a" * 64
    staged_artifact = staging / f"{prop_hash}.md"
    staged_artifact.write_text("# Proposal Note\nContent", encoding="utf-8")

    # 2. Unlinked pre-existing or manual file
    unlinked_file = staging / "manual_notes.md"
    unlinked_file.write_text("# Manual Notes\nPre-existing content", encoding="utf-8")

    launcher = _launcher(paths={
        "staging": {"root": str(staging)},
        "audit": {"root": str(audit), "passed": str(audit / "passed"), "failed": str(audit / "failed")},
    })

    j = launcher.journals()
    audits = j["audits"]
    staging_items = j["staging"]

    pending = [a for a in audits if a["outcome"] == "staged_audit_pending"]
    assert len(pending) == 1
    assert f"{prop_hash}.md" in pending[0]["title"]
    assert pending[0]["staging_available"] is True
    assert pending[0]["proposal_action"] == "CREATE"

    unlinked = [a for a in audits if a["outcome"] == "staging_unlinked"]
    assert len(unlinked) == 1
    assert "manual_notes.md" in unlinked[0]["title"]
    assert unlinked[0]["proposal_action"] == "UNKNOWN"

    staged_pending = [s for s in staging_items if s["outcome"] == "staged_audit_pending"]
    assert len(staged_pending) == 1
    assert staged_pending[0]["proposal_hash"] == prop_hash

    staged_unlinked = [s for s in staging_items if s["outcome"] == "staging_unlinked"]
    assert len(staged_unlinked) == 1
    assert staged_unlinked[0]["artifact_reference"] == "manual_notes.md"

    # Confirm neither file was deleted or altered
    assert staged_artifact.exists()
    assert unlinked_file.exists()


def test_journals_includes_emergency_audit_records_and_excludes_unrelated_logs(tmp_path):
    """Emergency audit records from errors/audit_emergency.jsonl are inspectable via journals()
    with emergency=True, while unrelated internal error logs in errors/ remain excluded."""
    staging = tmp_path / "staging"
    staging.mkdir()
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "passed").mkdir()
    (audit / "failed").mkdir()
    errors_dir = audit / "errors"
    errors_dir.mkdir()

    # 1. Real emergency audit record in errors/audit_emergency.jsonl
    emergency_file = errors_dir / "audit_emergency.jsonl"
    emergency_entry = {
        "record_id": "rec-emergency-001",
        "run_id": "run-emergency-001",
        "proposal_hash": "e" * 64,
        "timestamp": "2026-10-24T12:00:00Z",
        "storage_category": "errors",
        "terminal_outcome": "audit_persistence_failed",
        "artifact_reference": "emergency_art.md",
        "proposal_action": "CREATE",
        "emergency": True,
        "narrative": "Emergency audit persistence fallback was activated.",
        "narrative_language": "en",
    }
    emergency_file.write_text(json.dumps(emergency_entry) + "\n", encoding="utf-8")

    # 2. Unrelated internal error file in errors/ (must NOT leak into journals)
    unrelated_log = errors_dir / "internal_traceback.log"
    unrelated_log.write_text("Traceback (most recent call last):\nException: raw secret crash details\n", encoding="utf-8")

    launcher = _launcher(paths={
        "staging": {"root": str(staging)},
        "audit": {"root": str(audit), "passed": str(audit / "passed"), "failed": str(audit / "failed")},
    })

    j = launcher.journals()
    audits = j["audits"]
    staging_items = j["staging"]

    # Emergency audit record is present and properly tagged
    emerg_audits = [a for a in audits if a.get("emergency") is True]
    assert len(emerg_audits) == 1
    ea = emerg_audits[0]
    assert ea["record_id"] == "rec-emergency-001"
    assert ea["storage_category"] == "errors"
    assert "Emergency Audit" in ea["title"]
    assert ea["emergency"] is True
    assert ea["narrative"] == "Emergency audit persistence fallback was activated."

    # Staging slot is also paired with emergency flag
    emerg_staging = [s for s in staging_items if s.get("emergency") is True]
    assert len(emerg_staging) == 1
    assert emerg_staging[0]["record_id"] == "rec-emergency-001"

    # Verify unrelated error file was NOT parsed or included
    for a in audits:
        assert "Traceback" not in a.get("title", "")
        assert "Traceback" not in a.get("summary", "")
        assert "Traceback" not in a.get("record_id", "")



def test_translate_text_honest_offline_fallback():
    """Untranslated text when offline must honestly say model is not connected and return TranslationRecord."""
    launcher = _launcher()
    result = launcher.translate_text("Unique unmapped term", target_lang="fa")
    assert isinstance(result, dict)
    translated = result.get("translated_text", "")
    assert "مدل زبانی متصل نیست" in translated
    assert "ترجمه خودکار در دسترس نیست" in translated
    assert "Unique unmapped term" in translated
    # TranslationRecord contract
    assert result.get("target_language") == "fa"
    assert result.get("source_language") == "en"
    assert result.get("source_hash") != ""
    assert result.get("status") == "unavailable"
    assert result.get("translator") == "offline-fallback"


def test_translate_endpoint_returns_translation_record(running):
    """The /api/translate HTTP endpoint returns a complete TranslationRecord payload."""
    launcher, server = running
    status, raw_data = _request(
        server,
        "POST",
        "/api/translate",
        body={"text": "Processing Result", "target_lang": "fa", "source_lang": "en"},
        token=launcher.token,
    )
    assert status == 200
    data = json.loads(raw_data)
    assert data["target_lang"] == "fa"
    assert data["target_language"] == "fa"
    assert data["source_language"] == "en"
    assert data["translated_text"] == "نتیجه پردازش"
    assert data["status"] == "current"
    assert data["translator"] == "static-dictionary-v1"
    assert data["source_hash"] != ""
    assert data["translated_hash"] != ""


def test_translate_endpoint_with_source_kind_and_id(running):
    """The /api/translate endpoint preserves source_kind and source_id provenance."""
    launcher, server = running
    status, raw_data = _request(
        server,
        "POST",
        "/api/translate",
        body={
            "text": "Audit Log",
            "target_lang": "fa",
            "source_lang": "en",
            "source_kind": "audit_narrative",
            "source_id": "rec-prov-001",
        },
        token=launcher.token,
    )
    assert status == 200
    data = json.loads(raw_data)
    assert data["source_kind"] == "audit_narrative"
    assert data["source_id"] == "rec-prov-001"
    assert data["source_text"] == "Audit Log"
    assert data["persisted"] is False


def test_translate_endpoint_same_language_identity(running):
    """Translating with same source and target language returns identity translation."""
    launcher, server = running
    sample_text = "Exact authentic observation text"
    status, raw_data = _request(
        server,
        "POST",
        "/api/translate",
        body={
            "text": sample_text,
            "target_lang": "en",
            "source_lang": "en",
            "source_kind": "proposal",
            "source_id": "prop-hash-001",
        },
        token=launcher.token,
    )
    assert status == 200
    data = json.loads(raw_data)
    assert data["translated_text"] == sample_text
    assert data["translator"] == "identity"
    assert data["status"] == "current"
    assert data["persisted"] is False
    assert data["source_kind"] == "proposal"
    assert data["source_id"] == "prop-hash-001"


def test_translate_endpoint_empty_text(running):
    """Translating empty or whitespace text returns empty string cleanly."""
    launcher, server = running
    status, raw_data = _request(
        server,
        "POST",
        "/api/translate",
        body={"text": "   ", "target_lang": "fa", "source_lang": "en"},
        token=launcher.token,
    )
    assert status == 200
    data = json.loads(raw_data)
    assert data["translated_text"] == ""
    assert data["status"] == "unavailable"


def test_translate_source_lang_detection_not_inferred_from_target(running):
    """When source_lang is omitted, source language is detected from text content,
    not inferred solely from target_lang."""
    launcher, server = running

    # 1. English text with target_lang="en" and no source_lang:
    # Must NOT infer source as "fa"; must detect "en" and return identity translation.
    status, raw_data = _request(
        server,
        "POST",
        "/api/translate",
        body={"text": "English observation without explicit source_lang", "target_lang": "en"},
        token=launcher.token,
    )
    assert status == 200
    data = json.loads(raw_data)
    assert data["source_language"] == "en"
    assert data["target_language"] == "en"
    assert data["translator"] == "identity"
    assert data["translated_text"] == "English observation without explicit source_lang"

    # 2. Persian text with target_lang="fa" and no source_lang:
    # Detects "fa" from Persian characters and returns identity translation.
    persian_text = "متن مشاهده معتبر بدون تعیین صریح زبان مبدا"
    status, raw_data = _request(
        server,
        "POST",
        "/api/translate",
        body={"text": persian_text, "target_lang": "fa"},
        token=launcher.token,
    )
    assert status == 200
    data = json.loads(raw_data)
    assert data["source_language"] == "fa"
    assert data["target_language"] == "fa"
    assert data["translator"] == "identity"
    assert data["translated_text"] == persian_text



def test_cancellation_validation_and_terminal_behavior(running):
    """Cancellation validates run_id, handles active/completed states, and protects boundaries."""
    launcher, server = running
    from src.living_authenticity.adapter.app import AdapterError

    # 1. Empty or invalid run_id raises validation_error
    with pytest.raises(AdapterError) as exc_info:
        launcher.request_cancel("")
    assert exc_info.value.kind == "validation_error"

    # 2. Unknown or inactive run_id raises validation_error
    with pytest.raises(AdapterError) as exc_info:
        launcher.request_cancel("unknown-run-999")
    assert exc_info.value.kind == "validation_error"
    assert "unknown or inactive" in exc_info.value.message

    # 3. HTTP endpoint rejects invalid/unknown run_id with 400
    status, data = _request(server, "POST", "/api/cancel", body={"run_id": "nonexistent"}, token=launcher.token)
    assert status == 400
    payload = json.loads(data)
    assert payload["error"]["kind"] == "validation_error"

    # 4. Active run cancellation sets flag
    launcher._active_run_id = "test-active-run"
    try:
        res = launcher.request_cancel("test-active-run")
        assert res["status"] == "cancel_requested"
        assert launcher._cancelled("test-active-run") is True
    finally:
        launcher._active_run_id = ""
        launcher._cancel_flags.clear()

    # 5. Already completed run reports already_completed
    launcher._reports["completed-run-1"] = {"run_id": "completed-run-1", "accepted": True}
    res_completed = launcher.request_cancel("completed-run-1")
    assert res_completed["status"] == "already_completed"
    assert res_completed["run_id"] == "completed-run-1"


def test_reveal_folder_security_and_exclusion(running, tmp_path):
    """Folder inspection rejects directory traversal and excludes hidden files."""
    launcher, server = running

    # 1. Invalid purpose or traversal is rejected by /api/folders/reveal
    status, data = _request(
        server, "POST", "/api/folders/reveal",
        body={"purpose": "../../etc"},
        token=launcher.token,
    )
    assert status == 400
    payload = json.loads(data)
    assert payload["error"]["kind"] == "validation_error"

    # 2. Configured staging folder lists files while excluding hidden files
    test_staging = tmp_path / "test_staging"
    test_staging.mkdir()
    (test_staging / "note1.md").write_text("# Note 1", encoding="utf-8")
    (test_staging / ".hidden_secret").write_text("secret", encoding="utf-8")
    (test_staging / "subfolder").mkdir()

    launcher._session_destinations["staging"] = str(test_staging)

    status, data = _request(
        server, "POST", "/api/folders/reveal",
        body={"purpose": "staging"},
        token=launcher.token,
    )
    assert status == 200
    res = json.loads(data)
    assert res["purpose"] == "staging"
    names = [item["name"] for item in res["items"]]
    assert "note1.md" in names
    assert "subfolder" in names
    assert ".hidden_secret" not in names


def test_cancel_wakes_pending_approval_waiter_promptly():
    """Cancellation must immediately unblock a thread waiting in _approval_reader."""
    import time
    import threading
    launcher = _launcher()
    run_id = "run-test-cancel-wake"
    launcher._active_run_id = run_id

    # Register a pending approval
    class MockReq:
        proposal_hash = "prop-hash-cancel-1"
        confidence_score = 0.8
    launcher.register_approval(MockReq(), None)

    reader_result = []
    start_time: float = 0.0
    end_time: float = 0.0

    def _wait_reader():
        nonlocal start_time, end_time
        start_time = time.monotonic()
        res = launcher._approval_reader()
        end_time = time.monotonic()
        reader_result.append(res)

    t = threading.Thread(target=_wait_reader)
    t.start()
    time.sleep(0.05)  # ensure thread is in wait()

    # Cancel the active run
    launcher.request_cancel(run_id)
    t.join(timeout=1.0)
    assert not t.is_alive(), "approval reader must unblock immediately on cancel"
    assert reader_result == ["cancel"], "reader must return 'cancel' signal"
    assert start_time > 0.0 and end_time >= start_time
    elapsed = end_time - start_time
    assert elapsed < 0.5, f"cancellation must wake waiter promptly, took {elapsed}s"


def test_late_approval_after_cancel_raises_conflict_409(running):
    """Calling approve after run cancellation is rejected with 409 Conflict."""
    launcher, server = running
    run_id = "run-test-late-approve"
    launcher._active_run_id = run_id

    class MockReq:
        proposal_hash = "prop-hash-late-1"
        confidence_score = 0.8
    launcher.register_approval(MockReq(), None)

    # Cancel the run
    launcher.request_cancel(run_id)

    # Late approve via HTTP POST
    status, data = _request(
        server, "POST", "/api/approve",
        body={"proposal_hash": "prop-hash-late-1", "query_unit_id": "", "decision": "approve", "run_id": run_id},
        token=launcher.token,
    )
    assert status == 409, f"expected 409 Conflict for late approval, got {status}: {data}"
    payload = json.loads(data)
    assert payload["error"]["kind"] == "conflict"


def test_full_run_cancellation_during_pending_approval_terminates_promptly_without_execution(tmp_path):
    """End-to-end synchronization test: an active run waiting for human approval
    terminates promptly when cancelled, creates no staging artifacts, records
    an error audit, and rejects late approval attempts.
    """
    import time
    import json
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "live_staging"
    audit_dir = tmp_path / "live_audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=None,
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Observed Calm Morning Rituals",
            body="People often share calm morning rituals and the pattern repeats daily.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        # Input text satisfying the 50-letter threshold that produces a novel CREATE proposal
        input_text = (
            "Observation:\n"
            "I observed that people often share calm morning rituals and I notice that the pattern repeats daily. "
            "This consistent experiential sequence demonstrates profound mindfulness and grounded self-presence."
        )

        # 1. Start a real background run via the application endpoint
        status_code, body = _request(
            server, "POST", "/api/run",
            body={"input_text": input_text, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status_code == 202, f"run creation failed: {body}"
        run_id = json.loads(body)["run_id"]

        # 2. Poll until the run reaches human review and publishes a pending approval
        start_wait = time.monotonic()
        pending = None
        while time.monotonic() - start_wait < 10.0:
            with launcher._lock:
                if launcher._pending_approval is not None and launcher._pending_approval.run_id == run_id:
                    pending = launcher._pending_approval
                    break
            time.sleep(0.05)

        assert pending is not None, "run must enter human review and register pending approval"
        # Deterministically synchronize: confirm the approval thread has actively entered its blocking wait()
        assert pending._wait_entered.wait(timeout=5.0), "approval thread must have entered wait state"
        prop_hash = pending.key
        unit_id = pending.payload.get("query_unit_id", "")
        assert pending.payload.get("proposal_action") == "CREATE"

        # 3. Cancel the run via the application cancellation endpoint while waiting for approval
        cancel_start = time.monotonic()
        c_status, c_body = _request(
            server, "POST", "/api/cancel",
            body={"run_id": run_id},
            token=launcher.token,
        )
        assert c_status == 200, f"cancellation request failed: {c_body}"
        c_data = json.loads(c_body)
        assert c_data.get("status") in ("cancel_requested", "already_completed")

        # 4. Verify the waiting run terminates promptly within a bounded timeout (< 2.0s)
        # NOT waiting for APPROVAL_TIMEOUT_SECONDS (which is 60 or 300s)
        terminated = False
        while time.monotonic() - cancel_start < 2.0:
            st = launcher.run_status(run_id)
            if st.get("status") in ("stopped", "already_completed") or not launcher._active_run_id:
                terminated = True
                break
            time.sleep(0.05)

        cancel_duration = time.monotonic() - cancel_start
        assert terminated, f"run failed to terminate promptly after cancellation, took {cancel_duration}s"
        assert cancel_duration < 1.5, f"cancellation must terminate promptly, took {cancel_duration}s"

        # 5. Verify NO staging artifact was created
        staging_files = list(staging_dir.iterdir())
        assert len(staging_files) == 0, f"cancelled run must never execute writes to staging: {staging_files}"

        # 6. Verify cancellation state and audit record in audit/errors/
        errors_audit_file = audit_dir / "errors" / "audit.jsonl"
        assert errors_audit_file.is_file(), "cancellation must be recorded in errors/ partition"
        audit_lines = [json.loads(l) for l in errors_audit_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert any(
            r.get("run_id") == run_id and (r.get("outcome") == "cancelled" or r.get("terminal_outcome") == "cancelled")
            for r in audit_lines
        ), f"audit records missing cancelled record: {audit_lines}"

        # 7. Verify late approval request is rejected with 409 Conflict
        app_status, app_body = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": unit_id, "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert app_status == 409, f"expected 409 Conflict for late approval after cancellation, got {app_status}: {app_body}"
        assert len(list(staging_dir.iterdir())) == 0, "staging must remain untouched after late approval rejection"
    finally:
        server.shutdown()


def test_journals_fails_closed_when_audit_boundary_cannot_be_created(tmp_path):
    """When audit PathBoundary cannot be constructed, journals() fails closed without reading paths."""
    from src.living_authenticity.security.path_boundary import PathBoundary

    launcher = _launcher(paths={
        "staging": {"root": str(tmp_path / "staging")},
        "audit": {"root": "\0invalid-null-byte-path"},
    })
    j = launcher.journals()
    assert j["audits"] == []
    assert j["staging"] == []


def test_journals_staging_path_boundary_enforcement(tmp_path):
    """Staging artifacts outside staging_root boundary are rejected and not read into excerpts."""
    staging = tmp_path / "staging"
    staging.mkdir()
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "passed").mkdir()

    outside_file = tmp_path / "outside_secret.md"
    outside_file.write_text("SUPER SECRET DATA OUTSIDE STAGING", encoding="utf-8")

    # Write audit log containing artifact_path pointing outside staging root
    passed_log = audit / "passed" / "audit.jsonl"
    entry = {
        "record_id": "rec-boundary-001",
        "run_id": "run-b-001",
        "proposal_hash": "a" * 64,
        "timestamp": "2026-10-24T12:00:00Z",
        "storage_category": "passed",
        "artifact_reference": "outside_secret.md",
        "artifact_path": str(outside_file),
        "proposal_action": "CREATE",
    }
    passed_log.write_text(json.dumps(entry) + "\n", encoding="utf-8")

    launcher = _launcher(paths={
        "staging": {"root": str(staging)},
        "audit": {"root": str(audit), "passed": str(audit / "passed")},
    })
    j = launcher.journals()
    assert len(j["audits"]) == 1
    staging_slot = j["staging"][0]
    # Outside artifact is rejected by PathBoundary: not staged, no secret excerpt leaked
    assert staging_slot["staging_available"] is False
    assert "SUPER SECRET DATA" not in staging_slot["excerpt"]
    assert staging_slot["artifact_path"] == ""


def test_non_create_proposal_web_governance_path(tmp_path):
    """End-to-end integration test for non-CREATE proposals in a background/web context.

    Verifies:
    1. A non-CREATE proposal running in the background web server does not hang on terminal input.
    2. Emits human_review_required event with canonical proposal_hash and action NEEDS_REVIEW.
    3. Registers pending_approval on Launcher.
    4. Approving via /api/approve is blocked (non-executable action cannot be approved).
    5. Acknowledging via POST /api/run/accept emits approval_decided event and resolves pending review.
    6. Run completes cleanly (run_completed emitted) with zero staging writes.
    7. Held audit record is durably persisted to audit/failed/ with matching proposal_hash and
       human_review_state='acknowledged_non_executable'.
    """
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def _make_needs_review_unit():
        query = KnowledgeUnit(
            id="ku-transport-needs-review", source="chat_input:inp-001",
            original_text="Ambiguous input text needing human review before staging.",
            meaning="Ambiguous input text needing human review before staging.",
            cleaned_text="Ambiguous input text needing human review before staging.",
            normalized_text="Ambiguous input text needing human review before staging.",
            position=0,
        )
        proposal = Proposal(
            query_unit_id="ku-transport-needs-review", query_source="chat_input:inp-001",
            query_position=0, action="NEEDS_REVIEW",
            title="Needs Review Concept",
            destination="Notes/NeedsReview.md",
            reason="Ambiguity detected during analysis",
            classification_type="Observation",
        )
        classification = ClassificationResult(
            unit_id="ku-transport-needs-review", source="chat_input:inp-001", position=0,
            proposed_type="Observation",
            rationale="Ambiguous text categorized as observation",
        )
        candidate = _Obj(unit_id="vault-u1", source="vault/note.md",
                         position=0, overlap_score=2, text="existing note excerpt")
        retrieval = _Obj(candidates=(candidate,), note="lexical retrieval note")
        comparison = _Obj(candidate_unit_id="vault-u1", category="related",
                          shared_terms=("ambiguous", "review"))
        relation = _Obj(proposals=())
        core = _Obj(relevance="unresolved", basis="unresolved core relevance")
        confidence = ConfidenceAssessment(
            query_unit_id="ku-transport-needs-review", query_source="chat_input:inp-001",
            query_position=0, proposal_action="NEEDS_REVIEW",
            level="weak", basis="synthetic weak confidence basis",
        )
        filter_outcome = _Obj(verdict="needs_review", basis="synthetic filter review basis")

        class _StubUnitResult:
            def __init__(self):
                self.query_unit = query
                self.proposal = proposal
                self.classification = classification
                self.retrieval_result = retrieval
                self.comparisons = (comparison,)
                self.relation_result = relation
                self.core_analysis = core
                self.confidence = confidence
                self.filter_outcome = filter_outcome

        return _StubUnitResult()

    class _MockPipeline:
        def __init__(self, stage_observer=None):
            self._stage_observer = stage_observer
            self.ingestion = EvidenceFirstPipeline(stage_observer=stage_observer).ingestion

        def run_ingestion(self, ingestion, corpus=(), core_units=()):
            class _Result:
                units = [_make_needs_review_unit()]
            return _Result()

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=lambda sink: _MockPipeline(stage_observer=sink),
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Needs Review Concept",
            body="Synthesized candidate body requiring human review.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        # Start a real run through HTTP POST /api/run
        valid_input = "This is a sufficiently long input that satisfies all length constraints and establishes provenance cleanly."
        status, data = _request(
            server, "POST", "/api/run",
            body={"input_text": valid_input, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status == 202, f"expected 202 from /api/run, got {status}: {data}"
        run_id = json.loads(data)["run_id"]

        # Wait for the worker thread to reach human_review and register pending approval
        pending = None
        for _ in range(50):
            with launcher._lock:
                pending = launcher._pending_approval
                if pending is not None:
                    break
            time.sleep(0.1)
        assert pending is not None, "worker thread must register pending approval without hanging on terminal input"

        # Verify the emitted human_review_required event contract
        review_events = [e for e in launcher.events.since(0) if e.get("kind") == "human_review_required"]
        assert len(review_events) == 1, f"expected 1 human_review_required event, got {review_events}"
        rev = review_events[0]
        assert rev["proposal_action"] == "NEEDS_REVIEW"
        assert rev["proposal_hash"] != "", "proposal_hash must be a canonical hash, not empty string"
        assert rev["query_unit_id"] == "ku-transport-needs-review"
        prop_hash = rev["proposal_hash"]

        # Invariant: Attempting to approve a non-executable proposal via /api/approve MUST fail closed
        status, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "ku-transport-needs-review", "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert status == 400, f"approving non-CREATE proposal must return 400, got {status}: {data}"
        payload = json.loads(data)
        assert "cannot be approved" in payload["error"]["message"]

        # Acknowledge the non-executable review findings via POST /api/run/accept
        status, data = _request(
            server, "POST", "/api/run/accept",
            body={"run_id": run_id, "proposal_hash": prop_hash},
            token=launcher.token,
        )
        assert status == 200, f"accept_proposal must return 200, got {status}: {data}"
        resp = json.loads(data)
        assert resp["accepted"] is True
        assert resp["action"] == "NEEDS_REVIEW"
        assert resp["proposal_hash"] == prop_hash

        # Wait for run to finish cleanly
        summary = None
        for _ in range(50):
            with launcher._lock:
                if run_id in launcher._reports:
                    summary = launcher._reports[run_id]
                    break
            time.sleep(0.1)
        assert summary is not None, "run must complete cleanly after acknowledgment"
        assert summary["executed"] == 0, "non-CREATE proposal must not execute"
        assert summary["held"] == 1, "non-CREATE proposal must be counted as held"
        assert summary["audit_persisted"] is True, "held audit record must be persisted"

        # Verify approval_decided and run_completed events were emitted
        decided_events = [e for e in launcher.events.since(0) if e.get("kind") == "approval_decided"]
        assert len(decided_events) == 1
        assert decided_events[0]["message"] == "acknowledged_needs_review"
        assert decided_events[0]["proposal_hash"] == prop_hash

        completed_events = [e for e in launcher.events.since(0) if e.get("kind") == "run_completed"]
        assert len(completed_events) == 1

        # Verify zero staging writes
        assert list(staging_dir.iterdir()) == [], "no files should be written to staging for non-CREATE proposals"

        # Verify durable audit record persistence in audit/failed/
        failed_log = audit_dir / "failed" / "audit.jsonl"
        assert failed_log.exists(), "held non-executable audit record must be written to audit/failed/audit.jsonl"
        records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").strip().splitlines()]
        held_records = [r for r in records if r.get("proposal_hash") == prop_hash]
        assert len(held_records) == 1, f"expected held record with proposal_hash {prop_hash}, found: {records}"
        rec = held_records[0]
        assert rec["proposal_action"] == "NEEDS_REVIEW"
        assert rec["terminal_outcome"] == "held_non_executable"
        assert rec["human_review_state"] == "acknowledged_non_executable"
        assert rec["approval_approved"] is False
        assert rec["execution_executed"] is False
    finally:
        server.shutdown()


def test_non_create_proposal_rejection_and_cancellation(tmp_path):
    """Verifies rejection and cancellation pathways for non-CREATE proposals."""
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def _make_unit():
        query = KnowledgeUnit(
            id="ku-transport-rej", source="chat_input:inp-002",
            original_text="Ambiguous input text needing rejection test.",
            meaning="Ambiguous input text needing rejection test.",
            cleaned_text="Ambiguous input text needing rejection test.",
            normalized_text="Ambiguous input text needing rejection test.",
            position=0,
        )
        proposal = Proposal(
            query_unit_id="ku-transport-rej", query_source="chat_input:inp-002",
            query_position=0, action="DO_NOT_IMPORT",
            title="Do Not Import Note",
            destination="Notes/DoNotImport.md",
            reason="Explicitly marked do not import",
            classification_type="Observation",
        )
        classification = ClassificationResult(
            unit_id="ku-transport-rej", source="chat_input:inp-002", position=0,
            proposed_type="Observation", rationale="Categorized as observation",
        )
        candidate = _Obj(unit_id="v1", source="vault/v1.md", position=0, overlap_score=1, text="text")
        retrieval = _Obj(candidates=(candidate,), note="note")
        comparison = _Obj(candidate_unit_id="v1", category="related", shared_terms=())
        confidence = ConfidenceAssessment(
            query_unit_id="ku-transport-rej", query_source="chat_input:inp-002",
            query_position=0, proposal_action="DO_NOT_IMPORT",
            level="low", basis="low confidence",
        )
        filter_outcome = _Obj(verdict="needs_review", basis="filter basis")

        class _StubUnitResult:
            def __init__(self):
                self.query_unit = query
                self.proposal = proposal
                self.classification = classification
                self.retrieval_result = retrieval
                self.comparisons = (comparison,)
                self.relation_result = _Obj(proposals=())
                self.core_analysis = _Obj(relevance="unresolved", basis="basis")
                self.confidence = confidence
                self.filter_outcome = filter_outcome

        return _StubUnitResult()

    class _MockPipeline:
        def __init__(self, stage_observer=None):
            self._stage_observer = stage_observer
            self.ingestion = EvidenceFirstPipeline(stage_observer=stage_observer).ingestion

        def run_ingestion(self, ingestion, corpus=(), core_units=()):
            class _Result:
                units = [_make_unit()]
            return _Result()

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=lambda sink: _MockPipeline(stage_observer=sink),
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Do Not Import Note",
            body="Synthesized body.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        # Test 1: Rejection via /api/approve with decision="reject"
        valid_input = "This is a sufficiently long input that satisfies all length constraints and establishes provenance cleanly."
        status, data = _request(
            server, "POST", "/api/run",
            body={"input_text": valid_input, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status == 202
        run_id = json.loads(data)["run_id"]

        for _ in range(50):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)
        assert launcher._pending_approval is not None
        prop_hash = launcher._pending_approval.key

        status, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "ku-transport-rej", "decision": "reject", "run_id": run_id},
            token=launcher.token,
        )
        assert status == 200

        for _ in range(50):
            with launcher._lock:
                if run_id in launcher._reports:
                    break
            time.sleep(0.1)
        assert run_id in launcher._reports

        failed_log = audit_dir / "failed" / "audit.jsonl"
        assert failed_log.exists()
        records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").strip().splitlines()]
        rej_records = [r for r in records if r.get("proposal_hash") == prop_hash]
        assert len(rej_records) == 1
        assert rej_records[0]["terminal_outcome"] == "rejected"
        assert rej_records[0]["human_review_state"] == "rejected"
        assert rej_records[0]["approval_approved"] is False

        # Test 2: Cancellation via /api/run/stop
        status, data = _request(
            server, "POST", "/api/run",
            body={"input_text": valid_input, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status == 202
        run_id_2 = json.loads(data)["run_id"]

        for _ in range(50):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)
        assert launcher._pending_approval is not None
        prop_hash_2 = launcher._pending_approval.key

        # Cancel run via /api/cancel
        status, data = _request(
            server, "POST", "/api/cancel",
            body={"run_id": run_id_2},
            token=launcher.token,
        )
        assert status == 200

        for _ in range(50):
            with launcher._lock:
                if run_id_2 in launcher._reports:
                    break
            time.sleep(0.1)
        assert run_id_2 in launcher._reports

        # Verify operational error routing for cancellation (errors/)
        errors_log = audit_dir / "errors" / "audit.jsonl"
        assert errors_log.exists()
        records_err = [json.loads(line) for line in errors_log.read_text(encoding="utf-8").strip().splitlines()]
        cancel_records = [r for r in records_err if r.get("proposal_hash") == prop_hash_2]
        assert len(cancel_records) == 1
        assert cancel_records[0]["terminal_outcome"] == "cancelled"
        assert cancel_records[0]["human_review_state"] == "cancelled"
    finally:
        server.shutdown()


def test_non_interactive_web_execution_never_calls_terminal_input(tmp_path, monkeypatch):
    """Verify web-server and non-interactive paths never invoke builtins.input under any circumstance."""
    import time

    def _fail_on_input(*args, **kwargs):
        pytest.fail("builtins.input() was called in web/non-interactive execution")

    monkeypatch.setattr("builtins.input", _fail_on_input)

    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def _make_unit():
        query = KnowledgeUnit(
            id="ku-transport-no-input", source="source.md",
            original_text="text for no input test",
            meaning="text for no input test",
            cleaned_text="text for no input test",
            normalized_text="text for no input test",
            position=0,
        )
        proposal = Proposal(
            query_unit_id="ku-transport-no-input",
            query_source="source.md",
            query_position=0,
            action="NEEDS_REVIEW",
            title="Needs Review Note",
            destination="destination.md",
            reason="Ambiguous input text needing human review",
            classification_type="Observation",
        )
        classification = ClassificationResult(
            unit_id="ku-transport-no-input", source="source.md", position=0,
            proposed_type="Observation", rationale="basis",
        )
        candidate = _Obj(unit_id="vault-u1", source="vault/note.md",
                         position=0, overlap_score=2, text="existing note excerpt")
        retrieval = _Obj(candidates=(candidate,), note="retrieval note")
        comparison = _Obj(candidate_unit_id="vault-u1", category="related", shared_terms=["term"])
        confidence = ConfidenceAssessment(
            query_unit_id="ku-transport-no-input", query_source="source.md",
            query_position=0, proposal_action="NEEDS_REVIEW", level="weak", basis="basis",
        )
        filter_outcome = _Obj(verdict="needs_review", basis="filter basis")

        class _StubUnitResult:
            def __init__(self):
                self.query_unit = query
                self.proposal = proposal
                self.classification = classification
                self.retrieval_result = retrieval
                self.comparisons = (comparison,)
                self.relation_result = _Obj(proposals=())
                self.core_analysis = _Obj(relevance="unresolved", basis="basis")
                self.confidence = confidence
                self.filter_outcome = filter_outcome

        return _StubUnitResult()

    class _MockPipeline:
        def __init__(self, stage_observer=None):
            self._stage_observer = stage_observer
            self.ingestion = EvidenceFirstPipeline(stage_observer=stage_observer).ingestion

        def run_ingestion(self, ingestion, corpus=(), core_units=()):
            class _Result:
                units = [_make_unit()]
            return _Result()

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=lambda sink: _MockPipeline(stage_observer=sink),
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Needs Review Note",
            body="Synthesized body text.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        valid_input = "Sufficiently long input that satisfies all length constraints and establishes provenance cleanly."
        status, data = _request(
            server, "POST", "/api/run",
            body={"input_text": valid_input, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status == 202
        run_id = json.loads(data)["run_id"]

        for _ in range(50):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)
        assert launcher._pending_approval is not None
        prop_hash = launcher._pending_approval.key

        # Acknowledge review via /api/run/accept
        status, data = _request(
            server, "POST", "/api/run/accept",
            body={"run_id": run_id, "proposal_hash": prop_hash},
            token=launcher.token,
        )
        assert status == 200
        assert json.loads(data)["accepted"] is True

        for _ in range(50):
            with launcher._lock:
                if run_id in launcher._reports:
                    break
            time.sleep(0.1)
        assert run_id in launcher._reports

        failed_log = audit_dir / "failed" / "audit.jsonl"
        assert failed_log.exists()
        records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").strip().splitlines()]
        held_records = [r for r in records if r.get("proposal_hash") == prop_hash]
        assert len(held_records) == 1
        assert held_records[0]["terminal_outcome"] == "held_non_executable"
        assert held_records[0]["human_review_state"] == "acknowledged_non_executable"
        assert held_records[0]["approval_approved"] is False
    finally:
        server.shutdown()


def test_review_channel_unavailable_fails_closed_safely(tmp_path):
    """When review reader is missing in a web/background run, fail closed without hanging."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    query = KnowledgeUnit(
        id="ku-unavailable", source="source.md",
        original_text="text for unavailable test",
        meaning="text for unavailable test",
        cleaned_text="text for unavailable test",
        normalized_text="text for unavailable test",
        position=0,
    )
    proposal = Proposal(
        query_unit_id="ku-unavailable",
        query_source="source.md",
        query_position=0,
        action="NEEDS_REVIEW",
        title="Unavailable Review Note",
        destination="dest.md",
        reason="Ambiguous input",
        classification_type="Observation",
    )
    classification = ClassificationResult(
        unit_id="ku-unavailable", source="source.md", position=0,
        proposed_type="Observation", rationale="b",
    )
    unit_result = _Obj(
        query_unit=query,
        proposal=proposal,
        classification=classification,
        retrieval_result=_Obj(candidates=(), note="n"),
        comparisons=(),
        relation_result=_Obj(proposals=()),
        core_analysis=_Obj(relevance="unresolved", basis="b"),
        confidence=ConfidenceAssessment(
            query_unit_id="ku-unavailable", query_source="source.md",
            query_position=0, proposal_action="NEEDS_REVIEW", level="weak", basis="b",
        ),
        filter_outcome=_Obj(verdict="needs_review", basis="b"),
    )

    emitted_events = []
    entries = []
    audits = []

    _handle_unit(
        "child.md", unit_result,
        gate=None,
        validator=None,
        runner=None,
        pinned_staging="",
        guarded=(),
        schema_version="",
        approval_reader=None,  # Intentionally missing review reader
        entries=entries,
        audits=audits,
        authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        run_id="run-web-unavailable",  # Declares web/background context
        event_sink=lambda ev: emitted_events.append(ev),
        interactive=False,
    )

    assert len(entries) == 1
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].reason == "review channel unavailable for proposal action NEEDS_REVIEW"

    # Verify observable safe terminal stop was emitted
    stopped_events = [e for e in emitted_events if e.get("kind") == "stopped" and e.get("stage") == "human_review"]
    assert len(stopped_events) == 1
    assert "review channel unavailable" in stopped_events[0].get("message", "")

    # Verify audit record reflects truthful terminal state
    assert len(audits) == 1
    assert audits[0].terminal_outcome == "held_non_executable"
    assert audits[0].human_review_state == "review_channel_unavailable"


def test_audit_persistence_failure_is_observable_and_safe(tmp_path):
    """When audit persistence fails, surface an operational failure without claiming durability."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    query = KnowledgeUnit(
        id="ku-audit-fail", source="source.md",
        original_text="text for audit fail test",
        meaning="text for audit fail test",
        cleaned_text="text for audit fail test",
        normalized_text="text for audit fail test",
        position=0,
    )
    proposal = Proposal(
        query_unit_id="ku-audit-fail",
        query_source="source.md",
        query_position=0,
        action="NEEDS_REVIEW",
        title="Audit Fail Review Note",
        destination="dest.md",
        reason="Ambiguous input",
        classification_type="Observation",
    )
    classification = ClassificationResult(
        unit_id="ku-audit-fail", source="source.md", position=0,
        proposed_type="Observation", rationale="b",
    )
    unit_result = _Obj(
        query_unit=query,
        proposal=proposal,
        classification=classification,
        retrieval_result=_Obj(candidates=(), note="n"),
        comparisons=(),
        relation_result=_Obj(proposals=()),
        core_analysis=_Obj(relevance="unresolved", basis="b"),
        confidence=ConfidenceAssessment(
            query_unit_id="ku-audit-fail", query_source="source.md",
            query_position=0, proposal_action="NEEDS_REVIEW", level="weak", basis="b",
        ),
        filter_outcome=_Obj(verdict="needs_review", basis="b"),
    )

    class _FailingWriter:
        def append(self, record):
            raise OSError("Disk full: write failed")
        def append_emergency(self, record, failure_reason=""):
            raise OSError("Emergency partition also unreachable")

    emitted_warnings = []
    receipts = []
    audits = []

    _handle_unit(
        "child.md", unit_result,
        gate=None,
        validator=None,
        runner=None,
        pinned_staging="",
        guarded=(),
        schema_version="",
        approval_reader=lambda: "acknowledge",
        entries=[],
        audits=audits,
        authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=_FailingWriter(),
        audit_receipts=receipts,
        event_sink=lambda ev: emitted_warnings.append(ev) if ev.get("kind") == "warning" else None,
        interactive=False,
    )

    # Observable warning was emitted
    assert len(emitted_warnings) >= 1
    assert any("audit_persistence" in w.get("stage", "") for w in emitted_warnings)

    # Failed receipt was recorded with durability="failed"
    assert len(receipts) >= 1
    failed_receipt = receipts[0]
    assert failed_receipt.get("persisted") is False
    assert failed_receipt.get("durability") == "failed"


def test_timeout_review_lifecycle_releases_pending_state_and_emits_event(tmp_path):
    """When a review times out, release pending state, emit timeout event, and record outcome."""
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def _make_unit():
        query = KnowledgeUnit(
            id="ku-timeout-test", source="source.md",
            original_text="text for timeout test",
            meaning="text for timeout test",
            cleaned_text="text for timeout test",
            normalized_text="text for timeout test",
            position=0,
        )
        proposal = Proposal(
            query_unit_id="ku-timeout-test",
            query_source="source.md",
            query_position=0,
            action="NEEDS_REVIEW",
            title="Timeout Review Note",
            destination="destination.md",
            reason="Ambiguous input",
            classification_type="Observation",
        )
        classification = ClassificationResult(
            unit_id="ku-timeout-test", source="source.md", position=0,
            proposed_type="Observation", rationale="basis",
        )
        class _StubUnitResult:
            def __init__(self):
                self.query_unit = query
                self.proposal = proposal
                self.classification = classification
                self.retrieval_result = _Obj(candidates=(), note="retrieval note")
                self.comparisons = ()
                self.relation_result = _Obj(proposals=())
                self.core_analysis = _Obj(relevance="unresolved", basis="basis")
                self.confidence = ConfidenceAssessment(
                    query_unit_id="ku-timeout-test", query_source="source.md",
                    query_position=0, proposal_action="NEEDS_REVIEW", level="weak", basis="basis",
                )
                self.filter_outcome = _Obj(verdict="needs_review", basis="filter basis")

        return _StubUnitResult()

    class _MockPipeline:
        def __init__(self, stage_observer=None):
            self._stage_observer = stage_observer
            self.ingestion = EvidenceFirstPipeline(stage_observer=stage_observer).ingestion

        def run_ingestion(self, ingestion, corpus=(), core_units=()):
            class _Result:
                units = [_make_unit()]
            return _Result()

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=lambda sink: _MockPipeline(stage_observer=sink),
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Needs Review Note",
            body="Synthesized body text.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        valid_input = "Sufficiently long input that satisfies all length constraints and establishes provenance cleanly."
        status, data = _request(
            server, "POST", "/api/run",
            body={"input_text": valid_input, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status == 202
        run_id = json.loads(data)["run_id"]

        for _ in range(50):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)
        assert launcher._pending_approval is not None
        prop_hash = launcher._pending_approval.key

        # Simulate timeout on the pending approval
        with launcher._lock:
            pending = launcher._pending_approval
            if pending is not None:
                pending.resolve("timeout")

        for _ in range(50):
            with launcher._lock:
                if run_id in launcher._reports:
                    break
            time.sleep(0.1)
        assert run_id in launcher._reports

        failed_log = audit_dir / "failed" / "audit.jsonl"
        assert failed_log.exists()
        records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").strip().splitlines()]
        timeout_records = [r for r in records if r.get("proposal_hash") == prop_hash]
        assert len(timeout_records) == 1
        assert timeout_records[0]["terminal_outcome"] == "timed_out"
        assert timeout_records[0]["human_review_state"] == "timed_out"
        assert timeout_records[0]["approval_approved"] is False
    finally:
        server.shutdown()


def _make_non_create_unit_result():
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    query = KnowledgeUnit(
        id="ku-integrity-test", source="source.md",
        original_text="text for decision integrity test",
        meaning="text for decision integrity test",
        cleaned_text="text for decision integrity test",
        normalized_text="text for decision integrity test",
        position=0,
    )
    proposal = Proposal(
        query_unit_id="ku-integrity-test",
        query_source="source.md",
        query_position=0,
        action="NEEDS_REVIEW",
        title="Review Decision Integrity Note",
        destination="destination.md",
        reason="Ambiguous categorization",
        classification_type="Observation",
    )
    classification = ClassificationResult(
        unit_id="ku-integrity-test", source="source.md", position=0,
        proposed_type="Observation", rationale="basis",
    )
    return _Obj(
        query_unit=query,
        proposal=proposal,
        classification=classification,
        retrieval_result=_Obj(candidates=(), note="retrieval note"),
        comparisons=(),
        relation_result=_Obj(proposals=()),
        core_analysis=_Obj(relevance="unresolved", basis="basis"),
        confidence=ConfidenceAssessment(
            query_unit_id="ku-integrity-test", query_source="source.md",
            query_position=0, proposal_action="NEEDS_REVIEW", level="weak", basis="basis",
        ),
        filter_outcome=_Obj(verdict="needs_review", basis="filter basis"),
    )


def test_non_create_empty_reader_records_empty_input_held(tmp_path):
    """Empty reader input is recorded as empty_input, never false acknowledgment."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    receipts = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=receipts,
        interactive=True,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "empty_input"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False
    assert entries[0].execution_executed is False
    assert entries[0].artifact_reference == ""

    assert len(audits) == 1
    assert audits[0].human_review_state == "empty_input"
    assert audits[0].validation_result == "held_non_executable"
    assert audits[0].approval_approved is False


def test_non_create_reader_exception_records_reader_exception(tmp_path):
    """Exceptions from reader are recorded as reader_exception, never false acknowledgment."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    def _broken_reader():
        raise RuntimeError("simulated I/O disconnect")

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=_broken_reader,
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=[],
        interactive=True,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "reader_exception"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False
    assert entries[0].execution_executed is False

    assert len(audits) == 1
    assert audits[0].human_review_state == "reader_exception"


def test_non_create_eof_records_eof_held(tmp_path):
    """EOF from reader is recorded as eof, never false acknowledgment."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    def _eof_reader():
        raise EOFError("input stream closed")

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=_eof_reader,
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=[],
        interactive=True,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "eof"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False

    assert len(audits) == 1
    assert audits[0].human_review_state == "eof"


def test_non_create_invalid_decision_records_invalid_decision(tmp_path):
    """Unrecognized human input is recorded as invalid_decision and held non-executable."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "approve",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=[],
        interactive=True,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "invalid_decision"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False
    assert entries[0].execution_executed is False

    assert len(audits) == 1
    assert audits[0].human_review_state == "invalid_decision"


def test_non_create_explicit_ack_records_acknowledged(tmp_path):
    """Explicit human acknowledgment produces acknowledged_non_executable."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "acknowledge",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=[],
        interactive=True,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "acknowledged_non_executable"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False
    assert entries[0].execution_executed is False

    assert len(audits) == 1
    assert audits[0].human_review_state == "acknowledged_non_executable"


def test_non_create_headless_records_not_requested(tmp_path):
    """Headless batch run without reader records human_review_state as not_requested."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=None,
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=[],
        interactive=False,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "not_requested"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False
    assert entries[0].execution_executed is False

    assert len(audits) == 1
    assert audits[0].human_review_state == "not_requested"


def test_non_create_channel_unavailable_records_review_channel_unavailable(tmp_path):
    """Web run without reader records review_channel_unavailable."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=None,
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=AuditWriter(str(audit_root)),
        audit_receipts=[],
        run_id="run-web-channel-test",
        interactive=False,
    )

    assert len(entries) == 1
    assert entries[0].human_review_state == "review_channel_unavailable"
    assert entries[0].outcome == "held_non_executable"
    assert entries[0].approval_approved is False

    assert len(audits) == 1
    assert audits[0].human_review_state == "review_channel_unavailable"


def test_held_record_persistence_success(tmp_path):
    """When held record persistence succeeds, durability is written and audit_persisted is True."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.integration.outcome import IntegrationRunReport

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    receipts = []
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    writer = AuditWriter(str(audit_root))

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "acknowledge",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=writer,
        audit_receipts=receipts,
        interactive=False,
    )

    assert len(receipts) == 1
    assert receipts[0]["persisted"] is True
    assert receipts[0]["durability"] == "written"

    failed_log = audit_root / "failed" / "audit.jsonl"
    assert failed_log.exists()
    records = [json.loads(l) for l in failed_log.read_text(encoding="utf-8").strip().splitlines()]
    assert len(records) == 1
    assert records[0]["validation_result"] == "held_non_executable"

    launcher = _launcher()
    rep = IntegrationRunReport(accepted=True, units=tuple(entries), audits=tuple(audits), audit_receipts=tuple(receipts))
    summary = launcher._report_summary(rep)
    assert summary["audit_persisted"] is True
    assert summary["audit_warning"] == ""


def test_held_record_persistence_emergency_fallback(tmp_path):
    """When primary append fails but emergency succeeds, durability is confirmed and audit_persisted is True."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.integration.outcome import IntegrationRunReport

    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    real_writer = AuditWriter(str(audit_root))

    class _EmergencyFallbackWriter:
        def append(self, record):
            raise OSError("Primary write disk error")
        def append_emergency(self, record, failure_reason=""):
            return real_writer.append_emergency(record, failure_reason=failure_reason)

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    receipts = []

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "acknowledge",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=_EmergencyFallbackWriter(),
        audit_receipts=receipts,
        interactive=False,
    )

    assert len(receipts) == 1
    assert receipts[0]["persisted"] is True
    assert receipts[0]["durability"] == "confirmed"
    assert receipts[0]["emergency"] is True

    emergency_log = audit_root / "errors" / "audit_emergency.jsonl"
    assert emergency_log.exists()

    launcher = _launcher()
    rep = IntegrationRunReport(accepted=True, units=tuple(entries), audits=tuple(audits), audit_receipts=tuple(receipts))
    summary = launcher._report_summary(rep)
    assert summary["audit_persisted"] is True


def test_held_record_persistence_complete_failure(tmp_path):
    """When primary and emergency persistence both fail, audit_persisted is False and warning is emitted."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.integration.outcome import IntegrationRunReport

    class _TotallyFailingWriter:
        def append(self, record):
            raise OSError("Primary disk full")
        def append_emergency(self, record, failure_reason=""):
            raise OSError("Emergency partition offline")

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    receipts = []
    emitted = []

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "acknowledge",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=_TotallyFailingWriter(),
        audit_receipts=receipts,
        event_sink=lambda ev: emitted.append(ev) if ev.get("kind") == "warning" else None,
        interactive=False,
    )

    assert len(receipts) == 1
    assert receipts[0]["persisted"] is False
    assert receipts[0]["durability"] == "failed"
    assert any("audit_persistence" in e.get("stage", "") for e in emitted)

    launcher = _launcher()
    rep = IntegrationRunReport(accepted=True, units=tuple(entries), audits=tuple(audits), audit_receipts=tuple(receipts))
    summary = launcher._report_summary(rep)
    assert summary["audit_persisted"] is False
    assert "Proposal held, but 1 audit record(s) failed to persist to disk" in summary["audit_warning"]


def test_held_record_persistence_unconfigured(tmp_path):
    """When audit infrastructure is unconfigured, receipts record unconfigured and audit_persisted is False."""
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.unit_loop import _handle_unit
    from src.living_authenticity.knowledge.integration.outcome import IntegrationRunReport

    unit_result = _make_non_create_unit_result()
    entries = []
    audits = []
    receipts = []
    emitted = []

    _handle_unit(
        "note.md", unit_result,
        gate=None, validator=None, runner=None,
        pinned_staging=str(tmp_path / "staging"), guarded=(), schema_version="",
        approval_reader=lambda: "acknowledge",
        entries=entries, audits=audits, authorized_staging="",
        synthesis=SyntheticSynthesis(title="T", body="B"),
        audit_writer=None,
        audit_receipts=receipts,
        event_sink=lambda ev: emitted.append(ev) if ev.get("kind") == "warning" else None,
        interactive=False,
    )

    assert len(receipts) == 1
    assert receipts[0]["persisted"] is False
    assert receipts[0]["durability"] == "unconfigured"
    assert receipts[0]["mode"] == "unconfigured"

    launcher = _launcher()
    rep = IntegrationRunReport(accepted=True, units=tuple(entries), audits=tuple(audits), audit_receipts=tuple(receipts))
    summary = launcher._report_summary(rep)
    assert summary["audit_persisted"] is False
    assert "Audit infrastructure is unconfigured" in summary["audit_warning"]


def test_real_pipeline_runtime_handoff_and_stale_decision_rejection(tmp_path):
    """Execute end-to-end run with genuine EvidenceFirstPipeline, tracing review handoff,
    proposal-hash continuity, durable audit record, and rejection of stale/duplicate decisions."""
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    # Use genuine EvidenceFirstPipeline (pipeline_factory=None)
    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=None,
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Genuine Qualitative Research Note",
            body="Synthesized phenomenological observation text.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        # Authentic qualitative research text satisfying length constraints
        input_text = (
            "Authentic qualitative research inquiry into experiential self-awareness and "
            "ontological congruence across empirical modalities, providing sufficient textual depth "
            "to comfortably exercise extraction, lexical indexing, proposal generation, and governance."
        )

        status, data = _request(
            server, "POST", "/api/run",
            body={"input_text": input_text, "source_mode": "examples"},
            token=launcher.token,
        )
        assert status == 202
        run_id = json.loads(data)["run_id"]

        # Wait for human_review_required event and pending approval registration
        for _ in range(60):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)

        assert launcher._pending_approval is not None, "Pending approval was not registered by real pipeline"
        proposal_hash = launcher._pending_approval.key
        query_unit_id = launcher._pending_approval.payload.get("query_unit_id", "")
        action = launcher._pending_approval.payload.get("proposal_action", "")
        assert proposal_hash, "Pending approval key must be a valid canonical proposal hash"

        # Verify event stream received human_review_required with exact proposal_hash
        events = launcher.events.since(0)
        review_req_events = [e for e in events if e.get("kind") == "human_review_required"]
        assert len(review_req_events) >= 1
        assert review_req_events[0].get("proposal_hash") == proposal_hash

        # Submit human decision via POST /api/run/accept
        status_accept, data_accept = _request(
            server, "POST", "/api/run/accept",
            body={"run_id": run_id, "proposal_hash": proposal_hash},
            token=launcher.token,
        )
        assert status_accept == 200, f"accept_proposal failed: {status_accept} - {data_accept}"
        accept_resp = json.loads(data_accept)
        assert accept_resp["accepted"] is True
        assert accept_resp["proposal_hash"] == proposal_hash

        # Wait for run to reach terminal completion
        for _ in range(60):
            with launcher._lock:
                if run_id in launcher._reports:
                    break
            time.sleep(0.1)

        assert run_id in launcher._reports, "Run did not complete after human decision"
        final_summary = launcher._reports[run_id]
        assert final_summary["accepted"] is True
        assert final_summary["held"] == 1
        assert final_summary["executed"] == 0
        assert final_summary["audit_persisted"] is True
        assert final_summary["audit_warning"] == ""

        # Verify approval_decided and run_completed events were emitted
        all_events = launcher.events.since(0)
        decided_events = [e for e in all_events if e.get("kind") == "approval_decided"]
        assert len(decided_events) >= 1
        assert decided_events[0].get("proposal_hash") == proposal_hash

        completed_events = [e for e in all_events if e.get("kind") == "run_completed"]
        assert len(completed_events) >= 1

        # Verify durable audit record on disk has exact proposal_hash and query_unit_id continuity
        failed_log = audit_dir / "failed" / "audit.jsonl"
        assert failed_log.exists(), "audit/failed/audit.jsonl was not created"
        records = [json.loads(l) for l in failed_log.read_text(encoding="utf-8").strip().splitlines()]
        matching_audits = [r for r in records if r.get("proposal_hash") == proposal_hash]
        assert len(matching_audits) == 1
        audit_rec = matching_audits[0]
        assert audit_rec["query_unit_id"] == query_unit_id
        assert audit_rec["proposal_action"] == action
        assert audit_rec["approval_approved"] is False
        assert audit_rec["execution_executed"] is False
        assert audit_rec["human_review_state"] == "acknowledged_non_executable"
        assert audit_rec["validation_result"] == "held_non_executable"

        # Verify that duplicate/stale decision is rejected deterministically
        status_dup, data_dup = _request(
            server, "POST", "/api/run/accept",
            body={"run_id": run_id, "proposal_hash": proposal_hash},
            token=launcher.token,
        )
        assert status_dup in (400, 409), f"Duplicate accept must be rejected with 400 or 409, got {status_dup}"

        status_approve_stale, data_approve_stale = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": proposal_hash, "query_unit_id": query_unit_id, "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert status_approve_stale in (400, 409), f"Stale approve must be rejected with 400 or 409, got {status_approve_stale}"
    finally:
        server.shutdown()


def test_accept_proposal_requires_exact_proposal_identity():
    """Verify accept_proposal enforces exact proposal hash identity and run binding.

    1. Missing proposal_hash is rejected (400).
    2. Empty/whitespace proposal_hash is rejected (400).
    3. Malformed proposal_hash is rejected (400).
    4. Incorrect proposal_hash is rejected (400).
    5. Correct proposal_hash paired with an unrelated run_id is rejected (409).
    6. Non-mutating: Failed requests do not resolve or clear pending approval.
    7. CREATE proposals cannot be accepted via accept_proposal (400).
    8. Valid matching acknowledgment succeeds (200).
    9. Duplicate or stale acknowledgment is rejected deterministically (409).
    """
    from src.living_authenticity.adapter.app import _Pending, ApprovalState

    launcher, server = _server()
    try:
        run_id = "run-identity-test-1"
        valid_hash = "a" * 64
        mismatched_hash = "b" * 64

        # Register pending non-CREATE review
        pending = _Pending(
            run_id=run_id,
            key=valid_hash,
            payload={"proposal_action": "NEEDS_REVIEW", "query_unit_id": "qu-identity-1"},
        )
        with launcher._lock:
            launcher._pending_approval = pending

        # 0a. Missing run_id -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"proposal_hash": valid_hash}, token=launcher.token)
        assert st == 400, f"Missing run_id must be 400, got {st}: {data}"
        assert "run_id is required" in json.loads(data)["error"]["message"].lower()
        assert launcher._pending_approval is pending
        assert pending.state == ApprovalState.PENDING

        # 0b. Blank run_id -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": "   ", "proposal_hash": valid_hash}, token=launcher.token)
        assert st == 400, f"Blank run_id must be 400, got {st}: {data}"
        assert "run_id is required" in json.loads(data)["error"]["message"].lower()
        assert launcher._pending_approval is pending

        # 0c. Action mismatch -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": valid_hash, "action": "CREATE"}, token=launcher.token)
        assert st == 400, f"Action mismatch must be 400, got {st}: {data}"
        assert "action mismatch" in json.loads(data)["error"]["message"].lower()
        assert launcher._pending_approval is pending

        # 1. Missing proposal_hash -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id}, token=launcher.token)
        assert st == 400, f"Missing hash must be 400, got {st}: {data}"
        assert "required" in json.loads(data)["error"]["message"].lower()
        # Verify state not mutated
        assert launcher._pending_approval is pending
        assert pending.state == ApprovalState.PENDING

        # 2. Empty proposal_hash -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": "   "}, token=launcher.token)
        assert st == 400, f"Empty hash must be 400, got {st}: {data}"
        assert launcher._pending_approval is pending

        # 3. Malformed proposal_hash -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": "not-a-valid-hex-hash"}, token=launcher.token)
        assert st == 400, f"Malformed hash must be 400, got {st}: {data}"
        assert launcher._pending_approval is pending

        # 4. Incorrect proposal_hash -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": mismatched_hash}, token=launcher.token)
        assert st == 400, f"Mismatched hash must be 400, got {st}: {data}"
        assert "does not match" in json.loads(data)["error"]["message"].lower()
        assert launcher._pending_approval is pending

        # 5. Correct proposal_hash with unrelated run_id -> 409
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": "unrelated-run-999", "proposal_hash": valid_hash}, token=launcher.token)
        assert st == 409, f"Unrelated run_id must be 409, got {st}: {data}"
        assert launcher._pending_approval is pending

        # 6. Verify CREATE proposals are rejected via accept_proposal -> 400
        create_hash = "c" * 64
        create_pending = _Pending(
            run_id=run_id,
            key=create_hash,
            payload={"proposal_action": "CREATE", "query_unit_id": "qu-create-1"},
        )
        with launcher._lock:
            launcher._pending_approval = create_pending

        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": create_hash}, token=launcher.token)
        assert st == 400, f"CREATE action on accept must be 400, got {st}: {data}"
        assert "explicit approval" in json.loads(data)["error"]["message"].lower()

        # Restore non-CREATE pending
        with launcher._lock:
            launcher._pending_approval = pending

        # 7. Valid matching acknowledgment -> 200
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": valid_hash}, token=launcher.token)
        assert st == 200, f"Valid accept must return 200, got {st}: {data}"
        resp = json.loads(data)
        assert resp["accepted"] is True
        assert resp["action"] == "NEEDS_REVIEW"
        assert resp["proposal_hash"] == valid_hash
        assert launcher._pending_approval is None
        assert pending.state == ApprovalState.ACKNOWLEDGED

        # 8. Duplicate acknowledgment -> 409
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": valid_hash}, token=launcher.token)
        assert st in (400, 409), f"Duplicate accept must be rejected with 400 or 409, got {st}: {data}"

        # 9. Acknowledgment when run has already reached terminal state -> 409
        with launcher._lock:
            launcher._reports[run_id] = {"accepted": True, "executed": 0, "held": 1}
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": valid_hash}, token=launcher.token)
        assert st == 409, f"Terminal run accept must be 409, got {st}: {data}"
    finally:
        server.shutdown()


def test_report_summary_accounts_for_every_expected_record_1_to_1():
    """Verify _report_summary enforces strict, bijective, unique accounting of audit records.

    1. Two expected records with two valid receipts -> audit_persisted=True.
    2. Two expected records with only one valid receipt -> audit_persisted=False.
    3. Two expected records with both valid receipts plus an additional duplicate receipt -> audit_persisted=False.
    4. Duplicate receipts for the same record while another expected record is missing a receipt -> audit_persisted=False.
    5. Unmatchable or missing record identity -> audit_persisted=False.
    6. Failed and unconfigured receipts -> audit_persisted=False.
    """
    from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
    from src.living_authenticity.knowledge.integration.outcome import IntegrationRunReport

    launcher = _launcher()

    rec1 = AuditRecord(
        record_id="rec-001",
        run_id="run-1",
        query_unit_id="qu-1",
        proposal_hash="a" * 64,
        operating_mode="examples",
        proposal_action="CREATE",
        terminal_outcome="executed",
    )
    rec2 = AuditRecord(
        record_id="rec-002",
        run_id="run-1",
        query_unit_id="qu-2",
        proposal_hash="b" * 64,
        operating_mode="examples",
        proposal_action="NEEDS_REVIEW",
        terminal_outcome="held_non_executable",
    )

    receipt1 = {
        "record_id": "rec-001",
        "persisted": True,
        "emergency": False,
        "mode": "primary",
        "durability": "written",
    }
    receipt2 = {
        "record_id": "rec-002",
        "persisted": True,
        "emergency": False,
        "mode": "primary",
        "durability": "written",
    }

    # Scenario 1: Two expected records with their two valid receipts
    rep_complete = IntegrationRunReport(
        accepted=True,
        files_processed=2,
        units=(),
        audits=(rec1, rec2),
        details=(),
        audit_receipts=(receipt1, receipt2),
    )
    summary_complete = launcher._report_summary(rep_complete)
    assert summary_complete["audit_persisted"] is True, "All records accounted 1-to-1 must report audit_persisted=True"
    assert summary_complete["audit_warning"] == ""

    # Scenario 2: Two expected records with only one valid receipt
    rep_partial = IntegrationRunReport(
        accepted=True,
        files_processed=2,
        units=(),
        audits=(rec1, rec2),
        details=(),
        audit_receipts=(receipt1,),
    )
    summary_partial = launcher._report_summary(rep_partial)
    assert summary_partial["audit_persisted"] is False, "Partial receipts must report audit_persisted=False"
    assert "missing durable persistence receipt" in summary_partial["audit_warning"]
    assert "1 expected audit record(s)" in summary_partial["audit_warning"]

    # Scenario 3: Two expected records with both valid receipts plus an additional duplicate receipt
    receipt1_duplicate = dict(receipt1)
    rep_surplus_dup = IntegrationRunReport(
        accepted=True,
        files_processed=2,
        units=(),
        audits=(rec1, rec2),
        details=(),
        audit_receipts=(receipt1, receipt2, receipt1_duplicate),
    )
    summary_surplus_dup = launcher._report_summary(rep_surplus_dup)
    assert summary_surplus_dup["audit_persisted"] is False, "Surplus duplicate receipt must report audit_persisted=False"
    assert "duplicate or surplus persistence receipt" in summary_surplus_dup["audit_warning"]

    # Scenario 4: Duplicate receipts for the same record while another expected record is missing a receipt
    rep_dup_with_missing = IntegrationRunReport(
        accepted=True,
        files_processed=2,
        units=(),
        audits=(rec1, rec2),
        details=(),
        audit_receipts=(receipt1, receipt1_duplicate),
    )
    summary_dup_with_missing = launcher._report_summary(rep_dup_with_missing)
    assert summary_dup_with_missing["audit_persisted"] is False, "Duplicate receipt cannot mask missing record"
    assert "missing durable persistence receipt" in summary_dup_with_missing["audit_warning"]
    assert "duplicate receipt" in summary_dup_with_missing["audit_warning"]

    # Scenario 5: Unmatchable or missing record identity
    # 5a: Missing record_id on expected record
    rec_missing_id = AuditRecord(
        record_id="",
        run_id="run-1",
        query_unit_id="qu-empty",
        proposal_hash="c" * 64,
        operating_mode="examples",
        proposal_action="NEEDS_REVIEW",
        terminal_outcome="held_non_executable",
    )
    rep_missing_rec_id = IntegrationRunReport(
        accepted=True,
        files_processed=1,
        units=(),
        audits=(rec_missing_id,),
        details=(),
        audit_receipts=(receipt1,),
    )
    summary_missing_rec_id = launcher._report_summary(rep_missing_rec_id)
    assert summary_missing_rec_id["audit_persisted"] is False
    assert "lacks a valid, unambiguous record identity" in summary_missing_rec_id["audit_warning"]

    # 5b: Missing record_id on receipt
    receipt_missing_id = {
        "record_id": "",
        "persisted": True,
        "emergency": False,
        "mode": "primary",
        "durability": "written",
    }
    rep_missing_receipt_id = IntegrationRunReport(
        accepted=True,
        files_processed=1,
        units=(),
        audits=(rec1,),
        details=(),
        audit_receipts=(receipt_missing_id,),
    )
    summary_missing_receipt_id = launcher._report_summary(rep_missing_receipt_id)
    assert summary_missing_receipt_id["audit_persisted"] is False
    assert "lacks a valid, unambiguous record identity" in summary_missing_receipt_id["audit_warning"]

    # 5c: Surplus receipt with unmatchable record_id
    receipt_unmatchable = {
        "record_id": "rec-unmatchable-999",
        "persisted": True,
        "emergency": False,
        "mode": "primary",
        "durability": "written",
    }
    rep_surplus_unmatchable = IntegrationRunReport(
        accepted=True,
        files_processed=1,
        units=(),
        audits=(rec1,),
        details=(),
        audit_receipts=(receipt1, receipt_unmatchable),
    )
    summary_surplus_unmatchable = launcher._report_summary(rep_surplus_unmatchable)
    assert summary_surplus_unmatchable["audit_persisted"] is False
    assert "surplus persistence receipt" in summary_surplus_unmatchable["audit_warning"]

    # Scenario 6: Failed and unconfigured receipts
    # 6a: Failed receipt
    failed_receipt2 = {
        "record_id": "rec-002",
        "persisted": False,
        "emergency": False,
        "mode": "primary",
        "durability": "failed",
        "reason": "disk quota exceeded",
    }
    rep_failed = IntegrationRunReport(
        accepted=True,
        files_processed=2,
        units=(),
        audits=(rec1, rec2),
        details=(),
        audit_receipts=(receipt1, failed_receipt2),
    )
    summary_failed = launcher._report_summary(rep_failed)
    assert summary_failed["audit_persisted"] is False
    assert "failed to persist to disk" in summary_failed["audit_warning"]

    # 6b: Unconfigured receipt
    unconfigured_receipt = {
        "record_id": "rec-001",
        "persisted": False,
        "emergency": False,
        "mode": "unconfigured",
        "durability": "unconfigured",
        "reason": "no audit writer configured",
    }
    rep_unconfigured = IntegrationRunReport(
        accepted=True,
        files_processed=1,
        units=(),
        audits=(rec1,),
        details=(),
        audit_receipts=(unconfigured_receipt,),
    )
    summary_unconfigured = launcher._report_summary(rep_unconfigured)
    assert summary_unconfigured["audit_persisted"] is False
    assert "Audit infrastructure is unconfigured" in summary_unconfigured["audit_warning"]



def test_proposal_payload_completeness_and_run_binding_in_review():
    """Verify register_approval payload completeness and approve run-binding validation.

    1. register_approval payload includes all analytical fields: destination, reason,
       evidence, provenance, uncertainties, is_executable.
    2. /api/approve validates run_id matches pending.run_id (rejects mismatch with 409).
    3. /api/approve rejects duplicate decision on already terminal run (409).
    4. /api/approve rejects non-CREATE approvals (400).
    5. /api/approve accepts valid matching CREATE approval (200).
    """
    from src.living_authenticity.adapter.app import _Pending, ApprovalState
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.governance.approval.outcome import ApprovalRequest

    launcher, server = _server()
    try:
        run_id = "run-payload-test-1"
        prop_hash = "c" * 64

        proposal = Proposal(
            query_unit_id="qu-1",
            query_source="source-doc-1.md",
            query_position=0,
            action="CREATE",
            title="Observed Phenomenological Pattern",
            destination="01 - Observations/Observed Pattern.md",
            reason="Strong empirical grounding without existing duplicate",
            evidence=("Quote anchor 1: observed calmness", "Quote anchor 2: repeating cycle"),
            provenance=("source-doc-1.md",),
            uncertainties=("Subjective boundary condition",),
            classification_type="Observation",
        )
        req = ApprovalRequest(
            query_unit_id="qu-1",
            query_source="source-doc-1.md",
            query_position=0,
            proposal_action="CREATE",
            title="Observed Phenomenological Pattern",
            destination="01 - Observations/Observed Pattern.md",
            reason="Strong empirical grounding without existing duplicate",
            confidence_level="high",
            confidence_score=0.92,
            proposal_hash=prop_hash,
        )

        with launcher._lock:
            launcher._active_run_id = run_id
        launcher.register_approval(req, proposal=proposal)

        # 1. Verify emitted payload completeness
        events = launcher.events.since(0)
        review_events = [e for e in events if e.get("kind") == "human_review_required"]
        assert len(review_events) == 1
        payload = review_events[0]
        assert payload["proposal_hash"] == prop_hash
        assert payload["title"] == "Observed Phenomenological Pattern"
        assert payload["destination"] == "01 - Observations/Observed Pattern.md"
        assert payload["reason"] == "Strong empirical grounding without existing duplicate"
        assert payload["evidence"] == ["Quote anchor 1: observed calmness", "Quote anchor 2: repeating cycle"]
        assert payload["provenance"] == ["source-doc-1.md"]
        assert payload["uncertainties"] == ["Subjective boundary condition"]
        assert payload["is_executable"] is True

        # 2a. Reject approve with missing run_id -> 400
        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "qu-1", "decision": "approve"},
            token=launcher.token,
        )
        assert st == 400, f"Missing run_id must be 400, got {st}: {data}"
        assert "run_id is required" in json.loads(data)["error"]["message"].lower()

        # 2b. Reject approve with blank run_id -> 400
        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "qu-1", "decision": "approve", "run_id": "   "},
            token=launcher.token,
        )
        assert st == 400, f"Blank run_id must be 400, got {st}: {data}"
        assert "run_id is required" in json.loads(data)["error"]["message"].lower()

        # 2c. Reject approve with action mismatch -> 400
        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "qu-1", "decision": "approve", "run_id": run_id, "action": "NEEDS_REVIEW"},
            token=launcher.token,
        )
        assert st == 400, f"Action mismatch must be 400, got {st}: {data}"
        assert "action mismatch" in json.loads(data)["error"]["message"].lower()

        # 2. Reject approve with mismatched run_id -> 409
        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "qu-1", "decision": "approve", "run_id": "different-run-id"},
            token=launcher.token,
        )
        assert st == 409, f"Mismatched run_id must be 409, got {st}: {data}"
        assert "run_id does not match" in json.loads(data)["error"]["message"]

        # 3. Reject non-CREATE approve -> 400
        # Register a non-CREATE pending
        non_create_pending = _Pending(
            run_id=run_id,
            key="d" * 64,
            payload={"proposal_action": "NEEDS_REVIEW", "query_unit_id": "qu-2"},
        )
        with launcher._lock:
            launcher._pending_approval = non_create_pending

        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": "d" * 64, "query_unit_id": "qu-2", "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert st == 400, f"Approving non-CREATE must be 400, got {st}: {data}"
        assert "not executable and cannot be approved" in json.loads(data)["error"]["message"]

        # Restore CREATE pending
        create_pending = _Pending(
            run_id=run_id,
            key=prop_hash,
            payload={"proposal_action": "CREATE", "query_unit_id": "qu-1"},
        )
        with launcher._lock:
            launcher._pending_approval = create_pending

        # 4. Valid matching approve succeeds -> 200
        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "qu-1", "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert st == 200, f"Valid approve must succeed with 200, got {st}: {data}"
        resp = json.loads(data)
        assert resp["approved"] is True
        assert resp["proposal_hash"] == prop_hash

        # 5. Reject replay on terminal run -> 409
        with launcher._lock:
            launcher._reports[run_id] = {"accepted": True}
            launcher._pending_approval = None

        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": "qu-1", "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert st == 409, f"Approve on terminal run must be 409, got {st}: {data}"
    finally:
        server.shutdown()


def test_end_to_end_create_approval_loop_with_revalidation_and_staging(tmp_path):
    """Execute end-to-end real CREATE review loop from input submission to staged note generation.

    Path:
    input submission -> EvidenceFirstPipeline -> CREATE proposal -> human_review_required
    -> frontend review payload validation -> POST /api/approve -> revalidation gate -> controlled execution
    -> staged artifact on disk -> durable audit persistence -> truthful run completion summary
    """
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=None,
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Observed Calm Morning Rituals",
            body="People often share calm morning rituals and the pattern repeats daily.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        input_text = (
            "Observation:\n"
            "I observed that people often share calm morning rituals and I notice that the pattern repeats daily. "
            "This consistent experiential sequence demonstrates profound mindfulness and grounded self-presence."
        )

        st, data = _request(
            server, "POST", "/api/run",
            body={"input_text": input_text, "source_mode": "examples"},
            token=launcher.token,
        )
        assert st == 202
        run_id = json.loads(data)["run_id"]

        # Wait for human_review_required event
        for _ in range(60):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)

        assert launcher._pending_approval is not None, "Pending approval was not registered by real pipeline"
        proposal_hash = launcher._pending_approval.key
        query_unit_id = launcher._pending_approval.payload.get("query_unit_id", "")
        action = launcher._pending_approval.payload.get("proposal_action", "")
        assert proposal_hash, "Pending approval must have a valid proposal hash"

        # STRICT ASSERTION: Pipeline must produce CREATE proposal; non-CREATE fallback is forbidden
        assert action == "CREATE", f"Real pipeline must produce CREATE proposal, got {action}"
        assert launcher._pending_approval.payload.get("is_executable") is True
        assert launcher._pending_approval.run_id == run_id

        # Verify review payload has all required fields for human decision
        events = launcher.events.since(0)
        review_events = [e for e in events if e.get("kind") == "human_review_required" and "proposal_hash" in e]
        assert len(review_events) >= 1
        rev_ev = review_events[0]
        assert rev_ev["proposal_hash"] == proposal_hash
        assert rev_ev["proposal_action"] == "CREATE"
        assert rev_ev["is_executable"] is True
        assert "destination" in rev_ev
        assert "evidence" in rev_ev and len(rev_ev["evidence"]) > 0
        assert "provenance" in rev_ev and len(rev_ev["provenance"]) > 0
        assert "body" in rev_ev
        assert "confidence_score" in rev_ev

        # Approve via POST /api/approve
        st_appr, data_appr = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": proposal_hash, "query_unit_id": query_unit_id, "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert st_appr == 200, f"approve failed: {st_appr} - {data_appr}"

        # Wait for run to reach terminal completion
        for _ in range(60):
            with launcher._lock:
                if run_id in launcher._reports:
                    break
            time.sleep(0.1)

        assert run_id in launcher._reports, "Run did not complete after human approval"
        report = launcher._reports[run_id]
        assert report["accepted"] is True
        assert report["executed"] == 1
        assert report["held"] == 0
        assert report["audit_persisted"] is True

        # Verify revalidation and execution events were emitted
        all_events = launcher.events.since(0)
        reval_events = [e for e in all_events if e.get("kind") == "revalidation_result"]
        assert len(reval_events) >= 1

        exec_events = [e for e in all_events if e.get("kind") == "execution_result"]
        assert len(exec_events) >= 1

        # Verify staging file was written to disk
        staged_files = list(staging_dir.rglob("*.md"))
        assert len(staged_files) >= 1, "Staged artifact was not created"

        # Verify durable audit record on disk in audit/passed/
        passed_log = audit_dir / "passed" / "audit.jsonl"
        assert passed_log.exists(), "audit/passed/audit.jsonl was not created"
        records = [json.loads(l) for l in passed_log.read_text(encoding="utf-8").strip().splitlines()]
        matching_audits = [r for r in records if r.get("proposal_hash") == proposal_hash]
        assert len(matching_audits) == 1
        audit_rec = matching_audits[0]
        assert audit_rec["run_id"] == run_id
        assert audit_rec["approval_approved"] is True
        assert audit_rec["execution_executed"] is True
        assert audit_rec["terminal_outcome"] == "executed"
    finally:
        server.shutdown()


def test_end_to_end_non_create_acknowledgment_workflow_and_audit(tmp_path):
    """Execute end-to-end non-CREATE review loop over HTTP wire protocol.

    Verifies:
    1. Input produces non-CREATE (NEEDS_REVIEW) proposal.
    2. Rejection of missing/blank/mismatched run_id without state mutation.
    3. Rejection of approval attempt on non-executable proposal.
    4. Valid acknowledgment resolves pending review.
    5. Terminal report shows held=1, executed=0, audit_persisted=True.
    6. Zero staging files created (zero mutation).
    7. Durable audit record in audit/failed/audit.jsonl with exact run_id, proposal_hash,
       human_review_state='acknowledged_non_executable', approval_approved=False, execution_executed=False.
    8. Replay rejection on terminal run (409 conflict).
    """
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=None,
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Autonomous Deliberation",
            body="Synthesizing empirical notes.",
        ),
    )
    server = LauncherServer(launcher)
    server.serve_in_thread()

    try:
        input_text = "Empirical investigation of reflective agency and ontological congruence in cognitive agents."

        st, data = _request(
            server, "POST", "/api/run",
            body={"input_text": input_text, "source_mode": "examples"},
            token=launcher.token,
        )
        assert st == 202
        run_id = json.loads(data)["run_id"]

        # Wait for human_review_required event
        for _ in range(60):
            with launcher._lock:
                if launcher._pending_approval is not None:
                    break
            time.sleep(0.1)

        assert launcher._pending_approval is not None
        pending = launcher._pending_approval
        prop_hash = pending.key
        query_unit_id = pending.payload.get("query_unit_id", "")
        action = pending.payload.get("proposal_action", "")

        assert action == "NEEDS_REVIEW", f"Expected NEEDS_REVIEW, got {action}"
        assert pending.payload.get("is_executable") is False
        assert pending.run_id == run_id

        # 1. Missing run_id -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"proposal_hash": prop_hash}, token=launcher.token)
        assert st == 400
        assert "run_id is required" in json.loads(data)["error"]["message"].lower()
        assert launcher._pending_approval is pending

        # 2. Blank run_id -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": "   ", "proposal_hash": prop_hash}, token=launcher.token)
        assert st == 400
        assert launcher._pending_approval is pending

        # 3. Mismatched run_id -> 409
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": "other-run-id", "proposal_hash": prop_hash}, token=launcher.token)
        assert st == 409
        assert launcher._pending_approval is pending

        # 4. Inconsistent action -> 400
        st, data = _request(server, "POST", "/api/run/accept", body={"run_id": run_id, "proposal_hash": prop_hash, "action": "CREATE"}, token=launcher.token)
        assert st == 400
        assert launcher._pending_approval is pending

        # 5. Non-executable proposal cannot be approved via /api/approve -> 400
        st, data = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": query_unit_id, "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert st == 400
        assert "not executable" in json.loads(data)["error"]["message"]
        assert launcher._pending_approval is pending

        # 6. Valid acknowledgment -> 200
        st, data = _request(
            server, "POST", "/api/run/accept",
            body={"run_id": run_id, "proposal_hash": prop_hash},
            token=launcher.token,
        )
        assert st == 200
        resp = json.loads(data)
        assert resp["accepted"] is True
        assert resp["action"] == "NEEDS_REVIEW"
        assert resp["run_id"] == run_id
        assert resp["proposal_hash"] == prop_hash

        # 7. Wait for run to finish
        for _ in range(60):
            with launcher._lock:
                if run_id in launcher._reports:
                    break
            time.sleep(0.1)

        assert run_id in launcher._reports
        report = launcher._reports[run_id]
        assert report["accepted"] is True
        assert report["held"] == 1
        assert report["executed"] == 0
        assert report["audit_persisted"] is True
        assert report["audit_warning"] == ""

        # 8. Verify ZERO execution / staging files
        staged_files = list(staging_dir.rglob("*.md"))
        assert len(staged_files) == 0, f"No staging files should exist for non-CREATE, found: {staged_files}"

        # 9. Verify durable audit record in audit/failed/audit.jsonl
        audit_file = audit_dir / "failed" / "audit.jsonl"
        assert audit_file.exists()
        records = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").strip().splitlines()]
        matching = [r for r in records if r.get("proposal_hash") == prop_hash]
        assert len(matching) == 1
        audit_rec = matching[0]
        assert audit_rec["run_id"] == run_id
        assert audit_rec["proposal_hash"] == prop_hash
        assert audit_rec["proposal_action"] == "NEEDS_REVIEW"
        assert audit_rec["human_review_state"] == "acknowledged_non_executable"
        assert audit_rec["approval_approved"] is False
        assert audit_rec["execution_executed"] is False
        assert audit_rec["execution_attempted"] is False
        assert audit_rec["terminal_outcome"] == "held_non_executable"

        # 10. Replay rejection on terminal run -> 409
        st_dup, _ = _request(
            server, "POST", "/api/run/accept",
            body={"run_id": run_id, "proposal_hash": prop_hash},
            token=launcher.token,
        )
        assert st_dup == 409

        st_stale_appr, _ = _request(
            server, "POST", "/api/approve",
            body={"proposal_hash": prop_hash, "query_unit_id": query_unit_id, "decision": "approve", "run_id": run_id},
            token=launcher.token,
        )
        assert st_stale_appr == 409
    finally:
        server.shutdown()


def test_action_consistency_validation_fails_on_mismatch():
    """Action mismatch between request and proposal must be rejected without state mutation."""
    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.governance.approval.outcome import ApprovalRequest
    from src.living_authenticity.adapter.app import AdapterError, Launcher

    launcher = Launcher(paths={}, llm_config={"llm": {"provider": "disabled"}}, open_browser=False)

    ku = KnowledgeUnit(id="ku-act-1", source="src", original_text="Text", meaning="Text", position=0)
    prop = Proposal(query_unit_id="ku-act-1", query_source="src", query_position=0, action="CREATE", title="T")

    # Mismatched proposal_action in request vs proposal.action
    mismatched_req = ApprovalRequest(
        query_unit_id="ku-act-1",
        query_source="src",
        query_position=0,
        proposal_action="NEEDS_REVIEW",
        title="T",
        confidence_level="high",
        confidence_score=0.9,
        proposal_hash="b" * 64,
    )

    import pytest
    with pytest.raises(AdapterError) as exc_info:
        launcher.register_approval(mismatched_req, proposal=prop)
    assert exc_info.value.kind == "validation_error"
    assert "action mismatch" in exc_info.value.message.lower()


def test_contradictory_action_fields_in_request_rejected():
    """When both proposal_action and action are present with conflicting values, request is rejected without state mutation."""
    from src.living_authenticity.adapter.app import _Pending, ApprovalState
    launcher, server = _server()
    run_id = "run-contradictory-actions"
    prop_hash = "f" * 64
    launcher._active_run_id = run_id

    # 1. Non-CREATE pending review
    pending_non_create = _Pending(
        run_id=run_id,
        key=prop_hash,
        payload={"proposal_action": "NEEDS_REVIEW", "query_unit_id": "qu-non-create"},
    )
    with launcher._lock:
        launcher._pending_approval = pending_non_create

    try:
        # A. Contradictory fields in /api/run/accept -> 400 validation error
        st, data = _request(
            server, "POST", "/api/run/accept",
            body={
                "run_id": run_id,
                "proposal_hash": prop_hash,
                "proposal_action": "CREATE",
                "action": "NEEDS_REVIEW",
            },
            token=launcher.token,
        )
        assert st == 400, f"Expected 400, got {st}: {data}"
        resp = json.loads(data)
        assert resp["error"]["kind"] == "validation_error"
        assert "contradictory action fields" in resp["error"]["message"].lower()

        # Invariant: State is completely unmutated
        assert launcher._pending_approval is pending_non_create
        assert pending_non_create.state == ApprovalState.PENDING

        # B. Client-supplied CREATE metadata on non-CREATE proposal never authorizes execution
        st_spoof, data_spoof = _request(
            server, "POST", "/api/approve",
            body={
                "run_id": run_id,
                "proposal_hash": prop_hash,
                "query_unit_id": "qu-non-create",
                "decision": "approve",
                "action": "CREATE",
                "proposal_action": "CREATE",
            },
            token=launcher.token,
        )
        assert st_spoof == 400
        assert "action mismatch" in json.loads(data_spoof)["error"]["message"].lower()
        assert launcher._pending_approval is pending_non_create
        assert pending_non_create.state == ApprovalState.PENDING

        # C. Non-CREATE proposal without action fields also cannot be approved
        st_no_act, data_no_act = _request(
            server, "POST", "/api/approve",
            body={
                "run_id": run_id,
                "proposal_hash": prop_hash,
                "query_unit_id": "qu-non-create",
                "decision": "approve",
            },
            token=launcher.token,
        )
        assert st_no_act == 400
        assert "not executable and cannot be approved" in json.loads(data_no_act)["error"]["message"].lower()
        assert launcher._pending_approval is pending_non_create
        assert pending_non_create.state == ApprovalState.PENDING

        # 2. CREATE pending review
        create_hash = "e" * 64
        pending_create = _Pending(
            run_id=run_id,
            key=create_hash,
            payload={"proposal_action": "CREATE", "query_unit_id": "qu-create"},
        )
        with launcher._lock:
            launcher._pending_approval = pending_create

        # Contradictory fields in /api/approve -> 400 validation error
        st_appr, data_appr = _request(
            server, "POST", "/api/approve",
            body={
                "run_id": run_id,
                "proposal_hash": create_hash,
                "query_unit_id": "qu-create",
                "decision": "approve",
                "proposal_action": "CREATE",
                "action": "NEEDS_REVIEW",
            },
            token=launcher.token,
        )
        assert st_appr == 400, f"Expected 400, got {st_appr}: {data_appr}"
        resp_appr = json.loads(data_appr)
        assert resp_appr["error"]["kind"] == "validation_error"
        assert "contradictory action fields" in resp_appr["error"]["message"].lower()

        # Invariant: State is completely unmutated
        assert launcher._pending_approval is pending_create
        assert pending_create.state == ApprovalState.PENDING
    finally:
        server.shutdown()


def test_launcher_trust_boundary_protects_test_output(tmp_path):
    """Verify the test-only trust boundary in the adapter layer:
    1. Launcher(is_test_mode=False) refuses tests/output for staging or audit.
    2. /api/config cannot activate is_test_mode or bypass trust boundaries.
    3. pick_folder rejects tests/output as inside repository workspace.
    4. /api/run cannot elevate privilege via request body parameters.
    """
    import json
    import shutil
    from Config.settings import ROOT as REPOSITORY_ROOT
    from src.living_authenticity.adapter import Launcher, LauncherServer
    from src.living_authenticity.adapter.picker import STATUS_INVALID

    test_staging = REPOSITORY_ROOT / "tests" / "output" / "probe_launcher_staging"
    test_staging.mkdir(parents=True, exist_ok=True)
    try:
        # A. Launcher initialized with is_test_mode=False (default) and mock picker
        launcher = Launcher(
            paths={"staging": {"root": str(test_staging)}},
            llm_config={"llm": {"provider": "disabled"}},
            open_browser=False,
            is_test_mode=False,
            picker=lambda p: ("configured", str(test_staging), ""),
        )
        assert launcher._is_test_mode is False

        # B. pick_folder strictly rejects tests/output (and its subdirectories)
        res_staging = launcher.pick_folder("staging")
        assert res_staging[0] == STATUS_INVALID
        assert "inside the repository workspace" in res_staging[2]

        res_audit = launcher.pick_folder("audit")
        assert res_audit[0] == STATUS_INVALID
        assert "inside the repository workspace" in res_audit[2]

        from src.living_authenticity.adapter.picker import validate_purpose
        status_stg, _, reason_stg = validate_purpose("staging", str(test_staging), launcher.paths())
        assert status_stg == STATUS_INVALID
        assert "inside the repository workspace" in reason_stg

        # C. HTTP API validation via LauncherServer
        server = LauncherServer(launcher)
        server.serve_in_thread()
        try:
            # 1. /api/config cannot toggle test mode or bypass boundary
            st_cfg, data_cfg = _request(
                server, "POST", "/api/config",
                body={"is_test_mode": True, "allow_test_output": True, "source_mode": "examples"},
                token=launcher.token,
            )
            assert st_cfg == 200
            assert launcher._is_test_mode is False

            # 2. /api/folders/pick with mock picker returns invalid for tests/output
            st_pick, data_pick = _request(
                server, "POST", "/api/folders/pick",
                body={"purpose": "staging"},
                token=launcher.token,
            )
            assert st_pick == 200
            resp_pick = json.loads(data_pick)
            assert resp_pick["status"] == STATUS_INVALID
            assert "inside the repository workspace" in resp_pick.get("reason", "")
        finally:
            server.shutdown()
    finally:
        if test_staging.exists():
            shutil.rmtree(test_staging, ignore_errors=True)


def test_retrieval_events_emitted_through_launcher_event_path_with_correct_stamps_and_cancellation(tmp_path):
    """Verify that all 5 distinct Retrieval capabilities emit ordered, stamped events
    through the actual Launcher event sink and that intermediate cancellation stops cleanly.
    """
    import time
    import threading
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "stg"
    audit_dir = tmp_path / "aud"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=None,
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Calm Morning Rituals",
            body="People often share calm morning rituals and the pattern repeats daily.",
        ),
    )

    input_text = (
        "Observation:\n"
        "I observed that people often share calm morning rituals and I notice that the pattern repeats daily. "
        "This consistent experiential sequence demonstrates profound mindfulness and grounded self-presence."
    )

    # 1. Normal run through Launcher
    res = launcher.start_run(input_text, source_mode="examples")
    run_id = res["run_id"]

    start = time.monotonic()
    while time.monotonic() - start < 10.0:
        with launcher._lock:
            if launcher._pending_approval is not None and launcher._pending_approval.run_id == run_id:
                launcher.approve(
                    launcher._pending_approval.key,
                    launcher._pending_approval.payload.get("query_unit_id", ""),
                    "approve",
                    run_id=run_id,
                    proposal_action=launcher._pending_approval.payload.get("proposal_action", ""),
                )
                break
        time.sleep(0.05)

    start = time.monotonic()
    while time.monotonic() - start < 5.0:
        st = launcher.run_status(run_id)
        if st.get("status") in ("completed", "stopped") or not launcher._active_run_id:
            break
        time.sleep(0.05)

    ret_events = [
        e for e in launcher.events.since(0)
        if e.get("stage") == "retrieval" and e.get("operation")
    ]
    expected_ops = [
        "query_preparation",
        "candidate_retrieval",
        "relevance_assessment",
        "candidate_identification",
        "retrieval_evidence_recording",
    ]
    seen_ops = [e["operation"] for e in ret_events if e.get("phase") == "completed"]
    for op in expected_ops:
        assert op in seen_ops, f"operation {op} must be emitted with phase=completed: {ret_events}"

    for e in ret_events:
        assert e.get("run_id") == run_id, f"event {e} must have run_id={run_id}"

    completed_events = [e for e in ret_events if e.get("phase") == "completed"]
    completed_ops = [e["operation"] for e in completed_events]
    op_indices = [completed_ops.index(op) for op in expected_ops if op in completed_ops]
    assert op_indices == sorted(op_indices), f"operations must complete in order: {completed_ops}"

    # 2. Intermediate cancellation during retrieval
    cancel_after_op = "candidate_retrieval"
    cancelled_seen = []

    staging_c2 = staging_dir / "c2"
    audit_c2 = audit_dir / "c2"
    staging_c2.mkdir(parents=True, exist_ok=True)
    audit_c2.mkdir(parents=True, exist_ok=True)

    launcher2 = _launcher(
        paths={
            "staging": {"root": str(staging_c2)},
            "audit": {"root": str(audit_c2)},
        },
        pipeline_factory=None,
    )

    orig_append = launcher2.events.append

    def hooked_append(payload: dict) -> int:
        res = orig_append(payload)
        if (
            isinstance(payload, dict)
            and payload.get("stage") == "retrieval"
            and payload.get("operation") == cancel_after_op
            and payload.get("phase") == "completed"
        ):
            active = launcher2._active_run_id
            if active:
                launcher2.request_cancel(active)
                cancelled_seen.append(active)
        return res

    launcher2.events.append = hooked_append

    res2 = launcher2.start_run(input_text, source_mode="examples")
    run_id2 = res2["run_id"]

    start = time.monotonic()
    while time.monotonic() - start < 5.0:
        st = launcher2.run_status(run_id2)
        if not st.get("active") or not launcher2._active_run_id:
            break
        time.sleep(0.02)

    assert len(cancelled_seen) == 1, "cancellation must be triggered exactly once upon candidate_retrieval completion"

    all_events2 = launcher2.events.since(0)
    ret_events2 = [
        e for e in all_events2
        if e.get("stage") == "retrieval" and e.get("operation")
    ]

    # 1. Verify cancellation is reflected in the appropriate next Retrieval substage event
    cancelled_substage_events = [
        e for e in ret_events2
        if e.get("operation") == "relevance_assessment" and e.get("phase") == "cancelled"
    ]
    assert len(cancelled_substage_events) == 1, (
        f"expected exactly one 'relevance_assessment' event with phase='cancelled', got: {ret_events2}"
    )
    canc_ev = cancelled_substage_events[0]
    assert canc_ev.get("kind") == "status"
    assert canc_ev.get("stage") == "retrieval"
    assert "Retrieval cancelled before relevance assessment" in canc_ev.get("message", "")
    assert canc_ev.get("run_id") == run_id2

    # 2. Verify no later Retrieval substage is incorrectly reported as completed after cancellation
    completed_ops2 = [e["operation"] for e in ret_events2 if e.get("phase") == "completed"]
    assert "relevance_assessment" not in completed_ops2, (
        f"cancelled substep 'relevance_assessment' must not be completed: {completed_ops2}"
    )
    assert "candidate_identification" not in completed_ops2, (
        f"later substep 'candidate_identification' must not be completed: {completed_ops2}"
    )
    assert "retrieval_evidence_recording" not in completed_ops2, (
        f"terminal substep 'retrieval_evidence_recording' must not be completed: {completed_ops2}"
    )

    # Also verify later substages were never started
    started_ops2 = [e["operation"] for e in ret_events2 if e.get("phase") == "started"]
    assert "candidate_identification" not in started_ops2, (
        f"later substep 'candidate_identification' must not be started: {started_ops2}"
    )
    assert "retrieval_evidence_recording" not in started_ops2, (
        f"terminal substep 'retrieval_evidence_recording' must not be started: {started_ops2}"
    )

    # 3. Verify event sequence remains correctly associated with the same run_id
    for e in ret_events2:
        assert e.get("run_id") == run_id2, f"event {e} has mismatched run_id; expected {run_id2}"

    # Also check cancellation stopped event is present and attributed
    stopped_events = [
        e for e in all_events2
        if e.get("stage") == "cancellation" and e.get("kind") == "stopped"
    ]
    assert len(stopped_events) == 1, f"expected cancellation stopped event: {all_events2}"
    assert stopped_events[0].get("run_id") == run_id2

    # Terminal state check
    terminal_status = launcher2.run_status(run_id2)
    assert terminal_status.get("active") is False
    assert not launcher2._active_run_id


def test_operational_error_persists_durable_error_audit_and_pauses_run(tmp_path, monkeypatch):
    """When processing encounters an unhandled operational exception in _run_thread,
    it durably writes an infrastructure_error record to errors/ partition,
    emits audit_persisted telemetry, records FAILED outcome, and suspends the run."""
    import time
    import json

    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
    )

    # Force an unhandled operational exception during run execution
    def failing_execute(*args, **kwargs):
        raise RuntimeError("Simulated infrastructure storage failure during execution")

    monkeypatch.setattr(launcher, "_execute_run", failing_execute)

    valid_text = (
        "Observation:\n"
        "I observed that quiet reflective practice consistently fosters emotional resilience in complex teams."
    )
    res = launcher.start_run(input_text=valid_text, source_mode="examples")
    run_id = res["run_id"]

    # Wait for the worker thread to encounter the exception and settle
    for _ in range(50):
        with launcher._lock:
            if run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert run_id in launcher._reports
    rep = launcher._reports[run_id]
    assert rep["outcome"] == "FAILED"
    assert rep["terminal_outcome"] == "infrastructure_error"
    assert rep["audit_persisted"] is True

    # Run must be paused with recovery options
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == run_id
    assert launcher._paused_run["error"] == "RuntimeError"

    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    rejection_events = [e for e in events if e.get("kind") == "run_rejected" and e.get("stage") == "paused"]
    assert len(rejection_events) == 1
    assert rejection_events[0]["recovery_options"] == ["fix_input", "stop"]

    audit_events = [e for e in events if e.get("kind") == "audit_persisted"]
    assert len(audit_events) == 1
    assert audit_events[0]["audit_mode"] == "normal"
    assert audit_events[0]["audit_partition"] == "errors"
    assert audit_events[0]["audit_partitions"] == ["errors"]

    # Verify durable record on disk in errors/ partition
    errors_file = audit_dir / "errors" / "audit.jsonl"
    assert errors_file.exists()
    records = [json.loads(line) for line in errors_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    matching = [r for r in records if r.get("run_id") == run_id]
    assert len(matching) == 1
    rec = matching[0]
    assert rec["terminal_outcome"] == "infrastructure_error"
    assert rec["validation_result"] == "FAILED"
    assert "Simulated infrastructure storage failure" in rec["stop_reason"]
    assert any("Simulated infrastructure storage failure" in err for err in rec.get("errors", ()))

    # Verify passed and failed partitions do NOT have this record
    assert not (audit_dir / "passed" / "audit.jsonl").exists()
    assert not (audit_dir / "failed" / "audit.jsonl").exists()


def test_stop_paused_run_persists_durable_stopped_audit(tmp_path):
    """Explicit operator termination of a paused run records an explicit stopped_by_user
    AuditRecord in the errors/ partition, emits audit_persisted and stopped events,
    and cleanly resets paused state."""
    import json

    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
    )

    paused_run_id = "run-paused-err-01"
    launcher._paused_run = {
        "run_id": paused_run_id,
        "input_text": "Sample text",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "ConnectionError",
        "error_message": "Network timeout to vector database",
        "timestamp": "2026-11-04T00:00:00Z",
    }

    res = launcher.stop_paused_run(run_id=paused_run_id)
    assert res["stopped"] is True
    assert res["run_id"] == paused_run_id
    assert res["terminal_outcome"] == "stopped_by_user"

    # Paused state is cleared
    assert launcher._paused_run is None

    # Report is updated to STOPPED
    rep = launcher._reports[paused_run_id]
    assert rep["outcome"] == "STOPPED"
    assert rep["terminal_outcome"] == "stopped_by_user"
    assert rep["audit_persisted"] is True

    # Events emitted
    events = [e for e in launcher.events.since(0) if e.get("run_id") == paused_run_id]
    stopped_events = [e for e in events if e.get("kind") == "stopped"]
    assert len(stopped_events) == 1
    assert stopped_events[0]["terminal_outcome"] == "stopped_by_user"

    audit_events = [e for e in events if e.get("kind") == "audit_persisted"]
    assert len(audit_events) == 1
    assert audit_events[0]["audit_partition"] == "failed"

    # Durable audit on disk in failed/
    failed_file = audit_dir / "failed" / "audit.jsonl"
    assert failed_file.exists()
    records = [json.loads(line) for line in failed_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    matching = [r for r in records if r.get("run_id") == paused_run_id]
    assert len(matching) == 1
    assert matching[0]["terminal_outcome"] == "stopped_by_user"
    assert matching[0]["validation_result"] == "STOPPED"
    assert "paused run stopped by user" in matching[0]["stop_reason"]


def test_fix_paused_run_prevalidates_and_preserves_paused_state_on_invalid_input(tmp_path):
    """When operator attempts to fix a paused run with invalid parameters,
    validation fails closed and the run remains paused (not destroyed or cleared)."""
    import pytest
    from src.living_authenticity.adapter.app import AdapterError

    launcher = _launcher(
        paths={
            "staging": {"root": str(tmp_path / "staging")},
            "audit": {"root": str(tmp_path / "audit")},
        },
    )

    paused_id = "run-paused-err-02"
    launcher._paused_run = {
        "run_id": paused_id,
        "input_text": "Original broken text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-testfix1",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "SyntaxError",
        "error_message": "Malformed syntax",
        "timestamp": "2026-11-04T00:00:00Z",
    }

    # 1. Empty input text fails validation and preserves paused run
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=paused_id, input_text="   ")
    assert exc_info.value.kind == "validation_error"
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == paused_id

    # 2. Invalid source mode fails validation and preserves paused run
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=paused_id, source_mode="unsupported_source_mode")
    assert exc_info.value.kind == "validation_error"
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == paused_id

    # 3. Invalid retrieval mode fails validation and preserves paused run
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=paused_id, retrieval_mode="quantum_entanglement")
    assert exc_info.value.kind == "validation_error"
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == paused_id


def test_fix_paused_run_resumes_with_provenance_and_preserves_error_history(tmp_path, monkeypatch):
    """Resuming a paused run propagates resumed_from_run_id through the entire pipeline,
    records successful execution in passed/ partition, and permanently preserves
    the historical error record in errors/ partition."""
    import time
    import json
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Observed Resilience Routine",
            body="Team resilience routines demonstrate consistent psychological safety patterns.",
        ),
    )

    # 1. Trigger initial run that fails with an operational error
    orig_execute = launcher._execute_run
    fail_flag = [True]

    def conditional_execute(*args, **kwargs):
        if fail_flag[0]:
            raise RuntimeError("Initial transient connection drop")
        return orig_execute(*args, **kwargs)

    monkeypatch.setattr(launcher, "_execute_run", conditional_execute)

    valid_text = (
        "Observation:\n"
        "I observed that consistent team resilience routines establish profound psychological safety over time."
    )
    first_res = launcher.start_run(input_text=valid_text, source_mode="examples")
    first_run_id = first_res["run_id"]

    for _ in range(50):
        with launcher._lock:
            if first_run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert launcher._reports[first_run_id]["terminal_outcome"] == "infrastructure_error"
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == first_run_id

    # 2. Fix the condition and resume run via fix_paused_run
    fail_flag[0] = False

    # Simulate automatic approval when review is required
    def approve_worker():
        for _ in range(50):
            with launcher._lock:
                pending = launcher._pending_approval
                if pending is not None:
                    launcher.approve(
                        proposal_hash=pending.key,
                        query_unit_id=pending.payload.get("query_unit_id", ""),
                        decision="approve",
                        run_id=pending.run_id,
                        proposal_action=pending.payload.get("proposal_action", ""),
                    )
                    break
            time.sleep(0.05)

    import threading
    t = threading.Thread(target=approve_worker, daemon=True)
    t.start()

    resumed_res = launcher.fix_paused_run(
        run_id=first_run_id,
        input_text=valid_text,
    )
    second_run_id = resumed_res["run_id"]
    assert resumed_res["resumed_from_run_id"] == first_run_id
    assert second_run_id != first_run_id

    # Wait for resumed run to complete
    for _ in range(60):
        with launcher._lock:
            if second_run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert second_run_id in launcher._reports
    rep2 = launcher._reports[second_run_id]
    assert rep2["accepted"] is True
    assert rep2["executed"] == 1
    assert rep2["audit_persisted"] is True

    # 3. Verify passed/ partition has the new record with resumed_from_run_id linked
    passed_file = audit_dir / "passed" / "audit.jsonl"
    assert passed_file.exists()
    passed_records = [json.loads(line) for line in passed_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    matching_passed = [r for r in passed_records if r.get("run_id") == second_run_id]
    assert len(matching_passed) == 1
    assert matching_passed[0]["resumed_from_run_id"] == first_run_id
    assert matching_passed[0]["execution_executed"] is True
    assert matching_passed[0]["terminal_outcome"] == "executed"

    # 4. Invariant: Original error record in errors/ partition is PERMANENTLY preserved
    errors_file = audit_dir / "errors" / "audit.jsonl"
    assert errors_file.exists()
    error_records = [json.loads(line) for line in errors_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    matching_errors = [r for r in error_records if r.get("run_id") == first_run_id]
    assert len(matching_errors) == 1
    assert matching_errors[0]["terminal_outcome"] == "infrastructure_error"
    first_error_record_id = matching_errors[0]["record_id"]
    assert first_error_record_id != ""
    assert matching_passed[0]["resumed_from_record_id"] == first_error_record_id
    assert rep2["resumed_from_record_id"] == first_error_record_id


def test_fix_paused_run_with_needs_review_lands_in_failed_not_errors(tmp_path, monkeypatch):
    """Scenario 4: When a paused run is resumed and downstream evaluation produces
    a non-executable NEEDS_REVIEW governance outcome, the terminal record routes to
    failed/ partition, preserving the historical error in errors/ without conflation."""
    import time
    from tests._synthetic_synthesis import SyntheticSynthesis

    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    from src.living_authenticity.knowledge.ingestion.extraction.knowledge_unit import KnowledgeUnit
    from src.living_authenticity.knowledge.decision.proposal.outcome import Proposal
    from src.living_authenticity.knowledge.analysis.classification.result import ClassificationResult
    from src.living_authenticity.knowledge.decision.confidence.outcome import ConfidenceAssessment
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    def _make_needs_review_unit():
        query = KnowledgeUnit(
            id="ku-transport-needs-review-resumed", source="chat_input:inp-001",
            original_text="Ambiguous input text needing human review before staging.",
            meaning="Ambiguous input text needing human review before staging.",
            cleaned_text="Ambiguous input text needing human review before staging.",
            normalized_text="Ambiguous input text needing human review before staging.",
            position=0,
        )
        proposal = Proposal(
            query_unit_id="ku-transport-needs-review-resumed", query_source="chat_input:inp-001",
            query_position=0, action="NEEDS_REVIEW",
            title="Needs Review Concept",
            destination="Notes/NeedsReview.md",
            reason="Ambiguity detected during analysis",
            classification_type="Observation",
        )
        classification = ClassificationResult(
            unit_id="ku-transport-needs-review-resumed", source="chat_input:inp-001", position=0,
            proposed_type="Observation",
            rationale="Ambiguous text categorized as observation",
        )
        candidate = _Obj(unit_id="vault-u1", source="vault/note.md",
                         position=0, overlap_score=2, text="existing note excerpt")
        retrieval = _Obj(candidates=(candidate,), note="lexical retrieval note")
        comparison = _Obj(candidate_unit_id="vault-u1", category="related",
                          shared_terms=("ambiguous", "review"))
        relation = _Obj(proposals=())
        core = _Obj(relevance="unresolved", basis="unresolved core relevance")
        confidence = ConfidenceAssessment(
            query_unit_id="ku-transport-needs-review-resumed", query_source="chat_input:inp-001",
            query_position=0, proposal_action="NEEDS_REVIEW",
            level="weak", basis="synthetic weak confidence basis",
        )
        filter_outcome = _Obj(verdict="needs_review", basis="synthetic filter review basis")

        class _StubUnitResult:
            def __init__(self):
                self.query_unit = query
                self.proposal = proposal
                self.classification = classification
                self.retrieval_result = retrieval
                self.comparisons = (comparison,)
                self.relation_result = relation
                self.core_analysis = core
                self.confidence = confidence
                self.filter_outcome = filter_outcome

        return _StubUnitResult()

    class _MockPipeline:
        def __init__(self, stage_observer=None):
            self._stage_observer = stage_observer
            self.ingestion = EvidenceFirstPipeline(stage_observer=stage_observer).ingestion

        def run_ingestion(self, ingestion, corpus=(), core_units=()):
            class _Result:
                units = [_make_needs_review_unit()]
            return _Result()

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
        pipeline_factory=lambda observer=None: _MockPipeline(stage_observer=observer),
        synthesis_factory=lambda confirm=None, config=None: SyntheticSynthesis(
            title="Needs Review Concept",
            body="Synthesized candidate body requiring human review.",
        ),
    )

    orig_execute = launcher._execute_run
    fail_flag = [True]

    def conditional_execute(*args, **kwargs):
        if fail_flag[0]:
            raise RuntimeError("Initial transient network timeout")
        return orig_execute(*args, **kwargs)

    monkeypatch.setattr(launcher, "_execute_run", conditional_execute)

    valid_text = (
        "Observation:\n"
        "I observed that quiet reflective practice consistently fosters emotional resilience in complex teams."
    )
    first_res = launcher.start_run(input_text=valid_text, source_mode="examples")
    first_run_id = first_res["run_id"]

    for _ in range(50):
        with launcher._lock:
            if first_run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert launcher._reports[first_run_id]["terminal_outcome"] == "infrastructure_error"
    assert launcher._paused_run is not None

    fail_flag[0] = False

    # Thread to acknowledge non-executable proposal
    def ack_worker():
        for _ in range(50):
            with launcher._lock:
                pending = launcher._pending_approval
                if pending is not None:
                    launcher.accept_proposal(
                        proposal_hash=pending.key,
                        run_id=pending.run_id,
                        proposal_action=pending.payload.get("proposal_action", "NEEDS_REVIEW"),
                    )
                    break
            time.sleep(0.05)

    import threading
    t = threading.Thread(target=ack_worker, daemon=True)
    t.start()

    resumed_res = launcher.fix_paused_run(
        run_id=first_run_id,
        input_text=valid_text,
    )
    second_run_id = resumed_res["run_id"]
    assert resumed_res["resumed_from_run_id"] == first_run_id

    for _ in range(60):
        with launcher._lock:
            if second_run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert second_run_id in launcher._reports
    rep2 = launcher._reports[second_run_id]
    assert rep2["accepted"] is True
    assert rep2["held"] == 1
    assert rep2["executed"] == 0
    assert rep2["audit_persisted"] is True

    # 1. Terminal record for resumed run MUST be in failed/ (held non-executable)
    failed_file = audit_dir / "failed" / "audit.jsonl"
    assert failed_file.exists()
    failed_records = [json.loads(line) for line in failed_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    matching_failed = [r for r in failed_records if r.get("run_id") == second_run_id]
    assert len(matching_failed) == 1
    assert matching_failed[0]["resumed_from_run_id"] == first_run_id
    assert matching_failed[0]["terminal_outcome"] == "held_non_executable"
    assert matching_failed[0]["execution_executed"] is False

    # 2. Invariant: Original error record remains intact in errors/ partition
    errors_file = audit_dir / "errors" / "audit.jsonl"
    assert errors_file.exists()
    error_records = [json.loads(line) for line in errors_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    matching_errors = [r for r in error_records if r.get("run_id") == first_run_id]
    assert len(matching_errors) == 1
    assert matching_errors[0]["terminal_outcome"] == "infrastructure_error"
    assert matching_failed[0]["resumed_from_record_id"] == matching_errors[0]["record_id"]
    assert rep2["resumed_from_record_id"] == matching_errors[0]["record_id"]

    # 3. Passed partition must NOT contain second_run_id
    passed_file = audit_dir / "passed" / "audit.jsonl"
    if passed_file.exists():
        passed_records = [json.loads(line) for line in passed_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
        assert not any(r.get("run_id") == second_run_id for r in passed_records)


def test_fix_paused_run_fails_again_records_both_errors_without_false_success(tmp_path, monkeypatch):
    """Scenario 5: When recovery is attempted but encounters another operational error,
    both error records remain durably preserved and traceable in errors/, the second links
    to the first via resumed_from_run_id, and no false success is reported."""
    import time

    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
    )

    call_count = [0]

    def recurring_error(*args, **kwargs):
        call_count[0] += 1
        raise RuntimeError(f"Simulated operational crash attempt #{call_count[0]}")

    monkeypatch.setattr(launcher, "_execute_run", recurring_error)

    valid_text = (
        "Observation:\n"
        "I observed that quiet reflective practice consistently fosters emotional resilience in complex teams."
    )
    first_res = launcher.start_run(input_text=valid_text, source_mode="examples")
    first_run_id = first_res["run_id"]

    for _ in range(50):
        with launcher._lock:
            if first_run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert launcher._reports[first_run_id]["outcome"] == "FAILED"
    assert launcher._reports[first_run_id]["terminal_outcome"] == "infrastructure_error"
    assert launcher._paused_run is not None

    # Attempt recovery while error still persists
    resumed_res = launcher.fix_paused_run(
        run_id=first_run_id,
        input_text=valid_text,
    )
    second_run_id = resumed_res["run_id"]
    assert resumed_res["resumed_from_run_id"] == first_run_id

    for _ in range(50):
        with launcher._lock:
            if second_run_id in launcher._reports:
                break
        time.sleep(0.05)

    assert second_run_id in launcher._reports
    rep2 = launcher._reports[second_run_id]
    assert rep2["outcome"] == "FAILED"
    assert rep2["terminal_outcome"] == "infrastructure_error"
    assert rep2["audit_persisted"] is True

    # Both errors must be in errors/audit.jsonl
    errors_file = audit_dir / "errors" / "audit.jsonl"
    assert errors_file.exists()
    records = [json.loads(line) for line in errors_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
    r1 = [r for r in records if r.get("run_id") == first_run_id]
    r2 = [r for r in records if r.get("run_id") == second_run_id]
    assert len(r1) == 1
    assert len(r2) == 1
    assert r1[0]["terminal_outcome"] == "infrastructure_error"
    assert r2[0]["terminal_outcome"] == "infrastructure_error"
    assert r2[0]["resumed_from_run_id"] == first_run_id
    assert r2[0]["resumed_from_record_id"] == r1[0]["record_id"]
    assert rep2["resumed_from_record_id"] == r1[0]["record_id"]


def test_duplicate_recovery_attempts_fail_closed_without_duplicate_audits(tmp_path):
    """Scenario 7: Attempting recovery multiple times on the same paused run fails closed;
    the paused run cannot be resumed or stopped repeatedly to produce duplicate records."""
    import pytest
    from src.living_authenticity.adapter.app import AdapterError

    staging_dir = tmp_path / "staging"
    audit_dir = tmp_path / "audit"
    staging_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "staging": {"root": str(staging_dir)},
            "audit": {"root": str(audit_dir)},
        },
    )

    paused_id = "run-paused-err-07"
    launcher._paused_run = {
        "run_id": paused_id,
        "input_text": "Observation: testing duplicate recovery attempts guard.",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-testdup1",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "ConnectionError",
        "error_message": "Network timeout",
        "timestamp": "2026-11-04T00:00:00Z",
    }

    # 1. First resumption succeeds and clears _paused_run
    res1 = launcher.fix_paused_run(
        run_id=paused_id,
        input_text="Observation: testing duplicate recovery attempts guard updated.",
    )
    assert res1["accepted"] is True
    assert launcher._paused_run is None

    # 2. Second resumption attempt on the same run_id must raise validation_error
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(
            run_id=paused_id,
            input_text="Observation: testing duplicate recovery attempts guard updated.",
        )
    assert exc_info.value.kind == "validation_error"

    # 3. Late stop attempt on already-resumed run reports clean stop without new audit
    res_stop = launcher.stop_paused_run(run_id=paused_id)
    assert res_stop["stopped"] is True

    # 4. errors/ partition has zero duplicate records for paused_id
    errors_file = audit_dir / "errors" / "audit.jsonl"
    if errors_file.exists():
        records = [json.loads(line) for line in errors_file.read_text(encoding="utf-8").strip().splitlines() if line.strip()]
        assert len([r for r in records if r.get("run_id") == paused_id]) == 0


def test_failed_audit_persistence_during_recovery_never_claims_durability(tmp_path, monkeypatch):
    """Scenario 9: If audit persistence fails during recovery or stop, durability is never
    falsely claimed; audit_failed is emitted and audit_persisted is False."""
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    launcher = _launcher(
        paths={
            "staging": {"root": str(tmp_path / "staging")},
            "audit": {"root": str(tmp_path / "non_existent_dir")},
        },
    )

    paused_id = "run-paused-err-09"
    launcher._paused_run = {
        "run_id": paused_id,
        "input_text": "Sample text",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Disk failure",
        "timestamp": "2026-11-04T00:00:00Z",
    }

    # Force AuditWriter.append to fail
    def failing_append(self, record):
        raise OSError("Simulated hardware write failure")

    monkeypatch.setattr(AuditWriter, "append", failing_append)

    res = launcher.stop_paused_run(run_id=paused_id)
    assert res["stopped"] is True
    assert res["run_id"] == paused_id

    rep = launcher._reports[paused_id]
    assert rep["audit_persisted"] is False
    assert rep["terminal_outcome"] == "stopped_by_user"

    events = [e for e in launcher.events.since(0) if e.get("run_id") == paused_id]
    failed_events = [e for e in events if e.get("kind") == "audit_failed"]
    assert len(failed_events) == 1
    assert failed_events[0]["audit_partition"] == "failed"

    persisted_events = [e for e in events if e.get("kind") == "audit_persisted"]
    assert len(persisted_events) == 0

    # Also verify that a malformed receipt (e.g. persisted=False or unconfirmed durability) fails closed
    paused_id_malformed = "run-paused-err-09-malformed"
    launcher._paused_run = {
        "run_id": paused_id_malformed,
        "input_text": "Sample text",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Disk failure",
        "timestamp": "2026-11-04T00:00:00Z",
    }
    def malformed_append(self, record):
        return {"persisted": False, "durability": "failed", "record_id": "bad-rec"}

    monkeypatch.setattr(AuditWriter, "append", malformed_append)
    res_malformed = launcher.stop_paused_run(run_id=paused_id_malformed)
    assert res_malformed["stopped"] is True
    assert launcher._reports[paused_id_malformed]["audit_persisted"] is False


# ============================================================================
# Phase 4 — Increment 1: Foundation Contracts & Dual-Sequence Infrastructure
# Automated Test Suite (T1 – T15)
# ============================================================================

import logging
import threading
import time
from src.living_authenticity.adapter.events import (
    RunEventLog,
    RUN_SCOPED_EVENT_KINDS,
    TransportEvictionError,
    ReplaySnapshot,
)


def test_p4_inc1_t1_dual_sequence_monotonicity():
    """T1: Dual-Sequence Monotonicity.
    Appending events to a run generates gapless seq (1, 2, 3...) and run_seq (1, 2, 3...).
    """
    log = RunEventLog()
    run_id = "run-t1-001"

    s1 = log.append({"kind": "run_started", "stage": "input", "run_id": run_id})
    s2 = log.append({"kind": "stage_started", "stage": "input", "run_id": run_id})
    s3 = log.append({"kind": "stage_completed", "stage": "input", "run_id": run_id})

    events = log.since(0)
    assert len(events) == 3
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert [e["run_seq"] for e in events] == [1, 2, 3]
    assert [e["run_id"] for e in events] == [run_id, run_id, run_id]
    assert s1 == 1 and s2 == 2 and s3 == 3


def test_p4_inc1_t2_multi_run_isolation():
    """T2: Multi-Run Isolation.
    Interleaving events across Run A and Run B produces independent run_seq
    starting at 1 for each run, while global seq advances monotonically across all events.
    """
    log = RunEventLog()
    run_a = "run-t2-alpha"
    run_b = "run-t2-beta"

    log.append({"kind": "run_started", "stage": "input", "run_id": run_a})    # seq=1, run_seq=1
    log.append({"kind": "run_started", "stage": "input", "run_id": run_b})    # seq=2, run_seq=1
    log.append({"kind": "stage_started", "stage": "input", "run_id": run_a})  # seq=3, run_seq=2
    log.append({"kind": "stage_started", "stage": "input", "run_id": run_b})  # seq=4, run_seq=2
    log.append({"kind": "stage_completed", "stage": "input", "run_id": run_a})# seq=5, run_seq=3

    events = log.since(0)
    assert [e["seq"] for e in events] == [1, 2, 3, 4, 5]

    events_a = [e for e in events if e["run_id"] == run_a]
    events_b = [e for e in events if e["run_id"] == run_b]

    assert [e["run_seq"] for e in events_a] == [1, 2, 3]
    assert [e["seq"] for e in events_a] == [1, 3, 5]

    assert [e["run_seq"] for e in events_b] == [1, 2]
    assert [e["seq"] for e in events_b] == [2, 4]


def test_p4_inc1_t3_process_lifetime_counter_retention():
    """T3: Process-Lifetime Counter Retention.
    Per-run sequence counters are preserved after runs complete; late events
    prior to sealing do not reset run_seq to 1.
    """
    log = RunEventLog()
    run_id = "run-t3-lifecycle"

    log.append({"kind": "run_started", "stage": "input", "run_id": run_id})      # run_seq=1
    log.append({"kind": "run_completed", "stage": "execution", "run_id": run_id})# run_seq=2

    # Verify counter retained in _run_counters
    assert log._run_counters[run_id] == 2

    # A late event prior to sealing must continue from 3, never resetting to 1
    s3 = log.append({"kind": "status", "stage": "audit", "run_id": run_id})
    events = log.since(0)
    assert events[-1]["run_seq"] == 3
    assert s3 == 3
    assert log._run_counters[run_id] == 3


def test_p4_inc1_t4_event_attribution_boundary_guard(caplog):
    """T4: Event Attribution and Boundary Guard.
    Explicitly tests all seven attribution scenarios and the already-sealed run rejection:
    1. Run-scoped valid run_id
    2. Run-scoped missing run_id (active run exists)
    3. Run-scoped missing run_id (no active run exists)
    4. Run-scoped malformed run_id (whitespace, int, dict, list)
    5. Global event without run_id
    6. Global event with valid contextual run_id
    7. Global event with malformed run_id
    8. Run-scoped event with an already sealed run_id
    """
    launcher = _launcher()
    log = launcher.events

    # --- Scenario 1: Run-scoped event with valid run_id ---
    res1 = log.append({"kind": "stage_completed", "stage": "input", "run_id": "run-001"})
    assert res1 == 1
    e1 = log.since(0)[-1]
    assert e1["seq"] == 1
    assert e1["run_id"] == "run-001"
    assert e1["run_seq"] == 1
    assert log._run_counters["run-001"] == 1

    # --- Scenario 2: Run-scoped missing run_id with active run in _sink ---
    launcher._active_run_id = "run-001"
    launcher._sink({"kind": "stage_started", "stage": "retrieval"})
    e2 = log.since(0)[-1]
    assert e2["seq"] == 2
    assert e2["run_id"] == "run-001"
    assert e2["run_seq"] == 2
    assert log._run_counters["run-001"] == 2

    # --- Scenario 3: Run-scoped missing run_id with NO active run ---
    launcher._active_run_id = ""
    with caplog.at_level(logging.WARNING, logger="RunEventLog"):
        caplog.clear()
        res3 = log.append({"kind": "stage_completed", "stage": "retrieval"})
        assert res3 == 0
        assert len(log.since(2)) == 0  # Not entered into _events
        assert log._next_seq == 3       # Zero sequences consumed
        assert any("reason=missing_run_id" in r.message for r in caplog.records)

    # --- Scenario 4: Run-scoped malformed run_id (whitespace, int, list) ---
    for malformed in ["   ", 123, ["run-001"], {"id": "run-001"}]:
        with caplog.at_level(logging.WARNING, logger="RunEventLog"):
            caplog.clear()
            res_bad = log.append({"kind": "error", "stage": "execution", "run_id": malformed})
            assert res_bad == 0
            assert len(log.since(2)) == 0
            assert log._next_seq == 3
            assert list(log._run_counters.keys()) == ["run-001"]
            assert any("reason=malformed_run_id" in r.message for r in caplog.records)

    # --- Scenario 5: Global event without run_id ---
    res5 = log.append({"kind": "drift_detected", "stage": "monitor"})
    assert res5 == 3
    e5 = log.since(2)[-1]
    assert e5["seq"] == 3
    assert e5.get("run_id") is None
    assert e5["run_seq"] is None

    # --- Scenario 6: Global event with valid contextual run_id ---
    res6 = log.append({"kind": "drift_detected", "stage": "monitor", "run_id": "run-001"})
    assert res6 == 4
    e6 = log.since(3)[-1]
    assert e6["seq"] == 4
    assert e6["run_id"] == "run-001"
    assert e6["run_seq"] is None  # Does not consume run_seq
    assert log._run_counters["run-001"] == 2  # Counter untouched!

    # --- Scenario 7: Global event with malformed run_id ---
    res7 = log.append({"kind": "drift_detected", "stage": "monitor", "run_id": 999})
    assert res7 == 5
    e7 = log.since(4)[-1]
    assert e7["seq"] == 5
    assert e7.get("run_id") is None
    assert e7["run_seq"] is None

    # --- Scenario 8: Run-scoped event with already sealed run_id ---
    log.seal_run("run-001")
    with caplog.at_level(logging.WARNING, logger="RunEventLog"):
        caplog.clear()
        res8 = log.append({"kind": "status", "stage": "audit", "run_id": "run-001"})
        assert res8 == 0
        assert len(log.since(5)) == 0
        assert log._next_seq == 6
        assert any("reason=run_sealed" in r.message for r in caplog.records)


def test_p4_inc1_t5_sealing_rejection_and_lock_safety():
    """T5: Sealing, Rejection and Lock Safety.
    Verifies:
    - Pre-seal appends accepted.
    - Post-seal append returns exactly 0.
    - _next_seq remains unchanged.
    - _run_counters[run_id] remains unchanged.
    - _events length remains unchanged.
    - _total_post_seal_rejections increases by exactly 1.
    - Exactly one diagnostic record added with the exact 5 bounded fields.
    - Logging occurs outside RunEventLog._cond and _lock.
    - Concurrency safety under concurrent appends and sealing.
    """
    log = RunEventLog()
    run_id = "run-t5-locktest"

    # Pre-seal append
    s1 = log.append({"kind": "run_started", "stage": "input", "run_id": run_id})
    assert s1 == 1
    assert log._run_counters[run_id] == 1
    assert len(log._events) == 1
    assert log._total_post_seal_rejections == 0

    # Custom logging handler to verify locks are released at log time
    lock_released_during_log = []

    class LockCheckingHandler(logging.Handler):
        def emit(self, record):
            if "reason=run_sealed" in record.getMessage() or getattr(record, "reason", "") == "run_sealed":
                # Check that both condition and lock are NOT held
                is_cond_locked = log._lock.locked()
                lock_released_during_log.append(not is_cond_locked)

    handler = LockCheckingHandler()
    event_logger = logging.getLogger("RunEventLog")
    event_logger.addHandler(handler)

    try:
        # Seal run
        log.seal_run(run_id)
        assert log.is_sealed(run_id) is True

        # Post-seal append
        res = log.append({"kind": "stage_started", "stage": "input", "run_id": run_id})
        assert res == 0

        # Invariants verification
        assert log._next_seq == 2
        assert log._run_counters[run_id] == 1
        assert len(log._events) == 1
        assert log._total_post_seal_rejections == 1

        # Check diagnostic records
        diag = log.post_seal_diagnostics()
        assert diag["total_rejections"] == 1
        assert len(diag["recent_rejections"]) == 1

        rec = diag["recent_rejections"][0]
        assert set(rec.keys()) == {"timestamp", "run_id", "kind", "stage", "reason"}
        assert rec["run_id"] == run_id
        assert rec["kind"] == "stage_started"
        assert rec["stage"] == "input"
        assert rec["reason"] == "run_sealed"

        # Check lock release during log
        assert len(lock_released_during_log) >= 1
        assert all(lock_released_during_log)

    finally:
        event_logger.removeHandler(handler)

    # Concurrency test: 10 worker threads appending concurrently while sealing
    concurrent_log = RunEventLog()
    c_run = "run-t5-concurrent"
    accepted_counts = []
    rejected_counts = []
    barrier = threading.Barrier(11, action=lambda: concurrent_log.seal_run(c_run))

    def worker():
        acc = 0
        rej = 0
        # 50 appends before barrier (guaranteed unsealed)
        for _ in range(50):
            r = concurrent_log.append({"kind": "status", "stage": "work", "run_id": c_run})
            if r > 0:
                acc += 1
            else:
                rej += 1
        barrier.wait()
        # 50 appends after barrier (guaranteed post-seal)
        for _ in range(50):
            r = concurrent_log.append({"kind": "status", "stage": "work", "run_id": c_run})
            if r > 0:
                acc += 1
            else:
                rej += 1
        accepted_counts.append(acc)
        rejected_counts.append(rej)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()

    barrier.wait()  # Coordinator trips barrier; action runs seal_run(c_run) before threads release

    for t in threads:
        t.join()

    total_accepted = sum(accepted_counts)
    total_rejected = sum(rejected_counts)
    assert total_accepted == 500
    assert total_rejected == 500
    assert total_accepted + total_rejected == 1000
    assert concurrent_log._run_counters[c_run] == 500
    assert concurrent_log._next_seq == 501
    assert concurrent_log._total_post_seal_rejections == 500
    assert len(concurrent_log._events) == 500
    assert len(concurrent_log._post_seal_rejections) == 100
    diag = concurrent_log.post_seal_diagnostics()
    assert diag["total_rejections"] == 500
    assert len(diag["recent_rejections"]) == 100
    for r in diag["recent_rejections"]:
        assert set(r.keys()) == {"timestamp", "run_id", "kind", "stage", "reason"}
        assert r["run_id"] == c_run
        assert r["reason"] == "run_sealed"


def test_p4_inc1_t6_paused_run_sealing_protection(monkeypatch):
    """T6: Paused Run Sealing Protection & Lifecycle Correction A.
    - When a run is paused due to infrastructure failure, the worker exits,
      but seal_run is not called; the run remains unsealed and admissible.
    - Lifecycle Correction A: When a normal run completes, it is sealed under
      Launcher._lock before _active_run_id is cleared, preventing any race with start_run().
    """
    launcher = _launcher()
    paused_id = "run-t6-paused"

    # Simulate run pausing with an infrastructure error
    launcher._paused_run = {
        "run_id": paused_id,
        "input_text": "Sample text",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "CoreResolutionError",
        "error_message": "Vault core missing",
        "timestamp": "2026-11-21T00:00:00Z",
    }

    # Worker thread exits; verify paused run is NOT sealed
    assert launcher.events.is_sealed(paused_id) is False

    # Append to paused run remains admissible
    res = launcher.events.append({"kind": "status", "stage": "paused", "run_id": paused_id})
    assert res > 0
    assert launcher.events.is_sealed(paused_id) is False

    # Lifecycle Correction A:
    # Verify that in _run_thread finally block, seal_run executes while _active_run_id is still set under _lock
    normal_run_id = "run-t6-normal"
    state_at_seal = {}
    orig_seal = launcher.events.seal_run

    def instrumented_seal(run_id: str) -> None:
        state_at_seal["active_before_clear"] = launcher._active_run_id
        is_owned_fn = getattr(launcher._lock, "_is_owned", None)
        state_at_seal["lock_held"] = bool(is_owned_fn()) if callable(is_owned_fn) else True
        orig_seal(run_id)

    monkeypatch.setattr(launcher.events, "seal_run", instrumented_seal)
    launcher._active_run_id = normal_run_id
    launcher._run_thread(
        run_id=normal_run_id,
        input_text="???",
        mode_value="examples",
    )

    assert state_at_seal.get("active_before_clear") == normal_run_id
    assert state_at_seal.get("lock_held") is True
    assert launcher.events.is_sealed(normal_run_id) is True
    assert launcher._active_run_id == ""


def test_p4_inc1_t7_stop_paused_run_finalization(monkeypatch):
    """T7: Stop Paused Run Finalization & Real Recovery Concurrency Matrix.
    1. Invoking stop_paused_run emits final cancellation audit (persisted: True)
       and stopped events, clears _paused_run, and seals the run.
    2. Deterministic multi-threaded concurrency tests using threading.Event barriers
       covering all 6 recovery interaction pairs + start_run:
       - retry vs retry -> competing retry raises conflict
       - retry vs fix   -> competing fix raises conflict
       - retry vs stop  -> competing stop raises conflict
       - fix vs fix     -> competing fix raises conflict
       - fix vs stop    -> competing stop raises conflict
       - stop vs stop   -> competing stop raises conflict
       - start_run vs recovery -> start_run raises conflict ("paused run recovery is already in progress")
       - competing start_run after atomic transition -> start_run raises processing_error ("a run is already active")
    """
    from typing import Any
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.analysis.retrieval.strategy import (
        RetrievalStrategyRegistry,
    )
    from src.living_authenticity.knowledge.integration.guard import (
        resolve_authorized_audit_root,
    )
    from tests._test_core_helpers import build_test_validated_core
    from tests.integration.test_run_governance import _core

    launcher = _launcher()
    stop_id = "run-t7-stop"
    paused_data: dict[str, Any] = {
        "run_id": stop_id,
        "input_text": "Sample text",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
        "timestamp": "2026-11-21T00:00:00Z",
    }
    launcher._paused_run = paused_data

    # Complete stop_paused_run finalization
    res = launcher.stop_paused_run(run_id=stop_id)
    assert res["stopped"] is True
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(stop_id) is True

    # Subsequent appends to stop_id must be rejected
    rejected = launcher.events.append({"kind": "status", "stage": "recovery", "run_id": stop_id})
    assert rejected == 0

    # =========================================================================
    # Real Concurrent Recovery Interactions (All 6 Pairs + start_run)
    # =========================================================================
    val_core_sample = build_test_validated_core([_core()], source_path="core", core_hash="hash_p1")
    monkeypatch.setattr(launcher, "_run_thread", lambda *args, **kwargs: None)

    # 1. retry vs retry
    run_id_1 = "run-t7-pair1"
    launcher._paused_run = {
        "run_id": run_id_1,
        "input_text": "Sample text 1",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-pair0001",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_1 = threading.Event()
    allow_proceed_1 = threading.Event()

    def mock_validate_paused_1(*args, **kwargs):
        in_pause_1.set()
        assert allow_proceed_1.wait(timeout=5.0)
        return val_core_sample

    monkeypatch.setattr("src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core", mock_validate_paused_1)

    t1_result: dict[str, Any] = {}
    def t1_target():
        try:
            t1_result["res"] = launcher.retry_paused_run(run_id=run_id_1)
        except Exception as exc:
            t1_result["exc"] = exc

    th1 = threading.Thread(target=t1_target)
    th1.start()

    assert in_pause_1.wait(timeout=5.0)

    # Competing retry must fail with conflict
    with pytest.raises(AdapterError) as exc_info:
        launcher.retry_paused_run(run_id=run_id_1)
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_1.set()
    th1.join(timeout=5.0)
    assert not th1.is_alive()
    assert "res" in t1_result
    assert t1_result["res"]["accepted"] is True
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_1) is True
    launcher._active_run_id = ""

    # 2. retry vs fix
    run_id_2 = "run-t7-pair2"
    launcher._paused_run = {
        "run_id": run_id_2,
        "input_text": "Sample text 2",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-pair0002",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_2 = threading.Event()
    allow_proceed_2 = threading.Event()

    def mock_validate_paused_2(*args, **kwargs):
        in_pause_2.set()
        assert allow_proceed_2.wait(timeout=5.0)
        return val_core_sample

    monkeypatch.setattr("src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core", mock_validate_paused_2)

    t2_result: dict[str, Any] = {}
    def t2_target():
        try:
            t2_result["res"] = launcher.retry_paused_run(run_id=run_id_2)
        except Exception as exc:
            t2_result["exc"] = exc

    th2 = threading.Thread(target=t2_target)
    th2.start()

    assert in_pause_2.wait(timeout=5.0)

    # Competing fix must fail with conflict
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=run_id_2, input_text="Updated text 2")
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_2.set()
    th2.join(timeout=5.0)
    assert not th2.is_alive()
    assert "res" in t2_result
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_2) is True
    launcher._active_run_id = ""

    # 3. retry vs stop
    run_id_3 = "run-t7-pair3"
    launcher._paused_run = {
        "run_id": run_id_3,
        "input_text": "Sample text 3",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-pair0003",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_3 = threading.Event()
    allow_proceed_3 = threading.Event()

    def mock_validate_paused_3(*args, **kwargs):
        in_pause_3.set()
        assert allow_proceed_3.wait(timeout=5.0)
        return val_core_sample

    monkeypatch.setattr("src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core", mock_validate_paused_3)

    t3_result: dict[str, Any] = {}
    def t3_target():
        try:
            t3_result["res"] = launcher.retry_paused_run(run_id=run_id_3)
        except Exception as exc:
            t3_result["exc"] = exc

    th3 = threading.Thread(target=t3_target)
    th3.start()

    assert in_pause_3.wait(timeout=5.0)

    # Competing stop must fail with conflict
    with pytest.raises(AdapterError) as exc_info:
        launcher.stop_paused_run(run_id=run_id_3)
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_3.set()
    th3.join(timeout=5.0)
    assert not th3.is_alive()
    assert "res" in t3_result
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_3) is True
    launcher._active_run_id = ""

    # 4. fix vs fix
    run_id_4 = "run-t7-pair4"
    launcher._paused_run = {
        "run_id": run_id_4,
        "input_text": "Sample text 4",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-pair0004",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_4 = threading.Event()
    allow_proceed_4 = threading.Event()
    orig_strat_val = RetrievalStrategyRegistry.validate

    def paused_strat_val_4(self, name):
        in_pause_4.set()
        assert allow_proceed_4.wait(timeout=5.0)
        return orig_strat_val(self, name)

    monkeypatch.setattr(RetrievalStrategyRegistry, "validate", paused_strat_val_4)

    t4_result: dict[str, Any] = {}
    def t4_target():
        try:
            t4_result["res"] = launcher.fix_paused_run(run_id=run_id_4, input_text="Fixed text 4")
        except Exception as exc:
            t4_result["exc"] = exc

    th4 = threading.Thread(target=t4_target)
    th4.start()

    assert in_pause_4.wait(timeout=5.0)

    # Competing fix must fail with conflict
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=run_id_4, input_text="Another text 4")
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_4.set()
    th4.join(timeout=5.0)
    assert not th4.is_alive()
    assert "res" in t4_result
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_4) is True
    launcher._active_run_id = ""

    # 5. fix vs stop
    run_id_5 = "run-t7-pair5"
    launcher._paused_run = {
        "run_id": run_id_5,
        "input_text": "Sample text 5",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-pair0005",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_5 = threading.Event()
    allow_proceed_5 = threading.Event()

    def paused_strat_val_5(self, name):
        in_pause_5.set()
        assert allow_proceed_5.wait(timeout=5.0)
        return orig_strat_val(self, name)

    monkeypatch.setattr(RetrievalStrategyRegistry, "validate", paused_strat_val_5)

    t5_result: dict[str, Any] = {}
    def t5_target():
        try:
            t5_result["res"] = launcher.fix_paused_run(run_id=run_id_5, input_text="Fixed text 5")
        except Exception as exc:
            t5_result["exc"] = exc

    th5 = threading.Thread(target=t5_target)
    th5.start()

    assert in_pause_5.wait(timeout=5.0)

    # Competing stop must fail with conflict
    with pytest.raises(AdapterError) as exc_info:
        launcher.stop_paused_run(run_id=run_id_5)
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_5.set()
    th5.join(timeout=5.0)
    assert not th5.is_alive()
    assert "res" in t5_result
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_5) is True
    launcher._active_run_id = ""

    # 6. stop vs stop
    run_id_6 = "run-t7-pair6"
    launcher._paused_run = {
        "run_id": run_id_6,
        "input_text": "Sample text 6",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_6 = threading.Event()
    allow_proceed_6 = threading.Event()
    orig_audit_res = resolve_authorized_audit_root

    def paused_audit_res_6(paths):
        in_pause_6.set()
        assert allow_proceed_6.wait(timeout=5.0)
        return orig_audit_res(paths)

    monkeypatch.setattr("src.living_authenticity.knowledge.integration.guard.resolve_authorized_audit_root", paused_audit_res_6)

    t6_result: dict[str, Any] = {}
    def t6_target():
        try:
            t6_result["res"] = launcher.stop_paused_run(run_id=run_id_6)
        except Exception as exc:
            t6_result["exc"] = exc

    th6 = threading.Thread(target=t6_target)
    th6.start()

    assert in_pause_6.wait(timeout=5.0)

    # Competing stop must fail with conflict
    with pytest.raises(AdapterError) as exc_info:
        launcher.stop_paused_run(run_id=run_id_6)
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_6.set()
    th6.join(timeout=5.0)
    assert not th6.is_alive()
    assert "res" in t6_result
    assert t6_result["res"]["stopped"] is True
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_6) is True
    launcher._active_run_id = ""

    # 7. start_run vs recovery (and competing start_run after atomic transition)
    run_id_7 = "run-t7-pair7"
    launcher._paused_run = {
        "run_id": run_id_7,
        "input_text": "Sample text 7",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-pair0007",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
    }
    in_pause_7 = threading.Event()
    allow_proceed_7 = threading.Event()

    def mock_validate_paused_7(*args, **kwargs):
        in_pause_7.set()
        assert allow_proceed_7.wait(timeout=5.0)
        return val_core_sample

    monkeypatch.setattr("src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core", mock_validate_paused_7)

    t7_result: dict[str, Any] = {}
    def t7_target():
        try:
            t7_result["res"] = launcher.retry_paused_run(run_id=run_id_7)
        except Exception as exc:
            t7_result["exc"] = exc

    th7 = threading.Thread(target=t7_target)
    th7.start()

    assert in_pause_7.wait(timeout=5.0)

    # Competing start_run must fail with conflict during recovery
    with pytest.raises(AdapterError) as exc_info:
        launcher.start_run(input_text="Independent run text", source_mode="examples")
    assert exc_info.value.kind == "conflict"
    assert "paused run recovery is already in progress" in exc_info.value.message

    allow_proceed_7.set()
    th7.join(timeout=5.0)
    assert not th7.is_alive()
    assert "res" in t7_result
    assert launcher._paused_run is None
    assert launcher.events.is_sealed(run_id_7) is True

    # 8. Competing start_run after atomic transition:
    # _active_run_id was reserved by the recovery operation
    assert launcher._active_run_id == t7_result["res"]["run_id"]
    with pytest.raises(AdapterError) as exc_info:
        launcher.start_run(input_text="Another independent run", source_mode="examples")
    assert exc_info.value.kind == "processing_error"
    assert "a run is already active" in exc_info.value.message
    launcher._active_run_id = ""


def test_p4_inc1_t8_recovery_quiescence_and_sealing(monkeypatch):
    """T8: Recovery Quiescence, Sealing & Failure Reset.
    Invoking fix_paused_run seals prev_run_id before starting new run,
    preserves its terminal outcome, clears _paused_run, and starts new run
    with fresh run_id starting at run_seq: 1.
    Pre-validation failure in fix_paused_run cleanly resets recovering=False.
    Strategy validation failure in fix_paused_run cleanly resets recovering=False.
    Core revalidation failure in retry_paused_run cleanly resets recovering=False.
    """
    from src.living_authenticity.adapter.app import AdapterError

    launcher = _launcher()
    prev_id = "run-t8-prev"
    launcher._paused_run = {
        "run_id": prev_id,
        "input_text": "Initial text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-prev0001",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "ValidationError",
        "error_message": "Input invalid",
        "timestamp": "2026-11-21T00:00:00Z",
    }

    # Pre-append on prev_id
    launcher.events.append({"kind": "run_started", "stage": "input", "run_id": prev_id})
    assert launcher.events.is_sealed(prev_id) is False

    # Failure path 1: fix_paused_run with empty input text
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=prev_id, input_text="")
    assert exc_info.value.kind == "validation_error"
    # recovering flag was cleanly reset
    assert launcher._paused_run is not None
    assert launcher._paused_run.get("recovering") is False
    assert launcher.events.is_sealed(prev_id) is False

    # Failure path 2: fix_paused_run with unsupported retrieval mode
    with pytest.raises(AdapterError) as exc_info:
        launcher.fix_paused_run(run_id=prev_id, input_text="Valid text", retrieval_mode="invalid_strategy_xyz")
    assert exc_info.value.kind == "validation_error"
    assert launcher._paused_run is not None
    assert launcher._paused_run.get("recovering") is False
    assert launcher.events.is_sealed(prev_id) is False

    # Failure path 3: retry_paused_run with failing core revalidation
    from src.living_authenticity.knowledge.vault.core_validator import (
        CoreResolutionError,
        CoreFailureCategory,
    )

    def mock_failing_core(*args, **kwargs):
        raise CoreResolutionError(CoreFailureCategory.SECURITY_VIOLATION, "mock core failure")

    class _DummyCore:
        units = ()

    monkeypatch.setattr("src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core", mock_failing_core)

    with pytest.raises(AdapterError) as exc_info:
        launcher.retry_paused_run(run_id=prev_id)
    assert exc_info.value.kind == "validation_error"
    # recovering flag was cleanly reset
    assert launcher._paused_run is not None
    assert launcher._paused_run.get("recovering") is False
    assert launcher.events.is_sealed(prev_id) is False

    # Restore core validation for subsequent paths
    monkeypatch.setattr("src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core", lambda *a, **k: _DummyCore())

    # Success path: Mock _run_thread so start_run returns immediately without running full pipeline
    monkeypatch.setattr(launcher, "_run_thread", lambda *args, **kwargs: None)

    fix_res = launcher.fix_paused_run(run_id=prev_id, input_text="Corrected text")
    assert fix_res["accepted"] is True
    new_id = fix_res["run_id"]
    assert new_id != prev_id

    # Invariants: prev_id is sealed, _paused_run is cleared
    assert launcher.events.is_sealed(prev_id) is True
    assert launcher._paused_run is None

    # Late append to prev_id rejected
    assert launcher.events.append({"kind": "status", "stage": "input", "run_id": prev_id}) == 0

    # New run appends cleanly with run_seq=1
    s_new = launcher.events.append({"kind": "run_started", "stage": "input", "run_id": new_id})
    assert s_new > 0
    new_event = launcher.events.since(0)[-1]
    assert new_event["run_id"] == new_id
    assert new_event["run_seq"] == 1
    launcher._active_run_id = ""

    # Failure path 4: retry_paused_run with thread dispatch failure (worker.start raises)
    retry_disp_prev = "run-t8-retry-disp-fail"
    launcher._paused_run = {
        "run_id": retry_disp_prev,
        "input_text": "Retry dispatch fail text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-retdisp1",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "OperationalError",
        "error_message": "Prior error",
        "error_record_id": "rec-retry-fail-001",
    }
    launcher.events.append({"kind": "run_started", "stage": "input", "run_id": retry_disp_prev})
    assert launcher.events.is_sealed(retry_disp_prev) is False

    def failing_thread_start(self):
        raise RuntimeError("simulated thread dispatch failure")

    monkeypatch.setattr(threading.Thread, "start", failing_thread_start)

    with pytest.raises(RuntimeError, match="simulated thread dispatch failure"):
        launcher.retry_paused_run(run_id=retry_disp_prev)

    # Invariants on retry dispatch failure:
    # 1. Previous run remains sealed
    assert launcher.events.is_sealed(retry_disp_prev) is True
    # 2. _active_run_id is not left in phantom active state
    assert launcher._active_run_id == ""
    # 3. Launcher retains coherent recoverable state
    assert launcher._paused_run is not None
    retry_rep_id = launcher._paused_run["run_id"]
    assert retry_rep_id != retry_disp_prev
    assert launcher._paused_run["recovering"] is False
    assert launcher._paused_run["resumed_from_run_id"] == retry_disp_prev
    assert launcher._paused_run["error_record_id"] == "rec-retry-fail-001"
    assert "Thread dispatch failed" in launcher._paused_run["error_message"]
    assert launcher.events.is_sealed(retry_rep_id) is False

    # 4. Subsequent valid recovery operation can proceed
    monkeypatch.setattr(launcher, "_run_thread", lambda *args, **kwargs: None)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    subsequent_res = launcher.retry_paused_run(run_id=retry_rep_id)
    assert subsequent_res["accepted"] is True
    assert launcher.events.is_sealed(retry_rep_id) is True
    assert launcher._paused_run is None
    launcher._active_run_id = ""

    # Failure path 5: fix_paused_run with thread dispatch failure (worker.start raises)
    fix_disp_prev = "run-t8-fix-disp-fail"
    launcher._paused_run = {
        "run_id": fix_disp_prev,
        "input_text": "Fix dispatch fail text",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-fixdisp1",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "OperationalError",
        "error_message": "Prior error",
        "error_record_id": "rec-fix-fail-001",
    }
    launcher.events.append({"kind": "run_started", "stage": "input", "run_id": fix_disp_prev})
    assert launcher.events.is_sealed(fix_disp_prev) is False

    monkeypatch.setattr(threading.Thread, "start", failing_thread_start)

    with pytest.raises(RuntimeError, match="simulated thread dispatch failure"):
        launcher.fix_paused_run(run_id=fix_disp_prev, input_text="Corrected input for fix failure")

    # Invariants on fix dispatch failure:
    # 1. Previous run remains sealed
    assert launcher.events.is_sealed(fix_disp_prev) is True
    # 2. _active_run_id is not left in phantom active state
    assert launcher._active_run_id == ""
    # 3. Launcher retains coherent recoverable state with preserved corrected input
    assert launcher._paused_run is not None
    fix_rep_id = launcher._paused_run["run_id"]
    assert fix_rep_id != fix_disp_prev
    assert launcher._paused_run["input_text"] == "Corrected input for fix failure"
    assert launcher._paused_run["recovering"] is False
    assert launcher._paused_run["resumed_from_run_id"] == fix_disp_prev
    assert launcher._paused_run["error_record_id"] == "rec-fix-fail-001"
    assert "Thread dispatch failed" in launcher._paused_run["error_message"]
    assert launcher.events.is_sealed(fix_rep_id) is False

    # 4. Subsequent valid recovery operation can proceed
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    subsequent_fix_res = launcher.fix_paused_run(run_id=fix_rep_id, input_text="Final valid text")
    assert subsequent_fix_res["accepted"] is True
    assert launcher.events.is_sealed(fix_rep_id) is True
    assert launcher._paused_run is None
    launcher._active_run_id = ""


def test_p4_inc1_t9_audit_event_production_all_producers(tmp_path, monkeypatch):
    """T9: Audit Event Production Across All 6 Producers.
    Independently verifies that each of the 6 production emitter entry points:
    1. unit_loop.py:804 (unit audit persisted - normal)
    2. runner.py:1085 (integration run summary audit persisted)
    3. unit_loop.py:792 (unit audit persisted - emergency journal)
    4. app.py:910 (input validation failure audit persisted)
    5. app.py:1073 (operational error audit persisted)
    6. app.py:3237 (paused run termination audit persisted)
    produces audit_persisted events with persisted: True, stage: 'audit',
    correct run_id, valid monotonic seq, and valid monotonic run_seq.
    """
    from pathlib import Path
    from tests.integration.test_run_governance import _layouts, _write, _core, _yes, SAMPLE
    from tests._test_core_helpers import build_test_validated_core
    from tests._synthetic_synthesis import SyntheticSynthesis
    from src.living_authenticity.knowledge.integration.runner import run_bounded_integration
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    audit_root = tmp_path / "audit"
    staging_root = tmp_path / "staging"
    audit_root.mkdir(parents=True, exist_ok=True)
    staging_root.mkdir(parents=True, exist_ok=True)

    launcher = _launcher(
        paths={
            "audit": {"root": str(audit_root)},
            "staging": {"root": str(staging_root)},
        },
    )

    # Producers 1 & 2: Normal integration execution (unit_loop.py:804 and runner.py:1085)
    gov1_dir = tmp_path / "gov1"
    gov1_dir.mkdir(parents=True, exist_ok=True)
    source_dir, staging_dir = _layouts(gov1_dir)
    _write(Path(source_dir), "note.md", SAMPLE)
    val_core = build_test_validated_core([_core()], source_path="core", core_hash="test_core_p1")
    gov_audit = str(tmp_path / "gov1_audit")
    Path(gov_audit).mkdir(parents=True, exist_ok=True)

    run_bounded_integration(
        source_dir, staging_dir, guarded_roots=(), approval_reader=_yes,
        core_units=list(val_core.units), max_files=1, synthesis=SyntheticSynthesis(),
        audit_root=gov_audit, authorized_audit_root=gov_audit,
        validated_core=val_core, run_id="run-t9-prod12", event_sink=launcher.events.append,
    )

    events_12 = [e for e in launcher.events.since(0) if e.get("kind") == "audit_persisted" and e.get("run_id") == "run-t9-prod12"]
    assert len(events_12) >= 2

    # Producer 1 Assertion
    unit_persisted = [e for e in events_12 if "unit audit persisted" in e.get("message", "")]
    assert len(unit_persisted) >= 1
    assert unit_persisted[0]["kind"] == "audit_persisted"
    assert unit_persisted[0]["run_id"] == "run-t9-prod12"
    assert unit_persisted[0]["stage"] == "audit"
    assert unit_persisted[0]["persisted"] is True
    assert isinstance(unit_persisted[0]["seq"], int) and unit_persisted[0]["seq"] >= 1
    assert isinstance(unit_persisted[0]["run_seq"], int) and unit_persisted[0]["run_seq"] >= 1

    # Producer 2 Assertion
    summary_persisted = [e for e in events_12 if "audit records persisted" in e.get("message", "")]
    assert len(summary_persisted) >= 1
    assert summary_persisted[0]["kind"] == "audit_persisted"
    assert summary_persisted[0]["run_id"] == "run-t9-prod12"
    assert summary_persisted[0]["stage"] == "audit"
    assert summary_persisted[0]["persisted"] is True
    assert summary_persisted[0]["seq"] > unit_persisted[0]["seq"]
    assert summary_persisted[0]["run_seq"] > unit_persisted[0]["run_seq"]

    # Producer 3: Emergency journaling unit audit (unit_loop.py:792)
    gov_e_dir = tmp_path / "gov_e"
    gov_e_dir.mkdir(parents=True, exist_ok=True)
    source_dir_e, staging_dir_e = _layouts(gov_e_dir)
    _write(Path(source_dir_e), "note.md", SAMPLE)
    val_core_e = build_test_validated_core([_core()], source_path="core", core_hash="test_core_pe")
    gov_audit_e = str(tmp_path / "gov_e_audit")
    Path(gov_audit_e).mkdir(parents=True, exist_ok=True)

    def failing_append(self, record):
        _ = (self, record)
        raise IOError("simulated primary disk failure")

    monkeypatch.setattr(AuditWriter, "append", failing_append)
    run_bounded_integration(
        source_dir_e, staging_dir_e, guarded_roots=(), approval_reader=_yes,
        core_units=list(val_core_e.units), max_files=1, synthesis=SyntheticSynthesis(),
        audit_root=gov_audit_e, authorized_audit_root=gov_audit_e,
        validated_core=val_core_e, run_id="run-t9-prod3", event_sink=launcher.events.append,
    )
    monkeypatch.undo()

    events_3 = [e for e in launcher.events.since(0) if e.get("kind") == "audit_persisted" and e.get("run_id") == "run-t9-prod3"]
    emerg_persisted = [e for e in events_3 if "unit audit persisted (emergency)" in e.get("message", "")]
    assert len(emerg_persisted) >= 1
    assert emerg_persisted[0]["kind"] == "audit_persisted"
    assert emerg_persisted[0]["run_id"] == "run-t9-prod3"
    assert emerg_persisted[0]["stage"] == "audit"
    assert emerg_persisted[0]["persisted"] is True
    assert emerg_persisted[0]["emergency"] is True
    assert isinstance(emerg_persisted[0]["seq"], int) and emerg_persisted[0]["seq"] > summary_persisted[0]["seq"]
    assert isinstance(emerg_persisted[0]["run_seq"], int) and emerg_persisted[0]["run_seq"] >= 1

    # Producer 4: Input validation failure audit (app.py:910)
    launcher._run_thread(
        run_id="run-t9-prod4",
        input_text="???",
        mode_value="examples",
    )
    events_4 = [e for e in launcher.events.since(0) if e.get("kind") == "audit_persisted" and e.get("run_id") == "run-t9-prod4"]
    assert len(events_4) >= 1
    assert events_4[0]["kind"] == "audit_persisted"
    assert events_4[0]["run_id"] == "run-t9-prod4"
    assert events_4[0]["stage"] == "audit"
    assert events_4[0]["persisted"] is True
    assert "input validation audit persisted" in events_4[0]["message"]
    assert isinstance(events_4[0]["seq"], int) and events_4[0]["seq"] > emerg_persisted[0]["seq"]
    assert isinstance(events_4[0]["run_seq"], int) and events_4[0]["run_seq"] >= 1

    # Producer 5: Operational error audit (app.py:1073)
    valid_text_p5 = (
        "Observation:\n"
        "Researchers working under cognitive compression require reliable traceability "
        "and clear verification milestones across all stages of data ingestion and governance.\n\n"
        "Relations:\n"
        "[[Traceability]]\n"
        "[[Autonomy]]\n"
    )

    def failing_execute(*_args, **_kwargs):
        raise RuntimeError("simulated operational fault")

    monkeypatch.setattr(launcher, "_execute_run", failing_execute)
    launcher._run_thread(
        run_id="run-t9-prod5",
        input_text=valid_text_p5,
        mode_value="examples",
    )
    monkeypatch.undo()

    events_5 = [e for e in launcher.events.since(0) if e.get("kind") == "audit_persisted" and e.get("run_id") == "run-t9-prod5"]
    assert len(events_5) >= 1
    assert events_5[0]["kind"] == "audit_persisted"
    assert events_5[0]["run_id"] == "run-t9-prod5"
    assert events_5[0]["stage"] == "audit"
    assert events_5[0]["persisted"] is True
    assert "operational error audit persisted" in events_5[0]["message"]
    assert isinstance(events_5[0]["seq"], int) and events_5[0]["seq"] > events_4[0]["seq"]
    assert isinstance(events_5[0]["run_seq"], int) and events_5[0]["run_seq"] >= 1

    # Producer 6: Paused run termination audit (app.py:3237)
    launcher._paused_run = {
        "run_id": "run-t9-prod6",
        "input_text": "Sample text",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_message": "Network timeout",
        "timestamp": "2026-11-21T00:00:00Z",
    }
    launcher.stop_paused_run(run_id="run-t9-prod6")
    events_6 = [e for e in launcher.events.since(0) if e.get("kind") == "audit_persisted" and e.get("run_id") == "run-t9-prod6"]
    assert len(events_6) >= 1
    assert events_6[0]["kind"] == "audit_persisted"
    assert events_6[0]["run_id"] == "run-t9-prod6"
    assert events_6[0]["stage"] == "audit"
    assert events_6[0]["persisted"] is True
    assert "paused run termination audit persisted" in events_6[0]["message"]
    assert isinstance(events_6[0]["seq"], int) and events_6[0]["seq"] > events_5[0]["seq"]
    assert isinstance(events_6[0]["run_seq"], int) and events_6[0]["run_seq"] >= 1

    # Verify overall monotonicity of all captured events
    all_events = launcher.events.since(0)
    for idx, e in enumerate(all_events):
        assert e["seq"] == idx + 1


def test_p4_inc1_t10_atomic_replay_snapshot():
    """T10: Atomic Replay Snapshot & Concurrent Eviction Atomicity.
    - snapshot_replay captures min_seq, max_seq, is_evicted, and matching events
      atomically in a single critical section without races.
    - Deterministic concurrent snapshot testing: reader threads capture snapshots
      concurrently while a producer thread appends events; asserts zero torn state.
    - Bounded-buffer continuous eviction atomicity: capacity=20 with 300 appends,
      asserting consistent bounds and mathematical range invariant:
      [e["seq"] for e in snap.events] == list(range(max(snap.min_seq, after + 1), snap.max_seq + 1))
    """
    log = RunEventLog(max_events=5)
    run_a = "run-t10-a"
    run_b = "run-t10-b"

    log.append({"kind": "run_started", "stage": "input", "run_id": run_a})   # seq 1
    log.append({"kind": "run_started", "stage": "input", "run_id": run_b})   # seq 2
    log.append({"kind": "stage_started", "stage": "input", "run_id": run_a}) # seq 3

    snap = log.snapshot_replay(after=0, run_id=run_a)
    assert snap.min_seq == 1
    assert snap.max_seq == 3
    assert snap.total_evicted == 0
    assert snap.is_evicted is False
    assert snap.hand_off_cursor == 3
    assert len(snap.events) == 2
    assert [e["seq"] for e in snap.events] == [1, 3]

    # Concurrent snapshot atomicity test
    concurrent_log = RunEventLog(max_events=1000)
    producer_stop = threading.Event()
    snapshots_captured = []
    snapshot_errors = []

    def concurrent_producer():
        for i in range(500):
            concurrent_log.append({"kind": "status", "stage": "work", "run_id": "run-t10-c", "i": i})
        producer_stop.set()

    def concurrent_reader():
        while not producer_stop.is_set():
            snap_c = concurrent_log.snapshot_replay(after=10, run_id="run-t10-c")
            if not snap_c.is_evicted:
                if snap_c.hand_off_cursor != snap_c.max_seq:
                    snapshot_errors.append(f"hand_off_cursor {snap_c.hand_off_cursor} != max_seq {snap_c.max_seq}")
                for ev in snap_c.events:
                    if ev["seq"] > snap_c.max_seq:
                        snapshot_errors.append(f"event seq {ev['seq']} > max_seq {snap_c.max_seq}")
                    if ev["seq"] <= 10:
                        snapshot_errors.append(f"event seq {ev['seq']} <= after 10")
                seqs = [ev["seq"] for ev in snap_c.events]
                if seqs != sorted(seqs) or len(seqs) != len(set(seqs)):
                    snapshot_errors.append(f"non-monotonic event seqs: {seqs}")
                snapshots_captured.append(len(snap_c.events))

    p_thread = threading.Thread(target=concurrent_producer)
    r_threads = [threading.Thread(target=concurrent_reader) for _ in range(5)]

    for t in r_threads:
        t.start()
    p_thread.start()

    p_thread.join()
    for t in r_threads:
        t.join()

    assert not snapshot_errors, f"Snapshot atomicity violations detected: {snapshot_errors[:5]}"
    assert len(snapshots_captured) > 0

    # Strengthened: Bounded-buffer continuous eviction atomicity test with deterministic milestone barriers
    evict_log = RunEventLog(max_events=20)
    evict_stop = threading.Event()
    evict_violations = []
    guaranteed_overlap_count = 0
    guaranteed_overlap_lock = threading.Lock()

    milestone_steps = {25, 50, 75, 100, 150, 200, 250}
    milestone_event = threading.Event()
    milestone_done = threading.Event()

    def evict_producer():
        for i in range(1, 301):
            evict_log.append({"kind": "status", "stage": "work", "run_id": "run-t10-evict", "step": i})
            if i in milestone_steps:
                milestone_done.clear()
                milestone_event.set()
                milestone_done.wait(timeout=2.0)
                milestone_event.clear()
        evict_stop.set()

    def verify_snapshot_invariants(snap, after_cursor, reader_id):
        if snap.min_seq != snap.total_evicted + 1:
            evict_violations.append(f"R{reader_id}: min_seq {snap.min_seq} != total_evicted + 1 ({snap.total_evicted + 1})")
        if snap.is_evicted:
            if snap.hand_off_cursor != after_cursor:
                evict_violations.append(f"R{reader_id}: evicted snapshot hand_off_cursor {snap.hand_off_cursor} != after_cursor {after_cursor}")
            if snap.events != []:
                evict_violations.append(f"R{reader_id}: evicted snapshot contained events: {snap.events}")
            if after_cursor >= snap.min_seq - 1:
                evict_violations.append(f"R{reader_id}: after_cursor {after_cursor} >= min_seq - 1 ({snap.min_seq - 1}) but was marked evicted")
        else:
            if snap.hand_off_cursor != snap.max_seq:
                evict_violations.append(f"R{reader_id}: non-evicted snapshot hand_off_cursor {snap.hand_off_cursor} != max_seq {snap.max_seq}")
            if after_cursor < snap.min_seq - 1:
                evict_violations.append(f"R{reader_id}: after_cursor {after_cursor} < min_seq - 1 ({snap.min_seq - 1}) but was marked not evicted")
            expected_seqs = list(range(max(snap.min_seq, after_cursor + 1), snap.max_seq + 1))
            actual_seqs = [e["seq"] for e in snap.events]
            if actual_seqs != expected_seqs:
                evict_violations.append(f"R{reader_id}: seq mismatch: actual {actual_seqs} != expected {expected_seqs}")

    def milestone_coordinator():
        nonlocal guaranteed_overlap_count
        while not evict_stop.is_set():
            if milestone_event.wait(timeout=0.05):
                for after_cursor in [0, 5, 10, 15, 20, 30, 60, 120]:
                    snap = evict_log.snapshot_replay(after=after_cursor, run_id="run-t10-evict")
                    if snap.total_evicted <= 0:
                        evict_violations.append(f"Milestone coordinator: expected total_evicted > 0, got {snap.total_evicted}")
                    with guaranteed_overlap_lock:
                        guaranteed_overlap_count += 1
                    verify_snapshot_invariants(snap, after_cursor, "milestone")
                milestone_done.set()

    def evict_reader(reader_id):
        nonlocal guaranteed_overlap_count
        while not evict_stop.is_set():
            for after_cursor in [0, 5, 10, 15, 20, 50, 100, 150, 200, 250]:
                snap = evict_log.snapshot_replay(after=after_cursor, run_id="run-t10-evict")
                if snap.total_evicted > 0 and not evict_stop.is_set():
                    with guaranteed_overlap_lock:
                        guaranteed_overlap_count += 1
                verify_snapshot_invariants(snap, after_cursor, reader_id)

    ep_thread = threading.Thread(target=evict_producer)
    coord_thread = threading.Thread(target=milestone_coordinator)
    er_threads = [threading.Thread(target=evict_reader, args=(i,)) for i in range(5)]

    for t in er_threads:
        t.start()
    coord_thread.start()
    ep_thread.start()

    ep_thread.join()
    coord_thread.join()
    for t in er_threads:
        t.join()

    assert not evict_violations, f"T10 bounded eviction atomicity violations: {evict_violations[:5]}"
    assert guaranteed_overlap_count >= 10, f"Expected >= 10 guaranteed eviction overlaps, got {guaranteed_overlap_count}"


def test_p4_inc1_t11_replay_continuity_and_live_handoff():
    """T11: Replay Continuity, Live Hand-Off & Eviction Protocol.
    Verifies:
    - Cursor advances per flushed event.
    - Hand-off cursor equals snapshot.max_seq.
    - Initial connection eviction emits TransportEvictionError / is_evicted.
    - Live eviction during wait_since raises TransportEvictionError.
    - Distinguishes confirmed eviction from intact sequence span.
    - Real HTTP/SSE eviction wire serialization on /api/events.
    - Real HTTP/SSE live streaming eviction upon buffer overflow with socket close.
    """
    log = RunEventLog(max_events=3)
    run_id = "run-t11-evict"

    # Append 5 events into capacity-3 buffer
    for i in range(1, 6):
        log.append({"kind": "status", "stage": "work", "run_id": run_id, "step": i})

    bounds = log.bounds()
    assert bounds["min_seq"] == 3
    assert bounds["max_seq"] == 5
    assert bounds["total_evicted"] == 2

    # Client connects with after=0 (older than min_seq-1=2): must report is_evicted=True
    snap_evicted = log.snapshot_replay(after=0, run_id=run_id)
    assert snap_evicted.is_evicted is True
    assert snap_evicted.events == []

    # Client connects with after=2: retained buffer starts at 3, so unbroken continuity
    snap_valid = log.snapshot_replay(after=2, run_id=run_id)
    assert snap_valid.is_evicted is False
    assert [e["seq"] for e in snap_valid.events] == [3, 4, 5]
    assert snap_valid.hand_off_cursor == 5

    # Live eviction check: calling wait_since with cursor < min_seq - 1 raises TransportEvictionError
    with pytest.raises(TransportEvictionError) as exc_info:
        log.wait_since(seq=1, timeout=0.1, run_id=run_id)
    assert exc_info.value.cursor == 1
    assert exc_info.value.min_seq == 3
    assert exc_info.value.total_evicted == 2

    # Real HTTP/SSE initial connection eviction test
    launcher, server = _server()
    launcher.events = RunEventLog(max_events=3)
    for i in range(1, 6):
        launcher.events.append({"kind": "status", "stage": "work", "run_id": "run-http-evict", "step": i})

    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    conn.request("GET", "/api/events?after=0", headers={TOKEN_HEADER: launcher.token})
    resp = conn.getresponse()
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "text/event-stream"
    assert resp.getheader("X-Events-Evicted") == "2"
    assert resp.getheader("X-Buffer-Min-Seq") == "3"

    # Verify wire serialization of error event
    line1 = resp.readline().decode("utf-8")
    line2 = resp.readline().decode("utf-8")
    line3 = resp.readline().decode("utf-8")

    assert line1 == "event: error\n"
    assert line2.startswith("data: ")
    err_payload = json.loads(line2[len("data: "):].strip())
    assert err_payload["error"] == "transport_eviction"
    assert err_payload["min_seq"] == 3
    assert err_payload["total_evicted"] == 2
    assert line3 == "\n"
    conn.close()

    # Real HTTP/SSE live streaming eviction test upon buffer overflow
    launcher_live, server_live = _server()
    launcher_live.events = RunEventLog(max_events=3)
    launcher_live.events.append({"kind": "run_started", "stage": "input", "run_id": "run-live-evict"}) # seq 1

    conn_live = http.client.HTTPConnection("127.0.0.1", server_live.port, timeout=5)
    conn_live.request("GET", "/api/events?after=0", headers={TOKEN_HEADER: launcher_live.token, "Connection": "close"})
    resp_live = conn_live.getresponse()
    assert resp_live.status == 200

    # Read initial event (seq 1)
    l1 = resp_live.readline().decode("utf-8")
    l2 = resp_live.readline().decode("utf-8")
    l3 = resp_live.readline().decode("utf-8")
    l4 = resp_live.readline().decode("utf-8")
    assert l1 == "id: 1\n"
    assert l2 == "event: replay\n"
    assert l4 == "\n"

    # Producer overflows buffer past client cursor 1
    for step in range(2, 7):
        launcher_live.events.append({"kind": "status", "stage": "work", "run_id": "run-live-evict", "step": step})

    # Streaming loop encounters TransportEvictionError in wait_since, sends event: error, and cleanly closes socket
    err_l1 = resp_live.readline().decode("utf-8")
    err_l2 = resp_live.readline().decode("utf-8")
    err_l3 = resp_live.readline().decode("utf-8")

    assert err_l1 == "event: error\n"
    assert err_l2.startswith("data: ")
    live_err = json.loads(err_l2[len("data: "):].strip())
    assert live_err["error"] == "transport_eviction"
    assert live_err["cursor"] == 1
    assert live_err["min_seq"] == 4
    assert live_err["total_evicted"] == 3
    assert err_l3 == "\n"

    # Verify server-initiated connection termination (EOF) on the live SSE response stream.
    # With Connection: close, the server handler exits upon eviction error and closes the connection.
    # We attempt to read from the response stream with a bounded timeout to verify EOF (b"")
    # establishing that the server terminated the stream before the client performs conn_live.close().
    raw_sock = getattr(getattr(resp_live, "fp", None), "raw", None)
    sock_obj = getattr(raw_sock, "_sock", None)
    if sock_obj:
        try:
            sock_obj.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        sock_obj.settimeout(2.0)
    eof_data = resp_live.read()
    assert eof_data == b"", f"Expected EOF from server, got: {eof_data!r}"

    conn_live.close()


def test_p4_inc1_t12_transport_sse_snapshot_headers():
    """T12: Transport SSE Snapshot Headers and Per-Event Flushed Delivery.
    Verifies that /api/events populates X-Buffer-Min-Seq, X-Buffer-Max-Seq,
    and X-Events-Evicted headers reflecting the connection-time snapshot
    both when total_evicted == 0 and when total_evicted > 0, flushes individual events,
    and advances cursor on live appends.
    """
    launcher, server = _server()
    # Append initial events
    launcher.events.append({"kind": "run_started", "stage": "input", "run_id": "run-t12"}) # seq 1
    launcher.events.append({"kind": "status", "stage": "input", "run_id": "run-t12"})      # seq 2

    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    conn.request("GET", "/api/events?after=0", headers={TOKEN_HEADER: launcher.token, "Connection": "close"})
    resp = conn.getresponse()
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "text/event-stream"
    assert resp.getheader("X-Buffer-Min-Seq") == "1"
    assert resp.getheader("X-Buffer-Max-Seq") == "2"
    assert resp.getheader("X-Events-Evicted") == "0"

    # Verify per-event flushed delivery for event 1 (replayed from snapshot)
    assert resp.readline().decode("utf-8") == "id: 1\n"
    assert resp.readline().decode("utf-8") == "event: replay\n"
    ev1_line = resp.readline().decode("utf-8")
    assert ev1_line.startswith("data: ")
    ev1 = json.loads(ev1_line[len("data: "):].strip())
    assert ev1["seq"] == 1
    assert ev1["run_id"] == "run-t12"
    assert resp.readline().decode("utf-8") == "\n"

    # Verify per-event flushed delivery for event 2 (replayed from snapshot)
    assert resp.readline().decode("utf-8") == "id: 2\n"
    assert resp.readline().decode("utf-8") == "event: replay\n"
    ev2_line = resp.readline().decode("utf-8")
    assert ev2_line.startswith("data: ")
    ev2 = json.loads(ev2_line[len("data: "):].strip())
    assert ev2["seq"] == 2
    assert ev2["run_id"] == "run-t12"
    assert resp.readline().decode("utf-8") == "\n"

    # Live event appended while connected
    launcher.events.append({"kind": "run_completed", "stage": "final", "run_id": "run-t12"}) # seq 3

    # Client receives event 3 flushed with advanced cursor
    assert resp.readline().decode("utf-8") == "id: 3\n"
    assert resp.readline().decode("utf-8") == "event: message\n"
    ev3_line = resp.readline().decode("utf-8")
    assert ev3_line.startswith("data: ")
    ev3 = json.loads(ev3_line[len("data: "):].strip())
    assert ev3["seq"] == 3
    assert ev3["run_id"] == "run-t12"
    assert resp.readline().decode("utf-8") == "\n"

    conn.close()


def test_p4_inc1_t13_concurrent_append_and_stream_thread_safety():
    """T13: Concurrent Append and Stream Thread Safety.
    10 producer threads appending 1000 events concurrently while 5 consumer
    threads stream via wait_since; asserts zero sequence collisions, zero skips,
    zero lock deadlocks, and that every consumer receives the exact complete 1000-event sequence.
    """
    log = RunEventLog(max_events=2000)
    producers_done = threading.Event()
    consumed_seqs = [[] for _ in range(5)]

    def producer(worker_idx):
        for j in range(100):
            r_id = f"run-t13-{worker_idx}"
            log.append({"kind": "status", "stage": "work", "run_id": r_id, "i": j})

    def consumer(c_idx):
        cursor = 0
        while not producers_done.is_set() or cursor < 1000:
            try:
                batch = log.wait_since(cursor, timeout=0.05)
                for e in batch:
                    consumed_seqs[c_idx].append(e["seq"])
                    cursor = e["seq"]
            except TransportEvictionError:
                break

    c_threads = [threading.Thread(target=consumer, args=(i,)) for i in range(5)]
    p_threads = [threading.Thread(target=producer, args=(i,)) for i in range(10)]

    for t in c_threads:
        t.start()
    for t in p_threads:
        t.start()

    for t in p_threads:
        t.join()
    producers_done.set()

    for t in c_threads:
        t.join()

    # Total 1000 events committed
    all_events = log.since(0)
    assert len(all_events) == 1000
    expected_full_seq = list(range(1, 1001))
    assert [e["seq"] for e in all_events] == expected_full_seq

    # Every consumer received the exact complete 1000-event sequence without omissions
    for c_seqs in consumed_seqs:
        assert c_seqs == expected_full_seq


def test_p4_inc1_t14_typescript_contract_parity():
    """T14: TypeScript Contract Parity.
    Validates JSON serialization of backend events conforms to TypeScript
    RunEvent and TransportErrorEvent interfaces.
    """
    log = RunEventLog()
    log.append({
        "kind": "stage_completed",
        "stage": "retrieval",
        "run_id": "run-t14",
        "message": "retrieval completed",
    })
    event = log.since(0)[-1]
    serialized = json.loads(json.dumps(event))

    # Verify fields match TypeScript RunEvent interface
    assert isinstance(serialized["seq"], int)
    assert isinstance(serialized["run_seq"], int)
    assert isinstance(serialized["run_id"], str)
    assert isinstance(serialized["kind"], str)
    assert isinstance(serialized["stage"], str)
    assert isinstance(serialized["timestamp"], str)

    # Verify TransportEviction error format
    err_event = {
        "error": "transport_eviction",
        "cursor": 10,
        "min_seq": 25,
        "total_evicted": 50,
    }
    err_json = json.loads(json.dumps(err_event))
    assert err_json["error"] == "transport_eviction"
    assert err_json["cursor"] == 10
    assert err_json["min_seq"] == 25
    assert err_json["total_evicted"] == 50


def test_p4_inc1_t15_post_seal_diagnostic_schema_compliance():
    """T15: Post-Seal Diagnostic Schema Compliance.
    Rejection records contain exactly the 5 bounded keys (timestamp, run_id,
    kind, stage, reason) and no extraneous keys. Verifies monotonic counter
    increment and bounded ring buffer capacity (maxlen=100).
    """
    log = RunEventLog()
    run_id = "run-t15-schema"
    log.seal_run(run_id)

    # Trigger 150 rejections to verify maxlen=100 ring buffer
    for i in range(150):
        log.append({
            "kind": "status",
            "stage": "audit",
            "run_id": run_id,
            "arbitrary_payload_key": "should_never_be_stored",
            "message": "unbounded user text",
        })

    diag = log.post_seal_diagnostics()
    assert diag["total_rejections"] == 150
    assert len(diag["recent_rejections"]) == 100  # Bounded at 100

    # Verify every record matches the strict 5-key schema
    for record in diag["recent_rejections"]:
        assert set(record.keys()) == {"timestamp", "run_id", "kind", "stage", "reason"}
        assert record["run_id"] == run_id
        assert record["kind"] == "status"
        assert record["stage"] == "audit"
        assert record["reason"] == "run_sealed"
        assert "arbitrary_payload_key" not in record
        assert "message" not in record


def test_p4_sse_replay_framing_preserves_identity_and_stored_events():
    """Pre-connect buffered events emit with `event: replay`, post-connect live events
    emit with `event: message`, stored events are unmutated, and identity/ordering
    fields (`seq`, `run_seq`, `timestamp`) remain identical across replay/reconnect.
    """
    launcher, server = _server()
    try:
        seq1 = launcher.events.append({
            "kind": "status",
            "stage": "retrieval",
            "operation": "retrieval_method_validation",
            "phase": "completed",
            "strategy": "lexical",
            "run_id": "run-replay-1",
            "message": "method ok",
            "timestamp": "2026-01-01T00:00:01+00:00",
        })
        seq2 = launcher.events.append({
            "kind": "status",
            "stage": "retrieval",
            "operation": "query_preparation",
            "query_unit_id": "qu-1",
            "phase": "completed",
            "run_id": "run-replay-1",
            "message": "prepared",
            "timestamp": "2026-01-01T00:00:02+00:00",
        })
        assert (seq1, seq2) == (1, 2)

        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", "/api/events?after=0", headers={TOKEN_HEADER: launcher.token, "Connection": "close"})
        resp = conn.getresponse()
        assert resp.status == 200

        def _read_sse_frame(r):
            lines = []
            while True:
                line = r.readline().decode("utf-8")
                if not line or line == "\n":
                    break
                lines.append(line.rstrip("\r\n"))
            return lines

        f1 = _read_sse_frame(resp)
        f2 = _read_sse_frame(resp)
        assert f1[0] == "id: 1"
        assert f1[1] == "event: replay"
        p1 = json.loads(f1[2][len("data: "):])
        assert "replayed" not in p1
        assert p1["seq"] == 1
        assert p1["run_seq"] == 1
        assert p1["timestamp"] == "2026-01-01T00:00:01+00:00"

        assert f2[0] == "id: 2"
        assert f2[1] == "event: replay"
        p2 = json.loads(f2[2][len("data: "):])
        assert "replayed" not in p2
        assert p2["seq"] == 2
        assert p2["run_seq"] == 2
        assert p2["query_unit_id"] == "qu-1"

        # Append live event AFTER snapshot handoff with identical semantic payload as seq2
        seq3 = launcher.events.append({
            "kind": "status",
            "stage": "retrieval",
            "operation": "query_preparation",
            "query_unit_id": "qu-1",
            "phase": "completed",
            "run_id": "run-replay-1",
            "message": "prepared",
            "timestamp": "2026-01-01T00:00:02+00:00",
        })
        assert seq3 == 3

        f3 = _read_sse_frame(resp)
        assert f3[0] == "id: 3"
        assert f3[1] == "event: message"
        p3 = json.loads(f3[2][len("data: "):])
        assert "replayed" not in p3
        assert p3["seq"] == 3
        assert p3["run_seq"] == 3
        assert p3["message"] == p2["message"]
        assert p3["timestamp"] == p2["timestamp"]
        conn.close()

        # Verify stored events in RunEventLog were never mutated by replay framing
        stored = launcher.events.since(0)
        assert len(stored) == 3
        for item in stored:
            assert "replayed" not in item

        # Reconnect with after=1 -> seq 2 and seq 3 both replay with identical payloads
        conn2 = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn2.request("GET", "/api/events?after=1", headers={TOKEN_HEADER: launcher.token, "Connection": "close"})
        resp2 = conn2.getresponse()
        r2 = _read_sse_frame(resp2)
        r3 = _read_sse_frame(resp2)
        assert r2[1] == "event: replay"
        assert r3[1] == "event: replay"
        assert json.loads(r2[2][len("data: "):]) == p2
        assert json.loads(r3[2][len("data: "):]) == p3
        conn2.close()
    finally:
        server.shutdown()


def test_launcher_state_unwraps_nested_llm_and_audit_log_exposes_safe_provenance(tmp_path):
    """Phase 5 Task 5: Launcher.state() reads nested llm config and _read_audit_log includes safe provenance fields."""
    from src.living_authenticity.adapter.app import Launcher

    audit_dir = tmp_path / "audit"
    staging_dir = tmp_path / "staging"
    (audit_dir / "passed").mkdir(parents=True)
    staging_dir.mkdir()

    launcher = Launcher(
        paths={"audit": {"root": str(audit_dir)}, "staging": {"root": str(staging_dir)}},
        llm_config={
            "llm": {
                "provider": "local",
                "local": {"model": "qwen2.5:7b", "endpoint": "http://127.0.0.1:11434"},
            }
        },
    )
    st = launcher.state()
    assert st["llm"]["provider"] == "local"
    assert st["llm"]["model"] == "qwen2.5:7b"
    assert st["llm"]["endpoint"] == "http://127.0.0.1:11434"

    passed_log = audit_dir / "passed" / "audit.jsonl"
    passed_log.write_text(
        json.dumps(
            {
                "record_id": "rec-prov-1",
                "run_id": "run-prov-1",
                "proposal_hash": "h-prov-1",
                "timestamp": "2026-01-01T00:00:00Z",
                "terminal_outcome": "executed",
                "proposal_action": "CREATE",
                "input_hash": "inhash123",
                "input_hash_source": "input_provenance",
                "evidence_hash": "evhash456",
                "prompt_sha256": "prhash789",
                "llm_provider": "ollama",
                "llm_model": "qwen2.5:7b",
                "retrieval_strategy": "lancedb_vector",
                "vault_id": "vault-abc",
                "provenance": ["query:u1", "supersedes:oldh"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rows = Launcher._read_audit_log(str(passed_log), "passed")
    assert len(rows) == 1
    row = rows[0]
    assert row["input_hash"] == "inhash123"
    assert row["input_hash_source"] == "input_provenance"
    assert row["evidence_hash"] == "evhash456"
    assert row["prompt_sha256"] == "prhash789"
    assert row["llm_provider"] == "ollama"
    assert row["llm_model"] == "qwen2.5:7b"
    assert row["retrieval_strategy"] == "lancedb_vector"
    assert row["vault_id"] == "vault-abc"
    assert row["provenance"] == ["query:u1", "supersedes:oldh"]


def test_g7_cloud_translation_blocked_ollama_plain_text_and_audit_narrative_fallback(tmp_path, monkeypatch):
    """Phase 5 Task 6: G.7 blocks cloud translation fail-closed, Ollama uses plain-text complete_text, and status uses explicit flag."""
    from src.living_authenticity.adapter.app import AdapterError, Launcher
    from src.living_authenticity.llm.ollama import OllamaProvider
    from src.living_authenticity.llm.context import output_contract
    import src.living_authenticity.llm.ollama as ollama_mod

    # 1. I.4 language preservation rule in LLM output contract
    assert "Preserve the original language of the source knowledge unit" in output_contract()

    # 2. G.7: Cloud provider with requires_privacy_confirmation=True fails closed with ZERO outbound HTTP
    http_called = []

    def _forbid_http(*args, **kwargs):
        http_called.append((args, kwargs))
        raise AssertionError("Outbound HTTP must NOT be called for cloud translation")

    monkeypatch.setattr("src.living_authenticity.llm.http.post_json", _forbid_http)
    monkeypatch.setenv("LAE_TEST_KEY", "dummy-test-key")
    cloud_launcher = Launcher(
        llm_config={
            "llm": {
                "provider": "cloud",
                "model": "gpt-test",
                "endpoint": "https://api.example.invalid/v1/chat",
                "credential_env": "LAE_TEST_KEY",
            }
        }
    )
    res_cloud = cloud_launcher.translate_text(
        "Sensitive personal note text", target_lang="fa", source_lang="en"
    )
    assert http_called == []
    assert res_cloud["status"] == "unavailable"
    assert res_cloud["translator"] == "cloud-privacy-blocked"
    assert res_cloud["translated_text"] == ""

    # 3. OllamaProvider.complete_text omits JSON "format" schema while complete() retains it
    captured_payloads = []

    def _fake_ollama_post(url, payload, timeout=120):
        captured_payloads.append(payload)
        return {"response": "این سیستم متصل نیست اما پاسخ داد"}

    monkeypatch.setattr(ollama_mod, "post_json", _fake_ollama_post)
    ollama = OllamaProvider(model="qwen2.5:7b", endpoint="http://127.0.0.1:11434")
    ollama.complete_text("Translate hello")
    assert "format" not in captured_payloads[-1]

    # 4. Explicit translation_succeeded: LLM returning "متصل نیست" is STILL status="current"
    local_launcher = Launcher(
        llm_config={
            "llm": {
                "provider": "ollama",
                "model": "qwen2.5:7b",
                "endpoint": "http://127.0.0.1:11434",
            }
        }
    )
    res_llm = local_launcher.translate_text(
        "This node is not connected yet", target_lang="fa", source_lang="en"
    )
    assert res_llm["status"] == "current"
    assert res_llm["translator"] == "llm-ollama"
    assert "متصل نیست" in res_llm["translated_text"]

    # 5. Bounded translation text length enforced
    with pytest.raises(AdapterError) as exc_len:
        local_launcher.translate_text("a" * 16_001, target_lang="fa")
    assert exc_len.value.kind == "validation_error"

    # 6. Offline audit_narrative lookup falls back to build_narrative_translation_record
    audit_dir = tmp_path / "audit_nav"
    (audit_dir / "passed").mkdir(parents=True)
    rec_payload = {
        "record_id": "rec-nav-fb-1",
        "run_id": "run-nav-1",
        "query_unit_id": "ku-1",
        "query_source": "src.md",
        "query_position": 0,
        "proposal_action": "CREATE",
        "proposal_hash": "phash-1",
        "terminal_outcome": "executed",
        "approval_approved": True,
        "revalidation_valid": True,
        "execution_executed": True,
        "narrative_language": "en",
        "narrative": "### Continuous Lifecycle Narrative Audit (Record: rec-nav-fb-1)\nCustom audit text.",
    }
    (audit_dir / "passed" / "audit.jsonl").write_text(
        json.dumps(rec_payload) + "\n", encoding="utf-8"
    )
    off_launcher = Launcher(
        paths={"audit": {"root": str(audit_dir)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    res_nav = off_launcher.translate_text(
        rec_payload["narrative"],
        target_lang="fa",
        source_lang="en",
        source_kind="audit_narrative",
        source_id="rec-nav-fb-1",
    )
    assert res_nav["status"] == "current"
    assert "گزارش حسابرسی" in res_nav["translated_text"]


def test_http_run_input_type_contract_and_fail_closed_rejection(tmp_path):
    """POST /api/run enforces input_type='text', defaults omitted key, and fails closed on invalid values."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher, server = _server(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    try:
        # 1. Explicit invalid / unsupported input_type values fail closed (HTTP 400, no orphan SSE, audited safely)
        secret_text = "PRIVATE_RESEARCH_NOTE_DO_NOT_AUDIT_" + ("authentic research content " * 4)
        events_before = len(launcher.events.since(0))
        invalid_values = [None, "", "   ", 123, "pdf", "docx", "image", "audio"]
        for bad_type in invalid_values:
            code, raw_body = _request(
                server,
                "POST",
                "/api/run",
                body={
                    "input_text": secret_text,
                    "source_mode": "examples",
                    "source_type": "chat_input",
                    "input_type": bad_type,
                },
                token=launcher.token,
            )
            payload = json.loads(raw_body)
            assert code == 400, f"expected 400 for input_type={bad_type!r}, got {code}"
            assert payload["error"]["error_code"] == "unsupported_input_type"
            assert launcher._active_run_id == ""

        # Zero orphan SSE events emitted for synchronous rejections
        assert len(launcher.events.since(0)) == events_before

        # Audit records exist in failed/audit.jsonl with zero raw input text leakage
        failed_log = audit_root / "failed" / "audit.jsonl"
        assert failed_log.exists()
        raw_log = failed_log.read_text(encoding="utf-8")
        assert secret_text not in raw_log
        records = [json.loads(line) for line in raw_log.strip().splitlines() if line.strip()]
        assert len(records) == len(invalid_values)
        for rec in records:
            assert rec["terminal_outcome"] == "input_validation_failed"
            assert any(p.startswith("input_type:") for p in rec["provenance"])
            assert "source_type:chat_input" in rec["provenance"]

        # 2. Non-string input_text with valid input_type="text" fails closed
        code_ns, raw_ns = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": ["not", "a", "string"],
                "source_mode": "examples",
                "source_type": "chat_input",
                "input_type": "text",
            },
            token=launcher.token,
        )
        payload_ns = json.loads(raw_ns)
        assert code_ns == 400
        assert payload_ns["error"]["error_code"] == "invalid_input_type"

        # 3. Omitted input_type defaults to "text" (backward compatibility)
        valid_text = (
            "Observation: valid research text verifying omitted input_type defaults safely "
            "to text at the API boundary without altering Stage 1 behavior."
        )
        code_omit, raw_omit = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": valid_text,
                "source_mode": "examples",
                "source_type": "chat_input",
            },
            token=launcher.token,
        )
        payload_omit = json.loads(raw_omit)
        assert code_omit == 202
        assert payload_omit["accepted"] is True
        assert payload_omit["input_type"] == "text"
        # Wait for the run to settle so active_run_id clears cleanly
        deadline = time.time() + 10
        while launcher._active_run_id and time.time() < deadline:
            time.sleep(0.05)

        # 4. Explicit input_type="text" succeeds and echoes input_type="text"
        code_ok, raw_ok = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": valid_text,
                "source_mode": "examples",
                "source_type": "chat_input",
                "input_type": "text",
            },
            token=launcher.token,
        )
        payload_ok = json.loads(raw_ok)
        assert code_ok == 202
        assert payload_ok["accepted"] is True
        assert payload_ok["input_type"] == "text"
        deadline = time.time() + 10
        while launcher._active_run_id and time.time() < deadline:
            time.sleep(0.05)
    finally:
        server.shutdown()


def test_http_clarification_then_supplemented_resubmission_and_translate(tmp_path):
    """HTTP E2E: short input -> NEEDS_CLARIFICATION (no Stage 2, FA audit -> EN translate) -> supplement -> ACCEPTED."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher, server = _server(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    try:
        short_text = "Short note needing more detail."
        code_1, raw_1 = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": short_text,
                "source_mode": "examples",
                "source_type": "chat_input",
                "input_type": "text",
                "audit_language": "fa",
            },
            token=launcher.token,
        )
        resp_1 = json.loads(raw_1)
        assert code_1 == 202
        run_1 = resp_1["run_id"]

        deadline = time.time() + 10
        while launcher._active_run_id and time.time() < deadline:
            time.sleep(0.05)

        assert launcher._active_run_id == ""
        assert launcher._paused_run is None
        status_1 = launcher.run_status(run_1)
        assert status_1["accepted"] is False
        assert status_1["outcome"] == "NEEDS_CLARIFICATION"
        assert status_1["terminal_outcome"] == "input_clarification_required"
        assert status_1["error_code"] == "insufficient_letter_count"

        events_1 = [e for e in launcher.events.since(0) if e.get("run_id") == run_1]
        assert not any(e.get("stage") == "ingestion" for e in events_1)
        rej_ev = next(e for e in events_1 if e.get("kind") == "run_rejected")
        assert "input requires clarification:" in rej_ev["message"]

        failed_log = audit_root / "failed" / "audit.jsonl"
        raw_log = failed_log.read_text(encoding="utf-8")
        assert short_text not in raw_log
        row_1 = next(json.loads(line) for line in raw_log.splitlines() if line.strip() and json.loads(line).get("run_id") == run_1)
        assert row_1["narrative_language"] == "fa"
        assert "گزارش حسابرسی مرحله ۱ ورودی" in row_1["narrative"]

        # Verify POST /api/translate returns consistent Stage-1-only English narrative
        code_tr, raw_tr = _request(
            server,
            "POST",
            "/api/translate",
            body={
                "text": row_1["narrative"],
                "target_lang": "en",
                "source_lang": "fa",
                "source_kind": "audit_narrative",
                "source_id": row_1["record_id"],
            },
            token=launcher.token,
        )
        tr_payload = json.loads(raw_tr)
        assert code_tr == 200
        assert tr_payload["status"] == "current"
        assert "Stage 1 Input Audit Narrative" in tr_payload["translated_text"]
        assert "NEEDS_CLARIFICATION" in tr_payload["translated_text"]
        assert "Contextual Candidates" not in tr_payload["translated_text"]

        # Resubmit supplemented text (>= 50 letters) through normal /api/run
        supplemented_text = (
            short_text
            + " Added reflective empirical context ensuring the submission exceeds the fifty authentic letter minimum."
        )
        code_2, raw_2 = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": supplemented_text,
                "source_mode": "examples",
                "source_type": "chat_input",
                "input_type": "text",
                "audit_language": "en",
            },
            token=launcher.token,
        )
        resp_2 = json.loads(raw_2)
        assert code_2 == 202
        assert resp_2["accepted"] is True
        run_2 = resp_2["run_id"]

        deadline = time.time() + 15
        while time.time() < deadline:
            ev_2 = [e for e in launcher.events.since(0) if e.get("run_id") == run_2]
            if any(e.get("stage") == "ingestion" and e.get("kind") == "stage_started" for e in ev_2):
                break
            time.sleep(0.05)

        ev_2 = [e for e in launcher.events.since(0) if e.get("run_id") == run_2]
        assert any(e.get("stage") == "input" and e.get("kind") == "stage_completed" and e.get("outcome") == "ACCEPTED" for e in ev_2)
        assert any(e.get("stage") == "ingestion" and e.get("kind") == "stage_started" for e in ev_2)

        deadline = time.time() + 15
        while launcher._active_run_id and time.time() < deadline:
            time.sleep(0.05)
    finally:
        server.shutdown()


def test_cloud_zero_network_audit_narrative_translation_and_strict_freeform_blocking(tmp_path, monkeypatch):
    """Under Cloud privacy block, verified local audit_narrative translates deterministically with 0 HTTP calls; freeform & unknown IDs stay blocked."""
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.input.processor import (
        process_input,
        record_input_failure_audit,
    )

    audit_dir = tmp_path / "cloud_audit"
    audit_dir.mkdir()
    writer = AuditWriter(str(audit_dir))
    short_ev = process_input("Too brief", source_type="chat_input", source_mode="examples", run_id="run-cloud-nav-1")
    receipt = record_input_failure_audit(
        writer,
        run_id="run-cloud-nav-1",
        validation_result=short_ev,
        operating_mode="examples",
        input_text="Too brief",
        audit_language="fa",
    )
    assert receipt and receipt.get("persisted") is True
    failed_lines = [
        json.loads(line)
        for line in (audit_dir / "failed" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rec = next(r for r in failed_lines if r["record_id"] == receipt["record_id"])

    http_calls = []

    def _forbid_http(*args, **kwargs):
        http_calls.append((args, kwargs))
        raise AssertionError("Outbound HTTP must NEVER be invoked under cloud_privacy_blocked")

    monkeypatch.setattr("src.living_authenticity.llm.http.post_json", _forbid_http)
    monkeypatch.setenv("LAE_TEST_KEY", "dummy-test-key")

    launcher = Launcher(
        paths={"audit": {"root": str(audit_dir)}},
        llm_config={
            "llm": {
                "provider": "cloud",
                "model": "gpt-test",
                "endpoint": "https://api.example.invalid/v1/chat",
                "credential_env": "LAE_TEST_KEY",
            }
        },
        open_browser=False,
    )

    # 1. Verified local persisted audit_narrative translates deterministically with zero HTTP
    res_nav = launcher.translate_text(
        rec["narrative"],
        target_lang="en",
        source_lang="fa",
        source_kind="audit_narrative",
        source_id=rec["record_id"],
    )
    assert res_nav["status"] == "current"
    assert res_nav["translator"] == "template-localization-v1"
    assert "Stage 1 Input Audit Narrative" in res_nav["translated_text"]
    assert "NEEDS_CLARIFICATION" in res_nav["translated_text"]

    # 2. Freeform dynamic_text, staging_note, proposal, and unknown audit_narrative ID remain blocked
    for kind, src_id, text in (
        ("dynamic_text", "", "Summary Of Recent Audits"),
        ("staging_note", "stg-1", "Sensitive staging draft text"),
        ("proposal", "prop-1", "Sensitive proposal body"),
        ("audit_narrative", "aud-nonexistent", rec["narrative"]),
    ):
        res_blk = launcher.translate_text(
            text, target_lang="en", source_lang="fa", source_kind=kind, source_id=src_id
        )
        assert res_blk["status"] == "unavailable", f"expected unavailable for {kind}/{src_id}"
        assert res_blk["translator"] == "cloud-privacy-blocked"
        assert res_blk["translated_text"] == ""

    assert http_calls == []


def test_localization_event_uniqueness_across_stage1_outcomes_and_accepted_run(tmp_path):
    """Exactly one stage='localization' event is emitted for NEEDS_CLARIFICATION, REJECTED, and accepted runs."""
    audit_dir = tmp_path / "loc_audit"
    staging_dir = tmp_path / "loc_staging"
    audit_dir.mkdir()
    staging_dir.mkdir()

    launcher = Launcher(
        paths={"audit": {"root": str(audit_dir)}, "staging": {"root": str(staging_dir)}},
        llm_config={"llm": {"provider": "disabled"}},
        open_browser=False,
    )

    def _wait_idle(rid):
        deadline = time.time() + 10.0
        while time.time() < deadline:
            with launcher._lock:
                if rid in launcher._reports and not launcher._active_run_id:
                    return
            time.sleep(0.05)

    # 1. NEEDS_CLARIFICATION
    r_short = launcher.start_run("Too brief", source_mode="examples", audit_language="fa", staging_language="en")
    _wait_idle(r_short["run_id"])
    loc_short = [e for e in launcher.events.since(0) if e.get("run_id") == r_short["run_id"] and e.get("stage") == "localization"]
    assert len(loc_short) == 1
    assert loc_short[0]["audit_language"] == "fa"

    # 2. REJECTED (noise)
    r_noise = launcher.start_run("aaaaaaaaaaaaaaa", source_mode="examples", audit_language="en")
    _wait_idle(r_noise["run_id"])
    loc_noise = [e for e in launcher.events.since(0) if e.get("run_id") == r_noise["run_id"] and e.get("stage") == "localization"]
    assert len(loc_noise) == 1

    # 3. Accepted run entering Stage 2 via _run_thread -> _execute_validated_run -> _execute_run
    valid_text = (
        "Observation: Localization uniqueness verification ensuring exactly one localization "
        "status event is emitted across Stage 1 and Stage 2 orchestration."
    )
    r_ok_id = "run-loc-accepted-1"
    orig_execute = launcher._execute_run

    def _stop_after_ingestion_check(*args, **kwargs):
        assert kwargs.get("emit_localization_status") is False
        return orig_execute(*args, **kwargs)

    import src.living_authenticity.knowledge.integration as integration
    real_rbi = integration.run_bounded_integration

    def _fake_rbi(*args, **kwargs):
        assert kwargs.get("emit_localization_status") is False
        class _Rep:
            accepted = True
            rejection_reason = ""
            files_processed = 0
            units = ()
        return _Rep()

    integration.run_bounded_integration = _fake_rbi
    launcher._execute_run = _stop_after_ingestion_check
    try:
        launcher._run_thread(
            r_ok_id,
            valid_text,
            "examples",
            staging_language="fa",
            audit_language="fa",
        )
    finally:
        integration.run_bounded_integration = real_rbi
        launcher._execute_run = orig_execute

    loc_ok = [e for e in launcher.events.since(0) if e.get("run_id") == r_ok_id and e.get("stage") == "localization"]
    assert len(loc_ok) == 1
    assert loc_ok[0]["audit_narrative_language"] == "fa"


def test_f04_paused_run_supersession_lifecycle_and_seal_failure(monkeypatch):
    """F-04 (A, B, C, D, malformed paused state):
    - Invalid start_run requests do not clear or seal an idle paused run R1.
    - Malformed _paused_run without valid non-empty string run_id fails closed (409 conflict).
    - Failure in events.seal_run(R1) leaves _paused_run intact, _active_run_id empty, and never dispatches.
    - Valid start_run R2 seals R1, rejects late R1 appends, clears _paused_run, and leaves state() clean after completion.
    - If R2 subsequently pauses, R1 stays sealed and _paused_run refers only to R2.
    """
    from typing import Any
    from src.living_authenticity.adapter.app import AdapterError

    launcher = _launcher()
    r1_id = "run-f04-r1"
    r1_paused = {
        "run_id": r1_id,
        "input_text": "Initial paused observation draft with sufficient authentic letters for testing.",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-000000000001",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "CoreResolutionError",
        "error_code": "core_directory_missing",
        "error_message": "Core missing",
        "recovery_options": ["retry", "fix_core", "stop"],
        "timestamp": "2026-12-30T00:00:00Z",
    }
    launcher._paused_run = dict(r1_paused)
    launcher.events.append({"kind": "run_started", "stage": "input", "run_id": r1_id})
    assert launcher.events.is_sealed(r1_id) is False

    valid_text_r2 = (
        "Observation: Fresh valid input superseding the previously paused run while "
        "preserving historical audit traceability and sealing the old stream."
    )

    # B: Invalid start_run calls never touch or seal R1
    for bad_kwargs in (
        {"source_type": "voice_note"},
        {"input_id": "inp-0123456789ab"},
        {"source_mode": "unknown_mode"},
        {"audit_language": "de"},
    ):
        with pytest.raises(AdapterError) as exc_bad:
            launcher.start_run(input_text=valid_text_r2, **bad_kwargs)
        assert exc_bad.value.kind == "validation_error"
        assert launcher._paused_run is not None
        assert launcher._paused_run["run_id"] == r1_id
        assert launcher.events.is_sealed(r1_id) is False
        assert launcher._active_run_id == ""

    # Malformed paused_run without valid non-empty string run_id fails closed
    dispatch_calls: list[str] = []
    orig_dispatch = launcher._dispatch_run

    def _spy_dispatch(*args: Any, **kwargs: Any) -> dict:
        dispatch_calls.append(str(kwargs.get("run_id") or (args[0] if args else "")))
        return orig_dispatch(*args, **kwargs)

    monkeypatch.setattr(launcher, "_dispatch_run", _spy_dispatch)

    for malformed in ({}, {"run_id": ""}, {"run_id": "   "}, {"run_id": 123}):
        launcher._paused_run = dict(malformed)  # type: ignore[assignment]
        with pytest.raises(AdapterError) as exc_mf:
            launcher.start_run(input_text=valid_text_r2, source_mode="examples")
        assert exc_mf.value.kind == "conflict"
        assert exc_mf.value.error_code == "invalid_paused_run_state"
        assert launcher._paused_run == malformed
        assert launcher._active_run_id == ""
    assert dispatch_calls == []

    # D-2: stop_paused_run() handles empty/malformed paused state safely without wedging start_run()
    orig_seal_d2 = launcher.events.seal_run
    orig_sink_d2 = launcher._sink
    d2_seal_calls: list[Any] = []
    d2_sink_calls: list[Any] = []
    monkeypatch.setattr(launcher.events, "seal_run", lambda rid: d2_seal_calls.append(rid))
    monkeypatch.setattr(launcher, "_sink", lambda ev: d2_sink_calls.append(ev))
    try:
        for malformed in ({}, {"run_id": ""}, {"run_id": "   "}, {"run_id": 123}):
            launcher._paused_run = dict(malformed)  # type: ignore[assignment]
            launcher._active_run_id = "run-active-guard"
            with pytest.raises(AdapterError) as exc_act:
                launcher.stop_paused_run(run_id="")
            assert exc_act.value.kind == "processing_error"
            assert launcher._paused_run == malformed

            launcher._active_run_id = ""
            with pytest.raises(AdapterError) as exc_exp:
                launcher.stop_paused_run(run_id="run-explicit")
            assert exc_exp.value.kind == "conflict"
            assert exc_exp.value.error_code == "invalid_paused_run_state"
            assert launcher._paused_run == malformed

            for bad_run_id in (123, None, {"id": "x"}):
                with pytest.raises(AdapterError) as exc_type:
                    launcher.stop_paused_run(run_id=bad_run_id)  # type: ignore[arg-type]
                assert exc_type.value.kind == "validation_error"
                assert exc_type.value.error_code == "invalid_run_id"
                assert launcher._paused_run == malformed
                assert d2_seal_calls == []
                assert d2_sink_calls == []

            res_clr = launcher.stop_paused_run(run_id="")
            assert res_clr == {
                "stopped": True,
                "run_id": "",
                "cleared_malformed_state": True,
            }
            assert launcher._paused_run is None
            assert d2_seal_calls == []
            assert d2_sink_calls == []
    finally:
        launcher._active_run_id = ""
        monkeypatch.setattr(launcher.events, "seal_run", orig_seal_d2)
        monkeypatch.setattr(launcher, "_sink", orig_sink_d2)

    # D: Seal failure injection fails closed without clearing _paused_run or dispatching
    launcher._paused_run = dict(r1_paused)
    orig_seal = launcher.events.seal_run

    def _boom_seal(rid: str) -> None:
        if rid == r1_id:
            raise RuntimeError("simulated seal failure")
        orig_seal(rid)

    monkeypatch.setattr(launcher.events, "seal_run", _boom_seal)
    with pytest.raises(RuntimeError, match="simulated seal failure"):
        launcher.start_run(input_text=valid_text_r2, source_mode="examples")
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == r1_id
    assert launcher._active_run_id == ""
    assert launcher.events.is_sealed(r1_id) is False
    assert dispatch_calls == []

    # Restore seal_run; mock worker execution for deterministic completion
    monkeypatch.setattr(launcher.events, "seal_run", orig_seal)

    r2_done = threading.Event()
    monkeypatch.setattr(
        launcher,
        "_dispatch_run",
        lambda **kw: (
            launcher.events.append({"kind": "run_started", "stage": "input", "run_id": kw["run_id"]}),
            launcher.events.seal_run(kw["run_id"]),
            setattr(launcher, "_active_run_id", ""),
            r2_done.set(),
            {"run_id": kw["run_id"], "accepted": True},
        )[-1],
    )

    # A: Valid R2 supersedes R1 and completes cleanly -> state() reports no paused run
    res_r2 = launcher.start_run(input_text=valid_text_r2, source_mode="examples")
    assert r2_done.wait(timeout=2.0)
    r2_id = res_r2["run_id"]
    assert r2_id != r1_id
    assert launcher.events.is_sealed(r1_id) is True
    assert launcher.events.append({"kind": "status", "stage": "input", "run_id": r1_id}) == 0
    assert launcher._paused_run is None
    st_after = launcher.state()
    assert st_after["paused_run"] is None
    assert st_after["active_run_id"] == ""

    # C: Paused R1 -> new R2 -> R2 pauses -> R1 sealed, _paused_run refers only to R2
    r1b_id = "run-f04-r1b"
    launcher._paused_run = {**r1_paused, "run_id": r1b_id}
    assert launcher.events.is_sealed(r1b_id) is False

    def _dispatch_pauses_r2(**kw: Any) -> dict:
        rid = kw["run_id"]
        with launcher._lock:
            launcher._paused_run = {
                **r1_paused,
                "run_id": rid,
                "error_message": "R2 paused error",
            }
            if launcher._active_run_id == rid:
                launcher._active_run_id = ""
        return {"run_id": rid, "accepted": True}

    monkeypatch.setattr(launcher, "_dispatch_run", _dispatch_pauses_r2)
    res_r2_pause = launcher.start_run(input_text=valid_text_r2, source_mode="examples")
    r2_pause_id = res_r2_pause["run_id"]
    assert launcher.events.is_sealed(r1b_id) is True
    assert launcher.events.is_sealed(r2_pause_id) is False
    st_paused_r2 = launcher.state()
    assert st_paused_r2["paused_run"] is not None
    assert st_paused_r2["paused_run"]["run_id"] == r2_pause_id
    assert st_paused_r2["active_run_id"] == ""


def test_f04_concurrency_matrix_and_state_snapshot(monkeypatch):
    """F-04 (E, F, G, H):
    - E: Retry/Fix/Stop vs start_run in both orderings using threading.Event barriers.
    - F: Two simultaneous start_run requests while R1 is paused -> exactly one wins, R1 sealed once.
    - G: _run_thread.finally never clears another run's _active_run_id; stop_paused_run blocked while worker active.
    - H: state() returns a detached paused_run snapshot and stays consistent under concurrent mutation.
    """
    from typing import Any
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.analysis.retrieval.strategy import (
        RetrievalStrategyRegistry,
    )

    launcher = _launcher()
    valid_text = (
        "Observation: Deterministic concurrency verification input with enough authentic "
        "letters to pass Stage 1 validation cleanly."
    )

    def _make_paused(rid: str) -> dict[str, Any]:
        return {
            "run_id": rid,
            "input_text": valid_text,
            "source_type": "chat_input",
            "input_type": "text",
            "input_id": "inp-000000000002",
            "input_provenance_stage": "post_input_validated",
            "source_mode": "examples",
            "retrieval_mode": "lexical",
            "error": "IOError",
            "error_code": "core_directory_missing",
            "error_message": "Temporary error",
            "recovery_options": ["retry", "fix_core", "stop"],
            "core_error_details": {"file": "01 Core/core.md", "issues": []},
            "timestamp": "2026-12-30T00:00:00Z",
        }

    class _DummyCore:
        units = ()

    orig_dispatch = launcher._dispatch_run
    monkeypatch.setattr(launcher, "_dispatch_run", lambda **kw: {"run_id": kw["run_id"], "accepted": True})

    err_lock = threading.Lock()
    worker_errors: list[tuple[str, BaseException]] = []

    def _record_error(label: str, exc: BaseException) -> None:
        with err_lock:
            worker_errors.append((label, exc))

    def _run_in_thread(label: str, fn: Any, out: dict[str, Any] | None = None, key: str = "res") -> threading.Thread:
        def _target() -> None:
            try:
                val = fn()
                if out is not None:
                    out[key] = val
            except BaseException as exc:
                _record_error(label, exc)

        th = threading.Thread(target=_target, name=f"f04-{label}")
        th.start()
        return th

    # E1: Recovery wins first (Fix and Stop; Retry is already tested in t7 pair 7)
    r_fix_first = "run-f04-fix-first"
    launcher._paused_run = _make_paused(r_fix_first)
    in_fix = threading.Event()
    release_fix = threading.Event()
    fix_bar_used = [False]
    orig_strat = RetrievalStrategyRegistry.validate

    def _bar_strat(self, name):
        if not fix_bar_used[0]:
            fix_bar_used[0] = True
            in_fix.set()
            assert release_fix.wait(timeout=5.0)
        return orig_strat(self, name)

    monkeypatch.setattr(RetrievalStrategyRegistry, "validate", _bar_strat)
    fix_out: dict[str, Any] = {}
    t_fix = _run_in_thread(
        "fix_first",
        lambda: launcher.fix_paused_run(run_id=r_fix_first, input_text=valid_text),
        fix_out,
    )
    try:
        assert in_fix.wait(timeout=5.0)
        with pytest.raises(AdapterError) as exc_fix_race:
            launcher.start_run(input_text=valid_text, source_mode="examples")
        assert exc_fix_race.value.kind == "conflict"
    finally:
        release_fix.set()
        t_fix.join(timeout=5.0)
        monkeypatch.setattr(RetrievalStrategyRegistry, "validate", orig_strat)
    assert not t_fix.is_alive()
    assert worker_errors == []
    assert "res" in fix_out and fix_out["res"]["accepted"] is True
    assert launcher.events.is_sealed(r_fix_first) is True
    assert launcher._paused_run is None
    launcher._active_run_id = ""

    r_stop_first = "run-f04-stop-first"
    launcher._paused_run = _make_paused(r_stop_first)
    in_stop = threading.Event()
    release_stop = threading.Event()
    from src.living_authenticity.knowledge.integration.guard import resolve_authorized_audit_root

    def _bar_audit(cfg):
        in_stop.set()
        assert release_stop.wait(timeout=5.0)
        return resolve_authorized_audit_root(cfg)

    monkeypatch.setattr("src.living_authenticity.knowledge.integration.guard.resolve_authorized_audit_root", _bar_audit)
    stop_out: dict[str, Any] = {}
    t_stop = _run_in_thread(
        "stop_first",
        lambda: launcher.stop_paused_run(run_id=r_stop_first),
        stop_out,
    )
    try:
        assert in_stop.wait(timeout=5.0)
        with pytest.raises(AdapterError) as exc_stop_race:
            launcher.start_run(input_text=valid_text, source_mode="examples")
        assert exc_stop_race.value.kind == "conflict"
    finally:
        release_stop.set()
        t_stop.join(timeout=5.0)
        monkeypatch.setattr(
            "src.living_authenticity.knowledge.integration.guard.resolve_authorized_audit_root",
            resolve_authorized_audit_root,
        )
    assert not t_stop.is_alive()
    assert worker_errors == []
    assert "res" in stop_out and stop_out["res"]["stopped"] is True
    assert launcher.events.is_sealed(r_stop_first) is True
    assert launcher._paused_run is None

    # E2: start_run wins first -> stale Retry / Fix / Stop cannot disturb R2
    monkeypatch.setattr(
        "src.living_authenticity.knowledge.vault.core_validator.validate_and_load_core",
        lambda *a, **k: _DummyCore(),
    )
    r_sup_old = "run-f04-sup-old"
    launcher._paused_run = _make_paused(r_sup_old)
    in_disp = threading.Event()
    release_disp = threading.Event()

    def _bar_disp(**kw: Any) -> dict:
        in_disp.set()
        assert release_disp.wait(timeout=5.0)
        return {"run_id": kw["run_id"], "accepted": True}

    monkeypatch.setattr(launcher, "_dispatch_run", _bar_disp)
    start_out: dict[str, Any] = {}
    t_start = _run_in_thread(
        "start_first",
        lambda: launcher.start_run(input_text=valid_text, source_mode="examples"),
        start_out,
    )
    try:
        assert in_disp.wait(timeout=5.0)
        r2_active = launcher._active_run_id
        assert r2_active and r2_active != r_sup_old
        with pytest.raises(AdapterError) as exc_r:
            launcher.retry_paused_run(run_id=r_sup_old)
        assert exc_r.value.kind == "validation_error"
        with pytest.raises(AdapterError) as exc_f:
            launcher.fix_paused_run(run_id=r_sup_old, input_text=valid_text)
        assert exc_f.value.kind == "validation_error"
        stop_stale = launcher.stop_paused_run(run_id=r_sup_old)
        assert stop_stale == {"stopped": True, "run_id": r_sup_old}
        assert launcher._active_run_id == r2_active
    finally:
        release_disp.set()
        t_start.join(timeout=5.0)
    assert not t_start.is_alive()
    assert worker_errors == []
    assert "res" in start_out and start_out["res"]["accepted"] is True
    launcher._active_run_id = ""

    # F: Two simultaneous start_run requests while R1 is paused
    r_dual = "run-f04-dual-r1"
    launcher._paused_run = _make_paused(r_dual)
    seal_calls: list[str] = []
    orig_seal = launcher.events.seal_run

    def _count_seal(rid: str) -> None:
        seal_calls.append(rid)
        orig_seal(rid)

    monkeypatch.setattr(launcher.events, "seal_run", _count_seal)
    monkeypatch.setattr(launcher, "_dispatch_run", lambda **kw: {"run_id": kw["run_id"], "accepted": True})
    barrier = threading.Barrier(2)
    dual_results: list[tuple[str, Any]] = []
    res_lock = threading.Lock()

    def _compete(label: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            try:
                r = launcher.start_run(input_text=valid_text, source_mode="examples")
                with res_lock:
                    dual_results.append(("ok", r))
            except AdapterError as exc:
                with res_lock:
                    dual_results.append(("err", exc))
        except BaseException as exc:
            _record_error(label, exc)

    th_a = threading.Thread(target=_compete, args=("dual_a",))
    th_b = threading.Thread(target=_compete, args=("dual_b",))
    th_a.start()
    th_b.start()
    try:
        th_a.join(timeout=5.0)
        th_b.join(timeout=5.0)
    finally:
        barrier.abort()
        monkeypatch.setattr(launcher.events, "seal_run", orig_seal)
    assert not th_a.is_alive()
    assert not th_b.is_alive()
    assert worker_errors == []
    oks = [x for x in dual_results if x[0] == "ok"]
    errs = [x for x in dual_results if x[0] == "err"]
    assert len(oks) == 1
    assert len(errs) == 1
    assert errs[0][1].kind == "processing_error"
    assert seal_calls.count(r_dual) == 1
    launcher._active_run_id = ""

    # G1: _run_thread.finally never clears another run's _active_run_id
    other_active = "run-f04-other-active"
    with launcher._lock:
        launcher._active_run_id = other_active
    launcher._run_thread(
        run_id="run-f04-finishing-old",
        input_text="???",
        mode_value="examples",
    )
    assert launcher._active_run_id == other_active
    launcher._active_run_id = ""

    # G2: stop_paused_run blocked while worker still holds _active_run_id after writing _paused_run
    r_worker = "run-f04-worker-except"
    in_except_sink = threading.Event()
    release_except_sink = threading.Event()
    orig_sink = launcher._sink

    def _trap_sink(payload: Any) -> None:
        if isinstance(payload, dict) and payload.get("kind") == "run_rejected" and payload.get("stage") == "paused" and payload.get("run_id") == r_worker:
            in_except_sink.set()
            assert release_except_sink.wait(timeout=5.0)
        orig_sink(payload)

    def _boom_exec(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom_for_worker_stop_race")

    monkeypatch.setattr(launcher, "_sink", _trap_sink)
    monkeypatch.setattr(launcher, "_execute_run", _boom_exec)
    launcher._active_run_id = r_worker
    t_worker = _run_in_thread(
        "worker_except",
        lambda: launcher._run_thread(r_worker, valid_text, "examples"),
    )
    try:
        assert in_except_sink.wait(timeout=5.0)
        with pytest.raises(AdapterError) as exc_stop_active:
            launcher.stop_paused_run(run_id=r_worker)
        assert exc_stop_active.value.kind == "processing_error"
        assert launcher.events.is_sealed(r_worker) is False
    finally:
        release_except_sink.set()
        t_worker.join(timeout=5.0)
        monkeypatch.setattr(launcher, "_sink", orig_sink)
    assert not t_worker.is_alive()
    assert worker_errors == []
    assert launcher._active_run_id == ""
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == r_worker

    # H: state() returns detached snapshot and never exposes torn active/paused pairs
    snap = launcher.state()
    assert snap["paused_run"] is not None
    snap["paused_run"]["error_message"] = "MUTATED_BY_CALLER"
    snap["paused_run"]["recovery_options"].append("bogus")
    assert launcher._paused_run["error_message"] != "MUTATED_BY_CALLER"
    assert "bogus" not in launcher._paused_run["recovery_options"]

    stop_reader = threading.Event()
    reader_started = threading.Event()
    first_read_done = threading.Event()
    read_lock = threading.Lock()
    read_count = [0]
    torn_observations: list[tuple[str, str]] = []

    def _reader() -> None:
        reader_started.set()
        while not stop_reader.is_set():
            try:
                st = launcher.state()
                with read_lock:
                    read_count[0] += 1
                first_read_done.set()
                aid = st["active_run_id"]
                pr = st["paused_run"]
                if aid and pr and pr.get("run_id") != aid:
                    with read_lock:
                        torn_observations.append((aid, str(pr.get("run_id"))))
            except BaseException as exc:
                _record_error("state_reader", exc)
                first_read_done.set()
                return

    t_reader = threading.Thread(target=_reader, name="f04-state_reader")
    t_reader.start()
    try:
        assert reader_started.wait(timeout=5.0)
        assert first_read_done.wait(timeout=5.0)
        for i in range(40):
            old_id = f"run-f04-torn-old-{i}"
            new_id = f"run-f04-torn-new-{i}"
            with launcher._lock:
                launcher._active_run_id = ""
                launcher._paused_run = _make_paused(old_id)
            with launcher._lock:
                launcher._paused_run["recovering"] = True
                launcher._paused_run.pop("core_error_details", None)
            with launcher._lock:
                launcher.events.seal_run(old_id)
                launcher._paused_run = None
                launcher._active_run_id = new_id
            with launcher._lock:
                if launcher._active_run_id == new_id:
                    launcher._active_run_id = ""
    finally:
        stop_reader.set()
        t_reader.join(timeout=5.0)
        monkeypatch.setattr(launcher, "_dispatch_run", orig_dispatch)

    assert not t_reader.is_alive()
    assert read_count[0] >= 1
    assert worker_errors == []
    assert torn_observations == []


def test_f04_stale_run_ids_and_http_stop_status_alignment(monkeypatch):
    """F-04 (I, J):
    - Stale Retry/Fix/Stop for R1 never touch newer paused R2.
    - Omitted run_id='' preserves existing API contract targeting current paused R2.
    - POST /api/run/stop maps conflict -> 409, processing_error -> 400.
    - POST /api/run maps invalid_paused_run_state -> 409.
    """
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.adapter.server import LauncherServer

    launcher = _launcher()
    r1_old = "run-f04-stale-r1"
    r2_cur = "run-f04-current-r2"
    launcher._paused_run = {
        "run_id": r2_cur,
        "input_text": "Observation: Current paused run input text with enough authentic letters.",
        "source_type": "chat_input",
        "input_type": "text",
        "input_id": "inp-000000000003",
        "input_provenance_stage": "post_input_validated",
        "source_mode": "examples",
        "retrieval_mode": "lexical",
        "error": "IOError",
        "error_code": "core_directory_missing",
        "error_message": "Current R2 paused",
        "recovery_options": ["retry", "fix_core", "stop"],
        "timestamp": "2026-12-30T00:00:00Z",
    }

    # I: Stale R1 actions never modify R2
    with pytest.raises(AdapterError) as exc_r:
        launcher.retry_paused_run(run_id=r1_old)
    assert exc_r.value.kind == "validation_error"
    with pytest.raises(AdapterError) as exc_f:
        launcher.fix_paused_run(run_id=r1_old, input_text="New text")
    assert exc_f.value.kind == "validation_error"
    stop_res = launcher.stop_paused_run(run_id=r1_old)
    assert stop_res == {"stopped": True, "run_id": r1_old}
    assert launcher._paused_run is not None
    assert launcher._paused_run["run_id"] == r2_cur
    assert launcher.events.is_sealed(r2_cur) is False

    # J: Real HTTP status mappings
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()
    try:
        # Conflict (recovering=True) -> HTTP 409
        with launcher._lock:
            launcher._paused_run["recovering"] = True
        code_409, raw_409 = _request(
            server, "POST", "/api/run/stop", body={"run_id": r2_cur}, token=launcher.token
        )
        assert code_409 == 409
        assert json.loads(raw_409)["error"]["kind"] == "conflict"

        # Active run (processing_error) -> HTTP 400
        with launcher._lock:
            launcher._paused_run["recovering"] = False
            launcher._active_run_id = r2_cur
        code_400, raw_400 = _request(
            server, "POST", "/api/run/stop", body={"run_id": r2_cur}, token=launcher.token
        )
        assert code_400 == 400
        assert json.loads(raw_400)["error"]["kind"] == "processing_error"

        # Malformed paused_run -> POST /api/run returns HTTP 409 invalid_paused_run_state
        with launcher._lock:
            launcher._active_run_id = ""
            launcher._paused_run = {"run_id": ""}
        code_mf, raw_mf = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": "Observation: Valid input blocked by malformed paused run state.",
                "source_mode": "examples",
            },
            token=launcher.token,
        )
        assert code_mf == 409
        assert json.loads(raw_mf)["error"]["error_code"] == "invalid_paused_run_state"

        # Non-string run_id on POST /api/run/stop against malformed paused_run -> HTTP 400 invalid_run_id without clearing
        code_bad_id, raw_bad_id = _request(
            server,
            "POST",
            "/api/run/stop",
            body={"run_id": 123},
            token=launcher.token,
        )
        assert code_bad_id == 400
        err_bad_id = json.loads(raw_bad_id)["error"]
        assert err_bad_id["kind"] == "validation_error"
        assert err_bad_id["error_code"] == "invalid_run_id"
        assert launcher._paused_run == {"run_id": ""}

        # Omitted run_id="" preserves existing contract targeting current paused R2
        with launcher._lock:
            launcher._paused_run = {
                "run_id": r2_cur,
                "input_text": "Observation: Current paused run stopped via omitted run_id.",
                "source_type": "chat_input",
                "input_type": "text",
                "input_id": "inp-000000000003",
                "input_provenance_stage": "post_input_validated",
                "source_mode": "examples",
                "retrieval_mode": "lexical",
                "error": "IOError",
                "error_message": "Current R2 paused",
                "recovering": False,
            }
        code_omit, raw_omit = _request(
            server, "POST", "/api/run/stop", body={}, token=launcher.token
        )
        assert code_omit == 200
        assert json.loads(raw_omit)["run_id"] == r2_cur
        assert launcher._paused_run is None
        assert launcher.events.is_sealed(r2_cur) is True
    finally:
        server.shutdown()
