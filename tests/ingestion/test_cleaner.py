from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import Cleaner


def test_cleaner_preserves_normal_text():
    cleaner = Cleaner()
    text = "Observation:\nPeople often lose the ability to enjoy calmness.\n"
    assert cleaner.clean(text) == text


def test_cleaner_normalizes_unicode_nfc():
    cleaner = Cleaner()
    # é as e + combining acute accent (NFD) -> precomposed é (NFC)
    nfd = "People o\u0301ften lose the ability."
    expected = "People \u00f3ften lose the ability."
    assert cleaner.clean(nfd) == expected


def test_cleaner_normalizes_crlf_line_endings():
    cleaner = Cleaner()
    text = "Line one.\r\nLine two.\r\n"
    expected = "Line one.\nLine two.\n"
    assert cleaner.clean(text) == expected


def test_cleaner_normalizes_cr_line_endings():
    cleaner = Cleaner()
    text = "Line one.\rLine two.\r"
    expected = "Line one.\nLine two.\n"
    assert cleaner.clean(text) == expected


def test_cleaner_removes_trailing_whitespace():
    cleaner = Cleaner()
    text = "Line one.   \nLine two.\n"
    expected = "Line one.\nLine two.\n"
    assert cleaner.clean(text) == expected


def test_cleaner_collapses_excessive_blank_lines():
    cleaner = Cleaner()
    text = "Paragraph one.\n\n\n\nParagraph two.\n"
    expected = "Paragraph one.\n\nParagraph two.\n"
    assert cleaner.clean(text) == expected


def test_cleaner_preserves_meaning():
    cleaner = Cleaner()
    text = "Observation:\nPeople often lose the ability to enjoy calmness.\n\nRelations:\n[[Peace]]\n"
    cleaned = cleaner.clean(text)
    assert "Observation:" in cleaned
    assert "People often lose the ability to enjoy calmness." in cleaned
    assert "[[Peace]]" in cleaned


def test_cleaner_handles_empty_input():
    cleaner = Cleaner()
    assert cleaner.clean("") == ""


def test_cleaner_handles_whitespace_only_input():
    cleaner = Cleaner()
    assert cleaner.clean("   \n\n   \n") == "\n\n"


def test_cleaner_preserves_markdown_structure():
    cleaner = Cleaner()
    text = "# Heading\n\nParagraph with **bold** and *italic*.\n\n- List item 1\n- List item 2\n"
    cleaned = cleaner.clean(text)
    assert "# Heading" in cleaned
    assert "**bold**" in cleaned
    assert "*italic*" in cleaned
    assert "- List item 1" in cleaned


def test_cleaner_preserves_wikilinks_and_hashtags():
    cleaner = Cleaner()
    text = "Observation:\nPeople often lose the ability.\n\nRelations:\n[[Peace]]\n[[Survival]]\n\nTags:\n#peace\n#calmness\n"
    cleaned = cleaner.clean(text)
    assert "[[Peace]]" in cleaned
    assert "[[Survival]]" in cleaned
    assert "#peace" in cleaned
    assert "#calmness" in cleaned


def test_cleaner_preserves_special_characters():
    cleaner = Cleaner()
    text = "Observation:\nPeople often lose the ability to enjoy calmness & peace.\n"
    cleaned = cleaner.clean(text)
    assert "&" in cleaned
    assert "calmness & peace" in cleaned


def test_cleaner_preserves_persian_zwnj_and_content_without_loss():
    cleaner = Cleaner()
    persian = "مشاهده مطرح\u200cشده:\nافراد می\u200cتوانند آگاهی\u200cشان را با [[اصالت]] و #پژوهش گسترش دهند.\n"
    cleaned = cleaner.clean(persian)
    assert "\u200c" in cleaned
    assert "[[اصالت]]" in cleaned
    assert "#پژوهش" in cleaned
    assert cleaned == persian


def test_cleaner_rejects_non_string_input():
    import pytest

    cleaner = Cleaner()
    for bad in (None, 123, b"bytes", ["line"]):
        with pytest.raises(TypeError, match="text must be a string"):
            cleaner.clean(bad)  # type: ignore[arg-type]


def test_verify_cleaning_preservation_accepts_valid_deterministic_cleaning():
    from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
        verify_cleaning_preservation,
    )

    cleaner = Cleaner()
    samples = [
        "",
        "   \r\n\n\n   ",
        "People o\u0301ften lose the ability.   \r\n\r\n\r\n\r\nRelations:\r\n[[Peace]]\r\n",
        "مشاهده مطرح\u200cشده:\r\nافراد می\u200cتوانند [[اصالت]] و #پژوهش را حفظ کنند.   \n\n\n\nمفهوم:\nتفکیک دو مفهوم مستقل.\n",
        "  indented line one  \n  indented line two\n",
    ]
    for raw in samples:
        assert verify_cleaning_preservation(raw, cleaner.clean(raw)) is True


