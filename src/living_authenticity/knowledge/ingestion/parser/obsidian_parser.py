import re
from typing import Any

import yaml

from .base_parser import BaseParser
from .note_types import NoteType
from .parsed_note import ParsedNote


WIKILINK_PATTERN = re.compile(r"\[\[([^\[\]|#]+)(?:#[^\[\]|]+)?(?:\|[^\[\]]+)?\]\]")
HASHTAG_PATTERN = re.compile(r"(?:^|(?<=[\s(\[{]))#([\wآ-ی-]+)", re.UNICODE)
HEADING_PATTERN = re.compile(
    r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$",
    re.MULTILINE,
)
FENCE_PATTERN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
LABEL_LINE_PATTERN = re.compile(
    r"^(?P<label>[^\n:]{1,80}):(?:[ \t]*(?P<rest>.*))?$",
    re.MULTILINE,
)


def _mask_fenced_code_blocks(text: str) -> str:
    """Return ``text`` with fenced code block lines replaced by spaces.

    Preserves exact line lengths and line endings so character indices remain
    1:1 aligned with the original ``text`` for offset-sensitive structure
    scanning (sections, headings, wiki-links, and hashtags).
    """
    masked: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        if line.endswith("\r\n"):
            content, eol = line[:-2], "\r\n"
        elif line.endswith(("\n", "\r")):
            content, eol = line[:-1], line[-1]
        else:
            content, eol = line, ""

        match = FENCE_PATTERN.match(content)
        if not fence_char:
            if match:
                marker = match.group(1)
                if marker[0] == "`" and "`" in content[match.end() :]:
                    masked.append(line)
                    continue
                fence_char = marker[0]
                fence_len = len(marker)
                masked.append(" " * len(content) + eol)
                continue
            masked.append(line)
        else:
            if match:
                marker = match.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    trailing = content[match.end() :].strip()
                    if not trailing:
                        fence_char = ""
                        fence_len = 0
            masked.append(" " * len(content) + eol)
    return "".join(masked)


def _has_malformed_wikilink(non_code_text: str) -> bool:
    """Detect unclosed ``[[`` or empty/missing-target wiki-links without mutating text."""
    for line in non_code_text.splitlines():
        pos = 0
        while True:
            start = line.find("[[", pos)
            if start == -1:
                break
            close = line.find("]]", start + 2)
            nested = line.find("[[", start + 2)
            if close == -1 or (nested != -1 and nested < close):
                return True
            raw_inner = line[start + 2 : close]
            target = raw_inner.split("|", 1)[0].split("#", 1)[0].strip()
            if not target:
                return True
            pos = close + 2
    return False


def _normalize_label(label: str) -> str:
    cleaned = label.replace("\u200c", " ").replace("\u200b", " ").strip().lower()
    return re.sub(r"\s+", " ", cleaned)


_TYPE_BY_LABEL = {
    "observation": NoteType.OBSERVATION,
    "مشاهده": NoteType.OBSERVATION,
    "مشاهده مطرح شده": NoteType.OBSERVATION,
    "concept": NoteType.CONCEPT,
    "مفاهیم": NoteType.CONCEPT,
    "experience": NoteType.EXPERIENCE,
    "تجربه": NoteType.EXPERIENCE,
    "research": NoteType.RESEARCH,
    "پژوهش": NoteType.RESEARCH,
    "method": NoteType.METHOD,
    "روش": NoteType.METHOD,
    "source": NoteType.SOURCE,
    "منبع": NoteType.SOURCE,
    "core": NoteType.CORE,
    "meta": NoteType.META,
    "archive": NoteType.ARCHIVE,
}

_BODY_LABELS = {
    "observation",
    "مشاهده",
    "مشاهده مطرح شده",
    "body",
}

_RELATION_LABELS = {
    "relation",
    "relations",
    "ارتباط",
    "ارتباطات",
    "ارتباط ها",
}

_TAG_LABELS = {
    "tag",
    "tags",
    "تگ",
    "تگ ها",
    "برچسب",
    "برچسب ها",
}

_ORIGIN_LABELS = {
    "origin",
    "منشأ",
    "منشا",
}

_REGISTRATION_DATE_LABELS = {
    "registration date",
    "تاریخ ثبت",
}

_RELATED_CONCEPT_LABELS = {
    "also related to",
    "همچنین مرتبط با",
    "مرتبط با",
    "مرتبط با مفاهیم",
}

