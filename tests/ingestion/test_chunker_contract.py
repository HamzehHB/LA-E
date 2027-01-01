"""Contract tests for Stage 2 deterministic structural Chunking and baseline ID parity."""
import json
import os
from pathlib import Path

import pytest

from Config.settings import get_max_chunk_chars, load_models
from src.living_authenticity.knowledge.ingestion.chunking import (
    CHUNKING_VERSION,
    DEFAULT_MAX_CHUNK_CHARS,
    MarkdownChunker,
    ParagraphChunker,
    build_chunking_audit_summary,
    check_store_chunking_compatibility,
    extract_chunking_identity,
    make_chunk_record,
    project_cleaned_span_to_original,
    sanitize_chunking_summary,
    verify_chunking_preservation,
)
from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import Cleaner
from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import Normalizer
from src.living_authenticity.knowledge.ingestion.extraction.extractor_registry import (
    ExtractorRegistry,
)
from src.living_authenticity.knowledge.ingestion.extraction.markdown_extractor import (
    MarkdownKnowledgeExtractor,
)
from src.living_authenticity.knowledge.ingestion.extraction.plain_text_extractor import (
    PlainTextKnowledgeExtractor,
)
from src.living_authenticity.knowledge.ingestion.metadata.extractor import (
    MetadataExtractor,
    NoteMetadata,
)
from src.living_authenticity.knowledge.ingestion.parser.obsidian_parser import ObsidianParser
from src.living_authenticity.knowledge.ingestion.pipeline import IngestionPipeline
from src.living_authenticity.knowledge.ingestion.readers.reader_registry import ReaderRegistry
from src.living_authenticity.knowledge.ingestion.chunking.chunker_registry import ChunkerRegistry


def _pipeline(max_chunk_chars: int | None = None) -> IngestionPipeline:
    return IngestionPipeline(
        reader_registry=ReaderRegistry(),
        chunker_registry=ChunkerRegistry(),
        extractor_registry=ExtractorRegistry(),
        cleaner=Cleaner(),
        metadata_extractor=MetadataExtractor(),
        parser=ObsidianParser(),
        normalizer=Normalizer(),
        max_chunk_chars=max_chunk_chars,
    )


def test_config_exposes_single_max_chunk_chars_value():
    models = load_models()
    assert models["bge_m3"]["max_chunk_chars"] == 1600
    assert get_max_chunk_chars(models) == 1600
    assert DEFAULT_MAX_CHUNK_CHARS == 1600


@pytest.mark.parametrize(
    "text,expected_id,expected_context,expected_cleaned",
    [
        (
            "Observation:\nPeople often lose the ability to enjoy calmness.\n",
            "ku-1c837f975f17",
            "Observation",
            "People often lose the ability to enjoy calmness.",
        ),
        (
            "مشاهده:\nافرادی که در محیط\u200cهای پر فشار رشد کرده\u200cاند ممکن است آرامش را از دست بدهند.\n",
            "ku-cb5f7da26112",
            "مشاهده",
            "افرادی که در محیط\u200cهای پر فشار رشد کرده\u200cاند ممکن است آرامش را از دست بدهند.",
        ),
        (
            "Observation:\r\nCalmness emerges through steady focus.\r\n\r\nRelations:\r\n[[Peace]]\r\n",
            "ku-065a4e636c16",
            "Observation",
            "Calmness emerges through steady focus.",
        ),
        (
            "Observation:\nPeople  often   lose  calmness.\n",
            "ku-c0d99122931a",
            "Observation",
            "People  often   lose  calmness.",
        ),
        (
            "Observation:\nhi\n",
            "ku-83a20de7236c",
            "Observation",
            "hi",
        ),
        (
            "Observation:\ntwo words\n",
            "ku-d168153b90b8",
            "Observation",
            "two words",
        ),
    ],
)
def test_golden_baseline_d1a2b1b_unit_id_parity(
    text, expected_id, expected_context, expected_cleaned
):
    pipe = _pipeline()
    res = pipe.ingest_text(text, source="chat_input:inp-golden", kind="chat_input")
    assert len(res.knowledge_units) == 1
    unit = res.knowledge_units[0]
    assert unit.id == expected_id
    assert unit.position == 0
    assert unit.context == expected_context
    assert unit.cleaned_text == expected_cleaned
    assert unit.chunk_id.startswith("chk-")


