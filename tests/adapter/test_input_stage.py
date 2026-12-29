"""Input stage validation, provenance, safety, audit partitioning, and adapter integration tests.

Synthetic only: no real vault, no network, no staging or audit writes
outside pytest's temporary directories.
"""
import hashlib
import json
import time

import pytest

from src.living_authenticity.adapter import Launcher, LauncherServer
from src.living_authenticity.knowledge.governance.audit import (
    AuditWriter,
    audit_storage_category,
)
from src.living_authenticity.knowledge.input.processor import (
    ACCEPTED_SOURCE_TYPES,
    DEFAULT_MIN_LETTERS,
    MAX_TEXT_BYTES,
    InputProvenance,
    InputValidationResult,
    count_letters,
    count_tokens,
    process_input,
    record_input_failure_audit,
)
from tests.adapter.test_launcher_transport import _request, _server


def test_process_input_valid_text():
    """Valid text with >= 50 authentic letters and default chat_input returns valid result with provenance."""
    text = (
        "This is an authentic research observation documenting how existential autonomy and "
        "self-concordant decisions emerge across experiential modalities in qualitative inquiry, "
        "providing substantive textual evidence for authentic knowledge processing and validation."
    )
    result = process_input(text, source_type="chat_input", source_mode="personal_vault")

    assert result.valid is True
    assert result.reason == ""
    assert result.error_code == ""
    assert result.provenance is not None

    prov = result.provenance
    assert isinstance(prov, InputProvenance)
    assert prov.source_type == "chat_input"
    assert prov.resolved_type == "text"
    assert prov.operating_mode == "personal_vault"
    assert prov.byte_length == len(text.encode("utf-8"))
    assert prov.char_length == len(text)
    assert prov.input_hash == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert prov.input_id == f"inp-{prov.input_hash[:12]}"
    assert "T" in prov.timestamp


def test_process_input_persian_multiline_text():
    """Persian multiline input meeting authentic letter count computes accurate byte and character lengths."""
    text = (
        "یادداشت پژوهشی شماره یک درباره اصالت وجودی و خودآگاهی پایدار انسان.\n"
        "این سطر دوم است که مشاهدات تجربی، مبانی فلسفی و شواهد کیفی را با دقت فراوان "
        "برای ارزیابی و پردازش در بستر دانش مستندسازی و تحلیل می‌نماید تا محتوای کافی وجود داشته باشد."
    )
    result = process_input(text, source_type="chat_input", source_mode="examples")

    assert result.valid is True
    prov = result.provenance
    assert prov is not None
    assert prov.char_length == len(text)
    assert prov.byte_length == len(text.encode("utf-8"))
    assert prov.byte_length > prov.char_length  # UTF-8 multibyte Persian characters
    assert prov.input_id.startswith("inp-")


def test_process_input_custom_valid_input_id():
    """Backend always derives input_id from SHA-256 and never keeps a mismatched client ID."""
    custom_id = "inp-client12345"
    text = (
        "This valid research note provides substantive phenomenological depth and clear conceptual "
        "boundaries across multiple qualitative dimensions to comfortably satisfy the minimum 50-letter "
        "threshold required by the knowledge input evaluation system."
    )
    result = process_input(text, source_type="chat_input", input_id=custom_id)
    assert result.valid is True
    assert result.provenance is not None
    expected_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert result.provenance.input_hash == expected_hash
    assert result.provenance.input_id == f"inp-{expected_hash[:12]}"
    assert result.provenance.input_id != custom_id


def test_process_input_rejects_empty_and_whitespace():
    """Empty and whitespace-only text must be rejected with empty_input code."""
    res_empty = process_input("", source_type="chat_input")
    assert res_empty.valid is False
    assert res_empty.error_code == "empty_input"
    assert res_empty.provenance is None

    res_ws = process_input("   \t\n  \r\n  ", source_type="chat_input")
    assert res_ws.valid is False
    assert res_ws.error_code == "empty_input"
    assert res_ws.provenance is None


def test_process_input_rejects_non_string():
    """Non-string inputs must fail with invalid_input_type."""
    for invalid in [None, 12345, ["list"], {"key": "val"}]:
        res = process_input(invalid, source_type="chat_input")
        assert res.valid is False
        assert res.error_code == "invalid_input_type"
        assert res.provenance is None


def test_process_input_rejects_unsupported_source_type():
    """Only 'chat_input' is currently accepted; file uploads or voice are rejected."""
    for unsupported in ["file_upload", "voice", "scan", "api_batch", ""]:
        res = process_input("Some text", source_type=unsupported)
        assert res.valid is False
        assert res.error_code == "unsupported_source_type"
        assert "unsupported source_type" in res.reason


def test_process_input_rejects_invalid_source_mode():
    """Invalid source_mode must fail with invalid_source_mode."""
    for invalid_mode in ["unrestricted", "cloud", "production", ""]:
        res = process_input("Some text", source_type="chat_input", source_mode=invalid_mode)
        assert res.valid is False
        assert res.error_code == "invalid_source_mode"


def test_process_input_rejects_oversized_text():
    """Text exceeding max_bytes limit is rejected with size_limit_exceeded."""
    small_limit = 32
    oversized = "a" * (small_limit + 1)
    res = process_input(oversized, source_type="chat_input", max_bytes=small_limit)
    assert res.valid is False
    assert res.error_code == "size_limit_exceeded"
    assert "exceeds maximum limit" in res.reason


def test_record_input_failure_audit_partitions_into_failed_and_never_leaks_text(tmp_path):
    """Audit record for input validation failure partitions into failed/ and NEVER contains raw text."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    writer = AuditWriter(str(audit_root))

    secret_raw_text = "CONFIDENTIAL_PRIVATE_INPUT_RESEARCH_SECRET_XYZ"
    res = process_input(secret_raw_text, source_type="unsupported_source")
    assert res.valid is False

    receipt = record_input_failure_audit(
        writer,
        run_id="run-test-input-fail",
        validation_result=res,
        operating_mode="examples",
        input_text=secret_raw_text,
    )
    assert receipt is not None
    assert receipt["storage_category"] == "failed"
    assert "audit_path" in receipt

    # Verify audit file location: must be in failed/audit.jsonl
    failed_log = audit_root / "failed" / "audit.jsonl"
    assert failed_log.is_file(), "failure audit record must be written to failed/audit.jsonl"

    # Verify error log does NOT exist or does not contain this record (not classified as operational error)
    errors_log = audit_root / "errors" / "audit.jsonl"
    assert not errors_log.exists()

    content = failed_log.read_text(encoding="utf-8")
    records = [json.loads(line) for line in content.splitlines() if line.strip()]
    assert len(records) == 1
    rec = records[0]

    assert rec["run_id"] == "run-test-input-fail"
    assert rec["terminal_outcome"] == "input_validation_failed"
    assert rec["storage_category"] == "failed"
    assert rec["operating_mode"] == "examples"
    assert rec["input_hash"] == hashlib.sha256(secret_raw_text.encode("utf-8")).hexdigest()
    assert rec["approval_approved"] is False
    assert rec["execution_attempted"] is False
    assert rec["execution_executed"] is False

    # CRITICAL PRIVACY VERIFICATION: Raw text must NEVER appear anywhere in the audit log file
    assert secret_raw_text not in content


def test_api_run_rejects_unsupported_source_type_synchronously():
    """POST /api/run with an unsupported source_type returns 400 validation_error immediately."""
    launcher, server = _server()
    try:
        status, data = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": "hello",
                "source_mode": "examples",
                "source_type": "file_upload",
            },
            token=launcher.token,
        )
        assert status == 400
        payload = json.loads(data)
        assert payload["error"]["kind"] == "validation_error"
        assert "unsupported source_type" in payload["error"]["message"]
    finally:
        server.shutdown()


def test_api_run_accepts_valid_chat_input():
    """POST /api/run with valid chat_input returns 202 with accepted=True and source_type."""
    launcher, server = _server()
    try:
        status, data = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": "A valid synthetic note for input stage testing.",
                "source_mode": "examples",
                "source_type": "chat_input",
            },
            token=launcher.token,
        )
        assert status == 202
        payload = json.loads(data)
        assert payload["accepted"] is True
        assert payload["source_type"] == "chat_input"
        assert payload["run_id"].startswith("run-")
    finally:
        server.shutdown()


def test_run_thread_input_validation_failure_emits_events_and_audits(tmp_path):
    """When input validation fails inside _run_thread (e.g. whitespace-only), it halts and audits."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    launcher = Launcher(
        paths={"staging": {"root": ""}, "audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    # Empty text bypasses /api/run if passed directly to start_run or _run_thread
    # but process_input catches it
    run_id = "run-empty-test"
    launcher._run_thread(
        run_id=run_id,
        input_text="   \n\t  ",
        mode_value="examples",
        source_type="chat_input",
    )

    events = launcher.events.since(0)
    kinds = [e.get("kind") for e in events]
    stages = [e.get("stage") for e in events]

    assert "run_started" in kinds
    assert "stage_started" in kinds
    assert "input" in stages
    assert "stopped" in kinds
    assert "run_rejected" in kinds

    # Verify run report
    report = launcher.run_status(run_id)
    assert report["accepted"] is False
    assert report["terminal_outcome"] == "input_validation_failed"
    assert report["processed"] == 0
    assert report["executed"] == 0

    # Verify audit record written to failed/audit.jsonl
    failed_log = audit_root / "failed" / "audit.jsonl"
    assert failed_log.is_file()
    records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("terminal_outcome") == "input_validation_failed" for r in records)