_ALTERNATIVE_TITLE_LABELS = {
    "alternative title",
    "possible alternative title",
    "عنوان جایگزین",
    "عنوان جایگزین احتمالی",
}

_QUESTION_LABELS = {
    "questions",
    "open questions",
    "پرسش های باز",
    "سؤال های باز",
    "سوال های باز",
}

_STATUS_LABELS = {
    "status",
    "وضعیت",
}

_CONFLICT_LABELS = {
    "conflict",
    "تعارض",
    "تعارض با مدل فعلی",
}

_ADDITIONAL_LABELS = {
    "examples",
    "نمونه های مطرح شده",
}

_KNOWN_LABELS = (
    frozenset(_TYPE_BY_LABEL)
    | _BODY_LABELS
    | _RELATION_LABELS
    | _TAG_LABELS
    | _ORIGIN_LABELS
    | _REGISTRATION_DATE_LABELS
    | _RELATED_CONCEPT_LABELS
    | _ALTERNATIVE_TITLE_LABELS
    | _QUESTION_LABELS
    | _STATUS_LABELS
    | _CONFLICT_LABELS
    | _ADDITIONAL_LABELS
)

# Metadata sections whose extent is bounded by the shared value-end rule
# (see ``_metadata_value_end``). Content labels keep running to the next label.
_METADATA_SECTION_LABELS = (
    _RELATION_LABELS
    | _TAG_LABELS
    | _ORIGIN_LABELS
    | _REGISTRATION_DATE_LABELS
    | _RELATED_CONCEPT_LABELS
    | _ALTERNATIVE_TITLE_LABELS
    | _QUESTION_LABELS
    | _STATUS_LABELS
    | _CONFLICT_LABELS
)
_SINGLE_VALUE_LINE_LABELS = _ORIGIN_LABELS | _REGISTRATION_DATE_LABELS

_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*•+]|\d+[.)])[ \t]+\S")
_LINK_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*•+]|\d+[.)])[ \t]+)?(?:\[\[[^\[\]\n]+\]\][ \t,;،]*)+$"
)
_TAG_LINE_RE = re.compile(r"^[ \t]*#[^\s#]+(?:[ \t]+#[^\s#]+)*[ \t]*$")


def _matches_metadata_value_shape(key: str, line: str) -> bool:
    """Return True if ``line`` (after a blank line) still belongs to metadata ``key``."""
    stripped = line.strip()
    if key in _RELATION_LABELS:
        return bool(_LINK_LINE_RE.match(stripped) or _LIST_ITEM_RE.match(stripped))
    if key in _TAG_LABELS:
        return bool(_TAG_LINE_RE.match(stripped))
    if key in _QUESTION_LABELS:
        return stripped.endswith(("?", "؟"))
    if key in _CONFLICT_LABELS:
        return stripped.startswith("[[")
    return False


def _metadata_value_end(
    text: str,
    masked: str,
    match: re.Match[str],
    section_end: int,
) -> int:
    """Shared rule: return the offset where a metadata section's values end.

    1. The first contiguous block after the label belongs to the section.
    2. An ATX heading (or a fenced code block) always ends it; a new label
       already ends it via ``section_end``.
    3. After a blank line, each following line continues the section only if
       it matches that label's value shape (``_matches_metadata_value_shape``).
    4. Origin and registration date take exactly one value line.

    Content (non-metadata) labels return ``section_end`` unchanged.
    """
    key = _normalize_label(match.group("label"))
    if key not in _METADATA_SECTION_LABELS:
        return section_end
    single = key in _SINGLE_VALUE_LINE_LABELS
    has_inline = bool((match.group("rest") or "").strip())

    pos = match.end()
    if pos < section_end and text[pos] == "\n":
        pos += 1
    if single and has_inline:
        return min(pos, section_end)

    seen_value = has_inline
    after_blank = False
    shape_mode = False
    while pos < section_end:
        nl = text.find("\n", pos, section_end)
        line_end = section_end if nl == -1 else nl
        next_start = section_end if nl == -1 else nl + 1
        orig_line = text[pos:line_end]
        masked_line = masked[pos:line_end]
        if not orig_line.strip():
            if seen_value:
                after_blank = True
            pos = next_start
            continue
        if not masked_line.strip() or HEADING_PATTERN.match(masked_line):
            return pos
        if not seen_value:
            seen_value = True
            if single:
                return next_start
        elif after_blank or shape_mode:
            if not _matches_metadata_value_shape(key, masked_line):
                return pos
            shape_mode = True
            after_blank = False
        pos = next_start
    return section_end