def test_determinism_offsets_short_single_chunk_and_zero_overlap():
    text = (
        "Observation:\n"
        "Short paragraph one explaining attention.\n\n"
        "Short paragraph two remaining in the same section.\n"
    )
    meta = NoteMetadata(input_id="inp-det-1", input_hash="a" * 64)
    chunker = MarkdownChunker()
    c1 = chunker.chunk(text, note_metadata=meta, max_chunk_chars=1600)
    c2 = chunker.chunk(text, note_metadata=meta, max_chunk_chars=1600)
    assert c1 == c2
    assert len(c1) == 1
    assert c1[0].input_id == "inp-det-1"
    assert c1[0].input_hash == "a" * 64
    assert c1[0].position == 0
    assert c1[0].section == "Observation"
    assert text[c1[0].start_offset : c1[0].end_offset] == c1[0].text
    assert verify_chunking_preservation(text, c1) is True
    summary = build_chunking_audit_summary(c1, max_chunk_chars_limit=1600)
    assert summary.overlap_chars == 0
    assert summary.oversized_chunk_count == 0


def test_metadata_frontmatter_and_open_questions_never_chunked():
    text = (
        "---\n"
        "origin: \"synthetic-example\"\n"
        "tags: \"hidden\"\n"
        "---\n\n"
        "Observation:\n"
        "Core body statement preserved intact.\n\n"
        "ارتباط‌ها:\n"
        "[[SecretLink]]\n\n"
        "تگ‌ها:\n"
        "#secret\n\n"
        "منشأ:\n"
        "خارجی: Secret Source\n\n"
        "تاریخ ثبت:\n"
        "2026-12-31\n\n"
        "همچنین مرتبط با:\n"
        "secret concept\n\n"
        "عنوان جایگزین احتمالی:\n"
        "secret alt title\n\n"
        "پرسش‌های باز:\n"
        "secret question?\n"
    )
    chunks = MarkdownChunker().chunk(text)
    assert len(chunks) == 1
    assert "Core body statement preserved intact." in chunks[0].text
    for forbidden in (
        "synthetic-example",
        "SecretLink",
        "#secret",
        "Secret Source",
        "2026-12-31",
        "secret concept",
        "secret alt title",
        "secret question?",
    ):
        assert forbidden not in chunks[0].text


def test_heading_merge_rule_and_no_standalone_heading():
    text = (
        "# Alpha Heading\n\n"
        "Alpha paragraph content.\n\n"
        "# Beta Heading\n\n"
        "Beta paragraph content.\n"
    )
    chunks = MarkdownChunker().chunk(text, max_chunk_chars=1600)
    assert len(chunks) == 2
    assert "Alpha Heading" in chunks[0].text and "Alpha paragraph content." in chunks[0].text
    assert chunks[0].section == "Alpha Heading"
    assert "Beta Heading" in chunks[1].text and "Beta paragraph content." in chunks[1].text
    assert chunks[1].section == "Beta Heading"
    assert verify_chunking_preservation(text, chunks) is True


def test_oversized_section_splits_by_lines_lists_sentences_preserving_section_context():
    list_text = (
        "Observation:\n"
        + "\n".join(
            f"- Item {i}: محیط\u200cهای پرفشار می‌توانند آرامش را کاهش دهند؟ بله."
            for i in range(1, 10)
        )
        + "\n"
    )
    pipe = _pipeline(max_chunk_chars=180)
    res = pipe.ingest_text(list_text, source="chat_input:inp-list", kind="chat_input")
    assert len(res.chunk_records) >= 2
    for ch in res.chunk_records:
        assert ch.char_count <= 180
        assert ch.section == "Observation"
        assert "\u200c" not in ch.text[:0]  # sanity
        # Never split at ZWNJ: every ZWNJ stays bordered by letters on both sides
        for idx, char in enumerate(ch.text):
            if char == "\u200c":
                assert 0 < idx < len(ch.text) - 1
    assert verify_chunking_preservation(res.normalized_text or res.cleaned_text, res.chunk_records)
    # Every continuation chunk keeps section context == "Observation" on extracted units
    assert len(res.knowledge_units) >= 2
    for u in res.knowledge_units:
        assert u.context == "Observation"
        assert u.boundary_basis != "paragraph_fallback"
        assert u.chunk_id in {c.chunk_id for c in res.chunk_records}


def test_wikilinks_and_code_fences_stay_intact_and_oversized_counted():
    long_code = "```python\n" + "\n".join(f"x_{i} = {i} * 2" for i in range(30)) + "\n```"
    text = (
        "Observation:\n"
        "Intro with [[Very Long Important Note Title]] right near the limit.\n\n"
        f"{long_code}\n"
    )
    chunks = MarkdownChunker().chunk(text, max_chunk_chars=120)
    assert any("[[Very Long Important Note Title]]" in c.text for c in chunks)
    assert any(long_code in c.text for c in chunks)
    summary = build_chunking_audit_summary(chunks, max_chunk_chars_limit=120)
    assert summary.oversized_chunk_count >= 1
    assert verify_chunking_preservation(text, chunks) is True


def test_paragraph_chunker_splits_oversized_english_and_persian_sentences():
    text = (
        "First English sentence explaining cognitive load clearly. "
        "Second English sentence detailing retrieval precision! "
        "جمله سوم فارسی درباره حفظ پیوستگی معنایی است؟ "
        "جمله چهارم فارسی بر عدم افت محتوا تأکید می‌کند."
    )
    chunks = ParagraphChunker().chunk(text, max_chunk_chars=110)
    assert len(chunks) >= 2
    assert all(c.char_count <= 110 for c in chunks)
    assert verify_chunking_preservation(text, chunks) is True


