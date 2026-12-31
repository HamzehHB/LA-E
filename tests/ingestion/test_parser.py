from src.living_authenticity.knowledge.ingestion.parser.obsidian_parser import ObsidianParser
from src.living_authenticity.knowledge.ingestion.parser.note_types import NoteType


ENGLISH_NOTE = """
Observation:
People often lose the ability to enjoy calmness.

Relations:
[[Peace]]
[[Survival]]

Tags:
#peace

Origin:
Personal observation.

Questions:
How can calmness be relearned?
"""

PERSIAN_NOTE = """
مشاهده مطرح‌شده:
افرادی که در محیط‌های مملو از دغدغه رشد کرده‌اند ممکن است توانایی تجربه آرامش را از دست بدهند.

نمونه‌های مطرح‌شده:
- تجربه آرامش با احساس اتلاف وقت اشتباه گرفته می‌شود.

ارتباطات:
[[سیستم بقا]]
[[سیستم آرامش]]

Origin:
مشاهده مبتنی بر تجربه شخصی

وضعیت:
مستقل

تعارض با مدل فعلی:
ندارد

سؤال‌های باز:
چگونه می‌توان توانایی تجربه آرامش را بازآموخت؟
"""


def test_parse_english_labeled_note():
    parsed = ObsidianParser().parse(ENGLISH_NOTE)

    assert parsed.note_type == NoteType.OBSERVATION.value
    assert "People often lose the ability to enjoy calmness." in parsed.body
    assert parsed.relations == ["Peace", "Survival"]
    assert parsed.tags == ["peace"]
    assert parsed.origin == "Personal observation."
    assert parsed.open_questions == ["How can calmness be relearned?"]
    assert parsed.title.startswith("People often lose")


def test_parse_persian_labeled_note():
    parsed = ObsidianParser().parse(PERSIAN_NOTE)

    assert parsed.note_type == NoteType.OBSERVATION.value
    assert "آرامش" in parsed.body
    assert "سیستم بقا" in parsed.relations
    assert "سیستم آرامش" in parsed.relations
    assert parsed.status == "مستقل"
    assert parsed.conflicts == ["ندارد"]
    assert parsed.additional_notes
    assert parsed.open_questions


def test_parse_empty_input():
    parsed = ObsidianParser().parse("")

    assert parsed.note_type == ""
    assert parsed.body == ""
    assert parsed.relations == []
    assert parsed.tags == []
    assert parsed.title == ""


def test_parse_whitespace_only_input():
    parsed = ObsidianParser().parse("   \n\n   \n")

    assert parsed.note_type == ""
    assert parsed.body == ""
    assert parsed.relations == []
    assert parsed.tags == []


def test_parse_malformed_input_without_labels():
    text = "Just some random text without any labels."
    parsed = ObsidianParser().parse(text)

    assert parsed.note_type == ""
    assert text in parsed.body
    assert parsed.relations == []
    assert parsed.tags == []


def test_parse_preserves_unicode_in_body():
    text = "Observation:\nPeople o\u0301ften lose the ability.\n"
    parsed = ObsidianParser().parse(text)

    assert parsed.note_type == NoteType.OBSERVATION.value
    assert "People o\u0301ften lose the ability." in parsed.body
    assert not hasattr(NoteType, "INBOX")
    assert {member.value for member in NoteType} == {
        "Core",
        "Concept",
        "Observation",
        "Experience",
        "Research",
        "Method",
        "Source",
        "Meta",
        "Archive",
    }