def _section_layout(text: str) -> list[tuple[str, int, int, re.Match[str] | None]]:
    """Single source of section extents for ``parse`` and ``section_boundaries``.

    Returns ``(label, start, end, match)``; unlabeled spans have ``label == ""``
    and ``match is None``. Text after a metadata section's values becomes an
    unlabeled span so it is never lost or absorbed into metadata.
    """
    matches = _iter_label_matches(text)
    if not matches:
        return [("", 0, len(text), None)]
    masked = _mask_fenced_code_blocks(text)
    layout: list[tuple[str, int, int, re.Match[str] | None]] = []
    first = matches[0]
    if first.start() > 0 and text[: first.start()].strip():
        layout.append(("", 0, first.start(), None))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        label = match.group("label").strip()
        value_end = _metadata_value_end(text, masked, match, end)
        if value_end < end and text[value_end:end].strip():
            layout.append((label, match.start(), value_end, match))
            layout.append(("", value_end, end, None))
        else:
            layout.append((label, match.start(), end, match))
    return layout


def _iter_label_matches(text: str) -> list[re.Match[str]]:
    """Return matches for recognized canonical Obsidian section headers only.

    Masks fenced code blocks (preserving exact character offsets into ``text``),
    ignores URL lines (``rest`` starting with ``//``), and ignores ordinary
    colon-containing prose lines (e.g. ``Note: ...`` or ``Time: 10:30``) so
    content is never misclassified or silently dropped.
    """
    masked = _mask_fenced_code_blocks(text)
    matches: list[re.Match[str]] = []
    for match in LABEL_LINE_PATTERN.finditer(masked):
        rest = (match.group("rest") or "").lstrip()
        if rest.startswith("//"):
            continue
        if _normalize_label(match.group("label")) not in _KNOWN_LABELS:
            continue
        matches.append(match)
    return matches


def _non_empty_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