def test_no_silent_loss_for_small_trailing_continuation_chunk():
    text = (
        "Observation:\n"
        "First sentence stays inside the initial chunk of this section.\n\n"
        "tiny\n"
    )
    pipe = _pipeline(max_chunk_chars=80)
    res = pipe.ingest_text(text, source="chat_input:inp-tiny", kind="chat_input")
    assert any("tiny" in c.text for c in res.chunk_records)
    assert any("tiny" in u.cleaned_text for u in res.knowledge_units)
    for u in res.knowledge_units:
        assert u.context == "Observation"


def test_chunking_summary_privacy_and_store_compatibility():
    c = MarkdownChunker().chunk("Observation:\nPrivate body text.\n")
    summary = build_chunking_audit_summary(c, max_chunk_chars_limit=1600)
    sanitized = sanitize_chunking_summary({
        **summary.to_dict(),
        "text": "must-be-dropped",
        "section": "must-be-dropped",
    })
    assert "text" not in sanitized
    assert "section" not in sanitized
    assert sanitized["chunk_count"] == 1
    assert sanitized["oversized_chunk_count"] == 0

    active = extract_chunking_identity(1600)
    assert active == {"chunking_version": CHUNKING_VERSION, "chunking_max_chars": 1600}
    assert check_store_chunking_compatibility({}, 1600, 0)["compatible"] is True
    assert check_store_chunking_compatibility({}, 1600, 5)["error_code"] == "chunking_config_unknown"
    assert (
        check_store_chunking_compatibility(
            {"chunking_version": CHUNKING_VERSION, "chunking_max_chars": 800}, 1600, 5
        )["error_code"]
        == "chunking_config_mismatch"
    )
    assert (
        check_store_chunking_compatibility(active, 1600, 5)["compatible"] is True
    )


@pytest.mark.skipif(
    os.environ.get("LAE_RUN_OFFLINE_TOKENIZER_CHECK") != "1",
    reason="Opt-in offline check; set LAE_RUN_OFFLINE_TOKENIZER_CHECK=1 and LAE_BGE_M3_PATH.",
)
def test_offline_bge_m3_tokenizer_budget():
    model_path = os.environ.get("LAE_BGE_M3_PATH", "")
    if not model_path or not Path(model_path).is_dir():
        pytest.skip("Local bge-m3 model path not configured")
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
    for sample in (
        ("Attention shapes reasoning. " * 70)[:1600],
        ("آرامش در شرایط فشار ذهنی اهمیت اساسی دارد. " * 45)[:1600],
    ):
        token_count = len(tokenizer.encode(sample, add_special_tokens=True))
        assert token_count < 8192


def test_project_cleaned_span_to_original_exact_mapping_and_fail_closed():
    orig = (
        "Intro   \r\n\r\n\r\n"
        "Repeat token here.   \r\n"
        "Cafe\u0301  line.\r"
        "Repeat token here.  \r\n"
    )
    cleaned = Cleaner().clean(orig)
    second_idx = cleaned.rindex("Repeat token here.")
    proj = project_cleaned_span_to_original(
        orig, cleaned, second_idx, second_idx + len("Repeat token here.")
    )
    assert proj is not None
    # Must map to the SECOND occurrence in original_text, never first-match .find()
    assert proj[0] > orig.index("Cafe\u0301")
    assert orig[proj[0] : proj[1]] == "Repeat token here."

    cafe_idx = cleaned.index("Caf\u00e9  line.")
    cafe_proj = project_cleaned_span_to_original(
        orig, cleaned, cafe_idx, cafe_idx + len("Caf\u00e9  line.")
    )
    assert cafe_proj is not None
    assert orig[cafe_proj[0] : cafe_proj[1]] == "Cafe\u0301  line."

    # Multi-line span preserves original CRLF, trailing line whitespace, and 3+ newlines
    multi_proj = project_cleaned_span_to_original(orig, cleaned, 0, second_idx)
    assert multi_proj is not None
    assert "   \r\n\r\n\r\n" in orig[multi_proj[0] : multi_proj[1]]
    assert "Cafe\u0301  line.\r" in orig[multi_proj[0] : multi_proj[1]]

    # Divergent cleaned_text (outside the 4 Cleaner rules) fails closed with None
    assert (
        project_cleaned_span_to_original(orig, cleaned.replace("here", "there"), 0, 5)
        is None
    )


