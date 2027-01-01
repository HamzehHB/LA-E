"""Deterministic paragraph-and-sentence chunker for plain text notes."""
from typing import Any

from .base_chunker import (
    DEFAULT_MAX_CHUNK_CHARS,
    BaseChunker,
    Chunk,
    make_chunk_record,
    split_section_into_spans,
)


class ParagraphChunker(BaseChunker):
    """Chunker for plain text respecting paragraphs, lines/lists, sentences, and size limits."""

    def chunk(
        self,
        text: str,
        *,
        parsed: Any = None,
        note_metadata: Any = None,
        max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
    ) -> list[Chunk]:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if not text.strip():
            return []
        input_id = str(getattr(note_metadata, "input_id", "") or "")
        input_hash = str(getattr(note_metadata, "input_hash", "") or "")
        spans = split_section_into_spans(
            text,
            0,
            len(text),
            section="",
            max_chunk_chars=max_chunk_chars,
        )
        records: list[Chunk] = []
        for chunk_section, cs, ce in spans:
            chunk_text = text[cs:ce]
            if not chunk_text.strip():
                continue
            records.append(
                make_chunk_record(
                    text=chunk_text,
                    start_offset=cs,
                    end_offset=ce,
                    position=len(records),
                    section=chunk_section,
                    input_id=input_id,
                    input_hash=input_hash,
                    section_kind="heading" if chunk_section else "",
                )
            )
        return records

    def split(self, text: str) -> list[str]:
        return [c.text for c in self.chunk(text)]
