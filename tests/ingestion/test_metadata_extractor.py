"""Unit tests for Stage 2 Metadata Extraction contracts, round-trip, and ownership."""
import datetime
import json

import pytest

from src.living_authenticity.knowledge.ingestion.metadata import (
    MAX_OPEN_QUESTION_CHARS,
    MAX_OPEN_QUESTION_SUGGESTIONS,
    METADATA_FIELD_OWNERS,
    MetadataExtractionError,
    MetadataExtractor,
    MetadataOwnershipError,
    NoteMetadata,
    PendingMetadataSuggestion,
    build_metadata_audit_summary,
    complete_metadata,
    parse_origin,
    render_metadata_block,
    sanitize_metadata_summary,
)
from src.living_authenticity.knowledge.ingestion.parser.obsidian_parser import ObsidianParser
from src.living_authenticity.knowledge.ingestion.parser.parsed_note import ParsedNote


def test_parse_origin_strict_no_guessing():
    assert parse_origin("Personal") == ("Personal", None)
    assert parse_origin("  personal ") == ("Personal", None)
    assert parse_origin("شخصی") == ("Personal", None)
    assert parse_origin("External: Book X, p. 42") == ("External", "Book X, p. 42")
    assert parse_origin("خارجی: کتاب اول") == ("External", "کتاب اول")
    assert parse_origin("External:") == ("Unknown", None)
    assert parse_origin("External:   ") == ("Unknown", None)
    assert parse_origin("Unknown") == ("Unknown", None)
    assert parse_origin("نامشخص") == ("Unknown", None)
    assert parse_origin("") == ("Unknown", None)
    assert parse_origin("Personal observation.") == ("Unknown", None)
    assert parse_origin(None) == ("Unknown", None)


def test_extract_all_six_fields_and_title_with_strict_separation():
    text = (
        "Observation:\n"
        "Primary Note Title\n"
        "Body sentence explaining attention drift.\n\n"
        "ارتباط‌ها:\n"
        "[[Existing note title]]\n"
        "[[Second note]]\n\n"
        "تگ‌ها:\n"
        "#awareness #focus\n\n"
        "Origin:\n"
        "External: Cognitive Study 2026\n\n"
        "تاریخ ثبت:\n"
        "2026-04-15\n\n"
        "همچنین مرتبط با:\n"
        "plain-text concept\n"
        "[[LinkInsideConcepts]]\n\n"
        "عنوان جایگزین احتمالی:\n"
        "Alternative phrasing title\n"
    )
    parsed = ObsidianParser().parse(text)
    extractor = MetadataExtractor()
    meta = extractor.extract_structured(
        parsed=parsed,
        input_id="inp-abcdef123456",
        input_hash="a" * 64,
        source_type="chat_input",
        reader_id="chat_input_reader",
        registration_date="2026-12-31",
    )

    assert meta.input_id == "inp-abcdef123456"
    assert meta.input_hash == "a" * 64
    assert meta.source_type == "chat_input"
    assert meta.reader_id == "chat_input_reader"
    assert meta.title == "Primary Note Title"
    assert meta.relations == ("Existing note title", "Second note", "LinkInsideConcepts")
    assert meta.tags == ("awareness", "focus")
    assert meta.origin_kind == "External"
    assert meta.origin_source == "Cognitive Study 2026"
    assert meta.registration_date == "2026-04-15"  # declared valid ISO wins
    assert meta.invalid_declared_date is False
    assert meta.related_concepts == ("plain-text concept",)
    assert meta.alternative_title == "Alternative phrasing title"
    assert meta.chunk_count is None
    assert meta.pending_suggestions == ()


def test_source_type_never_determines_origin():
    parsed = ObsidianParser().parse("Observation:\nJust a plain observation note.\n")
    meta = MetadataExtractor().extract_structured(
        parsed=parsed,
        input_id="inp-origin-001",
        input_hash="b" * 64,
        source_type="chat_input",
        reader_id="chat_input_reader",
    )
    assert meta.source_type == "chat_input"
    assert meta.origin_kind == "Unknown"
    assert meta.origin_source is None