@pytest.mark.parametrize(
    "text,expected_id,expected_original,expected_cleaned",
    [
        # Cleanup noise: trailing spaces, 3+ blank lines, NFD decomposed Unicode
        (
            "Observation:\nFirst Cafe\u0301  line   \nand more.   \n\n\n",
            None,
            "First Cafe\u0301  line   \nand more.",
            "First Caf\u00e9  line\nand more.",
        ),
        # Double spaces
        (
            "Observation:\nPeople  often   lose  calmness.\n",
            "ku-c0d99122931a",
            "People  often   lose  calmness.",
            "People  often   lose  calmness.",
        ),
        # CRLF in labeled Markdown (baseline _strip_label_line joins lines with LF)
        (
            "Observation:\r\nLine one   \r\nand two.  \r\n\r\nRelations:\r\n[[Peace]]\r\n",
            None,
            "Line one   \nand two.",
            "Line one\nand two.",
        ),
        # Persian ZWNJ
        (
            "مشاهده:\nافرادی که در محیط\u200cهای پر فشار رشد کرده\u200cاند ممکن است آرامش را از دست بدهند.\n",
            "ku-cb5f7da26112",
            "افرادی که در محیط\u200cهای پر فشار رشد کرده\u200cاند ممکن است آرامش را از دست بدهند.",
            "افرادی که در محیط\u200cهای پر فشار رشد کرده\u200cاند ممکن است آرامش را از دست بدهند.",
        ),
    ],
)
def test_golden_original_text_parity_markdown(
    text, expected_id, expected_original, expected_cleaned
):
    pipe = _pipeline()
    res = pipe.ingest_text(text, source="chat_input:inp-golden", kind="chat_input")
    assert len(res.knowledge_units) == 1
    unit = res.knowledge_units[0]

    # Cross-check directly against baseline chunks=None extraction path
    baseline_units = MarkdownKnowledgeExtractor().extract(
        "chat_input:inp-golden",
        text,
        Cleaner().clean(text),
        Normalizer().normalize(Cleaner().clean(text)),
        parsed=ObsidianParser().parse(Normalizer().normalize(Cleaner().clean(text))),
        parser=ObsidianParser(),
        chunks=None,
    )
    assert len(baseline_units) == 1
    assert unit.id == baseline_units[0].id
    assert unit.original_text == baseline_units[0].original_text
    if expected_id is not None:
        assert unit.id == expected_id
    assert unit.original_text == expected_original
    assert unit.cleaned_text == expected_cleaned


def test_golden_original_text_parity_plain_text_crlf_and_list():
    raw_para = "First محیط\u200cهای line   \r\nand  Cafe\u0301.\r\n\r\n\r\n"
    cleaned_para = Cleaner().clean(raw_para)
    norm_para = Normalizer().normalize(cleaned_para)
    chunks_para = ParagraphChunker().chunk(norm_para)
    ext = PlainTextKnowledgeExtractor()
    got_para = ext.extract("src:plain", raw_para, cleaned_para, norm_para, chunks=chunks_para)
    base_para = ext.extract("src:plain", raw_para, cleaned_para, norm_para, chunks=None)
    assert len(got_para) == len(base_para) == 1
    assert got_para[0].id == base_para[0].id
    assert got_para[0].original_text == base_para[0].original_text
    assert got_para[0].original_text == "First محیط\u200cهای line   \r\nand  Cafe\u0301."

    raw_list = (
        "- First Cafe\u0301  item here.   \r\n"
        "- Second  محیط\u200cهای آرام item.\r\n"
    )
    cleaned_list = Cleaner().clean(raw_list)
    norm_list = Normalizer().normalize(cleaned_list)
    chunks_list = ParagraphChunker().chunk(norm_list)
    got_list = ext.extract("src:list", raw_list, cleaned_list, norm_list, chunks=chunks_list)
    base_list = ext.extract("src:list", raw_list, cleaned_list, norm_list, chunks=None)
    assert [u.id for u in got_list] == [u.id for u in base_list]
    assert [u.original_text for u in got_list] == [u.original_text for u in base_list]
    assert got_list[0].original_text == "First Cafe\u0301  item here."
    assert got_list[1].original_text == "Second  محیط\u200cهای آرام item."


def test_long_multi_chunk_note_preserves_exact_original_text_per_chunk():
    repeated = "repeated  phrase."
    text = (
        "Observation:\r\n"
        f"Chunk alpha Cafe\u0301  with محیط\u200cهای آرام.   \r\n"
        f"{repeated}\r\n\r\n\r\n"
        f"Chunk beta Cafe\u0301  after triple blank.   \r\n"
        f"{repeated}\r\n\r\n\r\n"
        f"Chunk gamma Cafe\u0301  final detail.   \r\n"
        f"{repeated}\r\n"
    )
    pipe = _pipeline(max_chunk_chars=80)
    res = pipe.ingest_text(text, source="chat_input:inp-long-orig", kind="chat_input")
    assert len(res.chunk_records) >= 3
    all_orig = "\n".join(u.original_text for u in res.knowledge_units)
    assert "Chunk alpha Cafe\u0301  with محیط\u200cهای آرام.   \nrepeated  phrase." in all_orig
    assert "Chunk beta Cafe\u0301  after triple blank.   \r\nrepeated  phrase." in all_orig
    assert "Chunk gamma Cafe\u0301  final detail.   \r\nrepeated  phrase." in all_orig
    assert "Caf\u00e9" not in all_orig  # raw NFD preserved, not NFC cleaned_text
    assert all(u.chunk_id in {c.chunk_id for c in res.chunk_records} for u in res.knowledge_units)
    assert all(u.context == "Observation" for u in res.knowledge_units)


