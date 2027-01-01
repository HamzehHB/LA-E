"""Deterministic structural chunker for Obsidian Markdown notes.

Excludes YAML frontmatter, metadata sections, and open questions so they are
never chunked as content. Preserves words, [[wiki-links]], fenced code blocks,
and Persian ZWNJ (U+200C).
"""
from typing import Any

from src.living_authenticity.knowledge.ingestion.parser.obsidian_parser import (
    ObsidianParser,
)

from .base_chunker import (
    DEFAULT_MAX_CHUNK_CHARS,
    BaseChunker,
    Chunk,
    is_excluded_chunk_label,
    make_chunk_record,
    split_section_into_spans,
)


def _content_section_spans(text: str) -> list[tuple[str, int, int]]:
    parser = ObsidianParser()
    boundaries = parser.section_boundaries(text)
    content: list[tuple[str, int, int]] = []
    for label, start, end in boundaries:
        if label and is_excluded_chunk_label(label):
            continue
        if text[start:end].strip():
            content.append((label, start, end))
    return content


class MarkdownChunker(BaseChunker):
    """Chunker for Obsidian Markdown respecting sections, headings, and size limits."""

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
        content_sections = _content_section_spans(text)
        if not content_sections:
            return []

        records: list[Chunk] = []
        for label, sec_start, sec_end in content_sections:
            # For a labeled Obsidian section, check whether there is actual body text
            # after the label line (avoid emitting bare empty label lines as chunks).
            if label:
                sec_text = text[sec_start:sec_end]
                lines = sec_text.splitlines()
                body_after_label = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
                if not body_after_label and lines and lines[0].strip().rstrip(":") == label:
                    continue
            spans = split_section_into_spans(
                text,
                sec_start,
                sec_end,
                section=label,
                max_chunk_chars=max_chunk_chars,
            )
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
                        section_kind="colon_label" if label else ("heading" if chunk_section else ""),
                    )
                )
        return records

    def split(self, text: str) -> list[str]:
        return [c.text for c in self.chunk(text)]