def test_run_thread_input_success_hands_off_to_ingestion_with_provenance(tmp_path):
    """Successful input validation emits stage_completed for input and passes provenance to ingestion."""
    staging_root = tmp_path / "staging"
    audit_root = tmp_path / "audit"
    staging_root.mkdir()
    audit_root.mkdir()

    launcher = Launcher(
        paths={"staging": {"root": str(staging_root)}, "audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    input_text = (
        "Authentic researcher entry for downstream handoff test evaluating how ontological "
        "commitments and epistemological boundaries interact within qualitative research "
        "environments to yield actionable knowledge artifacts, verifiable observations, and robust "
        "empirical evidence across iterative validation phases."
    )
    run_id = "run-success-input"

    expected_hash = hashlib.sha256(input_text.encode("utf-8")).hexdigest()
    expected_input_id = f"inp-{expected_hash[:12]}"

    # Start run and wait briefly for completion
    resp = launcher.start_run(
        input_text=input_text,
        source_mode="examples",
        source_type="chat_input",
    )
    assert resp["accepted"] is True

    # Poll launcher report for up to 5 seconds
    deadline = time.time() + 5.0
    report = None
    while time.time() < deadline:
        report = launcher.run_status(resp["run_id"])
        if not report.get("active", False) and report.get("run_id"):
            break
        time.sleep(0.05)

    assert report is not None
    events = launcher.events.since(0)
    stage_events = [e for e in events if e.get("run_id") == resp["run_id"]]
    stages_completed = [e.get("stage") for e in stage_events if e.get("kind") == "stage_completed"]

    assert "input" in stages_completed

    # Check provenance_id substep emits both input_id and input_hash
    prov_completed_ev = next(
        e for e in stage_events
        if e.get("kind") == "status"
        and e.get("stage") == "input"
        and e.get("operation") == "provenance_id"
        and e.get("phase") == "completed"
    )
    assert prov_completed_ev["input_id"] == expected_input_id
    assert prov_completed_ev["input_hash"] == expected_hash
    assert prov_completed_ev["content_hash"] == expected_hash

    # Check input stage completed event payload
    input_completed_ev = next(e for e in stage_events if e.get("kind") == "stage_completed" and e.get("stage") == "input")
    assert input_completed_ev["input_id"] == expected_input_id
    assert input_completed_ev["input_hash"] == expected_hash

    # Check ingestion stage started event
    ingestion_started_ev = next((e for e in stage_events if e.get("kind") == "stage_started" and e.get("stage") == "ingestion"), None)
    assert ingestion_started_ev is not None


def test_load_knowledge_corpus_examples_mode():
    """In Test Mode ('examples'), corpus and core are strictly loaded from synthetic examples."""
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    launcher = Launcher(
        paths={"obsidian": {"vault": ""}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    pipe = EvidenceFirstPipeline()
    corpus_units, core_units, vault_ctx = launcher._load_knowledge_corpus("examples", pipe, launcher.paths(), run_id="run-test-ex")

    assert len(corpus_units) >= 2
    assert len(core_units) >= 1
    assert vault_ctx is None

    # Check status event emitted for retrieval
    events = launcher.events.since(0)
    retrieval_ev = next(e for e in events if e.get("stage") == "retrieval" and "Test Mode" in e.get("message", ""))
    assert "synthetic examples" in retrieval_ev["message"]


def test_load_knowledge_corpus_vault_mode_configured(tmp_path):
    """In Vault Mode ('personal_vault'), corpus is loaded from the researcher's authentic vault."""
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    vault_dir = tmp_path / "MyAuthenticVault"
    vault_dir.mkdir()
    core_dir = vault_dir / "01 Core"
    core_dir.mkdir()
    (core_dir / "core.md").write_text(
        "---\nid: authentic_core\ntitle: Authentic Core\ncanonical_type: Core\ndraft: false\n---\n# Authentic Core\nFoundational principles.\n",
        encoding="utf-8",
    )
    (vault_dir / "01-observation.md").write_text("# Authentic Observation\nDeep inquiry on authenticity and awareness.", encoding="utf-8")

    launcher = Launcher(
        paths={"obsidian": {"vault": str(vault_dir)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    pipe = EvidenceFirstPipeline()
    corpus_units, core_units, vault_ctx = launcher._load_knowledge_corpus("personal_vault", pipe, launcher.paths(), run_id="run-test-vault")

    assert len(corpus_units) >= 2
    assert any("authenticity and awareness" in u.cleaned_text for u in corpus_units)
    assert len(core_units) >= 1
    assert vault_ctx is not None
    assert len(vault_ctx) >= 1

    events = launcher.events.since(0)
    retrieval_ev = next(e for e in events if e.get("stage") == "retrieval" and "Vault Mode" in e.get("message", ""))
    assert "authentic Vault" in retrieval_ev["message"]


def test_load_knowledge_corpus_vault_mode_unconfigured():
    """When vault is not configured in personal_vault mode, fail closed (no silent fallback)."""
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline

    launcher = Launcher(
        paths={"obsidian": {"vault": ""}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    pipe = EvidenceFirstPipeline()
    with pytest.raises(AdapterError) as exc_info:
        launcher._load_knowledge_corpus("personal_vault", pipe, launcher.paths(), run_id="run-test-unconf")

    assert exc_info.value.error_code == "missing_vault_root"


def test_count_letters_and_tokens_accuracy():
    """Letters and tokens are accurately identified across English, Persian (with ZWNJ), and symbols."""
    # Persian with ZWNJ
    fa_text = "این پژوهش‌ها پیوسته بررسی می‌شوند."
    assert count_letters(fa_text) == 27
    assert count_tokens(fa_text) == 5

    # English with punctuation and numbers
    en_text = "Authentic note #42! Validated at 100%."
    assert count_letters(en_text) == 24  # A-u-t-h-e-n-t-i-c (9) + n-o-t-e (4) + V-a-l-i-d-a-t-e-d (9) + a-t (2)
    assert count_tokens(en_text) == 6   # Authentic, note, 42, Validated, at, 100

    # Punctuation only
    assert count_letters("??? ... --- !!!") == 0
    assert count_tokens("??? ... --- !!!") == 0


def test_process_input_halts_under_min_letters_boundary():
    """Inputs with fewer than 50 authentic letters halt appropriately at input stage with English reasons."""
    punctuation_inputs = ["???", "....", "---", "ـ" * 60]
    for p_text in punctuation_inputs:
        res = process_input(p_text)
        assert res.valid is False
        assert res.outcome.value == "REJECTED"
        assert res.error_code == "punctuation_only"
        assert res.recovery_options == ()

    ambiguous_inputs = ["a", "x", "1", "ب", "(x)"]
    for a_text in ambiguous_inputs:
        res = process_input(a_text)
        assert res.valid is False
        assert res.outcome.value == "NEEDS_CLARIFICATION"
        assert res.error_code == "clarification_needed"
        assert res.recovery_options == ()

    short_inputs = [
        "aaaaaaaaaaaaaaaa",
        "asdfasdfasdfasdf",
        "Why?",
        "چرا؟",
        "AI-001",
        "x = y + 1",
        "TODO: verify citation [42]",
        "اصالت وجودی و خودآگاهی انسان",
        "Is authenticity relational or ontological?",
        "This short note has only thirty-five letters total.",
    ]
    for short_text in short_inputs:
        res = process_input(short_text)
        assert res.valid is False
        assert res.outcome.value == "NEEDS_CLARIFICATION"
        assert res.error_code == "insufficient_letter_count"
        assert "minimum 50 authentic letters required" in res.reason.lower()
        assert res.recovery_options == ()  # No Fix or Stop for INPUT


def test_process_input_rejects_repeated_character_spam():
    """Inputs with repetitive identical character sequences exceeding letter limit are rejected as spam."""
    spam = "aaaaaaaaaaaaaaaa " * 35
    res = process_input(spam)
    assert res.valid is False
    assert res.outcome.value == "REJECTED"
    assert res.error_code == "repeated_char_noise"
    assert res.recovery_options == ()  # No Fix or Stop for INPUT


def test_process_input_accepts_substantive_multilingual_research():
    """Research content meeting the 50 authentic letters minimum boundary is accepted with provenance."""
    text_en = (
        "This qualitative research inquiry investigates how authentic individual agency and "
        "existential self-awareness interact within organizational knowledge structures, comparing "
        "traditional ontological assumptions with contemporary phenomenology across longitudinal field "
        "observations and iterative hermeneutic analysis."
    )
    res_en = process_input(text_en, source_type="chat_input", source_mode="examples")
    assert res_en.valid is True
    assert res_en.outcome.value == "ACCEPTED"
    assert res_en.can_proceed is True
    assert res_en.provenance is not None

    text_fa = (
        "این پژوهش کیفی و اصیل به بررسی چگونگی شکل‌گیری آگاهی انسانی و پیوند آن با تصمیم‌گیری "
        "مستقل در بستر محیط‌های چندگانه اجتماعی و فلسفی می‌پردازد تا داده‌ها و شواهد تجربی کافی "
        "برای پردازش عمیق و بازیابی دقیق مفاهیم بنیادین فراهم گردد."
    )
    res_fa = process_input(text_fa, source_type="chat_input", source_mode="personal_vault")
    assert res_fa.valid is True
    assert res_fa.outcome.value == "ACCEPTED"
    assert res_fa.can_proceed is True
    assert res_fa.provenance is not None


def test_clarification_outcome_does_not_proceed_to_ingestion(tmp_path):
    """When input needs clarification, pipeline stops at input stage and does not start ingestion."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    launcher = Launcher(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    run_id = "run-clarify-test"
    launcher._run_thread(
        run_id=run_id,
        input_text="x",  # Ambiguous single token
        mode_value="examples",
    )

    events = launcher.events.since(0)
    kinds = [e.get("kind") for e in events]
    stages = [e.get("stage") for e in events]

    assert "run_rejected" in kinds
    # Ingestion stage must NOT have started
    assert not any(e.get("stage") == "ingestion" for e in events)

    report = launcher.run_status(run_id)
    assert report["accepted"] is False
    assert report["outcome"] == "NEEDS_CLARIFICATION"
    assert report["terminal_outcome"] == "input_clarification_required"


def test_cancellation_before_downstream_stops_cleanly(tmp_path):
    """When a run is cancelled cooperatively, it stops at the safe boundary and audits."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()

    launcher = Launcher(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    run_id = "run-cancel-early"
    secret_text = "A completely valid private note that gets cancelled before processing."
    # Mark run_id as cancelled prior to or during execution
    with launcher._lock:
        launcher._cancel_flags.add(run_id)

    launcher._run_thread(
        run_id=run_id,
        input_text=secret_text,
        mode_value="examples",
    )

    events = launcher.events.since(0)
    stop_events = [e for e in events if e.get("kind") == "stopped"]
    assert len(stop_events) >= 1
    assert any("cancelled" in e.get("message", "").lower() for e in stop_events)

    report = launcher.run_status(run_id)
    assert report["accepted"] is False
    assert report["outcome"] == "STOPPED"
    assert report["terminal_outcome"] == "stopped_by_user"
    # Ingestion must not have executed
    assert not any(e.get("stage") == "ingestion" for e in events)

    # Audit verification: Cancellation must be recorded in failed/audit.jsonl
    failed_log = audit_root / "failed" / "audit.jsonl"
    assert failed_log.is_file(), "cancellation must be persisted to failed/audit.jsonl"
    records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("terminal_outcome") == "stopped_by_user" for r in records)

    # Privacy verification: raw text must NEVER be leaked to audit
    content = failed_log.read_text(encoding="utf-8")
    assert secret_text not in content


def test_i1_unicode_letter_counting_rules():
    """I.1 rules: NFC normalization, Persian/Arabic, exclude Tatweel/ZWNJ/marks/digits/punct/ws, keep valid Lm."""
    import unicodedata
    import src.living_authenticity.knowledge.input as input_pkg
    import src.living_authenticity.knowledge.input.processor as proc

    # Dead 30-word symbols removed
    assert not hasattr(proc, "DEFAULT_MIN_WORDS")
    assert not hasattr(proc, "count_words")
    assert "DEFAULT_MIN_LETTERS" in input_pkg.__all__
    assert DEFAULT_MIN_LETTERS == 50

    # NFC normalization: NFD Hangul Jamo composes to 1 NFC syllable; NFD Latin accent composes to 1 letter
    hangul_nfd = "\u1100\u1161"  # NFD: 2 Jamo Lo chars; NFC: \uac00 (1 Lo char)
    assert unicodedata.normalize("NFC", hangul_nfd) == "\uac00"
    assert count_letters(hangul_nfd) == 1
    assert count_letters("\uac00") == 1

    latin_nfd = "e\u0301"
    assert count_letters(latin_nfd) == 1
    assert count_letters(unicodedata.normalize("NFC", latin_nfd)) == 1

    # Persian and Arabic letters counted accurately
    assert count_letters("سلام") == 4
    assert count_letters("کتابِ پژوهش") == 9  # kasra U+0650 combining mark excluded, space excluded

    # ZWNJ (U+200C) and Arabic Tatweel (U+0640) excluded
    assert count_letters("می\u200cشود") == 5
    assert count_letters("س\u0640\u0640\u0640لام") == 4
    assert count_letters("\u0640" * 50) == 0

    # Combining marks, digits (Latin & Persian), punctuation, whitespace excluded
    noise_padding = "\u064e\u0650\u0301 0123456789 ۰۱۲۳۴۵۶۷۸۹ !?.,،؛:\t\n"
    assert count_letters(noise_padding) == 0

    # Valid modifier letters (category Lm) in other languages MUST NOT be discarded
    for mod_letter in ("\u30fc", "\u3005", "\u02b0", "\u02d0", "\u02bb", "\u02bc"):
        assert unicodedata.category(mod_letter) == "Lm"
        assert count_letters(mod_letter) == 1


def test_i1_exact_50_letter_boundary_and_noise_filters():
    """Exact 49 vs 50 authentic letter boundary, punctuation-only, fragment spam, and English reason."""
    noise = "\u0640" * 10 + "\u200c" * 5 + "\u064e\u0650" + "۱۲۳۴۵67890!?.,،   \n"
    letters_49 = "ابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهیabcdefghijklmnopqrstuvwxyz"[:49]
    assert count_letters(letters_49 + noise) == 49
    res_49 = process_input(letters_49 + noise)
    assert res_49.valid is False
    assert res_49.outcome.value == "NEEDS_CLARIFICATION"
    assert res_49.error_code == "insufficient_letter_count"
    assert "minimum 50 authentic letters required" in res_49.reason.lower()

    # Adding 1 valid non-Tatweel Lm modifier letter reaches 50 and passes
    letters_50_with_lm = letters_49 + "\u30fc" + noise
    assert count_letters(letters_50_with_lm) == 50
    res_50 = process_input(letters_50_with_lm)
    assert res_50.valid is True
    assert res_50.outcome.value == "ACCEPTED"

    # Repeated fragment noise >= 50 letters rejected cleanly in noise_defense
    frag_spam = "asdfasdf" * 8
    res_frag = process_input(frag_spam)
    assert res_frag.valid is False
    assert res_frag.outcome.value == "REJECTED"
    assert res_frag.error_code == "repeated_fragment_noise"

    # Punctuation/Tatweel-only >= 50 chars rejected cleanly as punctuation_only
    punct_long = "!?.،؛\u0640" * 15
    res_punct = process_input(punct_long)
    assert res_punct.valid is False
    assert res_punct.outcome.value == "REJECTED"
    assert res_punct.error_code == "punctuation_only"


def test_api_run_accepts_near_1mb_utf8_payload_envelope():
    """HTTP transport MAX_JSON_BODY headroom lets a ~1MB input_text reach process_input() instead of 413."""
    launcher, server = _server()
    try:
        chunk = "Authentic qualitative observation on phenomenological agency and self-awareness. "
        reps = MAX_TEXT_BYTES // len(chunk.encode("utf-8"))
        near_1mb_text = (chunk * reps).ljust(MAX_TEXT_BYTES - 10, "a")
        assert len(near_1mb_text.encode("utf-8")) == MAX_TEXT_BYTES - 10
        body = {"input_text": near_1mb_text, "source_mode": "examples", "source_type": "chat_input"}
        assert len(json.dumps(body).encode("utf-8")) > MAX_TEXT_BYTES
        status, data = _request(
            server,
            "POST",
            "/api/run",
            body=body,
            token=launcher.token,
        )
        assert status == 202
        assert json.loads(data)["accepted"] is True
    finally:
        server.shutdown()


def test_persist_input_failure_audit_validates_receipt(tmp_path, monkeypatch):
    """If record_input_failure_audit returns an invalid/unconfirmed receipt, Launcher emits audit_failed."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher = Launcher(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    import src.living_authenticity.knowledge.input.processor as proc

    monkeypatch.setattr(
        proc,
        "record_input_failure_audit",
        lambda *a, **kw: {"persisted": True, "durability": "unconfirmed", "record_id": "aud-1", "audit_path": "x"},
    )
    run_id = "run-bad-receipt"
    launcher._run_thread(run_id=run_id, input_text="too short", mode_value="examples")
    events = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    assert any(e.get("kind") == "audit_failed" for e in events)
    assert not any(e.get("kind") == "audit_persisted" for e in events)
    assert launcher.run_status(run_id)["audit_persisted"] is False


def test_is_valid_input_id_option_a_contract_and_fallback():
    """Option A preserves caller-supplied inp- IDs up to 64 chars while rejecting unsafe forms."""
    from src.living_authenticity.knowledge.input import (
        MAX_INPUT_ID_LENGTH,
        is_valid_input_id,
    )

    assert MAX_INPUT_ID_LENGTH == 64

    # Preserved legitimate caller-supplied identifiers
    for valid_id in (
        "inp-client12345",
        "inp-provtest123",
        "inp-test-5stages",
        "inp-exact-prov-456",
        "inp-" + "a" * 60,  # exactly 64 chars
    ):
        assert is_valid_input_id(valid_id) is True, f"expected valid: {valid_id}"

    # Rejected forms
    for invalid_id in (
        None,
        12345,
        "",
        "inp-",
        "client-12345",
        "inp-" + "a" * 61,  # 65 chars exceeds MAX_INPUT_ID_LENGTH
        " inp-abc123",
        "inp-abc123 ",
        "inp-abc 123",
        "inp-abc:123",
        "inp-abc\n123",
        "inp-abc\x00123",
        "inp-abc\x7f123",
        "inp-invalid",
        "inp-cancelled",
        "inp-empty",
        "inp-encoding-err",
        "inp-control-err",
        "inp-oversized",
    ):
        assert is_valid_input_id(invalid_id) is False, f"expected invalid: {invalid_id!r}"

    # process_input always derives input_id strictly from content_hash, ignoring caller overrides
    valid_text = (
        "Authentic qualitative research observation exploring lived agency "
        "and phenomenological meaning across daily reflection."
    )
    res_valid = process_input(valid_text, input_id="  inp-client12345  ")
    assert res_valid.valid is True
    assert res_valid.input_id == f"inp-{res_valid.content_hash[:12]}"

    res_fallback = process_input(valid_text, input_id="inp-invalid")
    assert res_fallback.valid is True
    assert res_fallback.input_id == f"inp-{res_fallback.content_hash[:12]}"

    res_too_long = process_input(valid_text, input_id="inp-" + "x" * 61)
    assert res_too_long.valid is True
    assert res_too_long.input_id == f"inp-{res_too_long.content_hash[:12]}"


def test_record_input_failure_audit_strict_semantics_and_privacy(tmp_path):
    """Rejection audits preserve sanitized source_type, strict query_unit_id='', and empty input_hash_source."""
    from dataclasses import fields as dataclass_fields
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
    from src.living_authenticity.knowledge.input import (
        build_unsupported_source_result,
        record_input_failure_audit,
    )

    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    writer = AuditWriter(str(audit_root))
    expected_keys = {f.name for f in dataclass_fields(AuditRecord)}

    secret_text = "PRIVATE_UNSUPPORTED_SOURCE_TEXT_DO_NOT_LOG_98765"
    long_source = "file:upload\n" + "z" * 100
    rej_with_text = build_unsupported_source_result(
        source_type=long_source,
        operating_mode="examples",
        input_text=secret_text,
        run_id="run-rej-text-1",
    )
    assert len(rej_with_text.source_type) == 64
    assert ":" not in rej_with_text.source_type
    assert "\n" not in rej_with_text.source_type
    assert rej_with_text.input_id == f"inp-{rej_with_text.content_hash[:12]}"
    assert rej_with_text.input_id != "inp-invalid"

    receipt_1 = record_input_failure_audit(
        writer,
        run_id="run-rej-text-1",
        validation_result=rej_with_text,
        operating_mode="examples",
        input_text=secret_text,
    )
    assert receipt_1 is not None
    assert receipt_1["persisted"] is True

    rej_no_text = build_unsupported_source_result(
        source_type="voice_note",
        operating_mode="examples",
        input_text=None,
        input_id=None,
        run_id="run-rej-notext-2",
    )
    assert rej_no_text.input_id == ""
    assert rej_no_text.content_hash == ""
    receipt_2 = record_input_failure_audit(
        writer,
        run_id="run-rej-notext-2",
        validation_result=rej_no_text,
        operating_mode="examples",
        input_text=None,
    )
    assert receipt_2 is not None
    assert receipt_2["persisted"] is True

    failed_log = audit_root / "failed" / "audit.jsonl"
    raw_log = failed_log.read_text(encoding="utf-8")
    assert secret_text not in raw_log
    assert "inp-invalid" not in raw_log

    rows = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
    assert len(rows) == 2
    rec1, rec2 = rows

    assert set(rec1.keys()) == expected_keys | {"persistence_timestamp", "record_digest", "storage_category"}
    assert "source_type" not in rec1
    assert "input_id" not in rec1
    assert rec1["query_unit_id"] == ""
    assert rec1["input_hash_source"] == ""
    assert rec1["input_hash"] == rej_with_text.content_hash
    assert rec1["query_source"] == f"{rej_with_text.source_type}:{rej_with_text.input_id}"
    assert rec1["provenance"] == [
        f"source_type:{rej_with_text.source_type}",
        f"input_id:{rej_with_text.input_id}",
    ]

    assert set(rec2.keys()) == expected_keys | {"persistence_timestamp", "record_digest", "storage_category"}
    assert "source_type" not in rec2
    assert "input_id" not in rec2
    assert rec2["query_unit_id"] == ""
    assert rec2["input_hash"] == ""
    assert rec2["input_hash_source"] == ""
    assert rec2["query_source"] == "voice_note"
    assert rec2["provenance"] == ["source_type:voice_note"]


def test_api_run_unsupported_source_audit_and_failure_isolation(tmp_path, monkeypatch):
    """Synchronous POST /api/run rejection returns 400 error_code, audits cleanly, emits no SSE, and isolates audit errors."""
    from src.living_authenticity.knowledge.governance.audit import AuditWriter

    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher, server = _server(paths={"audit": {"root": str(audit_root)}})
    secret_text = "CONFIDENTIAL_SYNC_REJECTION_TEXT_4321"
    try:
        # 1. Normal synchronous rejection with audit persistence
        status, data = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": secret_text,
                "source_mode": "examples",
                "source_type": "pdf_upload",
            },
            token=launcher.token,
        )
        assert status == 400
        payload = json.loads(data)
        assert payload["error"]["kind"] == "validation_error"
        assert payload["error"]["error_code"] == "unsupported_source_type"
        assert launcher._active_run_id == ""
        assert launcher.events.since(0) == []

        failed_log = audit_root / "failed" / "audit.jsonl"
        assert failed_log.is_file()
        raw_log = failed_log.read_text(encoding="utf-8")
        assert secret_text not in raw_log
        records = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
        assert len(records) == 1
        assert records[0]["query_unit_id"] == ""
        assert records[0]["input_hash_source"] == ""
        assert records[0]["query_source"].startswith("pdf_upload:inp-")
        assert records[0]["terminal_outcome"] == "input_validation_failed"

        # 2. Audit persistence failure must NOT mask the original validation error
        def failing_append(self, record):
            raise OSError("Simulated disk full during rejection audit")

        monkeypatch.setattr(AuditWriter, "append", failing_append)
        status2, data2 = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": secret_text,
                "source_mode": "examples",
                "source_type": "audio_upload",
            },
            token=launcher.token,
        )
        assert status2 == 400
        payload2 = json.loads(data2)
        assert payload2["error"]["kind"] == "validation_error"
        assert payload2["error"]["error_code"] == "unsupported_source_type"
        assert "audio_upload" in payload2["error"]["message"]
        assert launcher._active_run_id == ""
        assert launcher.events.since(0) == []
    finally:
        server.shutdown()


def test_execute_run_fails_closed_on_invalid_input_provenance(tmp_path):
    """_execute_run refuses to enter ingestion without valid source_type and input_id."""
    from src.living_authenticity.adapter.app import AdapterError
    from src.living_authenticity.knowledge.input.processor import InputProvenance
    from tests._test_core_helpers import build_test_validated_core
    from tests.integration.test_run_governance import _core

    launcher = Launcher(
        paths={"audit": {"root": str(tmp_path / "audit")}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    val_core = build_test_validated_core([_core()], source_path="core", core_hash="hash_fc")
    import src.living_authenticity.knowledge.vault.core_validator as cv
    orig_val = cv.validate_and_load_core
    cv.validate_and_load_core = lambda **kw: val_core
    try:
        with pytest.raises(AdapterError) as exc_none:
            launcher._execute_run("run-fc-1", "Valid note text.", "examples", input_provenance=None)
        assert exc_none.value.error_code == "unsupported_source_type"

        bad_source_prov = InputProvenance(
            input_id="inp-valid123",
            input_hash="a" * 64,
            source_type="pdf_upload",
            resolved_type="text",
            byte_length=16,
            char_length=16,
            timestamp="2026-12-27T00:00:00Z",
            operating_mode="examples",
            run_id="run-fc-2",
            input_type="text",
        )
        with pytest.raises(AdapterError) as exc_src:
            launcher._execute_run("run-fc-2", "Valid note text.", "examples", input_provenance=bad_source_prov)
        assert exc_src.value.error_code == "unsupported_source_type"

        bad_id_prov = InputProvenance(
            input_id="inp-invalid",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=16,
            char_length=16,
            timestamp="2026-12-27T00:00:00Z",
            operating_mode="examples",
            run_id="run-fc-3",
            input_type="text",
        )
        with pytest.raises(AdapterError) as exc_id:
            launcher._execute_run("run-fc-3", "Valid note text.", "examples", input_provenance=bad_id_prov)
        assert exc_id.value.error_code == "invalid_input_provenance"

        # Approach B: empty input_type must fail closed even when resolved_type="text" (NO fallback)
        missing_type_prov = InputProvenance(
            input_id="inp-valid123",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=16,
            char_length=16,
            timestamp="2026-12-27T00:00:00Z",
            operating_mode="examples",
            run_id="run-fc-4",
            input_type="",
        )
        with pytest.raises(AdapterError) as exc_missing_type:
            launcher._execute_run("run-fc-4", "Valid note text.", "examples", input_provenance=missing_type_prov)
        assert exc_missing_type.value.error_code == "unsupported_input_type"

        bad_type_prov = InputProvenance(
            input_id="inp-valid123",
            input_hash="a" * 64,
            source_type="chat_input",
            resolved_type="text",
            byte_length=16,
            char_length=16,
            timestamp="2026-12-27T00:00:00Z",
            operating_mode="examples",
            run_id="run-fc-5",
            input_type="pdf",
        )
        with pytest.raises(AdapterError) as exc_bad_type:
            launcher._execute_run("run-fc-5", "Valid note text.", "examples", input_provenance=bad_type_prov)
        assert exc_bad_type.value.error_code == "unsupported_input_type"
    finally:
        cv.validate_and_load_core = orig_val


def test_runner_run_one_strict_provenance_all_six_cases():
    """Verify deterministic runner._extract_ingestion_provenance() and _run_one() error audits for all 6 cases."""
    from types import SimpleNamespace
    from src.living_authenticity.knowledge.integration.runner import (
        _extract_ingestion_provenance,
        _run_one,
    )

    class FailingPipe:
        def run_ingestion(self, ingestion, **kwargs):
            raise RuntimeError("Simulated downstream analysis failure")

    # Case 1: Both valid source_type and input_id + input_provenance hash + genuine KnowledgeUnit
    ku = SimpleNamespace(id="ku-real-001", source="ignored-source", input_id="inp-meta1234", input_hash="h" * 64)
    ing_1 = SimpleNamespace(
        file_path="/should/be/ignored.md",
        metadata={
            "source_type": "chat_input",
            "input_id": "inp-meta1234",
            "input_hash": "a" * 64,
            "input_hash_source": "input_provenance",
        },
        knowledge_units=[ku],
    )
    audits_1 = []
    outcome_1 = _run_one(
        "<text-input>", ing_1, FailingPipe(), [], [], None, None, None, None, None,
        "1.0", None, [], audits_1, False, None, [],
        operating_mode="examples", run_id="run-prov-1",
    )
    assert outcome_1 == "failed_operational"
    rec_1 = audits_1[0]
    assert rec_1.query_source == "chat_input:inp-meta1234"
    assert rec_1.query_unit_id == "ku-real-001"
    assert rec_1.input_hash == "a" * 64
    assert rec_1.input_hash_source == "input_provenance"
    assert rec_1.provenance == ("query:ku-real-001@chat_input", "source_type:chat_input", "input_id:inp-meta1234")

    # Case 2: Only source_type available
    p2 = _extract_ingestion_provenance(SimpleNamespace(metadata={"source_type": "chat_input"}, knowledge_units=[]))
    assert p2["query_source"] == "chat_input"
    assert p2["query_unit_id"] == ""
    assert p2["input_hash_source"] == ""
    assert p2["provenance"] == ("source_type:chat_input",)

    # Case 3: Only input_id available (no valid source_type)
    p3 = _extract_ingestion_provenance(SimpleNamespace(metadata={"input_id": "inp-only123"}, knowledge_units=[]))
    assert p3["query_source"] == "<text-input>"
    assert p3["query_unit_id"] == ""
    assert p3["provenance"] == ("input_id:inp-only123",)

    # Case 4: Neither available, but file_path/source/file_name/reader exist -> MUST NOT be inferred
    p4 = _extract_ingestion_provenance(SimpleNamespace(
        file_path="chat_input:/tmp/notes.md",
        metadata={"source": "chat_input:inp-fake999", "file_name": "notes.md", "extension": ".md", "reader": "ChatInputReader"},
        knowledge_units=[],
    ))
    assert p4["source_type"] == ""
    assert p4["input_id"] == ""
    assert p4["query_source"] == "<text-input>"
    assert p4["query_unit_id"] == ""
    assert p4["provenance"] == ()

    # Case 5: Neither available and no meaningful source metadata
    p5 = _extract_ingestion_provenance(SimpleNamespace(metadata={}, knowledge_units=[]))
    assert p5["query_source"] == "<text-input>"
    assert p5["query_unit_id"] == ""
    assert p5["input_hash"] == ""
    assert p5["input_hash_source"] == ""
    assert p5["provenance"] == ()

    # Case 6: Reject inp-* in query_unit_id even if placed on a unit object
    bad_ku = SimpleNamespace(id="inp-should-not-be-ku", source="chat_input:inp-abc")
    p6 = _extract_ingestion_provenance(SimpleNamespace(metadata={"source_type": "chat_input"}, knowledge_units=[bad_ku]))
    assert p6["query_unit_id"] == ""
    assert p6["provenance"] == ("source_type:chat_input",)


def test_extract_ingestion_provenance_strict_query_unit_id_contract():
    """_extract_ingestion_provenance preserves only genuine ku-... KnowledgeUnit IDs as query_unit_id."""
    from types import SimpleNamespace
    from src.living_authenticity.knowledge.integration.runner import (
        _extract_ingestion_provenance,
    )

    # 1. Genuine ku-... KnowledgeUnit IDs are preserved
    for valid_ku_id in ("ku-0123456789ab", "ku-real-001", "ku-core-abcdef12"):
        ing = SimpleNamespace(
            metadata={"source_type": "chat_input", "input_id": "inp-valid1234"},
            knowledge_units=[SimpleNamespace(id=valid_ku_id, source="ignored-source")],
        )
        res = _extract_ingestion_provenance(ing)
        assert res["query_unit_id"] == valid_ku_id
        assert res["provenance"] == (
            f"query:{valid_ku_id}@chat_input",
            "source_type:chat_input",
            "input_id:inp-valid1234",
        )

    # 2. An inp-... ID placed on first_unit.id is rejected as query_unit_id
    res_inp = _extract_ingestion_provenance(
        SimpleNamespace(
            metadata={"source_type": "chat_input", "input_id": "inp-valid1234"},
            knowledge_units=[SimpleNamespace(id="inp-not-a-ku")],
        )
    )
    assert res_inp["query_unit_id"] == ""
    assert res_inp["provenance"] == ("source_type:chat_input", "input_id:inp-valid1234")

    # 3. Arbitrary non-empty and malformed strings are rejected
    for bad_id in (
        "arbitrary-id",
        "unit-123",
        "/tmp/note.md",
        "ku-",
        " ku-padded ",
        "ku-has space",
        "ku-has:colon",
        "ku-ctrl\n",
        "ku-ctrl\x7f",
        12345,
    ):
        res_bad = _extract_ingestion_provenance(
            SimpleNamespace(
                metadata={"source_type": "chat_input"},
                knowledge_units=[SimpleNamespace(id=bad_id)],
            )
        )
        assert res_bad["query_unit_id"] == "", f"expected rejected: {bad_id!r}"
        assert res_bad["provenance"] == ("source_type:chat_input",)

    # 4. Empty, None, missing id attribute, or empty knowledge_units produce ""
    for ing_empty in (
        SimpleNamespace(metadata={"source_type": "chat_input"}, knowledge_units=[SimpleNamespace(id="")]),
        SimpleNamespace(metadata={"source_type": "chat_input"}, knowledge_units=[SimpleNamespace(id=None)]),
        SimpleNamespace(metadata={"source_type": "chat_input"}, knowledge_units=[SimpleNamespace()]),
        SimpleNamespace(metadata={"source_type": "chat_input"}, knowledge_units=[]),
    ):
        res_empty = _extract_ingestion_provenance(ing_empty)
        assert res_empty["query_unit_id"] == ""
        assert res_empty["provenance"] == ("source_type:chat_input",)

    # 5. No fallback to input_id occurs when first_unit.id is missing or invalid
    res_no_fallback = _extract_ingestion_provenance(
        SimpleNamespace(
            metadata={"source_type": "chat_input", "input_id": "inp-valid1234"},
            knowledge_units=[SimpleNamespace(id="", input_id="inp-valid1234")],
        )
    )
    assert res_no_fallback["query_unit_id"] == ""
    assert res_no_fallback["input_id"] == "inp-valid1234"
    assert res_no_fallback["query_source"] == "chat_input:inp-valid1234"
    assert res_no_fallback["provenance"] == ("source_type:chat_input", "input_id:inp-valid1234")


def test_input_type_detection_validation_and_audit_privacy(tmp_path):
    """Stage 1 Input Type Detection enforces text-only, truthful content_type, and targeted private audits."""
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.input.processor import (
        build_unsupported_source_result,
    )

    valid_text = (
        "Observation: authentic reflective research entry validating Stage 1 "
        "input type detection with explicit text provenance and privacy guarantees."
    )

    # 1. Valid explicit input_type="text" sets content_type, resolved_type, and independent input_type
    res_ok = process_input(valid_text, source_type="chat_input", source_mode="examples", input_type="text")
    assert res_ok.valid is True
    assert res_ok.content_type == "text"
    assert res_ok.provenance is not None
    assert res_ok.provenance.resolved_type == "text"
    assert res_ok.provenance.input_type == "text"

    # 2. Unsupported/invalid explicit input_type values fail closed without coercion
    for bad_type in (None, "", "   ", 123, "pdf", "yaml", "image", "audio", "X" * 100):
        res_bad = process_input(valid_text, source_type="chat_input", source_mode="examples", input_type=bad_type)
        assert res_bad.valid is False, f"expected rejection for {bad_type!r}"
        assert res_bad.can_proceed is False
        assert res_bad.provenance is None
        assert res_bad.error_code == "unsupported_input_type"
        assert res_bad.message_key == "input.error.unsupported_input_type"
        assert res_bad.content_type != "text"
        assert len(res_bad.content_type) <= 64

    # 3. Non-string payload rejected with invalid_input_type and empty content_type
    for bad_payload in (123, b"bytes", ["text"]):
        res_ns = process_input(bad_payload, source_type="chat_input", source_mode="examples", input_type="text")
        assert res_ns.valid is False
        assert res_ns.error_code == "invalid_input_type"
        assert res_ns.content_type == ""

    # 4. build_unsupported_source_result carries truthful empty content_type
    rej_src = build_unsupported_source_result("pdf_upload", input_text=valid_text)
    assert rej_src.content_type == ""

    # 5. Targeted audit provenance: input_type tag added ONLY for input-type failures, no raw text leak
    writer = AuditWriter(str(tmp_path / "audit"))
    secret = "SECRET_PRIVATE_INPUT_TEXT_" + ("confidential detail " * 5)
    rej_type = process_input(secret, source_type="chat_input", source_mode="examples", input_type="pdf\n:injected")
    record_input_failure_audit(writer, "run-t-1", rej_type, operating_mode="examples", input_text=secret)
    rej_ns = process_input(12345, source_type="chat_input", source_mode="examples", input_type="text")
    record_input_failure_audit(writer, "run-t-2", rej_ns, operating_mode="examples", input_text=12345)
    rej_src_priv = process_input(secret, source_type="pdf_upload", source_mode="examples", input_type="text")
    record_input_failure_audit(writer, "run-t-3", rej_src_priv, operating_mode="examples", input_text=secret)

    raw_audit = (tmp_path / "audit" / "failed" / "audit.jsonl").read_text(encoding="utf-8")
    assert secret not in raw_audit
    recs = {r["run_id"]: r for r in (json.loads(line) for line in raw_audit.strip().splitlines())}
    assert any(p.startswith("input_type:pdf") and "\n" not in p for p in recs["run-t-1"]["provenance"])
    assert "input_type:invalid_payload" in recs["run-t-2"]["provenance"]
    assert not any(p.startswith("input_type:") for p in recs["run-t-3"]["provenance"])


def test_extract_ingestion_provenance_input_type_trust_boundary():
    """Runner validates metadata['input_type'] strictly without inferring from other metadata."""
    from types import SimpleNamespace
    from src.living_authenticity.knowledge.integration.runner import _extract_ingestion_provenance

    # Valid source_type + valid metadata['input_type'] == 'text'
    ok = _extract_ingestion_provenance(
        SimpleNamespace(
            metadata={"source_type": "chat_input", "input_id": "inp-type1234", "input_type": "text"},
            knowledge_units=[],
        )
    )
    assert ok["input_type"] == "text"
    assert "input_type:text" in ok["provenance"]

    # Absent metadata['input_type'] is NOT inferred from file_path/extension/reader/resolved_type
    absent = _extract_ingestion_provenance(
        SimpleNamespace(
            file_path="/tmp/note.txt",
            metadata={
                "source_type": "chat_input",
                "resolved_type": "text",
                "extension": ".txt",
                "reader": "ChatInputReader",
            },
            knowledge_units=[],
        )
    )
    assert absent["input_type"] == ""
    assert not any(p.startswith("input_type:") for p in absent["provenance"])

    # Invalid/unsupported metadata['input_type'] or missing/unsupported source_type -> ""
    for meta in (
        {"source_type": "chat_input", "input_type": "pdf"},
        {"source_type": "chat_input", "input_type": "research_note"},
        {"source_type": "chat_input", "input_type": None},
        {"source_type": "chat_input", "input_type": 123},
        {"source_type": "pdf_upload", "input_type": "text"},
        {"input_type": "text"},
    ):
        res = _extract_ingestion_provenance(SimpleNamespace(metadata=meta, knowledge_units=[]))
        assert res["input_type"] == "", f"expected empty input_type for {meta!r}"
        assert not any(p.startswith("input_type:") for p in res["provenance"])


def test_input_validation_boundaries_del_size_and_proportionate_noise():
    """Verify exact 49/50 Unicode letters, 1MB byte limit, DEL/C0 controls, and proportionate noise."""
    # 1. Exact 1,000,000 vs 1,000,001 UTF-8 byte boundary
    base = "Observation: authentic empirical reflection on qualitative agency and meaning. "
    base_bytes = base.encode("utf-8")
    reps = MAX_TEXT_BYTES // len(base_bytes)
    rem = MAX_TEXT_BYTES - reps * len(base_bytes)
    exact_1mb = (base * reps) + ("0123456789abcdefghijklmnopqrstuvwxyz " * ((rem // 37) + 1))[:rem]
    assert len(exact_1mb.encode("utf-8")) == MAX_TEXT_BYTES
    res_1mb = process_input(exact_1mb, source_type="chat_input", source_mode="examples")
    assert res_1mb.valid is True
    assert res_1mb.outcome.value == "ACCEPTED"

    over_1mb = exact_1mb + "b"
    assert len(over_1mb.encode("utf-8")) == MAX_TEXT_BYTES + 1
    res_over = process_input(over_1mb, source_type="chat_input", source_mode="examples")
    assert res_over.valid is False
    assert res_over.outcome.value == "REJECTED"
    assert res_over.error_code == "size_limit_exceeded"

    # 2. Control characters: ASCII DEL (0x7F), NUL (0x00), and C0 controls rejected
    valid_text = (
        "Observation: authentic reflective research note testing control character "
        "boundaries without altering ordinary formatting or natural prose."
    )
    for bad_ctrl in ("\x7f", "\x00", "\x07", "\x1b"):
        res_ctrl = process_input(valid_text + bad_ctrl, source_type="chat_input", source_mode="examples")
        assert res_ctrl.valid is False, f"expected rejection for control char {bad_ctrl!r}"
        assert res_ctrl.outcome.value == "REJECTED"
        assert res_ctrl.error_code == "unsupported_control_chars"

    # 3. Legitimate tabs, line feeds, carriage returns, harmless repetition, and markdown dividers accepted
    formatted_text = (
        "Observation:\r\n"
        "\tResearchers researchers often revisit the same idea the same idea across notes.\n"
        "---\n"
        "============\n"
        "Authentic qualitative insight with normal punctuation (yes, really!) and Persian: "
        "پژوهش\u200cهای اصیل و دقیق."
    )
    res_fmt = process_input(formatted_text, source_type="chat_input", source_mode="examples")
    assert res_fmt.valid is True
    assert res_fmt.outcome.value == "ACCEPTED"

    # 4. Persian 49 vs 50 Unicode letters with ZWNJ, Tatweel, digits, and punctuation
    noise = "\u0640" * 8 + "\u200c" * 4 + "\u064e" + "۱۲۳۴۵67890!?.,،\n\t"
    fa_49 = "ابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهیابپتثجچحخدذرزژسشصض"[:49]
    assert count_letters(fa_49 + noise) == 49
    res_fa_49 = process_input(fa_49 + noise, source_type="chat_input", source_mode="examples")
    assert res_fa_49.outcome.value == "NEEDS_CLARIFICATION"
    assert res_fa_49.error_code == "insufficient_letter_count"

    fa_50 = fa_49 + "ی"
    assert count_letters(fa_50 + noise) == 50
    res_fa_50 = process_input(fa_50 + noise, source_type="chat_input", source_mode="examples")
    assert res_fa_50.outcome.value == "ACCEPTED"


def test_stage1_audit_narrative_en_fa_privacy_and_translation(tmp_path):
    """Stage 1 failure/clarification/stopped audits persist truthful EN/FA narratives & translate cleanly."""
    from types import SimpleNamespace
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.governance.audit.narrative import (
        build_narrative_translation_record,
        generate_lifecycle_narrative,
    )
    from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord

    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    writer = AuditWriter(str(audit_root))

    # 1. NEEDS_CLARIFICATION in Persian (audit_language="fa")
    short_secret = "SECRET_SHORT_NOTE"
    res_clar = process_input(short_secret, source_type="chat_input", source_mode="examples")
    assert res_clar.outcome.value == "NEEDS_CLARIFICATION"
    receipt_fa = record_input_failure_audit(
        writer,
        run_id="run-narr-fa",
        validation_result=res_clar,
        operating_mode="examples",
        input_text=short_secret,
        audit_language="fa",
    )
    assert receipt_fa is not None and receipt_fa["persisted"] is True

    # 2. REJECTED in English (audit_language="en")
    bad_secret = "PRIVATE_DEL_NOTE_WITH_SECRET_TOKEN_" + ("research " * 10) + "\x7f"
    res_rej = process_input(bad_secret, source_type="chat_input", source_mode="examples")
    assert res_rej.outcome.value == "REJECTED"
    receipt_en = record_input_failure_audit(
        writer,
        run_id="run-narr-en",
        validation_result=res_rej,
        operating_mode="examples",
        input_text=bad_secret,
        audit_language="en",
    )
    assert receipt_en is not None and receipt_en["persisted"] is True

    raw_log = (audit_root / "failed" / "audit.jsonl").read_text(encoding="utf-8")
    assert short_secret not in raw_log
    assert "PRIVATE_DEL_NOTE_WITH_SECRET_TOKEN_" not in raw_log

    rows = {r["run_id"]: r for r in (json.loads(line) for line in raw_log.splitlines() if line.strip())}

    rec_fa = rows["run-narr-fa"]
    assert rec_fa["narrative_language"] == "fa"
    assert rec_fa["validation_result"] == "insufficient_letter_count"
    assert "گزارش حسابرسی مرحله ۱ ورودی" in rec_fa["narrative"]
    assert "نیاز به شفاف‌سازی" in rec_fa["narrative"]
    assert "مرحله ۲ (استخراج و پاکسازی) و مراحل بعدی اجرا نشدند" in rec_fa["narrative"]
    for forbidden in ("token_overlap", "امتیاز همپوشانی", "اقدام پیشنهادی", "اعتبارسنجی مجدد"):
        assert forbidden not in rec_fa["narrative"]

    # Translate persisted FA Stage-1 record -> EN via build_narrative_translation_record
    trans_to_en = build_narrative_translation_record(SimpleNamespace(**rec_fa), target_language="en")
    assert "Stage 1 Input Audit Narrative" in trans_to_en.translated_text
    assert "NEEDS_CLARIFICATION" in trans_to_en.translated_text
    assert "Stage 2 (INGESTION) and downstream stages were not executed" in trans_to_en.translated_text
    for forbidden in ("token_overlap", "Contextual Candidates", "Knowledge Unit ID", "Proposed Action", "Revalidation"):
        assert forbidden not in trans_to_en.translated_text
    assert "Custom Source Notes" not in trans_to_en.translated_text

    rec_en = rows["run-narr-en"]
    assert rec_en["narrative_language"] == "en"
    assert rec_en["validation_result"] == "unsupported_control_chars"
    assert "Stage 1 Input Audit Narrative" in rec_en["narrative"]
    assert "REJECTED" in rec_en["narrative"]
    for forbidden in ("token_overlap", "Contextual Candidates", "Knowledge Unit ID", "Proposed Action", "Revalidation"):
        assert forbidden not in rec_en["narrative"]

    # Translate persisted EN Stage-1 record -> FA
    trans_to_fa = build_narrative_translation_record(SimpleNamespace(**rec_en), target_language="fa")
    assert "گزارش حسابرسی مرحله ۱ ورودی" in trans_to_fa.translated_text
    assert "رد شده" in trans_to_fa.translated_text
    assert "یادداشت‌های تکمیلی منبع" not in trans_to_fa.translated_text

    # 3. Non-Stage-1 stopped_by_user (no source_type: provenance, e.g. stop_paused_run / sync cancel)
    #    must continue using the standard lifecycle narrative branch.
    downstream_stop = AuditRecord(
        record_id="aud-ds-stop",
        run_id="run-ds-stop",
        terminal_outcome="stopped_by_user",
        vault_id="vault-123",
    )
    ds_narr = generate_lifecycle_narrative(downstream_stop, language="en")
    assert "Continuous Lifecycle Narrative Audit" in ds_narr
    assert "Stage 1 Input Audit Narrative" not in ds_narr

    # 4. Stage-1 stopped_by_user WITH source_type: provenance uses Stage-1 branch
    stage1_stop = AuditRecord(
        record_id="aud-s1-stop",
        run_id="run-s1-stop",
        terminal_outcome="stopped_by_user",
        validation_result="stopped_by_user",
        stop_reason="run cancelled by user request",
        query_source="chat_input:inp-abc123",
        provenance=("source_type:chat_input", "input_id:inp-abc123"),
    )
    s1_stop_narr = generate_lifecycle_narrative(stage1_stop, language="en")
    assert "Stage 1 Input Audit Narrative" in s1_stop_narr
    assert "STOPPED" in s1_stop_narr


def test_api_run_rejects_client_supplied_input_id_and_audits(tmp_path):
    """POST /api/run rejects any client-supplied input_id (HTTP 400) and audits without raw text."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher, server = _server(
        paths={"staging": {"root": ""}, "audit": {"root": str(audit_root)}}
    )
    try:
        secret_text = "PRIVATE_RESEARCH_NOTE_FOR_CLIENT_INPUT_ID_TEST_2026"
        expected_hash = hashlib.sha256(secret_text.encode("utf-8")).hexdigest()
        expected_id = f"inp-{expected_hash[:12]}"

        for supplied_id in ("inp-client12345", "", None, expected_id):
            status, data = _request(
                server,
                "POST",
                "/api/run",
                body={
                    "input_text": secret_text,
                    "source_mode": "examples",
                    "source_type": "chat_input",
                    "input_id": supplied_id,
                },
                token=launcher.token,
            )
            assert status == 400, f"expected 400 for input_id={supplied_id!r}"
            payload = json.loads(data)
            assert payload["error"]["kind"] == "validation_error"
            assert payload["error"]["error_code"] == "client_input_id_not_allowed"

        failed_log = audit_root / "failed" / "audit.jsonl"
        assert failed_log.is_file()
        raw_content = failed_log.read_text(encoding="utf-8")
        assert secret_text not in raw_content
        assert "inp-client12345" not in raw_content

        records = [json.loads(line) for line in raw_content.splitlines() if line.strip()]
        assert len(records) == 4
        for rec in records:
            assert rec["terminal_outcome"] == "input_validation_failed"
            assert rec["validation_result"] == "client_input_id_not_allowed"
            assert rec["input_hash"] == expected_hash
            assert rec["query_source"] == f"chat_input:{expected_id}"
            assert rec["provenance"] == ["source_type:chat_input", f"input_id:{expected_id}"]
            assert rec["query_unit_id"] == ""
    finally:
        server.shutdown()


def test_input_id_always_matches_hash_across_outcomes_and_audits(tmp_path):
    """input_id equals inp-<input_hash[:12]> for ACCEPTED, NEEDS_CLARIFICATION, and REJECTED."""
    from src.living_authenticity.knowledge.input import (
        InputOutcome,
        build_unsupported_input_type_result,
        build_unsupported_source_result,
    )

    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher = Launcher(
        paths={"staging": {"root": ""}, "audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    # 1. ACCEPTED
    accepted_text = (
        "Authentic qualitative research observation exploring lived agency, reflective awareness, "
        "and phenomenological meaning across daily structured notes."
    )
    accepted_hash = hashlib.sha256(accepted_text.encode("utf-8")).hexdigest()
    accepted_id = f"inp-{accepted_hash[:12]}"
    res_acc = process_input(accepted_text, source_type="chat_input", input_id="inp-override-acc")
    assert res_acc.valid is True
    assert res_acc.outcome == InputOutcome.ACCEPTED
    assert res_acc.content_hash == accepted_hash
    assert res_acc.input_id == accepted_id
    assert res_acc.provenance is not None
    assert res_acc.provenance.input_id == accepted_id

    # 2. NEEDS_CLARIFICATION (via _run_thread -> SSE provenance_id & run_rejected + failed audit)
    short_text = "Short research thought"
    short_hash = hashlib.sha256(short_text.encode("utf-8")).hexdigest()
    short_id = f"inp-{short_hash[:12]}"
    clar_run_id = "run-id-match-clar"
    launcher._run_thread(
        run_id=clar_run_id,
        input_text=short_text,
        mode_value="examples",
        source_type="chat_input",
        input_id="inp-override-clar",
    )
    clar_events = [e for e in launcher.events.since(0) if e.get("run_id") == clar_run_id]
    clar_prov = next(
        e for e in clar_events
        if e.get("kind") == "status" and e.get("operation") == "provenance_id" and e.get("phase") == "completed"
    )
    clar_rej = next(e for e in clar_events if e.get("kind") == "run_rejected")
    assert clar_prov["input_id"] == short_id
    assert clar_prov["input_hash"] == short_hash
    assert clar_rej["outcome"] == "NEEDS_CLARIFICATION"
    assert clar_rej["input_id"] == short_id
    assert clar_rej["input_hash"] == short_hash

    # 3. REJECTED (post-provenance noise via _run_thread + pre-provenance builders)
    noise_text = "???!...---###"
    noise_hash = hashlib.sha256(noise_text.encode("utf-8")).hexdigest()
    noise_id = f"inp-{noise_hash[:12]}"
    rej_run_id = "run-id-match-rej"
    launcher._run_thread(
        run_id=rej_run_id,
        input_text=noise_text,
        mode_value="examples",
        source_type="chat_input",
        input_id="inp-override-rej",
    )
    rej_events = [e for e in launcher.events.since(0) if e.get("run_id") == rej_run_id]
    rej_ev = next(e for e in rej_events if e.get("kind") == "run_rejected")
    assert rej_ev["outcome"] == "REJECTED"
    assert rej_ev["input_id"] == noise_id
    assert rej_ev["input_hash"] == noise_hash

    unsup_src = build_unsupported_source_result("pdf_upload", input_text=accepted_text, input_id="inp-override-src")
    assert unsup_src.input_id == accepted_id
    assert unsup_src.content_hash == accepted_hash
    unsup_type = build_unsupported_input_type_result("pdf", input_text=accepted_text, input_id="inp-override-type")
    assert unsup_type.input_id == accepted_id
    assert unsup_type.content_hash == accepted_hash

    failed_records = [
        json.loads(line)
        for line in (audit_root / "failed" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    clar_audit = next(r for r in failed_records if r["run_id"] == clar_run_id)
    assert clar_audit["input_hash"] == short_hash
    assert clar_audit["query_source"] == f"chat_input:{short_id}"
    rej_audit = next(r for r in failed_records if r["run_id"] == rej_run_id)
    assert rej_audit["input_hash"] == noise_hash
    assert rej_audit["query_source"] == f"chat_input:{noise_id}"


def test_api_run_source_mode_missing_defaults_and_invalid_rejected_with_audit(tmp_path):
    """Missing source_mode defaults to personal_vault; explicit '', null, non-string, unknown fail with 400 + audit."""
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    launcher, server = _server(
        paths={"staging": {"root": ""}, "audit": {"root": str(audit_root)}}
    )
    try:
        secret_text = "PRIVATE_SOURCE_MODE_VALIDATION_NOTE_2026"
        expected_hash = hashlib.sha256(secret_text.encode("utf-8")).hexdigest()

        # 1. Explicit "", None, non-string, unknown -> HTTP 400 invalid_source_mode + failed/audit.jsonl
        for bad_mode in ("", None, 123, "cloud_mode"):
            status, data = _request(
                server,
                "POST",
                "/api/run",
                body={
                    "input_text": secret_text,
                    "source_type": "chat_input",
                    "source_mode": bad_mode,
                },
                token=launcher.token,
            )
            assert status == 400, f"expected 400 for source_mode={bad_mode!r}"
            payload = json.loads(data)
            assert payload["error"]["kind"] == "validation_error"
            assert payload["error"]["error_code"] == "invalid_source_mode"

        failed_log = audit_root / "failed" / "audit.jsonl"
        assert failed_log.is_file()
        raw = failed_log.read_text(encoding="utf-8")
        assert secret_text not in raw
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        assert len(records) == 4
        for rec in records:
            assert rec["validation_result"] == "invalid_source_mode"
            assert rec["input_hash"] == expected_hash
            assert rec["terminal_outcome"] == "input_validation_failed"

        # 2. Missing source_mode key defaults to personal_vault (NOT rejected for invalid_source_mode)
        status_missing, data_missing = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": secret_text,
                "source_type": "chat_input",
            },
            token=launcher.token,
        )
        assert status_missing == 202, data_missing
        payload_missing = json.loads(data_missing)
        assert payload_missing["accepted"] is True
        # Wait briefly so background thread exits cleanly before server shutdown
        deadline = time.time() + 5.0
        while time.time() < deadline:
            with launcher._lock:
                if not launcher._active_run_id:
                    break
            time.sleep(0.05)
    finally:
        server.shutdown()


def test_api_vault_sync_authorize_rejects_client_vault_root():
    """POST /api/vault/sync/authorize rejects client-supplied vault_root with HTTP 400."""
    launcher, server = _server()
    try:
        status, data = _request(
            server,
            "POST",
            "/api/vault/sync/authorize",
            body={"vault_root": "/some/arbitrary/path"},
            token=launcher.token,
        )
        assert status == 400, data
        payload = json.loads(data)
        assert payload["error"]["kind"] == "validation_error"
        assert payload["error"]["error_code"] == "client_vault_root_not_allowed"
    finally:
        server.shutdown()


def test_unsafe_audit_path_writes_nothing_and_blocks_stage2(tmp_path, monkeypatch):
    """Unsafe audit path (inside repo, overlapping, or ancestor symlink) writes nothing and reports audit_persisted=False."""
    from pathlib import Path
    from Config.settings import ROOT as REPOSITORY_ROOT
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.integration import guard as guard_mod
    from src.living_authenticity.knowledge.governance.audit import persistence as pers_mod

    # 1. Unsafe audit path inside repository workspace: write NOTHING (including emergency journal)
    unsafe_audit = Path(REPOSITORY_ROOT) / "tests" / "output" / "_unsafe_audit_probe_should_not_exist"
    if unsafe_audit.exists():
        import shutil
        shutil.rmtree(unsafe_audit)
    staging = tmp_path / "staging"
    staging.mkdir()

    launcher = Launcher(
        paths={"staging": {"root": str(staging)}, "audit": {"root": str(unsafe_audit)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    run_id = "run-unsafe-audit-stage1"
    launcher._run_thread(
        run_id=run_id,
        input_text="Too short",
        mode_value="examples",
        source_type="chat_input",
    )
    report = launcher.run_status(run_id)
    assert report["audit_persisted"] is False
    assert not (unsafe_audit / "failed" / "audit.jsonl").exists()
    assert not (unsafe_audit / "errors" / "audit.jsonl").exists()
    assert not (unsafe_audit / "errors" / "audit_emergency.jsonl").exists()
    assert not unsafe_audit.exists()

    # 2. Overlapping vault/audit/staging blocks BEFORE Stage 2 (ingestion) runs
    overlap_dir = tmp_path / "overlap"
    overlap_dir.mkdir()
    launcher_ov = Launcher(
        paths={"staging": {"root": str(overlap_dir)}, "audit": {"root": str(overlap_dir)}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    long_text = (
        "Authentic qualitative research observation exploring lived agency, reflective awareness, "
        "and phenomenological meaning across daily structured notes."
    )
    ov_run_id = "run-overlap-blocks-stage2"
    launcher_ov._run_thread(
        run_id=ov_run_id,
        input_text=long_text,
        mode_value="examples",
        source_type="chat_input",
    )
    ov_events = [e for e in launcher_ov.events.since(0) if e.get("run_id") == ov_run_id]
    assert not any(e.get("stage") == "ingestion" for e in ov_events)
    ov_rep = launcher_ov.run_status(ov_run_id)
    assert ov_rep["accepted"] is False
    assert ov_rep["error_code"] == "unsafe_path_boundary"
    assert ov_rep["audit_persisted"] is False
    assert not (overlap_dir / "errors" / "audit.jsonl").exists()
    assert not (overlap_dir / "errors" / "audit_emergency.jsonl").exists()

    # 3. Ancestor symlink rejected deterministically in guard + AuditWriter
    normal_audit = tmp_path / "normal_audit"
    normal_staging = tmp_path / "normal_staging"
    normal_audit.mkdir()
    normal_staging.mkdir()

    # Normal non-symlink configuration MUST pass (Decision 5)
    ok_a, reason_a, _ = guard_mod.check_audit_eligible(
        str(normal_audit), (), str(normal_audit)
    )
    assert ok_a is True, reason_a
    ok_s, reason_s, _ = guard_mod.check_staging_eligible(
        str(normal_staging), (), str(normal_staging)
    )
    assert ok_s is True, reason_s
    normal_writer = AuditWriter(str(normal_audit))
    assert Path(normal_writer.root).resolve() == normal_audit.resolve()

    # Deterministic ancestor symlink simulation
    monkeypatch.setattr(guard_mod, "find_symlink_component", lambda _p: Path("ancestor_link"))
    monkeypatch.setattr(pers_mod, "find_symlink_component", lambda _p: Path("ancestor_link"))
    bad_a, bad_reason_a, _ = guard_mod.check_audit_eligible(
        str(normal_audit), (), str(normal_audit)
    )
    assert bad_a is False
    assert "symlink" in bad_reason_a.lower()
    bad_s, bad_reason_s, _ = guard_mod.check_staging_eligible(
        str(normal_staging), (), str(normal_staging)
    )
    assert bad_s is False
    assert "symlink" in bad_reason_s.lower()
    with pytest.raises(ValueError, match="symlink"):
        AuditWriter(str(normal_audit))


def test_picker_validate_purpose_rejects_overlapping_roots_and_empty_paths_safe(tmp_path):
    """validate_purpose rejects overlapping vault/staging/audit/vector_db; empty examples paths stay safe."""
    from src.living_authenticity.adapter.picker import (
        STATUS_CONFIGURED,
        STATUS_INVALID,
        validate_purpose,
    )

    vault = tmp_path / "vault"
    staging = tmp_path / "staging"
    audit = tmp_path / "audit"
    nested = vault / "child_staging"
    for d in (vault, staging, audit, nested):
        d.mkdir(parents=True)

    paths = {
        "obsidian": {"vault": str(vault)},
        "staging": {"root": str(staging)},
        "audit": {"root": str(audit)},
    }
    # Disjoint vault passes
    st_ok, _disp, _rsn = validate_purpose("vault", str(vault), paths)
    assert st_ok == STATUS_CONFIGURED

    # Vault overlapping staging or audit fails
    st_vs, _, rsn_vs = validate_purpose("vault", str(staging), paths)
    assert st_vs == STATUS_INVALID and "overlap" in rsn_vs.lower()
    st_va, _, rsn_va = validate_purpose("vault", str(audit), paths)
    assert st_va == STATUS_INVALID and "overlap" in rsn_va.lower()

    # Staging nested inside vault fails
    st_sv, _, rsn_sv = validate_purpose("staging", str(nested), paths)
    assert st_sv == STATUS_INVALID and "overlap" in rsn_sv.lower()

    # Empty staging/audit paths in examples mode do NOT raise unsafe_path_boundary
    launcher = Launcher(
        paths={"staging": {"root": ""}, "audit": {"root": ""}},
        llm_config={"llm": {"provider": "disabled"}},
    )
    long_text = (
        "Authentic qualitative research observation exploring lived agency, reflective awareness, "
        "and phenomenological meaning across daily structured notes."
    )
    empty_run_id = "run-empty-examples-paths"
    launcher._run_thread(
        run_id=empty_run_id,
        input_text=long_text,
        mode_value="examples",
        source_type="chat_input",
    )
    rep = launcher.run_status(empty_run_id)
    assert rep.get("error_code") != "unsafe_path_boundary"
    assert rep.get("accepted") is False


def test_personal_vault_requires_audit_and_staging_before_stage2(tmp_path):
    """In personal_vault mode, empty audit.root or staging.root fails closed BEFORE Stage 2."""
    vault = tmp_path / "pv_vault"
    core_dir = vault / "01 Core"
    core_dir.mkdir(parents=True)
    (core_dir / "core.md").write_text(
        "---\ntitle: Core\ncanonical_type: Core\ndraft: false\n---\n\nCore research thesis.",
        encoding="utf-8",
    )
    staging = tmp_path / "pv_staging"
    audit = tmp_path / "pv_audit"
    staging.mkdir()
    audit.mkdir()

    note_text = (
        "Observation: Authentic qualitative research notes require durable audit and staging "
        "boundaries before entering ingestion."
    )

    # 1. Empty audit.root -> missing_audit_root BEFORE Stage 2
    l_no_audit = Launcher(
        paths={
            "obsidian": {"vault": str(vault)},
            "staging": {"root": str(staging)},
            "audit": {"root": ""},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    l_no_audit._run_thread(
        run_id="run-pv-no-audit",
        input_text=note_text,
        mode_value="personal_vault",
        source_type="chat_input",
    )
    evs_na = [e for e in l_no_audit.events.since(0) if e.get("run_id") == "run-pv-no-audit"]
    assert not any(e.get("stage") == "ingestion" for e in evs_na)
    rep_na = l_no_audit.run_status("run-pv-no-audit")
    assert rep_na["accepted"] is False
    assert rep_na["error_code"] == "missing_audit_root"

    # 2. Empty staging.root -> missing_staging_root BEFORE Stage 2
    l_no_staging = Launcher(
        paths={
            "obsidian": {"vault": str(vault)},
            "staging": {"root": ""},
            "audit": {"root": str(audit)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    l_no_staging._run_thread(
        run_id="run-pv-no-staging",
        input_text=note_text,
        mode_value="personal_vault",
        source_type="chat_input",
    )
    evs_ns = [e for e in l_no_staging.events.since(0) if e.get("run_id") == "run-pv-no-staging"]
    assert not any(e.get("stage") == "ingestion" for e in evs_ns)
    rep_ns = l_no_staging.run_status("run-pv-no-staging")
    assert rep_ns["accepted"] is False
    assert rep_ns["error_code"] == "missing_staging_root"

    # 3. Session selections satisfy requirement even when paths dict leaves audit/staging empty
    l_sess = Launcher(
        paths={
            "obsidian": {"vault": str(vault)},
            "staging": {"root": ""},
            "audit": {"root": ""},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    l_sess._session_destinations["staging"] = str(staging)
    l_sess._session_destinations["audit"] = str(audit)
    l_sess._run_thread(
        run_id="run-pv-session-ok",
        input_text=note_text,
        mode_value="personal_vault",
        source_type="chat_input",
    )
    evs_ok = [e for e in l_sess.events.since(0) if e.get("run_id") == "run-pv-session-ok"]
    assert any(e.get("stage") == "ingestion" for e in evs_ok)


def test_real_windows_junction_ancestor_of_audit_root_fails_closed_no_write(tmp_path):
    """Real NTFS directory junction (mklink /J) as ancestor of audit_root fails closed with zero writes."""
    import os
    import subprocess
    import sys
    from src.living_authenticity.knowledge.governance.audit import AuditWriter
    from src.living_authenticity.knowledge.integration.guard import check_audit_eligible

    if sys.platform != "win32":
        pytest.skip("Windows mklink /J junction test runs on win32 only")

    real_target = tmp_path / "real_audit_target"
    real_target.mkdir()
    junc_parent = tmp_path / "junction_ancestor"
    staging = tmp_path / "safe_staging"
    staging.mkdir()

    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junc_parent), str(real_target)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        pytest.skip(f"mklink /J unavailable: {proc.stderr.strip() or proc.stdout.strip()}")

    try:
        audit_via_junction = junc_parent / "audit_sub"
        ok_a, reason_a, _ = check_audit_eligible(
            str(audit_via_junction), (), str(audit_via_junction)
        )
        assert ok_a is False
        assert "symlink" in reason_a.lower() or "junction" in reason_a.lower()

        with pytest.raises(ValueError, match="symlink|junction"):
            AuditWriter(str(audit_via_junction))

        launcher = Launcher(
            paths={
                "staging": {"root": str(staging)},
                "audit": {"root": str(audit_via_junction)},
            },
            llm_config={"llm": {"provider": "disabled"}},
        )
        long_text = (
            "Observation: Real NTFS junction ancestor on audit root must block processing "
            "before Stage 2 and write zero bytes."
        )
        # Stage 1 rejection audit must write nothing and report audit_persisted=False
        launcher._run_thread(
            run_id="run-junc-stage1",
            input_text="Too short",
            mode_value="examples",
            source_type="chat_input",
        )
        assert launcher.run_status("run-junc-stage1")["audit_persisted"] is False

        # Stage 2 gate must halt BEFORE ingestion and write nothing (including emergency journal)
        launcher._run_thread(
            run_id="run-junc-stage2",
            input_text=long_text,
            mode_value="examples",
            source_type="chat_input",
        )
        evs = [e for e in launcher.events.since(0) if e.get("run_id") == "run-junc-stage2"]
        assert not any(e.get("stage") == "ingestion" for e in evs)
        rep = launcher.run_status("run-junc-stage2")
        assert rep["accepted"] is False
        assert rep["error_code"] == "unsafe_path_boundary"
        assert rep["audit_persisted"] is False

        # Zero files or directories written through the junction into real_target
        assert list(real_target.rglob("*")) == []
    finally:
        if junc_parent.exists():
            os.rmdir(junc_parent)


def test_vault_staging_overlap_stops_run_but_audits_to_separate_safe_audit_root(tmp_path):
    """Overlap between vault and staging stops the run before Stage 2 while still writing to safe audit root."""
    overlap_dir = tmp_path / "vault_and_staging"
    core_dir = overlap_dir / "01 Core"
    core_dir.mkdir(parents=True)
    (core_dir / "core.md").write_text(
        "---\ntitle: Core\ncanonical_type: Core\ndraft: false\n---\n\nCore research thesis.",
        encoding="utf-8",
    )
    safe_audit = tmp_path / "separate_safe_audit"
    safe_audit.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(overlap_dir)},
            "staging": {"root": str(overlap_dir)},
            "audit": {"root": str(safe_audit)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    note_text = (
        "Observation: Overlapping vault and staging must stop before Stage 2 while preserving "
        "error audit logging in the separate safe audit folder."
    )
    run_id = "run-vs-overlap-safe-audit"
    launcher._run_thread(
        run_id=run_id,
        input_text=note_text,
        mode_value="personal_vault",
        source_type="chat_input",
    )
    evs = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    assert not any(e.get("stage") == "ingestion" for e in evs)
    rep = launcher.run_status(run_id)
    assert rep["accepted"] is False
    assert rep["error_code"] == "unsafe_path_boundary"
    assert rep["audit_persisted"] is True

    err_log = safe_audit / "errors" / "audit.jsonl"
    assert err_log.is_file()
    records = [json.loads(line) for line in err_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("run_id") == run_id and "overlap" in r.get("stop_reason", "").lower() for r in records)


def test_picker_validate_purpose_rejects_overlapping_session_selections(tmp_path, monkeypatch):
    """validate_purpose and pick_folder compare against current session selections, not only config paths."""
    import Config.settings as settings_mod
    from src.living_authenticity.adapter.picker import (
        STATUS_CONFIGURED,
        STATUS_INVALID,
        validate_purpose,
    )

    monkeypatch.setattr(settings_mod, "save_paths_local", lambda *_a, **_kw: None)

    vault = tmp_path / "sess_vault"
    nested_staging = vault / "nested_staging"
    disjoint_staging = tmp_path / "sess_staging"
    for d in (vault, nested_staging, disjoint_staging):
        d.mkdir(parents=True)

    # Direct validate_purpose check with empty paths dict and session_destinations
    st_ov, _, rsn_ov = validate_purpose(
        "staging",
        str(nested_staging),
        paths={},
        session_destinations={"vault": str(vault)},
    )
    assert st_ov == STATUS_INVALID and "overlap" in rsn_ov.lower()

    # Sequential pick_folder calls with empty paths dict: never mutates Config/paths.local.yaml
    picks = iter([
        ("configured", str(vault), ""),
        ("configured", str(vault), ""),
        ("configured", str(nested_staging), ""),
        ("configured", str(disjoint_staging), ""),
    ])
    launcher = Launcher(
        paths={},
        picker=lambda _purpose: next(picks),
        llm_config={"llm": {"provider": "disabled"}},
    )
    r1 = launcher.pick_folder("vault")
    assert r1[0] == STATUS_CONFIGURED
    r2 = launcher.pick_folder("staging")
    assert r2[0] == STATUS_INVALID and "overlap" in r2[2].lower()
    r3 = launcher.pick_folder("staging")
    assert r3[0] == STATUS_INVALID and "overlap" in r3[2].lower()
    r4 = launcher.pick_folder("staging")
    assert r4[0] == STATUS_CONFIGURED


def test_safety_check_failure_and_stop_paused_run_preserve_provenance_narrative_and_privacy(tmp_path):
    """Safety-check pause and stop_paused_run preserve provenance, truthful EN/FA Stage-1 narratives, and zero raw canary text."""
    canary = "CANARY_SECRET_SAFETY_TOKEN_7391"
    overlap_dir = tmp_path / "ov_vault_staging"
    core_dir = overlap_dir / "01 Core"
    core_dir.mkdir(parents=True)
    (core_dir / "core.md").write_text(
        "---\ntitle: Core\ncanonical_type: Core\ndraft: false\n---\n\nCore thesis.",
        encoding="utf-8",
    )
    safe_audit = tmp_path / "safe_audit_fa"
    safe_audit.mkdir()

    launcher = Launcher(
        paths={
            "obsidian": {"vault": str(overlap_dir)},
            "staging": {"root": str(overlap_dir)},
            "audit": {"root": str(safe_audit)},
        },
        llm_config={"llm": {"provider": "disabled"}},
    )
    launcher._audit_language = "fa"

    note_text = (
        f"Observation: Private research reflection containing {canary} that must never leak "
        "into audit records, narratives, or SSE payloads when safety checks fail."
    )
    expected_hash = hashlib.sha256(note_text.encode("utf-8")).hexdigest()
    expected_id = f"inp-{expected_hash[:12]}"
    run_id = "run-safety-prov-fa"

    launcher._run_thread(
        run_id=run_id,
        input_text=note_text,
        mode_value="personal_vault",
        source_type="chat_input",
        audit_language="fa",
    )

    evs = [e for e in launcher.events.since(0) if e.get("run_id") == run_id]
    rej_ev = next(e for e in evs if e.get("kind") == "run_rejected" and e.get("stage") == "paused")
    assert rej_ev["error_code"] == "unsafe_path_boundary"
    assert rej_ev["recovery_options"] == ["retry", "stop"]
    assert rej_ev["input_id"] == expected_id
    assert rej_ev["input_hash"] == expected_hash
    assert canary not in json.dumps(evs, ensure_ascii=False)

    err_log = safe_audit / "errors" / "audit.jsonl"
    raw_err_log = err_log.read_text(encoding="utf-8")
    assert canary not in raw_err_log
    err_rec = next(
        json.loads(line)
        for line in raw_err_log.splitlines()
        if line.strip() and json.loads(line).get("run_id") == run_id
    )
    assert err_rec["validation_result"] == "unsafe_path_boundary"
    assert err_rec["input_hash"] == expected_hash
    assert err_rec["input_hash_source"] == "input_provenance"
    assert err_rec["query_source"] == f"chat_input:{expected_id}"
    assert f"input_id:{expected_id}" in err_rec["provenance"]
    assert err_rec["narrative_language"] == "fa"
    assert "گزارش حسابرسی مرحله ۱ ورودی" in err_rec["narrative"]
    assert "توقف موقت (بررسی ایمنی مسیر)" in err_rec["narrative"]
    assert "Contextual Candidates" not in err_rec["narrative"]

    # Deterministic EN translation of the Stage 1 safety-failure narrative
    tr = launcher.translate_text(
        err_rec["narrative"],
        target_lang="en",
        source_lang="fa",
        source_kind="audit_narrative",
        source_id=err_rec["record_id"],
    )
    assert tr["status"] == "current"
    assert "Stage 1 Input Audit Narrative" in tr["translated_text"]
    assert "PAUSED (INITIAL SAFETY CHECKS)" in tr["translated_text"]
    assert canary not in tr["translated_text"]

    # stop_paused_run() preserves historical provenance, narrative_language, and Stage-1 narrative
    stop_res = launcher.stop_paused_run(run_id=run_id)
    assert stop_res["stopped"] is True
    all_audit_text = "\n".join(
        p.read_text(encoding="utf-8") for p in safe_audit.rglob("audit.jsonl")
    )
    assert canary not in all_audit_text
    stopped_recs = [
        json.loads(line)
        for p in safe_audit.rglob("audit.jsonl")
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("terminal_outcome") == "stopped_by_user"
    ]
    assert len(stopped_recs) == 1
    srec = stopped_recs[0]
    assert srec["input_hash"] == expected_hash
    assert srec["input_hash_source"] == "input_provenance"
    assert f"input_id:{expected_id}" in srec["provenance"]
    assert "source_type:chat_input" in srec["provenance"]
    assert srec["narrative_language"] == "fa"
    assert "گزارش حسابرسی مرحله ۱ ورودی" in srec["narrative"]


def test_sync_invalid_input_type_is_audited_without_raw_payload_and_invalid_language_code(tmp_path):
    """Non-string input_text rejection is audited without leaking contents; invalid language returns error_code."""
    from src.living_authenticity.adapter.app import AdapterError

    audit_root = tmp_path / "sync_audit"
    audit_root.mkdir()
    launcher = Launcher(
        paths={"audit": {"root": str(audit_root)}},
        llm_config={"llm": {"provider": "disabled"}},
    )

    with pytest.raises(AdapterError) as exc_type:
        launcher.start_run({"secret": "PRIVATE_CANARY_PAYLOAD_99"}, source_mode="examples")
    assert exc_type.value.error_code == "invalid_input_type"

    failed_log = audit_root / "failed" / "audit.jsonl"
    assert failed_log.is_file()
    raw_failed = failed_log.read_text(encoding="utf-8")
    assert "PRIVATE_CANARY_PAYLOAD_99" not in raw_failed
    recs = [json.loads(line) for line in raw_failed.splitlines() if line.strip()]
    assert any(r.get("validation_result") == "invalid_input_type" for r in recs)

    with pytest.raises(AdapterError) as exc_lang:
        launcher.start_run("Valid text string for language test.", source_mode="examples", audit_language="de")
    assert exc_lang.value.error_code == "invalid_language_code"


def test_stop_paused_run_after_stage1_completion_not_misclassified_as_stage1_halt(tmp_path, monkeypatch):
    """A run that completes Stage 1 and pauses downstream must NOT be classified as a Stage-1-only halt when stopped."""
    from types import SimpleNamespace
    from src.living_authenticity.knowledge.governance.audit.narrative import _is_stage1_input_audit

    vault_dir = tmp_path / "vault_ok"
    core_dir = vault_dir / "01 Core"
    core_dir.mkdir(parents=True)
    (core_dir / "core.md").write_text(
        "---\ntitle: Core\ncanonical_type: Core\ndraft: false\n---\n\nCore thesis.",
        encoding="utf-8",
    )
    staging_dir = tmp_path / "staging_ok"
    audit_dir = tmp_path / "audit_ok"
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

    def _fail_downstream(*_args, **_kwargs):
        raise RuntimeError("simulated_stage2_operational_error")

    monkeypatch.setattr(launcher, "_execute_run", _fail_downstream)

    valid_text = (
        "Observation: Authentic research entry completing Stage 1 cleanly before pausing "
        "during downstream execution for negative narrative classification verification."
    )
    run_id = "run-downstream-pause-stop"
    launcher._run_thread(
        run_id=run_id,
        input_text=valid_text,
        mode_value="personal_vault",
        source_type="chat_input",
        audit_language="fa",
    )

    assert launcher._paused_run is not None
    assert launcher._paused_run["input_provenance_stage"] == "stage1_completed"
    assert launcher._paused_run["stage1_safety_halt"] is False

    stop_res = launcher.stop_paused_run(run_id=run_id)
    assert stop_res["stopped"] is True

    stopped_recs = [
        json.loads(line)
        for p in audit_dir.rglob("audit.jsonl")
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("terminal_outcome") == "stopped_by_user"
    ]
    assert len(stopped_recs) == 1
    srec = stopped_recs[0]
    assert srec.get("resumed_from_record_id")
    assert "stage1_halt:safety_checks" not in srec.get("provenance", [])
    assert _is_stage1_input_audit(SimpleNamespace(**srec)) is False
    assert "گزارش حسابرسی مرحله ۱ ورودی" not in srec["narrative"]
    assert "Stage 1 Input Audit Narrative" not in srec["narrative"]

    tr = launcher.translate_text(
        srec["narrative"],
        target_lang="en",
        source_lang="fa",
        source_kind="audit_narrative",
        source_id=srec["record_id"],
    )
    assert tr["status"] == "current"
    assert "Stage 1 Input Audit Narrative" not in tr["translated_text"]
    assert "Processing halted at Stage 1" not in tr["translated_text"]


def test_api_run_fix_rejects_non_string_input_text_and_client_input_id_with_privacy_audit(tmp_path, monkeypatch):
    """POST /api/run/fix rejects non-string input_text and client input_id fail-closed, audits without raw leaks, and preserves valid Fix & Resume."""
    import time
    from src.living_authenticity.adapter.server import LauncherServer
    from tests.adapter.test_launcher_transport import _request

    audit_dir = tmp_path / "fix_audit"
    staging_dir = tmp_path / "fix_staging"
    audit_dir.mkdir()
    staging_dir.mkdir()

    launcher = Launcher(
        paths={"audit": {"root": str(audit_dir)}, "staging": {"root": str(staging_dir)}},
        llm_config={"llm": {"provider": "disabled"}},
        open_browser=False,
    )
    server = LauncherServer(launcher, port=0)
    server.serve_in_thread()

    orig_execute = launcher._execute_run
    should_fail = [True]

    def _cond_execute(*args, **kwargs):
        if should_fail[0]:
            raise RuntimeError("transient_pause_for_fix_test")
        return orig_execute(*args, **kwargs)

    monkeypatch.setattr(launcher, "_execute_run", _cond_execute)
    try:
        initial_text = (
            "Observation: Initial private research draft FIX_INIT_CANARY_442 paused before downstream "
            "execution to verify strict Fix & Resume validation and audit privacy."
        )
        code_start, raw_start = _request(
            server,
            "POST",
            "/api/run",
            body={
                "input_text": initial_text,
                "source_mode": "examples",
                "source_type": "chat_input",
                "input_type": "text",
                "audit_language": "en",
            },
            token=launcher.token,
        )
        assert code_start == 202
        paused_run_id = json.loads(raw_start)["run_id"]
        deadline = time.time() + 10.0
        while time.time() < deadline:
            with launcher._lock:
                if launcher._paused_run and launcher._paused_run.get("run_id") == paused_run_id and not launcher._active_run_id:
                    break
            time.sleep(0.05)
        assert launcher._paused_run is not None

        # 1. Numeric input_text rejected with invalid_input_type
        code_num, raw_num = _request(
            server,
            "POST",
            "/api/run/fix",
            body={"run_id": paused_run_id, "input_text": 123456},
            token=launcher.token,
        )
        assert code_num == 400
        assert json.loads(raw_num)["error"]["error_code"] == "invalid_input_type"

        # 2. Object input_text rejected with invalid_input_type and zero raw payload leak
        code_obj, raw_obj = _request(
            server,
            "POST",
            "/api/run/fix",
            body={"run_id": paused_run_id, "input_text": {"secret": "FIX_CANARY_OBJ_881"}},
            token=launcher.token,
        )
        assert code_obj == 400
        assert json.loads(raw_obj)["error"]["error_code"] == "invalid_input_type"
        assert "FIX_CANARY_OBJ_881" not in raw_obj

        # 3. Client-supplied input_id rejected with client_input_id_not_allowed
        code_cid, raw_cid = _request(
            server,
            "POST",
            "/api/run/fix",
            body={"run_id": paused_run_id, "input_id": "inp-0123456789ab"},
            token=launcher.token,
        )
        assert code_cid == 400
        assert json.loads(raw_cid)["error"]["error_code"] == "client_input_id_not_allowed"

        # Verify synchronous rejection audits exist without leaking private canary text
        failed_log = audit_dir / "failed" / "audit.jsonl"
        assert failed_log.is_file()
        raw_failed = failed_log.read_text(encoding="utf-8")
        assert "FIX_CANARY_OBJ_881" not in raw_failed
        assert "FIX_INIT_CANARY_442" not in raw_failed
        failed_recs = [json.loads(line) for line in raw_failed.splitlines() if line.strip()]
        failed_codes = [r.get("validation_result") for r in failed_recs if r.get("resumed_from_run_id") == paused_run_id]
        assert failed_codes.count("invalid_input_type") == 2
        assert failed_codes.count("client_input_id_not_allowed") == 1

        # Paused run remains intact and ready for valid recovery
        assert launcher._paused_run is not None
        assert launcher._paused_run.get("recovering") is False

        # 4. Valid Fix & Resume succeeds cleanly
        should_fail[0] = False
        fixed_text = (
            "Observation: Updated valid research phrasing accepted by Fix & Resume after previous "
            "invalid payloads were safely rejected and audited."
        )
        code_ok, raw_ok = _request(
            server,
            "POST",
            "/api/run/fix",
            body={"run_id": paused_run_id, "input_text": fixed_text},
            token=launcher.token,
        )
        assert code_ok == 202
        ok_payload = json.loads(raw_ok)
        assert ok_payload["accepted"] is True
        assert ok_payload["resumed_from_run_id"] == paused_run_id

        resumed_id = ok_payload["run_id"]
        deadline = time.time() + 10.0
        while time.time() < deadline:
            evs_ok = [e for e in launcher.events.since(0) if e.get("run_id") == resumed_id]
            if any(e.get("stage") == "ingestion" and e.get("kind") == "stage_started" for e in evs_ok):
                break
            time.sleep(0.05)
        try:
            launcher.request_cancel(resumed_id)
        except Exception:
            pass
        deadline = time.time() + 5.0
        while launcher._active_run_id and time.time() < deadline:
            time.sleep(0.05)
    finally:
        server.shutdown()