def test_registration_date_precedence_and_invalid_flag():
    extractor = MetadataExtractor()

    # Valid declared ISO date wins over caller-injected date
    p_valid = ParsedNote(note_type="", title="T", body="B", registration_date="2025-01-20")
    m_valid = extractor.extract_structured(
        parsed=p_valid,
        input_id="inp-date-1",
        input_hash="c" * 64,
        registration_date="2026-12-31",
    )
    assert m_valid.registration_date == "2025-01-20"
    assert m_valid.invalid_declared_date is False

    # Invalid declared date sets boolean flag and falls back to caller-injected date
    p_invalid = ParsedNote(note_type="", title="T", body="B", registration_date="not-a-date-marker")
    m_invalid = extractor.extract_structured(
        parsed=p_invalid,
        input_id="inp-date-2",
        input_hash="c" * 64,
        registration_date="2026-12-31",
    )
    assert m_invalid.registration_date == "2026-12-31"
    assert m_invalid.invalid_declared_date is True
    summary_json = json.dumps(build_metadata_audit_summary(m_invalid).to_dict(), ensure_ascii=False)
    assert "not-a-date-marker" not in summary_json

    # Frontmatter datetime.date works; datetime.datetime is rejected as invalid
    p_fm_date = ParsedNote(
        note_type="", title="T", body="B", frontmatter={"registration_date": datetime.date(2024, 6, 1)}
    )
    m_fm_date = extractor.extract_structured(parsed=p_fm_date, registration_date="2026-12-31")
    assert m_fm_date.registration_date == "2024-06-01"
    assert m_fm_date.invalid_declared_date is False

    p_fm_dt = ParsedNote(
        note_type="",
        title="T",
        body="B",
        frontmatter={"registration_date": datetime.datetime(2024, 6, 1, 10, 30)},
    )
    m_fm_dt = extractor.extract_structured(parsed=p_fm_dt, registration_date="2026-12-31")
    assert m_fm_dt.registration_date == "2026-12-31"
    assert m_fm_dt.invalid_declared_date is True


def test_require_provenance_fails_closed():
    extractor = MetadataExtractor()
    with pytest.raises(MetadataExtractionError) as exc_info:
        extractor.extract_structured(input_id="", input_hash="a" * 64, require_provenance=True)
    assert exc_info.value.error_code == "missing_input_provenance"

    with pytest.raises(MetadataExtractionError) as exc_info2:
        extractor.extract_structured(input_id="inp-123456", input_hash="", require_provenance=True)
    assert exc_info2.value.error_code == "missing_input_provenance"