_EXCLUDED_LABEL_HEADINGS = [
    ("#", "تعارض"),
    ("##", "Conflict"),
    ("#", "وضعیت"),
    ("##", "Status"),
    ("#", "تگ\u200cها"),
    ("##", "Tags"),
    ("#", "منشأ"),
    ("##", "Origin"),
    ("#", "ارتباط\u200cها"),
    ("##", "Relations"),
    ("#", "پرسش\u200cهای باز"),
    ("##", "Questions"),
    ("#", "تاریخ ثبت"),
    ("##", "Registration date"),
    ("#", "همچنین مرتبط با"),
    ("##", "Also related to"),
    ("#", "عنوان جایگزین احتمالی"),
    ("##", "Alternative title"),
]


@pytest.mark.parametrize("hashes,heading_name", _EXCLUDED_LABEL_HEADINGS)
def test_atx_heading_matching_excluded_label_is_never_dropped_markdown(hashes, heading_name):
    raw_text = (
        f"{hashes} {heading_name}   \r\n\r\n"
        f"Body text under {heading_name} with Cafe\u0301  and محیط\u200cهای آرام.\r\n"
    )
    source = "chat_input:inp-heading-parity"
    pipe = _pipeline()
    res = pipe.ingest_text(raw_text, source=source, kind="chat_input")

    assert res.chunk_records
    assert all(c.section == heading_name for c in res.chunk_records)
    assert all(c.section_kind == "heading" for c in res.chunk_records)

    cleaned = Cleaner().clean(raw_text)
    normalized = Normalizer().normalize(cleaned)
    baseline_units = MarkdownKnowledgeExtractor().extract(
        source,
        raw_text,
        cleaned,
        normalized,
        parsed=ObsidianParser().parse(normalized),
        parser=ObsidianParser(),
        chunks=None,
    )
    assert len(res.knowledge_units) == len(baseline_units) == 2
    assert [u.id for u in res.knowledge_units] == [u.id for u in baseline_units]
    assert [u.original_text for u in res.knowledge_units] == [u.original_text for u in baseline_units]
    assert any(heading_name in u.cleaned_text for u in res.knowledge_units)
    assert any(f"Body text under {heading_name}" in u.cleaned_text for u in res.knowledge_units)


@pytest.mark.parametrize("hashes,heading_name", _EXCLUDED_LABEL_HEADINGS)
def test_atx_heading_matching_excluded_label_is_never_dropped_plain_text(hashes, heading_name):
    raw_text = (
        f"{hashes} {heading_name}   \r\n\r\n"
        f"Body text under {heading_name} with Cafe\u0301  and محیط\u200cهای آرام.\r\n"
    )
    source = "src:plain-heading"
    cleaned = Cleaner().clean(raw_text)
    normalized = Normalizer().normalize(cleaned)
    chunks = ParagraphChunker().chunk(normalized)
    assert chunks
    assert all(c.section == heading_name for c in chunks)
    assert all(c.section_kind == "heading" for c in chunks)

    ext = PlainTextKnowledgeExtractor()
    got_units = ext.extract(source, raw_text, cleaned, normalized, chunks=chunks)
    base_units = ext.extract(source, raw_text, cleaned, normalized, chunks=None)
    assert len(got_units) == len(base_units) == 2
    assert [u.id for u in got_units] == [u.id for u in base_units]
    assert [u.original_text for u in got_units] == [u.original_text for u in base_units]
    assert any(heading_name in u.cleaned_text for u in got_units)
    assert any(f"Body text under {heading_name}" in u.cleaned_text for u in got_units)


@pytest.mark.parametrize("hashes,heading_name", [("#", "تعارض"), ("##", "Tags")])
def test_long_multi_chunk_atx_heading_keeps_continuation_chunks(hashes, heading_name):
    raw_text = (
        f"{hashes} {heading_name}\n\n"
        "First detailed paragraph explaining the tension clearly with concrete notes.\n\n"
        "Second continuation paragraph that must not be dropped across chunks.\n\n"
        "Third final paragraph staying under the same ATX heading section.\n"
    )
    pipe = _pipeline(max_chunk_chars=80)
    res = pipe.ingest_text(raw_text, source="chat_input:inp-long-heading", kind="chat_input")
    assert len(res.chunk_records) >= 3
    assert all(c.section == heading_name for c in res.chunk_records)
    assert all(c.section_kind == "heading" for c in res.chunk_records)
    joined = "\n".join(u.cleaned_text for u in res.knowledge_units)
    assert heading_name in joined
    assert "First detailed paragraph" in joined
    assert "Second continuation paragraph" in joined
    assert "Third final paragraph" in joined


