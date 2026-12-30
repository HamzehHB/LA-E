from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import Normalizer


def test_normalizer_preserves_normal_text():
    normalizer = Normalizer()
    text = "Observation:\nPeople often lose the ability to enjoy calmness.\n"
    assert normalizer.normalize(text) == text


def test_normalizer_collapses_multiple_spaces():
    normalizer = Normalizer()
    text = "Word1    Word2\n"
    expected = "Word1 Word2\n"
    assert normalizer.normalize(text) == expected


def test_normalizer_collapses_many_spaces():
    normalizer = Normalizer()
    text = "A        B\n"
    expected = "A B\n"
    assert normalizer.normalize(text) == expected


def test_normalizer_preserves_single_spaces():
    normalizer = Normalizer()
    text = "A B C\n"
    assert normalizer.normalize(text) == text


def test_normalizer_preserves_meaning():
    normalizer = Normalizer()
    text = "Observation:\nPeople often lose the ability to enjoy calmness.\n"
    normalized = normalizer.normalize(text)
    assert "Observation:" in normalized
    assert "People often lose the ability to enjoy calmness." in normalized


def test_normalizer_handles_empty_input():
    normalizer = Normalizer()
    assert normalizer.normalize("") == ""


def test_normalizer_preserves_markdown_structure():
    normalizer = Normalizer()
    text = "# Heading\n\nParagraph with **bold** and *italic*.\n"
    normalized = normalizer.normalize(text)
    assert "# Heading" in normalized
    assert "**bold**" in normalized
    assert "*italic*" in normalized


def test_normalizer_preserves_leading_spaces():
    normalizer = Normalizer()
    text = "  indented line\n"
    assert normalizer.normalize(text) == text


def test_normalizer_preserves_line_structure():
    normalizer = Normalizer()
    text = "Line one.\nLine two.\nLine three.\n"
    assert normalizer.normalize(text) == text


def test_normalizer_preserves_persian_text():
    normalizer = Normalizer()
    text = "مشاهده:\nافرادی که در محیط‌های مملو از دغدغه رشد کرده‌اند.\n"
    normalized = normalizer.normalize(text)
    assert "مشاهده:" in normalized
    assert "افرادی که در محیط‌های مملو از دغدغه رشد کرده‌اند." in normalized


def test_normalizer_preserves_wikilinks_and_hashtags():
    normalizer = Normalizer()
    text = "Relations:\n[[Peace]]\n[[Survival]]\n\nTags:\n#peace\n#calmness\n"
    normalized = normalizer.normalize(text)
    assert "[[Peace]]" in normalized
    assert "[[Survival]]" in normalized
    assert "#peace" in normalized
    assert "#calmness" in normalized


def test_normalizer_rejects_non_string_input():
    import pytest

    normalizer = Normalizer()
    for bad in (None, 123, b"bytes", ["line"]):
        with pytest.raises(TypeError):
            normalizer.normalize(bad)  # type: ignore[arg-type]


def test_normalizer_does_not_perform_nfc_normalization():
    # Decision 1: Cleaning exclusively owns Unicode NFC normalization.
    normalizer = Normalizer()
    decomposed = "e\u0301  cafe\u0301"
    assert normalizer.normalize(decomposed) == "e\u0301 cafe\u0301"
    assert "e\u0301" in normalizer.normalize(decomposed)


def test_normalizer_is_deterministic_idempotent_and_preserves_tabs_zwnj_and_boundaries():
    normalizer = Normalizer()
    text = (
        "  indented   line\t\tkept\n"
        "\n"
        "مشاهده:\n"
        "محیط\u200cهای   مملو   از دغدغه\n"
        "[[Target   Note]]  #calmness\n"
    )
    once = normalizer.normalize(text)
    twice = normalizer.normalize(once)
    assert once == twice
    assert once == (
        "  indented line\t\tkept\n"
        "\n"
        "مشاهده:\n"
        "محیط\u200cهای مملو از دغدغه\n"
        "[[Target Note]] #calmness\n"
    )
    assert "\t\t" in once
    assert "\u200c" in once
    assert once.startswith("  indented")
    assert normalizer.normalize("   \n  ") == "   \n  "


def test_verify_normalization_preservation_positive_cases():
    from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
        verify_normalization_preservation,
    )

    normalizer = Normalizer()
    samples = [
        "",
        "   \n  ",
        "Observation:\nPeople   often   lose calmness.\n",
        "  leading   spaces\twith\ttabs\n\nParagraph   two.\n",
        "محیط\u200cهای   مملو   از آرامش\n[[Peace]]   #calmness\n",
        "e\u0301  decomposed",
    ]
    for sample in samples:
        assert verify_normalization_preservation(sample, normalizer.normalize(sample)) is True


def test_verify_normalization_preservation_rejects_unauthorized_or_reverse_transforms():
    from typing import cast

    from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
        verify_normalization_preservation,
    )

    # Content deletion / unexpected edit
    assert verify_normalization_preservation("Alpha  Beta", "Alpha") is False
    assert verify_normalization_preservation("Alpha  Beta", "Alpha Gamma") is False
    # Leading indentation loss
    assert verify_normalization_preservation("  indented  line", "indented line") is False
    # Line / paragraph boundary changes
    assert verify_normalization_preservation("A\n\nB", "A\nB") is False
    assert verify_normalization_preservation("A\nB", "A\n\nB") is False
    # Persian ZWNJ alteration
    assert verify_normalization_preservation("محیط\u200cها  خوب", "محیطها خوب") is False
    # Tab conversion to space (Decision 4)
    assert verify_normalization_preservation("A\t\tB", "A B") is False
    # Wiki-link / hashtag alteration
    assert verify_normalization_preservation("[[Peace]]  #calm", "Peace #calm") is False
    # Uncollapsed consecutive ASCII spaces
    assert verify_normalization_preservation("A   B", "A   B") is False
    # Directional check: reverse space expansion must be rejected
    assert verify_normalization_preservation("A B", "A  B") is False
    # Non-string fail-closed
    assert verify_normalization_preservation(cast(str, None), "") is False
    assert verify_normalization_preservation("", cast(str, None)) is False
    assert verify_normalization_preservation(cast(str, 123), "123") is False
    assert verify_normalization_preservation("123", cast(str, 123)) is False


def test_normalization_result_is_internal_and_frozen():
    from dataclasses import FrozenInstanceError

    import pytest

    from src.living_authenticity.knowledge.ingestion import cleaning as cleaning_pkg
    from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import CleaningResult
    from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
        NormalizationResult,
    )
    from src.living_authenticity.knowledge.ingestion.readers.base_reader import ReadingResult

    assert "NormalizationResult" not in getattr(cleaning_pkg, "__all__", [])
    rr = ReadingResult(
        raw_text="A  B",
        source="chat_input:inp-1",
        source_type="chat_input",
        reader_id="chat_input_reader",
        reader_class="ChatInputReader",
        char_count=4,
        bom_stripped=False,
        input_id="inp-1",
        input_hash="a" * 64,
    )
    cr = CleaningResult(
        reading=rr,
        cleaned_text="A  B",
        cleaned_char_count=4,
        preservation_verified=True,
    )
    nr = NormalizationResult(
        cleaning=cr,
        normalized_text="A B",
        normalized_char_count=3,
        preservation_verified=True,
    )
    with pytest.raises(FrozenInstanceError):
        nr.normalized_text = "changed"  # type: ignore[misc]
