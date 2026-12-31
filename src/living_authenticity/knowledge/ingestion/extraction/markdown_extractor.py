import re

from .base_extractor import KnowledgeUnitExtractor, make_unit_id
from .knowledge_unit import KnowledgeUnit

_METADATA_LABELS = {
    "relation", "relations", "ارتباط", "ارتباطات", "ارتباط ها",
    "tag", "tags", "تگ", "تگ ها", "برچسب", "برچسب ها",
    "origin", "منشأ", "منشا",
    "registration date", "تاریخ ثبت",
    "also related to", "همچنین مرتبط با", "مرتبط با", "مرتبط با مفاهیم",
    "alternative title", "possible alternative title",
    "عنوان جایگزین", "عنوان جایگزین احتمالی",
    "questions", "open questions", "پرسش های باز",
    "سؤال های باز", "سوال های باز", "status", "وضعیت",
    "conflict", "تعارض", "تعارض با مدل فعلی",
}
_MIN_WORDS = 3


def _norm(label: str) -> str:
    cleaned = label.replace("\u200c", " ").replace("\u200b", " ").strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def _independent(text: str) -> bool:
    s = text.strip()
    if not s:
        return False
    return s[0].isupper() or s[0].isdigit() or len(s.split()) >= _MIN_WORDS


def _blocks(text: str) -> list[str]:
    return [b for b in re.split(r"\n\s*\n", text) if b.strip()]


def _list_items(text: str) -> list[str]:
    return [ln.strip().lstrip("-*• \t").strip() for ln in text.splitlines() if ln.strip()]


def _orig_span(span_list, idx, length):
    """Return the (start, end) for span_list[idx], clamped to length."""
    if not span_list or idx >= len(span_list):
        return 0, length
    _, start, end = span_list[idx]
    return start, end


def _strip_label_line(body: str, label: str) -> str:
    """Remove the leading label line (e.g. "Observation:") from a section body.

    ``section_boundaries`` spans include the label line, but the label is
    already captured in the unit's ``context``. It must not be treated as
    content or as a list item.
    """
    if not label or not body:
        return body
    lines = body.splitlines()
    if lines and _norm(lines[0].strip().rstrip(":")) == _norm(label.rstrip(":")):
        return "\n".join(lines[1:]).strip()
    return body



