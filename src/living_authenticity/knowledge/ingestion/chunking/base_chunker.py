"""Stage 2 Chunking contracts, deterministic structural splitter, and compatibility checks.

Pure, deterministic, zero-LLM, zero-embedding, zero-overlap splitting.
Excludes YAML frontmatter, metadata sections, and open questions from chunks.
Preserves words, [[wiki-links]], fenced code blocks, and Persian ZWNJ (U+200C).
"""
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import re
from typing import Any
import unicodedata

from src.living_authenticity.knowledge.ingestion.parser.obsidian_parser import (
    HEADING_PATTERN,
    WIKILINK_PATTERN,
    _mask_fenced_code_blocks,
    _normalize_label,
)

DEFAULT_MAX_CHUNK_CHARS = 1600
CHUNKING_VERSION = "v3_metadata_value_end"
CHUNKING_IDENTITY_FIELDS = ("chunking_version", "chunking_max_chars")

EXCLUDED_CHUNK_LABELS: frozenset[str] = frozenset({
    "relation", "relations", "ارتباط", "ارتباطات", "ارتباط ها",
    "tag", "tags", "تگ", "تگ ها", "برچسب", "برچسب ها",
    "origin", "منشأ", "منشا",
    "registration date", "تاریخ ثبت",
    "also related to", "همچنین مرتبط با", "مرتبط با", "مرتبط با مفاهیم",
    "alternative title", "possible alternative title",
    "عنوان جایگزین", "عنوان جایگزین احتمالی",
    "questions", "open questions", "پرسش های باز",
    "سؤال های باز", "سوال های باز",
    "status", "وضعیت",
    "conflict", "تعارض", "تعارض با مدل فعلی",
})

_SENTENCE_END_RE = re.compile(r"(?<=[.!?؟])\s+")
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n+")
_LIST_ITEM_START_RE = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])[ \t]+")