class ObsidianParser(BaseParser):
    """
    Minimal labeled-section parser for fixture notes.

    Does not write files or invent knowledge identifiers.
    """

    def parse(self, text: str) -> ParsedNote:
        if not isinstance(text, str):
            raise TypeError("text must be a string")

        frontmatter, body_offset, issues = self._extract_leading_frontmatter(text)
        body_source = text[body_offset:]
        non_code_body = _mask_fenced_code_blocks(body_source)
        headings = self._extract_headings(non_code_body)
        if _has_malformed_wikilink(non_code_body):
            issues.append("malformed_wikilink")

        sections = self._split_sections(body_source)

        body_parts: list[str] = []
        additional_parts: list[str] = []
        relations: list[str] = []
        tags: list[str] = []
        related_concepts: list[str] = []
        open_questions: list[str] = []
        conflicts: list[str] = []
        origin = ""
        status = ""
        note_type = ""
        alternative_title = ""
        registration_date = ""

        unlabeled_parts: list[str] = []

        for label, content in sections:
            if label == "":
                if content.strip():
                    unlabeled_parts.append(content.strip())
                continue

            key = _normalize_label(label)
            mapped_type = _TYPE_BY_LABEL.get(key)
            if mapped_type is not None and not note_type:
                note_type = mapped_type.value

            if key in _BODY_LABELS:
                body_parts.append(content.strip())
            elif key in _RELATION_LABELS:
                relations.extend(self._extract_wikilinks(content))
            elif key in _TAG_LABELS:
                tags.extend(self._extract_tags(content))
            elif key in _ORIGIN_LABELS:
                origin = content.strip()
            elif key in _REGISTRATION_DATE_LABELS:
                date_lines = _non_empty_lines(content)
                if date_lines and not registration_date:
                    registration_date = date_lines[0]
            elif key in _RELATED_CONCEPT_LABELS:
                masked_content = _mask_fenced_code_blocks(content)
                # [[...]] is always a note link (relation), never a plain-text concept.
                found_links = self._extract_wikilinks(content)
                if found_links:
                    relations.extend(found_links)
                plain_content = WIKILINK_PATTERN.sub("", masked_content)
                for line in plain_content.splitlines():
                    item = line.strip().lstrip("-*• \t").strip()
                    if item:
                        related_concepts.append(item)
            elif key in _ALTERNATIVE_TITLE_LABELS:
                alt_lines = _non_empty_lines(content)
                if alt_lines and not alternative_title:
                    alternative_title = alt_lines[0]
            elif key in _QUESTION_LABELS:
                for line in _non_empty_lines(content):
                    q_item = line.lstrip("-*• \t").strip()
                    if q_item:
                        open_questions.append(q_item)
            elif key in _STATUS_LABELS:
                status = content.strip()
            elif key in _CONFLICT_LABELS:
                conflicts.extend(_non_empty_lines(content))
            elif key in _ADDITIONAL_LABELS:
                additional_parts.append(content.strip())
            elif mapped_type is not None:
                body_parts.append(content.strip())

        if not relations:
            relations = self._extract_wikilinks(non_code_body)

        if not tags:
            tags = self._extract_tags(non_code_body)

        body = "\n\n".join(part for part in body_parts if part)
        if not body and unlabeled_parts:
            body = "\n\n".join(unlabeled_parts)

        additional_notes = "\n\n".join(part for part in additional_parts if part)
        title = self._title_from_body(body)

        return ParsedNote(
            note_type=note_type,
            title=title,
            body=body,
            relations=self._unique(relations),
            tags=self._unique(tags),
            additional_notes=additional_notes,
            open_questions=open_questions,
            origin=origin,
            status=status,
            conflicts=conflicts,
            frontmatter=frontmatter,
            headings=headings,
            structural_issues=self._unique(issues),
            related_concepts=self._unique(related_concepts),
            alternative_title=alternative_title,
            registration_date=registration_date,
        )

    def _extract_leading_frontmatter(
        self, text: str
    ) -> tuple[dict[str, Any], int, list[str]]:
        """Extract a valid leading YAML frontmatter mapping without modifying ``text``.

        Returns ``(frontmatter_dict, closing_offset, issues)``. On malformed or
        unclosed frontmatter, returns ``closing_offset == 0`` so no content is skipped.
        """
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            return {}, 0, []

        end_idx = -1
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break

        if end_idx == -1:
            return {}, 0, ["unclosed_frontmatter"]

        fm_raw = "".join(lines[1:end_idx])
        closing_offset = sum(len(ln) for ln in lines[: end_idx + 1])

        try:
            meta = yaml.safe_load(fm_raw)
        except Exception:
            return {}, 0, ["malformed_frontmatter_yaml"]

        if not isinstance(meta, dict):
            return {}, 0, ["non_mapping_frontmatter"]

        return meta, closing_offset, []

    def _extract_headings(self, non_code_text: str) -> list[tuple[int, str]]:
        """Extract Markdown ATX headings ``(level, text)`` in document order."""
        headings: list[tuple[int, str]] = []
        for match in HEADING_PATTERN.finditer(non_code_text):
            heading_text = match.group(2).strip()
            if heading_text:
                headings.append((len(match.group(1)), heading_text))
        return headings

    def _split_sections(self, text: str) -> list[tuple[str, str]]:
        sections: list[tuple[str, str]] = []
        for label, start, end, match in _section_layout(text):
            if match is None:
                sections.append(("", text[start:end]))
                continue
            rest = match.group("rest") or ""
            following = text[match.end() : end]
            content = rest + (("\n" + following) if following else "")
            sections.append((label, content))
        return sections

    def section_boundaries(self, text: str) -> list[tuple[str, int, int]]:
        """Return labeled sections as ``(label, start, end)`` char spans.

        ``start`` points at the first character of the label line and ``end``
        points just past the last character of that section's content. The
        returned spans are therefore suitable for slicing the text (and any
        representation that preserves character positions relative to it) into
        per-section chunks.

        When a valid leading YAML frontmatter block is present, scanning begins
        after its closing ``---`` delimiter while preserving exact character
        offsets into ``text``. Malformed or unclosed frontmatter is never skipped.

        Sections without a leading label are returned with an empty label.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")

        _frontmatter, body_offset, _issues = self._extract_leading_frontmatter(text)
        body_source = text[body_offset:]
        return [
            (label, body_offset + start, body_offset + end)
            for label, start, end, _match in _section_layout(body_source)
        ]

    def _extract_wikilinks(self, text: str) -> list[str]:
        return [
            match.strip()
            for match in WIKILINK_PATTERN.findall(_mask_fenced_code_blocks(text))
        ]

    def _extract_tags(self, text: str) -> list[str]:
        return [
            match.strip()
            for match in HASHTAG_PATTERN.findall(_mask_fenced_code_blocks(text))
        ]

    def _title_from_body(self, body: str) -> str:
        for line in body.splitlines():
            stripped = line.strip().lstrip("#").strip()
            if stripped:
                return stripped
        return ""

    def _unique(self, values: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            if value not in seen:
                seen.add(value)
                result.append(value)
        return result
