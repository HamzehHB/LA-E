from src.living_authenticity.knowledge.ingestion.chunking.paragraph_chunker import (
    ParagraphChunker,
)


PERSIAN_NOTE = """
مشاهده مطرح‌شده:
افرادی که در محیط‌های مملو از دغدغه، فشار یا مشکلات مزمن رشد کرده‌اند ممکن است توانایی تجربه آرامش در امور ساده زندگی را از دست بدهند.

نمونه‌های مطرح‌شده:
- تجربه آرامش با احساس اتلاف وقت اشتباه گرفته می‌شود.
- فرد حتی در نبود فشار یا وظیفه بیرونی برای خود تنش ایجاد می‌کند.
- نبود دغدغه ممکن است به جای آرامش، احساس بی‌قراری ایجاد کند.
"""


def test_paragraph_chunker_packs_short_single_section_and_splits_when_limited():
    chunker = ParagraphChunker()
    short_chunks = chunker.chunk(PERSIAN_NOTE, max_chunk_chars=1600)
    assert len(short_chunks) == 1
    assert "مشاهده مطرح‌شده" in short_chunks[0].text
    assert "نمونه‌های مطرح‌شده" in short_chunks[0].text

    limited_chunks = chunker.chunk(PERSIAN_NOTE, max_chunk_chars=220)
    assert len(limited_chunks) >= 2
    assert all(c.char_count <= 220 for c in limited_chunks)