class ChunkingError(RuntimeError):
    """Typed error for Stage 2 Chunking failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "chunking_failed",
        stage: str = "ingestion",
        operation: str = "chunking",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "chunking_failed")
        self.stage = str(stage or "ingestion")
        self.operation = str(operation or "chunking")
        self.source_type = str(source_type or "")
        self.reader_id = str(reader_id or "")
        self.reader_class = str(reader_class or "")


@dataclass(frozen=True)
class Chunk:
    """Immutable structural content segment ready for retrieval and extraction."""

    chunk_id: str
    chunk_hash: str
    input_id: str
    input_hash: str
    position: int
    section: str
    start_offset: int
    end_offset: int
    text: str
    char_count: int
    section_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "chunk_hash": self.chunk_hash,
            "input_id": self.input_id,
            "input_hash": self.input_hash,
            "position": self.position,
            "section": self.section,
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "text": self.text,
            "char_count": self.char_count,
            "section_kind": self.section_kind,
        }


@dataclass(frozen=True)
class ChunkingAuditSummary:
    """Privacy-safe summary for Audit persistence and live SSE telemetry.

    Contains ONLY counts and sizes — never chunk text, headings, or paths.
    """

    chunk_count: int
    chunk_sizes: tuple[int, ...]
    min_chunk_chars: int
    max_chunk_chars: int
    total_chunk_chars: int
    max_chunk_chars_limit: int
    oversized_chunk_count: int
    overlap_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_count": self.chunk_count,
            "chunk_sizes": list(self.chunk_sizes),
            "min_chunk_chars": self.min_chunk_chars,
            "max_chunk_chars": self.max_chunk_chars,
            "total_chunk_chars": self.total_chunk_chars,
            "max_chunk_chars_limit": self.max_chunk_chars_limit,
            "oversized_chunk_count": self.oversized_chunk_count,
            "overlap_chars": self.overlap_chars,
        }


@dataclass(frozen=True)
class ChunkingResult:
    """Internal handoff container from Stage 2 Chunking to Extraction."""

    chunks: tuple[Chunk, ...]
    summary: ChunkingAuditSummary


def make_chunk_record(
    *,
    text: str,
    start_offset: int,
    end_offset: int,
    position: int,
    section: str = "",
    input_id: str = "",
    input_hash: str = "",
    section_kind: str = "",
) -> Chunk:
    chunk_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    id_basis = f"{input_hash}:{position}:{start_offset}:{end_offset}:{chunk_hash}"
    chunk_id = "chk-" + hashlib.sha256(id_basis.encode("utf-8")).hexdigest()[:12]
    return Chunk(
        chunk_id=chunk_id,
        chunk_hash=chunk_hash,
        input_id=str(input_id or ""),
        input_hash=str(input_hash or ""),
        position=int(position),
        section=str(section or ""),
        start_offset=int(start_offset),
        end_offset=int(end_offset),
        text=text,
        char_count=len(text),
        section_kind=str(section_kind or ""),
    )


def build_chunking_audit_summary(
    chunks: Sequence[Chunk],
    *,
    max_chunk_chars_limit: int = DEFAULT_MAX_CHUNK_CHARS,
) -> ChunkingAuditSummary:
    sizes = tuple(len(c.text) for c in chunks)
    limit = int(max_chunk_chars_limit)
    return ChunkingAuditSummary(
        chunk_count=len(sizes),
        chunk_sizes=sizes,
        min_chunk_chars=min(sizes) if sizes else 0,
        max_chunk_chars=max(sizes) if sizes else 0,
        total_chunk_chars=sum(sizes),
        max_chunk_chars_limit=limit,
        oversized_chunk_count=sum(1 for sz in sizes if sz > limit),
        overlap_chars=0,
    )


def sanitize_chunking_summary(raw: Any) -> dict[str, Any]:
    """Return a strict allowlisted copy of a chunking summary dict, or ``{}``."""
    if type(raw) is not dict:
        return {}
    int_keys = (
        "chunk_count",
        "min_chunk_chars",
        "max_chunk_chars",
        "total_chunk_chars",
        "max_chunk_chars_limit",
        "oversized_chunk_count",
        "overlap_chars",
    )
    out: dict[str, Any] = {}
    for key in int_keys:
        val = raw.get(key)
        if type(val) is int and val >= 0:
            out[key] = val
    sizes = raw.get("chunk_sizes")
    if isinstance(sizes, (list, tuple)):
        out["chunk_sizes"] = [s for s in sizes if type(s) is int and s >= 0]
    return out


def extract_chunking_identity(
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
) -> dict[str, Any]:
    """Return canonical chunking-config marker fields stored in vector-store metadata."""
    return {
        "chunking_version": CHUNKING_VERSION,
        "chunking_max_chars": int(max_chunk_chars),
    }


def check_store_chunking_compatibility(
    meta: dict | None,
    max_chunk_chars: int,
    vector_count: int,
) -> dict[str, Any]:
    """Compare stored vector-store chunking config against active pipeline (fail closed)."""
    active = extract_chunking_identity(max_chunk_chars)
    data = meta if isinstance(meta, dict) else {}
    stored_ver = str(data.get("chunking_version", "") or "").strip()
    raw_max = data.get("chunking_max_chars", 0)
    try:
        stored_max = int(raw_max or 0)
    except (TypeError, ValueError):
        stored_max = 0
    stored = {
        "chunking_version": stored_ver,
        "chunking_max_chars": stored_max,
    }
    if int(vector_count or 0) <= 0:
        return {
            "compatible": True,
            "status": "empty",
            "error_code": "",
            "reason": "",
            "stored": stored,
            "active": active,
        }
    missing = []
    if not stored_ver:
        missing.append("chunking_version")
    if stored_max <= 0:
        missing.append("chunking_max_chars")
    if missing:
        return {
            "compatible": False,
            "status": "unknown",
            "error_code": "chunking_config_unknown",
            "reason": (
                "Existing vector store lacks chunking configuration "
                f"({', '.join(missing)}). Re-index required; run an explicit full re-index after user approval."
            ),
            "stored": stored,
            "active": active,
        }
    diffs = [k for k in CHUNKING_IDENTITY_FIELDS if stored[k] != active[k]]
    if diffs:
        return {
            "compatible": False,
            "status": "mismatch",
            "error_code": "chunking_config_mismatch",
            "reason": (
                "Chunking configuration mismatch between vector store and active pipeline "
                f"({', '.join(diffs)}). Re-index required; run an explicit full re-index after user approval."
            ),
            "stored": stored,
            "active": active,
        }
    return {
        "compatible": True,
        "status": "matched",
        "error_code": "",
        "reason": "",
        "stored": stored,
        "active": active,
    }


def project_normalized_span_to_cleaned(
    cleaned_text: str,
    normalized_text: str,
    start: int,
    end: int,
) -> tuple[int, int] | None:
    """Map a ``[start, end)`` span in ``normalized_text`` back to ``cleaned_text``.

    Deterministically inverts ``Normalizer``'s ``(?<=\\S) {2,} -> " "`` rule so
    short single-chunk notes preserve exact ``cleaned_text`` bytes (including
    double spaces) and therefore bit-for-bit baseline ``unit.id`` parity.
    Returns ``None`` if ``cleaned_text`` and ``normalized_text`` diverge beyond
    intra-line ASCII-space collapsing.
    """
    if cleaned_text == normalized_text:
        return (start, end)
    n_len = len(normalized_text)
    c_len = len(cleaned_text)
    if start < 0 or end < start or end > n_len:
        return None
    mapping = [0] * (n_len + 1)
    ci = 0
    ni = 0
    prev_non_space = False
    while ni < n_len:
        if ci >= c_len:
            return None
        ch_n = normalized_text[ni]
        ch_c = cleaned_text[ci]
        if ch_n != ch_c:
            return None
        mapping[ni] = ci
        ci += 1
        ni += 1
        if ch_n == " " and prev_non_space:
            while ci < c_len and cleaned_text[ci] == " ":
                ci += 1
            prev_non_space = False
        else:
            prev_non_space = not ch_n.isspace()
    if ci != c_len:
        return None
    mapping[n_len] = c_len
    return (mapping[start], mapping[end])


def project_cleaned_span_to_original(
    original_text: str,
    cleaned_text: str,
    start: int,
    end: int,
) -> tuple[int, int] | None:
    """Map a ``[start, end)`` span in ``cleaned_text`` back to ``original_text``.

    Uses exact forward character-index tracking across the four authorized
    ``Cleaner.clean()`` transformations (NFC, CRLF/CR->LF, per-line rstrip,
    and collapsing 3+ newlines to 2). Never uses substring search guesses.
    Returns ``None`` if ``cleaned_text`` diverges from that exact transform or
    if a span boundary falls inside an indivisible Unicode cluster.
    """
    if start < 0 or end < start or end > len(cleaned_text):
        return None
    if original_text == cleaned_text:
        return (start, end)

    orig_len = len(original_text)
    if unicodedata.is_normalized("NFC", original_text):
        s1 = original_text
        s1_starts = list(range(orig_len))
        s1_ends = list(range(1, orig_len + 1))
    else:
        parts: list[str] = []
        s1_starts = []
        s1_ends = []
        cluster_start = 0
        for i in range(1, orig_len + 1):
            at_boundary = i == orig_len
            if not at_boundary:
                ch = original_text[i]
                cp = ord(ch)
                if unicodedata.combining(ch) == 0 and not (0x1160 <= cp <= 0x11FF):
                    at_boundary = True
            if at_boundary:
                piece = unicodedata.normalize("NFC", original_text[cluster_start:i])
                parts.append(piece)
                for _ in piece:
                    s1_starts.append(cluster_start)
                    s1_ends.append(i)
                cluster_start = i
        s1 = "".join(parts)
        if s1 != unicodedata.normalize("NFC", original_text):
            return None

    # Step 2: CRLF / CR -> LF
    s2_chars: list[str] = []
    s2_starts: list[int] = []
    s2_ends: list[int] = []
    i = 0
    s1_len = len(s1)
    while i < s1_len:
        ch = s1[i]
        if ch == "\r":
            if i + 1 < s1_len and s1[i + 1] == "\n":
                s2_chars.append("\n")
                s2_starts.append(s1_starts[i])
                s2_ends.append(s1_ends[i + 1])
                i += 2
            else:
                s2_chars.append("\n")
                s2_starts.append(s1_starts[i])
                s2_ends.append(s1_ends[i])
                i += 1
        else:
            s2_chars.append(ch)
            s2_starts.append(s1_starts[i])
            s2_ends.append(s1_ends[i])
            i += 1

    # Step 3: per-line rstrip()
    s3_chars: list[str] = []
    s3_starts: list[int] = []
    s3_ends: list[int] = []
    line_s = 0
    s2_len = len(s2_chars)
    while line_s <= s2_len:
        line_e = line_s
        while line_e < s2_len and s2_chars[line_e] != "\n":
            line_e += 1
        trimmed_e = line_e
        while trimmed_e > line_s and s2_chars[trimmed_e - 1].isspace():
            trimmed_e -= 1
        for k in range(line_s, trimmed_e):
            s3_chars.append(s2_chars[k])
            s3_starts.append(s2_starts[k])
            s3_ends.append(s2_ends[k])
        if line_e < s2_len:
            s3_chars.append("\n")
            s3_starts.append(s2_starts[line_e])
            s3_ends.append(s2_ends[line_e])
            line_s = line_e + 1
        else:
            break

    # Step 4: collapse runs of 3+ "\n" to 2 "\n"
    s4_chars: list[str] = []
    s4_starts: list[int] = []
    s4_ends: list[int] = []
    idx = 0
    s3_len = len(s3_chars)
    while idx < s3_len:
        if s3_chars[idx] == "\n":
            run_end = idx + 1
            while run_end < s3_len and s3_chars[run_end] == "\n":
                run_end += 1
            if run_end - idx >= 3:
                s4_chars.append("\n")
                s4_starts.append(s3_starts[idx])
                s4_ends.append(s3_ends[idx])
                s4_chars.append("\n")
                s4_starts.append(s3_starts[idx + 1])
                s4_ends.append(s3_ends[run_end - 1])
            else:
                for k in range(idx, run_end):
                    s4_chars.append("\n")
                    s4_starts.append(s3_starts[k])
                    s4_ends.append(s3_ends[k])
            idx = run_end
        else:
            s4_chars.append(s3_chars[idx])
            s4_starts.append(s3_starts[idx])
            s4_ends.append(s3_ends[idx])
            idx += 1

    if "".join(s4_chars) != cleaned_text:
        return None

    if start == end:
        if not s4_chars:
            return (0, 0)
        if start == len(s4_chars):
            return (orig_len, orig_len)
        return (s4_starts[start], s4_starts[start])

    if start > 0 and s4_starts[start] < s4_ends[start - 1]:
        return None
    if end < len(s4_chars) and s4_starts[end] < s4_ends[end - 1]:
        return None

    return (s4_starts[start], s4_ends[end - 1])


def _trim_span(text: str, start: int, end: int) -> tuple[int, int] | None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start >= end:
        return None
    return (start, end)


def _wikilink_ranges(masked_text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in WIKILINK_PATTERN.finditer(masked_text)]


def _in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    for rs, re_ in ranges:
        if rs < pos < re_:
            return True
    return False


def _fenced_block_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of fenced code blocks (inclusive of fences)."""
    spans: list[tuple[int, int]] = []
    fence_char = ""
    fence_len = 0
    block_start = 0
    fence_re = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.endswith("\r\n"):
            content = line[:-2]
        elif line.endswith(("\n", "\r")):
            content = line[:-1]
        else:
            content = line
        m = fence_re.match(content)
        if not fence_char:
            if m:
                marker = m.group(1)
                if marker[0] == "`" and "`" in content[m.end():]:
                    offset += len(line)
                    continue
                fence_char = marker[0]
                fence_len = len(marker)
                block_start = offset
        else:
            if m:
                marker = m.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    if not content[m.end():].strip():
                        spans.append((block_start, offset + len(line)))
                        fence_char = ""
                        fence_len = 0
        offset += len(line)
    if fence_char:
        spans.append((block_start, len(text)))
    return spans