def test_render_metadata_block_exact_format_and_round_trip():
    meta = NoteMetadata(
        input_id="inp-rt-01",
        input_hash="d" * 64,
        relations=("Existing note title",),
        tags=("tag1", "tag2"),
        origin_kind="External",
        origin_source="Source A",
        registration_date="2026-12-31",
        related_concepts=("plain-text concept",),
        alternative_title="plain text",
        open_questions=("How does this claim hold under stress?",),
    )

    # Golden Persian output — zero English labels or origin values
    rendered_fa = render_metadata_block(meta, staging_language="fa")
    expected_fa = (
        "ارتباط‌ها:\n"
        "[[Existing note title]]\n\n"
        "تگ‌ها:\n"
        "#tag1 #tag2\n\n"
        "منشأ:\n"
        "خارجی: Source A\n\n"
        "تاریخ ثبت:\n"
        "2026-12-31\n\n"
        "همچنین مرتبط با:\n"
        "plain-text concept\n\n"
        "عنوان جایگزین احتمالی:\n"
        "plain text\n\n"
        "پرسش‌های باز:\n"
        "How does this claim hold under stress?"
    )
    assert rendered_fa == expected_fa
    for en_label in (
        "Relations:",
        "Tags:",
        "Origin:",
        "Registration date:",
        "Also related to:",
        "Alternative title:",
        "Open questions:",
        "Personal",
        "External:",
        "Unknown",
    ):
        assert en_label not in rendered_fa

    # Golden English output — zero Persian labels or origin values
    rendered_en = render_metadata_block(meta, staging_language="en")
    expected_en = (
        "Relations:\n"
        "[[Existing note title]]\n\n"
        "Tags:\n"
        "#tag1 #tag2\n\n"
        "Origin:\n"
        "External: Source A\n\n"
        "Registration date:\n"
        "2026-12-31\n\n"
        "Also related to:\n"
        "plain-text concept\n\n"
        "Alternative title:\n"
        "plain text\n\n"
        "Open questions:\n"
        "How does this claim hold under stress?"
    )
    assert rendered_en == expected_en
    for fa_label in (
        "ارتباط‌ها:",
        "تگ‌ها:",
        "منشأ:",
        "تاریخ ثبت:",
        "همچنین مرتبط با:",
        "عنوان جایگزین احتمالی:",
        "پرسش‌های باز:",
        "شخصی",
        "خارجی:",
        "نامشخص",
    ):
        assert fa_label not in rendered_en

    # Round-trip in BOTH languages
    for lang, rendered in (("fa", rendered_fa), ("en", rendered_en)):
        reparsed = ObsidianParser().parse(rendered)
        reextracted = MetadataExtractor().extract_structured(
            parsed=reparsed,
            input_id="inp-rt-01",
            input_hash="d" * 64,
        )
        assert reextracted.relations == meta.relations
        assert reextracted.tags == meta.tags
        assert reextracted.origin_kind == meta.origin_kind
        assert reextracted.origin_source == meta.origin_source
        assert reextracted.registration_date == meta.registration_date
        assert reextracted.related_concepts == meta.related_concepts
        assert reextracted.alternative_title == meta.alternative_title
        assert reextracted.open_questions == meta.open_questions
        assert render_metadata_block(
            reextracted, staging_language="fa" if lang == "fa" else "en"
        ) == rendered

    # Minimal metadata omits all empty optional sections (including Open questions)
    minimal = NoteMetadata()
    assert render_metadata_block(minimal, staging_language="fa") == "منشأ:\nنامشخص"
    assert render_metadata_block(minimal, staging_language="en") == "Origin:\nUnknown"
    assert "پرسش‌های باز" not in render_metadata_block(minimal, staging_language="fa")
    assert "Open questions" not in render_metadata_block(minimal, staging_language="en")

    # Round-trip Personal / Unknown in both languages
    personal = NoteMetadata(origin_kind="Personal")
    assert render_metadata_block(personal, staging_language="fa") == "منشأ:\nشخصی"
    assert render_metadata_block(personal, staging_language="en") == "Origin:\nPersonal"
    for lang in ("fa", "en"):
        p_rt = MetadataExtractor().extract_structured(
            parsed=ObsidianParser().parse(
                render_metadata_block(personal, staging_language="fa" if lang == "fa" else "en")
            )
        )
        assert p_rt.origin_kind == "Personal"
        u_rt = MetadataExtractor().extract_structured(
            parsed=ObsidianParser().parse(
                render_metadata_block(minimal, staging_language="fa" if lang == "fa" else "en")
            )
        )
        assert u_rt.origin_kind == "Unknown"

    with pytest.raises(ValueError):
        render_metadata_block(minimal, staging_language="de")  # type: ignore[arg-type]