def test_mixed_atx_heading_and_colon_labels_keeps_heading_and_excludes_colon_labels():
    raw_text = (
        "# تعارض\n\n"
        "این متن واقعی زیر هدینگ تعارض است.\n\n"
        "Tags:\n"
        "#hidden-tag\n\n"
        "تعارض:\n"
        "این متن لیبل تعارض با دونقطه باید خارج بماند.\n"
    )
    source = "chat_input:inp-mixed-heading-label"
    pipe = _pipeline()
    res = pipe.ingest_text(raw_text, source=source, kind="chat_input")

    assert [c.section for c in res.chunk_records] == ["تعارض"]
    assert [c.section_kind for c in res.chunk_records] == ["heading"]

    cleaned = Cleaner().clean(raw_text)
    normalized = Normalizer().normalize(cleaned)
    baseline_units = MarkdownKnowledgeExtractor().extract(
        source,
        raw_text,
        cleaned,
        normalized,
        parsed=ObsidianParser().parse(normalized),
        parser=ObsidianParser(),
        chunks=None,
    )
    assert [u.id for u in res.knowledge_units] == [u.id for u in baseline_units]
    assert [u.original_text for u in res.knowledge_units] == [u.original_text for u in baseline_units]
    joined = "\n".join(u.cleaned_text for u in res.knowledge_units)
    assert "این متن واقعی زیر هدینگ تعارض است." in joined
    assert "#hidden-tag" not in joined
    assert "این متن لیبل تعارض با دونقطه باید خارج بماند." not in joined


@pytest.mark.parametrize(
    "label",
    [
        "تعارض",
        "Conflict",
        "وضعیت",
        "Status",
        "Tags",
        "تگ\u200cها",
        "Origin",
        "منشأ",
        "Relations",
        "ارتباط\u200cها",
        "Questions",
        "پرسش\u200cهای باز",
    ],
)
def test_colon_label_exclusion_behavior_remains_unchanged(label):
    raw_text = (
        "مشاهده:\n"
        "این جمله اصلی مشاهده است که باید حفظ شود.\n\n"
        f"{label}:\n"
        f"EXCLUDED_COLON_BODY_{label}\n"
    )
    res = _pipeline().ingest_text(
        raw_text, source="chat_input:inp-colon-excl", kind="chat_input"
    )
    assert [u.context for u in res.knowledge_units] == ["مشاهده"]
    assert all(f"EXCLUDED_COLON_BODY_{label}" not in c.text for c in res.chunk_records)
    assert all(f"EXCLUDED_COLON_BODY_{label}" not in u.cleaned_text for u in res.knowledge_units)


def test_synthetic_chunk_without_section_kind_excludes_colon_label_but_keeps_atx_heading():
    ext = MarkdownKnowledgeExtractor()

    colon_text = "Tags:\n#secret-tag"
    colon_chunk = make_chunk_record(
        text=colon_text,
        start_offset=0,
        end_offset=len(colon_text),
        position=0,
        section="Tags",
        section_kind="",
    )
    assert ext.extract("src:syn-colon", colon_text, colon_text, colon_text, chunks=[colon_chunk]) == []

    heading_text = "# Tags\n\nHeading body content stays."
    heading_chunk = make_chunk_record(
        text=heading_text,
        start_offset=0,
        end_offset=len(heading_text),
        position=0,
        section="Tags",
        section_kind="",
    )
    heading_units = ext.extract(
        "src:syn-heading", heading_text, heading_text, heading_text, chunks=[heading_chunk]
    )
    assert len(heading_units) == 2
    assert any("Tags" in u.cleaned_text for u in heading_units)
    assert any("Heading body content stays." in u.cleaned_text for u in heading_units)


# ---------------------------------------------------------------------------
# Shared metadata section-end rule (parser, chunker, extractors)
# ---------------------------------------------------------------------------