def _split_whitespace_safe(
    text: str,
    start: int,
    end: int,
    max_chars: int,
) -> list[tuple[int, int]]:
    """Split only at ASCII whitespace outside [[links]] and code fences; never at ZWNJ."""
    trimmed = _trim_span(text, start, end)
    if trimmed is None:
        return []
    s, e = trimmed
    if e - s <= max_chars:
        return [(s, e)]
    sub = text[s:e]
    masked = _mask_fenced_code_blocks(sub)
    link_ranges = _wikilink_ranges(masked)
    fence_spans = _fenced_block_spans(sub)
    protected = link_ranges + fence_spans

    # Collect safe ASCII whitespace cut points (relative to sub)
    pieces: list[tuple[int, int]] = []
    cur_start = 0
    last_safe_cut = -1
    i = 0
    n = len(sub)
    while i < n:
        if sub[i] in (" ", "\t", "\n") and not _in_ranges(i, protected):
            # Walk to end of whitespace run only if not entering protected span
            ws_start = i
            while i < n and sub[i] in (" ", "\t", "\n") and not _in_ranges(i, protected):
                i += 1
            if i < n and not _in_ranges(ws_start, protected):
                if i - cur_start <= max_chars or last_safe_cut <= cur_start:
                    last_safe_cut = ws_start
                if i - cur_start > max_chars and last_safe_cut > cur_start:
                    p = _trim_span(sub, cur_start, last_safe_cut)
                    if p is not None:
                        pieces.append((s + p[0], s + p[1]))
                    # Advance past whitespace run after last_safe_cut
                    next_s = last_safe_cut
                    while next_s < n and sub[next_s] in (" ", "\t", "\n"):
                        next_s += 1
                    cur_start = next_s
                    last_safe_cut = -1
                    if i < cur_start:
                        i = cur_start
                    continue
        else:
            i += 1
    if cur_start < n:
        # Check if remaining tail still exceeds max_chars and has a last_safe_cut
        if n - cur_start > max_chars and last_safe_cut > cur_start:
            p1 = _trim_span(sub, cur_start, last_safe_cut)
            if p1 is not None:
                pieces.append((s + p1[0], s + p1[1]))
            next_s = last_safe_cut
            while next_s < n and sub[next_s] in (" ", "\t", "\n"):
                next_s += 1
            p2 = _trim_span(sub, next_s, n)
            if p2 is not None:
                pieces.append((s + p2[0], s + p2[1]))
        else:
            p = _trim_span(sub, cur_start, n)
            if p is not None:
                pieces.append((s + p[0], s + p[1]))
    return pieces