class MarkdownKnowledgeExtractor(KnowledgeUnitExtractor):
    """Semantic extractor for labeled Markdown/Obsidian text.

    Sections are structural evidence, not 1:1 units. Within a section,
    dependent sentences stay together; only clearly independent ideas split.
    """

    def extract(
        self,
        source,
        original_text,
        cleaned_text,
        normalized_text,
        parsed=None,
        parser=None,
        metadata=None,
        input_provenance=None,
        **kwargs,
    ):
        if not cleaned_text.strip():
            return []
        input_id = getattr(input_provenance, "input_id", "") or (
            metadata.get("input_id", "") if isinstance(metadata, dict) else ""
        )
        input_hash = getattr(input_provenance, "input_hash", "") or (
            metadata.get("input_hash", "") if isinstance(metadata, dict) else ""
        )
        if parsed is not None and parser is not None:
            units = self._from_parsed(
                source, original_text, cleaned_text, normalized_text, parser,
                input_id=input_id, input_hash=input_hash,
            )
            if units is not None:
                return units
        return self._from_blocks(
            source, original_text, cleaned_text, normalized_text,
            input_id=input_id, input_hash=input_hash,
        )

    def _from_parsed(self, source, original_text, cleaned_text, normalized_text, parser,
                     input_id="", input_hash=""):
        if not hasattr(parser, "section_boundaries"):
            return None
        cb = parser.section_boundaries(cleaned_text)
        if not any(l for l, _, _ in cb):
            return None
        ob = parser.section_boundaries(original_text) if original_text else []
        nb = parser.section_boundaries(normalized_text) if normalized_text else []
        units, pos = [], 0
        for i, (label, cs, ce) in enumerate(cb):
            key = _norm(label) if label else ""
            if key in _METADATA_LABELS:
                continue
            body = cleaned_text[cs:ce].strip()
            if not body:
                continue
            oe = _orig_span(ob, i, len(original_text)) if len(ob) == len(cb) else (0, len(original_text))
            orig = original_text[oe[0]:oe[1]].strip() if original_text else ""
            ne = _orig_span(nb, i, len(normalized_text)) if len(nb) == len(cb) else None
            norm_sec = normalized_text[ne[0]:ne[1]].strip() if (normalized_text and ne is not None) else body
            for u in self._split(
                source, orig, norm_sec, body, label, pos,
                input_id=input_id, input_hash=input_hash,
            ):
                units.append(u)
                pos += 1
        return units

    def _split(self, source, orig, norm_sec, body, label, pos,
               input_id="", input_hash=""):
        body = _strip_label_line(body, label)
        orig_body = _strip_label_line(orig, label) if orig else body
        norm_body = _strip_label_line(norm_sec, label) if norm_sec else body
        blks = _blocks(body)
        if len(blks) > 1:
            orig_blks = _blocks(orig_body)
            norm_blks = _blocks(norm_body)
            return [
                self._unit(
                    source,
                    orig_blks[k].strip() if len(orig_blks) == len(blks) else blks[k].strip(),
                    norm_blks[k].strip() if len(norm_blks) == len(blks) else blks[k].strip(),
                    b.strip(),
                    label,
                    pos + k,
                    "section_sub_idea",
                    input_id=input_id,
                    input_hash=input_hash,
                )
                for k, b in enumerate(blks)
            ]
        items = _list_items(body)
        if len(items) > 1 and all(_independent(it) for it in items):
            orig_items = _list_items(orig_body)
            norm_items = _list_items(norm_body)
            return [
                self._unit(
                    source,
                    orig_items[k] if len(orig_items) == len(items) else it,
                    norm_items[k] if len(norm_items) == len(items) else it,
                    it,
                    label,
                    pos + k,
                    "independent_list_items",
                    input_id=input_id,
                    input_hash=input_hash,
                )
                for k, it in enumerate(items)
            ]
        return [self._unit(
            source, orig_body, norm_body, body, label, pos, "labeled_section",
            input_id=input_id, input_hash=input_hash,
        )]

    def _from_blocks(self, source, original_text, cleaned_text, normalized_text,
                     input_id="", input_hash=""):
        units = []
        c_blocks = _blocks(cleaned_text)
        o_blocks = _blocks(original_text) if original_text else []
        n_blocks = _blocks(normalized_text) if normalized_text else []
        pos = 0
        for i, block in enumerate(c_blocks):
            c_block = block.strip()
            o_block = o_blocks[i].strip() if len(o_blocks) == len(c_blocks) else c_block
            n_block = n_blocks[i].strip() if len(n_blocks) == len(c_blocks) else c_block
            items = _list_items(c_block)
            if len(items) > 1 and all(_independent(it) for it in items):
                o_items = _list_items(o_block)
                n_items = _list_items(n_block)
                for k, it in enumerate(items):
                    units.append(self._unit(
                        source,
                        o_items[k] if len(o_items) == len(items) else it,
                        n_items[k] if len(n_items) == len(items) else it,
                        it,
                        "",
                        pos,
                        "independent_list_items",
                        input_id=input_id,
                        input_hash=input_hash,
                    ))
                    pos += 1
                continue
            units.append(self._unit(
                source, o_block, n_block, c_block, "", pos, "paragraph_fallback",
                input_id=input_id, input_hash=input_hash,
            ))
            pos += 1
        return units

    @staticmethod
    def _unit(source, orig, norm, body, label, pos, basis,
              input_id="", input_hash=""):
        return KnowledgeUnit(
            id=make_unit_id(source, pos, body), source=source,
            original_text=orig if orig else body, cleaned_text=body,
            normalized_text=norm if norm else body, meaning=body, context=label or "",
            proposed_type="", position=pos, boundary_basis=basis,
            input_id=input_id, input_hash=input_hash)