def test_parse_preserves_urls_time_and_colon_prose():
    """Colon-containing prose, timestamps, and URLs are never dropped as unknown sections."""
    text = (
        "Observation:\n"
        "Reflective inquiry benefits from external references.\n"
        "Note: this prose line starts with a colon prefix.\n"
        "Time: 10:30 AM recorded in field notes.\n"
        "https://example.org/authentic-inquiry\n\n"
        "Relations:\n"
        "[[Inquiry]]\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.note_type == NoteType.OBSERVATION.value
    assert "Note: this prose line starts with a colon prefix." in parsed.body
    assert "Time: 10:30 AM recorded in field notes." in parsed.body
    assert "https://example.org/authentic-inquiry" in parsed.body
    assert parsed.relations == ["Inquiry"]


def test_parse_unlabeled_colon_prose_preserved():
    """Unlabeled notes containing colon-prefixed sentences and URLs keep every line in body."""
    text = (
        "Note: standalone insight without canonical header.\n"
        "Reference: https://example.org/paper\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.note_type == ""
    assert "Note: standalone insight without canonical header." in parsed.body
    assert "Reference: https://example.org/paper" in parsed.body


def test_parse_rejects_non_string_input():
    import pytest

    parser = ObsidianParser()
    for bad in (None, 123, b"bytes", ["Observation:"]):
        with pytest.raises(TypeError):
            parser.parse(bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            parser.section_boundaries(bad)  # type: ignore[arg-type]


def test_parse_valid_frontmatter_option_a_no_override_and_date_value():
    import datetime

    text = (
        "---\n"
        "canonical_type: Core\n"
        "origin: \"synthetic-example\"\n"
        "status: \"example\"\n"
        "tags: \"alpha, beta\"\n"
        "created: 2026-12-30\n"
        "---\n\n"
        "Method:\n"
        "Calibrate instruments carefully.\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.frontmatter["canonical_type"] == "Core"
    assert parsed.frontmatter["origin"] == "synthetic-example"
    assert parsed.frontmatter["status"] == "example"
    assert parsed.frontmatter["tags"] == "alpha, beta"
    assert parsed.frontmatter["created"] == datetime.date(2026, 12, 30)
    # Decision 1 (Option A): frontmatter never populates or overrides body fields
    assert parsed.note_type == "Method"
    assert parsed.origin == ""
    assert parsed.status == ""
    assert parsed.tags == []
    assert parsed.relations == []
    assert parsed.structural_issues == []
    assert "---" not in parsed.body
    assert "Calibrate instruments carefully." in parsed.body


def test_parse_headings_and_fenced_code_exclusion():
    text = (
        "# Title One\n\n"
        "## Section Two ##\n\n"
        "### Subsection Three\n\n"
        "Observation:\n"
        "Body text with #realtag and #آرامش and [[RealLink]].\n\n"
        "```python\n"
        "# not a heading\n"
        "tag = '#codetag'\n"
        "link = '[[CodeLink]]'\n"
        "```\n\n"
        "~~~markdown\n"
        "## also not a heading\n"
        "[[TildeLink]] #tildetag\n"
        "~~~\n\n"
        "###### Deep Heading\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.headings == [
        (1, "Title One"),
        (2, "Section Two"),
        (3, "Subsection Three"),
        (6, "Deep Heading"),
    ]
    assert parsed.relations == ["RealLink"]
    assert parsed.tags == ["realtag", "آرامش"]
    assert parsed.structural_issues == []
    assert "# not a heading" in parsed.body


def test_parse_wikilinks_valid_malformed_and_url_fragment_safety():
    text = (
        "Observation:\n"
        "See [[Peace]], [[Peace#Calm|calm alias]], and https://example.org/page#anchor.\n"
        "Also keep https://example.org/#root and (#paren-tag) intact.\n"
        "Broken links: [[unclosed and [[]] and [[|missing-target]].\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.relations == ["Peace"]
    assert "anchor" not in parsed.tags
    assert "root" not in parsed.tags
    assert "paren-tag" in parsed.tags
    assert "malformed_wikilink" in parsed.structural_issues
    # Full source content preserved despite malformed wiki-links
    assert "[[unclosed" in parsed.body
    assert "[[]]" in parsed.body
    assert "[[|missing-target]]" in parsed.body


def test_parse_malformed_frontmatter_preserves_content_and_records_issue_codes():
    unclosed = "---\ntitle: Draft\nObservation:\nRetained body text.\n"
    parsed_unclosed = ObsidianParser().parse(unclosed)
    assert parsed_unclosed.frontmatter == {}
    assert "unclosed_frontmatter" in parsed_unclosed.structural_issues
    assert "Retained body text." in parsed_unclosed.body

    invalid_yaml = "---\ntitle: [unclosed\n---\nObservation:\nRetained after bad yaml.\n"
    parsed_invalid = ObsidianParser().parse(invalid_yaml)
    assert parsed_invalid.frontmatter == {}
    assert "malformed_frontmatter_yaml" in parsed_invalid.structural_issues
    assert "Retained after bad yaml." in parsed_invalid.body

    non_mapping_list = "---\n- one\n- two\n---\nObservation:\nRetained after list.\n"
    parsed_list = ObsidianParser().parse(non_mapping_list)
    assert parsed_list.frontmatter == {}
    assert "non_mapping_frontmatter" in parsed_list.structural_issues
    assert "Retained after list." in parsed_list.body

    empty_fm = "---\n---\nObservation:\nRetained after empty fm.\n"
    parsed_empty_fm = ObsidianParser().parse(empty_fm)
    assert parsed_empty_fm.frontmatter == {}
    assert "non_mapping_frontmatter" in parsed_empty_fm.structural_issues
    assert "Retained after empty fm." in parsed_empty_fm.body


def test_parse_is_deterministic():
    text = (
        "---\norigin: \"synthetic\"\n---\n\n"
        "# Heading\n\nObservation:\nDeterministic text with [[Peace]] and #calm.\n"
    )
    parser = ObsidianParser()
    assert parser.parse(text) == parser.parse(text)


def test_section_boundaries_skips_valid_frontmatter_with_exact_offsets():
    text = (
        "---\n"
        "origin: \"yaml-origin\"\n"
        "status: \"yaml-status\"\n"
        "tags: \"yaml-tag\"\n"
        "---\n\n"
        "Observation:\n"
        "Exact span content.\n\n"
        "Relations:\n"
        "[[ExactSpan]]\n"
    )
    spans = ObsidianParser().section_boundaries(text)
    labels = [label for label, _, _ in spans]
    assert labels == ["Observation", "Relations"]
    for label, start, end in spans:
        sliced = text[start:end]
        assert sliced.startswith(f"{label}:")
    obs_start, obs_end = spans[0][1], spans[0][2]
    assert "yaml-origin" not in text[obs_start:obs_end]
    assert "Exact span content." in text[obs_start:obs_end]

    # Malformed/unclosed frontmatter is NOT skipped (Decision 4)
    unclosed = "---\norigin: \"kept\"\nObservation:\nBody kept.\n"
    unclosed_spans = ObsidianParser().section_boundaries(unclosed)
    assert unclosed_spans[0][1] == 0
    assert "---" in unclosed[unclosed_spans[0][1] : unclosed_spans[0][2]]


def test_parsing_result_is_internal_frozen_handoff_container():
    from dataclasses import FrozenInstanceError

    import pytest

    from src.living_authenticity.knowledge.ingestion import parser as parser_pkg
    from src.living_authenticity.knowledge.ingestion.parser.base_parser import ParsingResult
    from src.living_authenticity.knowledge.ingestion.parser.parsed_note import ParsedNote
    from src.living_authenticity.knowledge.ingestion.readers.base_reader import ReadingResult

    assert "ParsingResult" not in getattr(parser_pkg, "__all__", [])
    rr = ReadingResult(
        raw_text="Observation:\nHi\n",
        source="chat_input:inp-p1",
        source_type="chat_input",
        reader_id="chat_input_reader",
        reader_class="ChatInputReader",
        char_count=16,
        bom_stripped=False,
        input_id="inp-p1",
        input_hash="p" * 64,
    )
    pn = ParsedNote(note_type="Observation", title="Hi", body="Hi")
    pr = ParsingResult(
        reading=rr,
        parsed=pn,
        headings_count=0,
        relations_count=0,
        tags_count=0,
        has_frontmatter=False,
        structural_issues_count=0,
    )
    with pytest.raises(FrozenInstanceError):
        pr.headings_count = 1  # type: ignore[misc]


def test_parse_ignores_canonical_labels_inside_backtick_fenced_block_only():
    text = (
        "Here is an example:\n\n"
        "```markdown\n"
        "Observation:\n"
        "This is sample code, not an actual note section.\n\n"
        "Research:\n"
        "This is also sample code.\n\n"
        "Relations:\n"
        "[[FakeLink]]\n\n"
        "Tags:\n"
        "#faketag\n"
        "```\n"
    )
    parser = ObsidianParser()
    parsed = parser.parse(text)
    assert parsed.note_type == ""
    assert parsed.relations == []
    assert parsed.tags == []
    assert "Observation:" in parsed.body
    assert "Research:" in parsed.body
    assert "This is sample code, not an actual note section." in parsed.body
    assert "This is also sample code." in parsed.body
    spans = parser.section_boundaries(text)
    assert spans == [("", 0, len(text))]


def test_parse_real_section_after_fenced_block_preserves_exact_offsets():
    text = (
        "Here is an example:\n\n"
        "```markdown\n"
        "Observation:\n"
        "This is sample code, not an actual note section.\n\n"
        "Research:\n"
        "This is also sample code.\n"
        "```\n\n"
        "Research:\n"
        "This is the actual research content.\n"
    )
    parser = ObsidianParser()
    parsed = parser.parse(text)
    assert parsed.note_type == NoteType.RESEARCH.value
    assert parsed.body == "This is the actual research content."
    spans = parser.section_boundaries(text)
    assert len(spans) == 2
    assert spans[0][0] == ""
    assert spans[1][0] == "Research"
    expected_research_start = text.rfind("Research:")
    assert spans[0] == ("", 0, expected_research_start)
    assert spans[1] == ("Research", expected_research_start, len(text))
    assert text[spans[1][1] : spans[1][2]] == "Research:\nThis is the actual research content.\n"


def test_parse_real_section_before_fenced_block_preserves_code_and_offsets():
    text = (
        "Observation:\n"
        "Actual observation before code.\n\n"
        "```markdown\n"
        "Research:\n"
        "Sample research label inside code.\n"
        "```\n\n"
        "Trailing line outside code.\n"
    )
    parser = ObsidianParser()
    parsed = parser.parse(text)
    assert parsed.note_type == NoteType.OBSERVATION.value
    assert "Actual observation before code." in parsed.body
    assert "Research:" in parsed.body
    assert "Sample research label inside code." in parsed.body
    assert "Trailing line outside code." in parsed.body
    spans = parser.section_boundaries(text)
    assert spans == [("Observation", 0, len(text))]
    assert text[spans[0][1] : spans[0][2]] == text


def test_parse_frontmatter_plus_fenced_code_preserves_exact_original_offsets():
    text = (
        "---\n"
        "canonical_type: Concept\n"
        "origin: \"synthetic-example\"\n"
        "---\n\n"
        "Intro paragraph.\n\n"
        "```markdown\n"
        "Observation:\n"
        "Sample observation in code.\n"
        "```\n\n"
        "Research:\n"
        "Actual research after frontmatter and code.\n"
    )
    parser = ObsidianParser()
    parsed = parser.parse(text)
    assert parsed.frontmatter["canonical_type"] == "Concept"
    assert parsed.note_type == NoteType.RESEARCH.value
    assert parsed.origin == ""
    assert parsed.body == "Actual research after frontmatter and code."
    spans = parser.section_boundaries(text)
    assert [label for label, _, _ in spans] == ["", "Research"]
    research_start = text.rfind("Research:")
    assert spans[1] == ("Research", research_start, len(text))
    assert text[spans[1][1] : spans[1][2]].startswith("Research:\nActual research")
    assert "canonical_type" not in text[spans[0][1] : spans[0][2]]


def test_parse_ignores_canonical_labels_inside_tilde_fenced_blocks():
    text = (
        "Example with tilde fence:\n\n"
        "~~~markdown\n"
        "Observation:\n"
        "Ignored observation inside tilde fence.\n\n"
        "Research:\n"
        "Ignored research inside tilde fence.\n"
        "~~~\n\n"
        "Research:\n"
        "Real research after tilde fence.\n"
    )
    parser = ObsidianParser()
    parsed = parser.parse(text)
    assert parsed.note_type == NoteType.RESEARCH.value
    assert parsed.body == "Real research after tilde fence."
    spans = parser.section_boundaries(text)
    assert [label for label, _, _ in spans] == ["", "Research"]
    research_start = text.rfind("Research:")
    assert spans[1] == ("Research", research_start, len(text))
    assert text[spans[1][1] : spans[1][2]] == "Research:\nReal research after tilde fence.\n"


def test_parse_persian_metadata_aliases_with_and_without_zwnj():
    text = (
        "مشاهده:\n"
        "یادداشت آزمایشی برای بررسی برچسب‌ها.\n\n"
        "ارتباط ها:\n"
        "[[یادداشت یک]]\n\n"
        "تگ ها:\n"
        "#آگاهی\n\n"
        "منشأ:\n"
        "شخصی\n\n"
        "تاریخ ثبت:\n"
        "2026-12-31\n\n"
        "همچنین مرتبط با:\n"
        "مفهوم گسترده\n"
        "[[یادداشت دو]]\n\n"
        "عنوان جایگزین احتمالی:\n"
        "عنوان دوم\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.relations == ["یادداشت یک", "یادداشت دو"]
    assert parsed.tags == ["آگاهی"]
    assert parsed.origin == "شخصی"
    assert parsed.registration_date == "2026-12-31"
    assert parsed.related_concepts == ["مفهوم گسترده"]
    assert parsed.alternative_title == "عنوان دوم"
    assert "یادداشت دو" not in parsed.related_concepts
    assert "مفهوم گسترده" not in parsed.body
    assert "عنوان دوم" not in parsed.body

    text_zwnj = (
        "ارتباط\u200cها:\n"
        "[[یادداشت سه]]\n\n"
        "تگ\u200cها:\n"
        "#تمرکز\n"
    )
    parsed_zwnj = ObsidianParser().parse(text_zwnj)
    assert parsed_zwnj.relations == ["یادداشت سه"]
    assert parsed_zwnj.tags == ["تمرکز"]


def test_parse_ignores_metadata_labels_inside_fenced_code_blocks():
    text = (
        "Observation:\n"
        "Real body line.\n\n"
        "```markdown\n"
        "عنوان جایگزین احتمالی:\n"
        "Fake title in code\n\n"
        "تاریخ ثبت:\n"
        "2099-01-01\n"
        "```\n"
    )
    parsed = ObsidianParser().parse(text)
    assert parsed.alternative_title == ""
    assert parsed.registration_date == ""


def test_parse_bilingual_open_questions_and_unknown_origin():
    fa_text = (
        "منشأ:\n"
        "نامشخص\n\n"
        "پرسش\u200cهای باز:\n"
        "- این ادعا در چه شرایطی نقض می‌شود؟\n"
    )
    p_fa = ObsidianParser().parse(fa_text)
    assert p_fa.origin == "نامشخص"
    assert p_fa.open_questions == ["این ادعا در چه شرایطی نقض می‌شود؟"]

    en_text = (
        "Origin:\n"
        "Unknown\n\n"
        "Open questions:\n"
        "What counterexample challenges this claim?\n"
    )
    p_en = ObsidianParser().parse(en_text)
    assert p_en.origin == "Unknown"
    assert p_en.open_questions == ["What counterexample challenges this claim?"]