def _pack_spans(
    text: str,
    spans: list[tuple[int, int]],
    max_chars: int,
) -> list[tuple[int, int]]:
    """Greedily pack consecutive ordered spans within the SAME section up to max_chunk_chars."""
    packed: list[tuple[int, int]] = []
    for sp_s, sp_e in spans:
        trimmed = _trim_span(text, sp_s, sp_e)
        if trimmed is None:
            continue
        ts, te = trimmed
        if not packed:
            packed.append((ts, te))
            continue
        prev_s, prev_e = packed[-1]
        if te - prev_s <= max_chars:
            packed[-1] = (prev_s, te)
        else:
            packed.append((ts, te))
    return packed


def _split_sentences_safe(
    text: str,
    start: int,
    end: int,
    max_chars: int,
) -> list[tuple[int, int]]:
    trimmed = _trim_span(text, start, end)
    if trimmed is None:
        return []
    s, e = trimmed
    if e - s <= max_chars:
        return [(s, e)]
    sub = text[s:e]
    masked = _mask_fenced_code_blocks(sub)
    link_ranges = _wikilink_ranges(masked)
    fence_spans = _fenced_block_spans(sub)
    protected = link_ranges + fence_spans

    cuts: list[int] = [0]
    for m in _SENTENCE_END_RE.finditer(masked):
        if not _in_ranges(m.start(), protected):
            cuts.append(m.start())
    cuts.append(len(sub))

    atom_spans: list[tuple[int, int]] = []
    for i in range(len(cuts) - 1):
        seg = _trim_span(sub, cuts[i], cuts[i + 1])
        if seg is None:
            continue
        seg_s, seg_e = s + seg[0], s + seg[1]
        if seg_e - seg_s > max_chars:
            atom_spans.extend(_split_whitespace_safe(text, seg_s, seg_e, max_chars))
        else:
            atom_spans.append((seg_s, seg_e))
    return _pack_spans(text, atom_spans, max_chars)