def test_verify_cleaning_preservation_detects_content_or_boundary_loss():
    from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
        verify_cleaning_preservation,
    )

    base = "Observation:\nFirst concept about peace.\n\nConcept:\nSecond concept about survival.\n"
    # Deleted substantive word
    assert verify_cleaning_preservation(base, base.replace("peace", "")) is False
    # Merged independent concept blocks (\n\n -> \n)
    assert verify_cleaning_preservation(base, base.replace("\n\n", "\n")) is False
    # Fragmented single concept block (\n -> \n\n)
    assert verify_cleaning_preservation("Observation:\nLine one\nLine two\n", "Observation:\nLine one\n\nLine two\n") is False
    # Lost leading indentation
    assert verify_cleaning_preservation("  indented\n", "indented\n") is False
    # Altered Persian ZWNJ
    assert verify_cleaning_preservation("می\u200cتواند", "میتواند") is False
    # Altered wiki-link / hashtag
    assert verify_cleaning_preservation("[[Peace]] #calm", "[[Peac]] #calm") is False
    assert verify_cleaning_preservation("[[Peace]] #calm", "[[Peace]] calm") is False
    # Non-string inputs fail closed
    assert verify_cleaning_preservation(base, None) is False  # type: ignore[arg-type]
    assert verify_cleaning_preservation(None, base) is False  # type: ignore[arg-type]


def test_verify_cleaning_preservation_blank_line_boundaries():
    from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
        verify_cleaning_preservation,
    )

    # Valid collapse of 3+ consecutive newlines/blank lines to 2
    assert verify_cleaning_preservation("Para 1\n\n\n\nPara 2\n", "Para 1\n\nPara 2\n") is True
    assert verify_cleaning_preservation("\n\n\nObs", "\n\nObs") is True
    assert verify_cleaning_preservation("Obs\n\n\n", "Obs\n\n") is True
    assert verify_cleaning_preservation("Obs\n\n\n\n", "Obs\n\n") is True

    # Preservation of 1 and 2 leading blank lines
    assert verify_cleaning_preservation("\nObs", "\nObs") is True
    assert verify_cleaning_preservation("\n\nObs", "\n\nObs") is True

    # Preservation of 1 and 2 trailing newlines/blank lines
    assert verify_cleaning_preservation("Obs\n", "Obs\n") is True
    assert verify_cleaning_preservation("Obs\n\n", "Obs\n\n") is True

    # Rejection of removal of leading blank lines
    assert verify_cleaning_preservation("\nObs", "Obs") is False
    assert verify_cleaning_preservation("\n\nObs", "Obs") is False

    # Rejection of removal of trailing blank lines
    assert verify_cleaning_preservation("Obs\n", "Obs") is False
    assert verify_cleaning_preservation("Obs\n\n", "Obs") is False

    # Rejection of changing 1 blank line into 2 (leading, trailing, and interior)
    assert verify_cleaning_preservation("\nObs", "\n\nObs") is False
    assert verify_cleaning_preservation("Obs\n", "Obs\n\n") is False
    assert verify_cleaning_preservation("A\nB", "A\n\nB") is False

    # Rejection of changing 2 blank lines into 1 (leading, trailing, and interior)
    assert verify_cleaning_preservation("\n\nObs", "\nObs") is False
    assert verify_cleaning_preservation("Obs\n\n", "Obs\n") is False
    assert verify_cleaning_preservation("A\n\nB", "A\nB") is False

    # Continued acceptance of NFC, CRLF/CR->LF, and trailing whitespace around blank lines
    assert verify_cleaning_preservation(
        "  e\u0301   \r\n   \r\n   \r\n\r\nLine\t  \r\n",
        "  \u00e9\n\nLine\n",
    ) is True
    assert verify_cleaning_preservation("A\r\n\r\nB\r", "A\n\nB\n") is True


def test_verify_cleaning_preservation_rejects_reverse_or_bypassed_transformations():
    from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
        verify_cleaning_preservation,
    )

    # Reject outputs that reverse authorized transformations
    assert verify_cleaning_preservation("A\n\nB", "A\n\n\nB") is False
    assert verify_cleaning_preservation("A\nB", "A\nB   ") is False
    assert verify_cleaning_preservation("\u00e9", "e\u0301") is False
    assert verify_cleaning_preservation("A\nB", "A\r\nB") is False

    # Reject uncleaned pass-through outputs that bypass authorized transformations
    assert verify_cleaning_preservation("A\r\nB", "A\r\nB") is False
    assert verify_cleaning_preservation("A   \n", "A   \n") is False
    assert verify_cleaning_preservation("e\u0301", "e\u0301") is False
    assert verify_cleaning_preservation("A\n\n\nB", "A\n\n\nB") is False