_META_BLOCKS = {
    "en": (
        "Relations:\n[[Existing Note]]\n\n"
        "Tags:\n#awareness #focus\n\n"
        "Origin:\nPersonal\n\n"
        "Registration date:\n2026-12-31\n\n"
        "Also related to:\ncognitive load\n\n"
        "Alternative title:\nAlt Title\n\n"
        "Open questions:\nDoes this hold under stress?"
    ),
    "fa": (
        "ارتباط\u200cها:\n[[یادداشت موجود]]\n\n"
        "تگ\u200cها:\n#آگاهی #تمرکز\n\n"
        "منشأ:\nشخصی\n\n"
        "تاریخ ثبت:\n2026-12-31\n\n"
        "همچنین مرتبط با:\nبار شناختی\n\n"
        "عنوان جایگزین احتمالی:\nعنوان دیگر\n\n"
        "پرسش\u200cهای باز:\nآیا این در فشار هم صادق است؟"
    ),
}
_LABELS = {
    "en": {"obs": "Observation", "exp": "Experience", "tags": "Tags", "rel": "Relations",
           "q": "Open questions", "origin": "Origin", "date": "Registration date",
           "conflict": "Conflict", "heading": "Conflict"},
    "fa": {"obs": "مشاهده", "exp": "تجربه", "tags": "تگ\u200cها", "rel": "ارتباط\u200cها",
           "q": "پرسش\u200cهای باز", "origin": "منشأ", "date": "تاریخ ثبت",
           "conflict": "تعارض", "heading": "تعارض"},
}


def _ingest(text: str, source: str = "chat_input:inp-meta-end"):
    return _pipeline().ingest_text(text, source=source, kind="chat_input")


def _unit_text(res) -> str:
    return "\n".join(u.cleaned_text for u in res.knowledge_units)


def _metadata_json(res) -> str:
    assert res.note_metadata is not None
    data = res.note_metadata.to_dict()
    data.pop("title", None)
    return json.dumps(data, ensure_ascii=False)


def _assert_body_reaches_units_not_metadata(res, marker: str) -> None:
    assert marker in _unit_text(res)
    assert marker not in _metadata_json(res)
    if res.parsed is not None:
        assert marker not in res.parsed.status
        assert all(marker not in c for c in res.parsed.conflicts)


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_case_a_tags_then_atx_heading_body(lang):
    lab = _LABELS[lang]
    res = _ingest(f"{lab['tags']}:\n#x\n\n# {lab['heading']}\nBODY_A body text.")
    _assert_body_reaches_units_not_metadata(res, "BODY_A body text.")
    assert res.note_metadata is not None
    assert res.note_metadata.tags == ("x",)


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_case_b_full_block_then_unlabeled_body(lang):
    res = _ingest(_META_BLOCKS[lang] + "\n\nBODY_B unlabeled body text.")
    _assert_body_reaches_units_not_metadata(res, "BODY_B unlabeled body text.")
    assert res.note_metadata is not None
    assert len(res.note_metadata.open_questions) == 1


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_case_c_full_block_then_heading_body(lang):
    res = _ingest(_META_BLOCKS[lang] + "\n\n# Main Insight\nBODY_C body under heading.")
    _assert_body_reaches_units_not_metadata(res, "BODY_C body under heading.")
    assert "Main Insight" in _unit_text(res)
    assert "Main Insight" not in _metadata_json(res)
    assert res.note_metadata is not None
    assert res.note_metadata.title == "Main Insight"
    assert "BODY_C" not in (res.note_metadata.title or "")


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_metadata_in_middle_keeps_all_body_and_baseline_prefix_ids(lang):
    lab = _LABELS[lang]
    text = (
        f"{lab['obs']}:\nBODY_OBS first observation sentence.\n\n"
        f"{lab['tags']}:\n#t\n\n"
        "BODY_MID free paragraph after tags.\n\n"
        f"{lab['exp']}:\nBODY_EXP experience sentence here.\n"
    )
    res = _ingest(text)
    for marker in ("BODY_OBS", "BODY_MID", "BODY_EXP"):
        _assert_body_reaches_units_not_metadata(res, marker)
    # The unit before the recovered paragraph keeps the id it had when no text was lost.
    no_loss = _ingest(
        f"{lab['obs']}:\nBODY_OBS first observation sentence.\n\n{lab['tags']}:\n#t\n"
    )
    assert res.knowledge_units[0].id == no_loss.knowledge_units[0].id


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_metadata_at_end_then_body(lang):
    lab = _LABELS[lang]
    head = f"{lab['obs']}:\nBODY_OBS observation before metadata.\n\n"
    res = _ingest(head + _META_BLOCKS[lang] + "\n\nBODY_END trailing body text.")
    _assert_body_reaches_units_not_metadata(res, "BODY_OBS")
    _assert_body_reaches_units_not_metadata(res, "BODY_END trailing body text.")
    no_loss = _ingest(head + _META_BLOCKS[lang])
    assert res.knowledge_units[0].id == no_loss.knowledge_units[0].id
    assert len(no_loss.knowledge_units) == 1


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_blank_lines_between_relations_tags_questions_stay_metadata(lang):
    lab = _LABELS[lang]
    text = (
        f"{lab['obs']}:\nKept observation sentence.\n\n"
        f"{lab['rel']}:\n[[A]]\n\n[[B]]\n\n- [[C]]\n\n"
        f"{lab['tags']}:\n#a\n\n#b #c\n\n"
        f"{lab['q']}:\nFirst question?\n\nSecond question؟\n"
    )
    res = _ingest(text)
    assert len(res.knowledge_units) == 1
    assert res.knowledge_units[0].cleaned_text == "Kept observation sentence."
    meta = res.note_metadata
    assert meta is not None
    assert meta.relations == ("A", "B", "C")
    assert meta.tags == ("a", "b", "c")
    assert meta.open_questions == ("First question?", "Second question؟")


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_body_after_open_questions_becomes_body(lang):
    lab = _LABELS[lang]
    text = (
        f"{lab['obs']}:\nKept observation sentence.\n\n"
        f"{lab['q']}:\nFirst question?\n\nSecond question?\nBODY_Q statement after questions.\n\n"
        "BODY_Q2 another paragraph.\n"
    )
    res = _ingest(text)
    _assert_body_reaches_units_not_metadata(res, "BODY_Q statement after questions.")
    _assert_body_reaches_units_not_metadata(res, "BODY_Q2 another paragraph.")
    assert res.note_metadata is not None
    assert res.note_metadata.open_questions == ("First question?", "Second question?")
    assert "question?" not in _unit_text(res)


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_origin_and_date_take_one_value_line(lang):
    lab = _LABELS[lang]
    text = (
        f"{lab['origin']}:\nPersonal\nBODY_O directly under origin value.\n\n"
        f"{lab['date']}: 2026-12-31\nBODY_D directly under inline date.\n"
    )
    res = _ingest(text)
    _assert_body_reaches_units_not_metadata(res, "BODY_O directly under origin value.")
    _assert_body_reaches_units_not_metadata(res, "BODY_D directly under inline date.")
    assert res.note_metadata is not None
    assert res.note_metadata.origin_kind == "Personal"
    assert res.note_metadata.registration_date == "2026-12-31"


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_conflict_continues_only_with_link_lines(lang):
    lab = _LABELS[lang]
    text = (
        f"{lab['obs']}:\nKept observation sentence.\n\n"
        f"{lab['conflict']}:\nConflicting claim text.\n\n[[Other Model]] contradicts it.\n\n"
        "BODY_CF paragraph after conflict.\n"
    )
    res = _ingest(text)
    _assert_body_reaches_units_not_metadata(res, "BODY_CF paragraph after conflict.")
    joined = _unit_text(res)
    assert "Conflicting claim text." not in joined
    assert "contradicts it" not in joined


