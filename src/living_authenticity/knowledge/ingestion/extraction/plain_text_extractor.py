import re

from .base_extractor import KnowledgeUnitExtractor, make_unit_id
from .knowledge_unit import KnowledgeUnit

_MIN_SENTENCE_WORDS = 3


def _is_independent_sentence(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped[0].isupper():
        return True
    if stripped[0].isdigit():
        return True
    if len(stripped.split()) >= _MIN_SENTENCE_WORDS:
        return True
    return False


class PlainTextKnowledgeExtractor(KnowledgeUnitExtractor):
    """Extractor for plain text without Obsidian labels.

    Splits on blank-line blocks. A block of independent list items becomes
    one unit per item; otherwise a block stays as one unit so related
    sentences remain together.
    """

    def extract(
        self,
        source: str,
        original_text: str,
        cleaned_text: str,
        normalized_text: str,
        parsed=None,
        parser=None,
        metadata: dict | None = None,
        input_provenance: object | None = None,
        chunks=None,
        **kwargs,
    ) -> list[KnowledgeUnit]:
        if not cleaned_text.strip():
            return []

        input_id = getattr(input_provenance, "input_id", "") or (
            metadata.get("input_id", "") if isinstance(metadata, dict) else ""
        )
        input_hash = getattr(input_provenance, "input_hash", "") or (
            metadata.get("input_hash", "") if isinstance(metadata, dict) else ""
        )

        if chunks is not None:
            from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
                Chunk,
                project_cleaned_span_to_original,
                project_normalized_span_to_cleaned,
            )
            norm_source = normalized_text if normalized_text is not None else cleaned_text
            chunk_units: list[KnowledgeUnit] = []
            pos = 0
            for item in chunks:
                if not isinstance(item, Chunk):
                    continue
                norm_body = item.text.strip()
                if not norm_body:
                    continue
                proj = project_normalized_span_to_cleaned(
                    cleaned_text,
                    norm_source,
                    item.start_offset,
                    item.end_offset,
                )
                if proj is not None:
                    c_start, c_end = proj
                    c_block = cleaned_text[c_start:c_end].strip()
                    orig_proj = (
                        project_cleaned_span_to_original(
                            original_text, cleaned_text, c_start, c_end
                        )
                        if original_text
                        else None
                    )
                    o_block = (
                        original_text[orig_proj[0]:orig_proj[1]].strip()
                        if orig_proj is not None
                        else c_block
                    )
                else:
                    c_block = norm_body
                    o_block = c_block
                if not c_block:
                    continue
                c_sub_blocks = [b for b in re.split(r"\n\s*\n", c_block) if b.strip()]
                o_sub_blocks = [b for b in re.split(r"\n\s*\n", o_block) if b.strip()] if o_block else []
                n_sub_blocks = [b for b in re.split(r"\n\s*\n", norm_body) if b.strip()] if norm_body else []
                for sub_blk_idx, raw_c_sub in enumerate(c_sub_blocks):
                    sub_c = raw_c_sub.strip()
                    sub_o = o_sub_blocks[sub_blk_idx].strip() if len(o_sub_blocks) == len(c_sub_blocks) else sub_c
                    sub_n = n_sub_blocks[sub_blk_idx].strip() if len(n_sub_blocks) == len(c_sub_blocks) else sub_c
                    items = [
                        ln.strip().lstrip("-*• \t").strip()
                        for ln in sub_c.splitlines()
                        if ln.strip()
                    ]
                    o_items = [
                        ln.strip().lstrip("-*• \t").strip()
                        for ln in sub_o.splitlines()
                        if ln.strip()
                    ]
                    n_items = [
                        ln.strip().lstrip("-*• \t").strip()
                        for ln in sub_n.splitlines()
                        if ln.strip()
                    ]
                    if len(items) > 1 and all(_is_independent_sentence(it) for it in items):
                        for sub_idx, sub_item in enumerate(items):
                            chunk_units.append(self._make_unit(
                                source,
                                sub_item,
                                pos,
                                "independent_list_items",
                                orig_body=o_items[sub_idx] if len(o_items) == len(items) else sub_item,
                                norm_body=n_items[sub_idx] if len(n_items) == len(items) else sub_item,
                                input_id=input_id,
                                input_hash=input_hash,
                                chunk_id=item.chunk_id,
                                context=item.section,
                            ))
                            pos += 1
                        continue
                    chunk_units.append(self._make_unit(
                        source,
                        sub_c,
                        pos,
                        "labeled_section" if item.section else "paragraph_fallback",
                        orig_body=sub_o,
                        norm_body=sub_n,
                        input_id=input_id,
                        input_hash=input_hash,
                        chunk_id=item.chunk_id,
                        context=item.section,
                    ))
                    pos += 1
            return chunk_units

        blocks = [b for b in re.split(r"\n\s*\n", cleaned_text) if b.strip()]
        orig_blocks = [b for b in re.split(r"\n\s*\n", original_text) if b.strip()] if original_text else []
        norm_blocks = [b for b in re.split(r"\n\s*\n", normalized_text) if b.strip()] if normalized_text else []
        units: list[KnowledgeUnit] = []
        pos = 0

        for index, block in enumerate(blocks):
            c_block = block.strip()
            o_block = orig_blocks[index].strip() if len(orig_blocks) == len(blocks) else c_block
            n_block = norm_blocks[index].strip() if len(norm_blocks) == len(blocks) else c_block
            items = [
                ln.strip().lstrip("-*• \t").strip()
                for ln in c_block.splitlines()
                if ln.strip()
            ]
            if len(items) > 1 and all(_is_independent_sentence(it) for it in items):
                o_items = [ln.strip().lstrip("-*• \t").strip() for ln in o_block.splitlines() if ln.strip()]
                n_items = [ln.strip().lstrip("-*• \t").strip() for ln in n_block.splitlines() if ln.strip()]
                for sub_index, item in enumerate(items):
                    units.append(self._make_unit(
                        source,
                        item,
                        pos,
                        "independent_list_items",
                        orig_body=o_items[sub_index] if len(o_items) == len(items) else item,
                        norm_body=n_items[sub_index] if len(n_items) == len(items) else item,
                        input_id=input_id,
                        input_hash=input_hash,
                    ))
                    pos += 1
                continue

            units.append(self._make_unit(
                source,
                c_block,
                pos,
                "paragraph_fallback",
                orig_body=o_block,
                norm_body=n_block,
                input_id=input_id,
                input_hash=input_hash,
            ))
            pos += 1

        return units

    @staticmethod
    def _make_unit(
        source: str,
        body: str,
        position: int,
        basis: str,
        orig_body: str = "",
        norm_body: str = "",
        input_id: str = "",
        input_hash: str = "",
        chunk_id: str = "",
        context: str = "",
    ) -> KnowledgeUnit:
        return KnowledgeUnit(
            id=make_unit_id(source, position, body),
            source=source,
            original_text=orig_body or body,
            cleaned_text=body,
            normalized_text=norm_body or body,
            meaning=body,
            context=context or "",
            proposed_type="",
            position=position,
            boundary_basis=basis,
            input_id=input_id,
            input_hash=input_hash,
            chunk_id=chunk_id,
        )