def _split_lines_and_lists_safe(
    text: str,
    start: int,
    end: int,
    max_chars: int,
) -> list[tuple[int, int]]:
    trimmed = _trim_span(text, start, end)
    if trimmed is None:
        return []
    s, e = trimmed
    if e - s <= max_chars:
        return [(s, e)]
    sub = text[s:e]
    fence_spans = _fenced_block_spans(sub)

    # Split into line/atomic-fence units without breaking fenced code blocks
    line_spans: list[tuple[int, int]] = []
    offset = 0
    fence_idx = 0
    lines = sub.splitlines(keepends=True)
    while offset < len(sub):
        if fence_idx < len(fence_spans) and offset >= fence_spans[fence_idx][0]:
            fs, fe = fence_spans[fence_idx]
            seg = _trim_span(sub, fs, fe)
            if seg is not None:
                line_spans.append((s + seg[0], s + seg[1]))
            offset = fe
            fence_idx += 1
            continue
        # Advance one line
        nl = sub.find("\n", offset)
        line_end = len(sub) if nl == -1 else nl + 1
        # Do not overshoot into next fence
        if fence_idx < len(fence_spans) and line_end > fence_spans[fence_idx][0]:
            line_end = fence_spans[fence_idx][0]
        seg = _trim_span(sub, offset, line_end)
        if seg is not None:
            seg_s, seg_e = s + seg[0], s + seg[1]
            # Keep list marker attached; split oversized single line by sentences
            if seg_e - seg_s > max_chars:
                line_spans.extend(_split_sentences_safe(text, seg_s, seg_e, max_chars))
            else:
                line_spans.append((seg_s, seg_e))
        offset = line_end
    return _pack_spans(text, line_spans, max_chars) if lines else []