def test_parser_section_boundaries_and_chunks_share_the_same_rule():
    assert CHUNKING_VERSION == "v3_metadata_value_end"
    text = "Tags:\n#x\n\nBody paragraph after tags.\n"
    parser = ObsidianParser()
    bounds = parser.section_boundaries(text)
    assert [label for label, _, _ in bounds] == ["Tags", ""]
    assert text[bounds[1][1] : bounds[1][2]].strip() == "Body paragraph after tags."
    parsed = parser.parse(text)
    assert parsed.tags == ["x"]
    assert parsed.body == "Body paragraph after tags."
    chunks = MarkdownChunker().chunk(text)
    assert [c.text for c in chunks] == ["Body paragraph after tags."]


@pytest.mark.parametrize(
    "text,expected_ids",
    [
        (
            "Observation:\nPeople often lose calmness.\n\nRelations:\n[[Peace]]\n\n"
            "Tags:\n#peace #calm\n\nOrigin:\nPersonal\n",
            ["ku-7b10aa377479"],
        ),
        (
            "مشاهده:\nافراد آرامش را از دست می‌دهند.\n\nارتباط\u200cها:\n[[آرامش]]\n\n"
            "تگ\u200cها:\n#آرامش\n\nمنشأ:\nشخصی\n",
            ["ku-9789fac120bc"],
        ),
        ("Tags:\n#t\n\nObservation:\nKept observation sentence here.\n", ["ku-c87612a7e5cf"]),
        (
            "Observation:\nFirst part.\n\nTags:\n#t\n\nExperience:\nSecond part is here.\n",
            ["ku-0f36ff395ebb", "ku-c51f39a30e19"],
        ),
        ("Observation:\r\nCalm line.\r\n\r\nRelations:\r\n[[Peace]]\r\n", ["ku-220c23a279fd"]),
        ("Observation:\nKept.\n\nRelations:\n[[A]]\n\n[[B]]\n\n- [[C]]\n", ["ku-d27bc5dd1bd1"]),
        ("Observation:\nKept.\n\nTags:\n#a\n\n#b #c\n", ["ku-d27bc5dd1bd1"]),
        ("Observation:\nKept.\n\nOpen questions:\nQ1?\n\nQ2؟\n", ["ku-d27bc5dd1bd1"]),
    ],
)
def test_notes_without_lost_text_keep_baseline_d1a2b1b_ids(text, expected_ids):
    res = _ingest(text, source="chat_input:inp-parity")
    assert [u.id for u in res.knowledge_units] == expected_ids