def test_field_owner_map_and_complete_metadata_purity():
    assert dict(METADATA_FIELD_OWNERS) == {
        "chunking": frozenset({"chunk_count"}),
        "relation_analysis": frozenset({"relations"}),
        "llm_synthesis": frozenset({
            "tags",
            "related_concepts",
            "alternative_title",
            "open_questions",
        }),
        "human_review": frozenset({"accept", "edit", "reject"}),
    }
    assert MAX_OPEN_QUESTION_SUGGESTIONS == 3
    assert MAX_OPEN_QUESTION_CHARS == 240

    base = NoteMetadata(
        input_id="inp-own-01",
        input_hash="e" * 64,
        source_type="chat_input",
        reader_id="chat_input_reader",
        relations=("DeclaredNote",),
        tags=("declared",),
        origin_kind="Personal",
    )

    # chunking sets chunk_count once and cannot overwrite it or unowned fields
    after_chunk = complete_metadata(base, "chunking", {"chunk_count": 3})
    assert base.chunk_count is None  # purity
    assert after_chunk.chunk_count == 3
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(after_chunk, "chunking", {"chunk_count": 4})
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(base, "chunking", {"tags": ["x"]})

    # unknown stage rejected
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(base, "parsing", {"tags": ["x"]})

    # relation_analysis stores pending suggestion without mutating declared relations
    after_rel = complete_metadata(after_chunk, "relation_analysis", {"relations": ["SuggestedNote"]})
    assert after_rel.relations == ("DeclaredNote",)
    assert after_rel.pending_suggestions == (
        PendingMetadataSuggestion(
            field="relations",
            value=("SuggestedNote",),
            stage="relation_analysis",
        ),
    )
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(after_rel, "relation_analysis", {"tags": ["x"]})
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(after_rel, "relation_analysis", {"chunk_count": 9})

    # llm_synthesis stores pending suggestions separately from declared fields
    after_llm = complete_metadata(
        after_rel,
        "llm_synthesis",
        {
            "tags": ["#auto-tag"],
            "related_concepts": ["broader concept"],
            "alternative_title": "Suggested alt",
            "open_questions": ["Does context shift weaken the main claim?"],
        },
    )
    assert after_llm.tags == ("declared",)
    assert after_llm.related_concepts == ()
    assert after_llm.alternative_title is None
    assert after_llm.open_questions == ()
    assert len(after_llm.pending_suggestions) == 5
    # 0 items is valid (no-op); >3 items or multi-line rejected
    assert complete_metadata(after_llm, "llm_synthesis", {"open_questions": []}) == after_llm
    with pytest.raises(ValueError):
        complete_metadata(after_llm, "llm_synthesis", {"open_questions": ["q1", "q2", "q3", "q4"]})
    with pytest.raises(ValueError):
        complete_metadata(after_llm, "llm_synthesis", {"open_questions": ["line1\nline2"]})
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(after_llm, "relation_analysis", {"open_questions": ["q1"]})
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(after_llm, "llm_synthesis", {"relations": ["bad"]})
    with pytest.raises(MetadataOwnershipError):
        complete_metadata(after_llm, "llm_synthesis", {"origin_kind": "External"})

    # human_review: reject removes matching suggestions without changing declared values
    after_reject = complete_metadata(after_llm, "human_review", {"reject": ["tags"]})
    assert after_reject.tags == ("declared",)
    assert all(s.field != "tags" for s in after_reject.pending_suggestions)

    # human_review: accept promotes remaining suggestions into declared fields
    after_accept = complete_metadata(after_reject, "human_review", {"accept": "all"})
    assert after_accept.relations == ("DeclaredNote", "SuggestedNote")
    assert after_accept.related_concepts == ("broader concept",)
    assert after_accept.alternative_title == "Suggested alt"
    assert after_accept.open_questions == ("Does context shift weaken the main claim?",)
    assert after_accept.pending_suggestions == ()

    # human_review: edit updates editable fields only, rejects immutable provenance
    after_edit = complete_metadata(
        after_accept,
        "human_review",
        {"edit": {"alternative_title": "Human alt", "origin_kind": "Unknown"}},
    )
    assert after_edit.alternative_title == "Human alt"
    assert after_edit.origin_kind == "Unknown"
    for immutable in ("input_id", "input_hash", "source_type", "reader_id", "chunk_count"):
        with pytest.raises(MetadataOwnershipError):
            complete_metadata(after_edit, "human_review", {"edit": {immutable: "tampered"}})


def test_metadata_audit_summary_privacy_and_allowlist():
    secret_title = "private-title-never-audit"
    secret_alt = "private-alt-title-never-audit"
    secret_origin = "private-external-source-never-audit"
    secret_link = "private-note-link-never-audit"
    secret_concept = "private-concept-never-audit"
    secret_question = "private-open-question-never-audit"
    meta = NoteMetadata(
        input_id="inp-priv-01",
        input_hash="f" * 64,
        title=secret_title,
        relations=(secret_link,),
        tags=("privatetag",),
        origin_kind="External",
        origin_source=secret_origin,
        registration_date="2026-12-31",
        invalid_declared_date=True,
        related_concepts=(secret_concept,),
        alternative_title=secret_alt,
        open_questions=(secret_question,),
        chunk_count=None,
    )
    summary = build_metadata_audit_summary(meta)
    dumped = json.dumps(summary.to_dict(), ensure_ascii=False)
    for forbidden in (
        secret_title,
        secret_alt,
        secret_origin,
        secret_link,
        secret_concept,
        secret_question,
        "privatetag",
        "2026-12-31",
    ):
        assert forbidden not in dumped
    assert summary.has_title is True
    assert summary.has_alternative_title is True
    assert summary.has_origin_source is True
    assert summary.has_open_questions is True
    assert summary.open_questions_count == 1
    assert summary.invalid_declared_date is True
    assert summary.relations_count == 1
    assert summary.tags_count == 1
    assert summary.related_concepts_count == 1
    assert summary.pending_fields == ("chunk_count",)

    # sanitize_metadata_summary drops injected arbitrary fields
    sanitized = sanitize_metadata_summary({
        **summary.to_dict(),
        "title": secret_title,
        "origin_kind": "Forged",
        "pending_fields": ["chunk_count", "evil_field"],
    })
    assert "title" not in sanitized
    assert "origin_kind" not in sanitized
    assert sanitized["pending_fields"] == ["chunk_count"]