def _split_paragraphs_safe(
    text: str,
    start: int,
    end: int,
    max_chars: int,
) -> list[tuple[int, int]]:
    trimmed = _trim_span(text, start, end)
    if trimmed is None:
        return []
    s, e = trimmed
    if e - s <= max_chars:
        return [(s, e)]
    sub = text[s:e]
    masked = _mask_fenced_code_blocks(sub)
    fence_spans = _fenced_block_spans(sub)

    para_spans: list[tuple[int, int]] = []
    cur = 0
    for m in _BLANK_LINE_RE.finditer(masked):
        if _in_ranges(m.start(), fence_spans):
            continue
        seg = _trim_span(sub, cur, m.start())
        if seg is not None:
            para_spans.append((s + seg[0], s + seg[1]))
        cur = m.end()
    tail = _trim_span(sub, cur, len(sub))
    if tail is not None:
        para_spans.append((s + tail[0], s + tail[1]))

    resolved: list[tuple[int, int]] = []
    for ps, pe in para_spans:
        if pe - ps > max_chars:
            resolved.extend(_split_lines_and_lists_safe(text, ps, pe, max_chars))
        else:
            resolved.append((ps, pe))
    return _pack_spans(text, resolved, max_chars)


def split_section_into_spans(
    text: str,
    start: int,
    end: int,
    *,
    section: str,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
) -> list[tuple[str, int, int]]:
    """Split one content section strictly into ``(section, start, end)`` spans.

    Respects the heading merge rule:
    - Never merges across distinct Markdown headings (`#`–`######`, outside fences).
    - A heading is never emitted alone when content follows it under that heading.
    - Small consecutive paragraphs within the same heading/section pack up to
      ``max_chunk_chars``.
    """
    trimmed = _trim_span(text, start, end)
    if trimmed is None:
        return []
    s, e = trimmed
    sub = text[s:e]
    masked = _mask_fenced_code_blocks(sub)
    heading_matches = list(HEADING_PATTERN.finditer(masked))

    if not heading_matches:
        spans = _split_paragraphs_safe(text, s, e, max_chunk_chars)
        return [(section, cs, ce) for cs, ce in spans]

    # Partition section by ATX headings; keep heading attached to its following content.
    # For labeled Obsidian sections (section != ""), keep the canonical section label
    # on continuation chunks; for unlabeled notes, use the heading text as section.
    groups: list[tuple[str, int, int]] = []
    first_h = heading_matches[0]
    if first_h.start() > 0:
        pre = _trim_span(sub, 0, first_h.start())
        if pre is not None:
            groups.append((section, s + pre[0], s + pre[1]))
    for idx, hm in enumerate(heading_matches):
        g_start = s + hm.start()
        g_end = s + heading_matches[idx + 1].start() if idx + 1 < len(heading_matches) else e
        g_trim = _trim_span(text, g_start, g_end)
        if g_trim is None:
            continue
        heading_label = section if section else hm.group(2).strip()
        groups.append((heading_label, g_trim[0], g_trim[1]))

    out: list[tuple[str, int, int]] = []
    for g_label, gs, ge in groups:
        sub_spans = _split_paragraphs_safe(text, gs, ge, max_chunk_chars)
        for cs, ce in sub_spans:
            out.append((g_label, cs, ce))
    return out


def verify_chunking_preservation(
    source_text: str,
    chunks: Sequence[Chunk],
    *,
    expected_content_spans: Sequence[tuple[int, int]] | None = None,
) -> bool:
    """Deterministic offset, non-overlap, and zero-content-loss check."""
    if not isinstance(source_text, str):
        return False
    prev_end = 0
    for c in chunks:
        if not isinstance(c, Chunk):
            return False
        if not c.text or not c.text.strip():
            return False
        if c.start_offset < prev_end or c.end_offset <= c.start_offset:
            return False
        if c.end_offset > len(source_text):
            return False
        if source_text[c.start_offset:c.end_offset] != c.text:
            return False
        if c.char_count != len(c.text):
            return False
        prev_end = c.end_offset
    if expected_content_spans is not None:
        chunk_non_ws = "".join(ch for c in chunks for ch in c.text if not ch.isspace())
        expected_non_ws = "".join(
            ch
            for sp_s, sp_e in expected_content_spans
            for ch in source_text[sp_s:sp_e]
            if not ch.isspace()
        )
        if chunk_non_ws != expected_non_ws:
            return False
    return True


def is_excluded_chunk_label(label: str) -> bool:
    return _normalize_label(label) in EXCLUDED_CHUNK_LABELS


class BaseChunker(ABC):
    """Base class for deterministic structural chunkers."""

    @abstractmethod
    def split(self, text: str) -> list[str]:
        """Split cleaned/normalized text into chunk strings."""

    def chunk(
        self,
        text: str,
        *,
        parsed: Any = None,
        note_metadata: Any = None,
        max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
    ) -> list[Chunk]:
        """Return structured ``Chunk`` records with offsets, section, and IDs."""
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        input_id = str(getattr(note_metadata, "input_id", "") or "")
        input_hash = str(getattr(note_metadata, "input_hash", "") or "")
        pieces = self.split(text)
        records: list[Chunk] = []
        cursor = 0
        for piece in pieces:
            if not isinstance(piece, str) or not piece.strip():
                continue
            pos = text.find(piece, cursor)
            if pos == -1:
                pos = cursor
                end_pos = min(len(text), cursor + len(piece))
            else:
                end_pos = pos + len(piece)
                cursor = end_pos
            records.append(
                make_chunk_record(
                    text=piece,
                    start_offset=pos,
                    end_offset=end_pos,
                    position=len(records),
                    section="",
                    input_id=input_id,
                    input_hash=input_hash,
                )
            )
        return records
