"""Stage 2 Metadata Extraction contracts, deterministic parser, ownership rules, and renderer.

Strictly deterministic and analysis-only: no LLM calls, no embeddings,
no vault lookups, no filesystem writes, and no ID/hash mutation.
"""
from collections.abc import Mapping
from dataclasses import dataclass, replace
import datetime
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Literal

OriginKind = Literal["Personal", "External", "Unknown"]
StagingLanguage = Literal["fa", "en"]
PendingField = Literal[
    "relations",
    "tags",
    "related_concepts",
    "alternative_title",
    "open_questions",
]
SuggestionStage = Literal["relation_analysis", "llm_synthesis"]
UnfilledField = Literal[
    "relations",
    "tags",
    "related_concepts",
    "alternative_title",
    "open_questions",
    "chunk_count",
]

MAX_OPEN_QUESTION_SUGGESTIONS = 3
MAX_OPEN_QUESTION_CHARS = 240

ALLOWED_STAGING_LANGUAGES: frozenset[str] = frozenset({"fa", "en"})
ALLOWED_ORIGIN_KINDS: frozenset[str] = frozenset({"Personal", "External", "Unknown"})
ALLOWED_PENDING_FIELDS: tuple[PendingField, ...] = (
    "relations",
    "tags",
    "related_concepts",
    "alternative_title",
    "open_questions",
)
ALLOWED_UNFILLED_FIELDS: tuple[UnfilledField, ...] = (
    "relations",
    "tags",
    "related_concepts",
    "alternative_title",
    "open_questions",
    "chunk_count",
)
ALLOWED_SUGGESTION_STAGES: frozenset[str] = frozenset(
    {"relation_analysis", "llm_synthesis"}
)
_EDITABLE_HUMAN_REVIEW_FIELDS: frozenset[str] = frozenset({
    "title",
    "relations",
    "tags",
    "origin_kind",
    "origin_source",
    "registration_date",
    "related_concepts",
    "alternative_title",
    "open_questions",
})

METADATA_FIELD_OWNERS: Mapping[str, frozenset[str]] = MappingProxyType({
    "chunking": frozenset({"chunk_count"}),
    "relation_analysis": frozenset({"relations"}),
    "llm_synthesis": frozenset({
        "tags",
        "related_concepts",
        "alternative_title",
        "open_questions",
    }),
    "human_review": frozenset({"accept", "edit", "reject"}),
})

_METADATA_LABELS_BY_LANG: Mapping[str, Mapping[str, str]] = MappingProxyType({
    "fa": MappingProxyType({
        "relations": "ارتباط‌ها",
        "tags": "تگ‌ها",
        "origin": "منشأ",
        "registration_date": "تاریخ ثبت",
        "related_concepts": "همچنین مرتبط با",
        "alternative_title": "عنوان جایگزین احتمالی",
        "open_questions": "پرسش‌های باز",
        "origin_personal": "شخصی",
        "origin_external_prefix": "خارجی: ",
        "origin_unknown": "نامشخص",
    }),
    "en": MappingProxyType({
        "relations": "Relations",
        "tags": "Tags",
        "origin": "Origin",
        "registration_date": "Registration date",
        "related_concepts": "Also related to",
        "alternative_title": "Alternative title",
        "open_questions": "Open questions",
        "origin_personal": "Personal",
        "origin_external_prefix": "External: ",
        "origin_unknown": "Unknown",
    }),
})

_ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXTERNAL_PREFIXES = ("external:", "خارجی:")
_PERSONAL_VALUES = frozenset({"personal", "شخصی"})


class MetadataExtractionError(RuntimeError):
    """Typed error for Stage 2 Metadata Extraction failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "metadata_extraction_failed",
        stage: str = "ingestion",
        operation: str = "metadata_extraction",
        source_type: str = "",
        reader_id: str = "",
        reader_class: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "metadata_extraction_failed")
        self.stage = str(stage or "ingestion")
        self.operation = str(operation or "metadata_extraction")
        self.source_type = str(source_type or "")
        self.reader_id = str(reader_id or "")
        self.reader_class = str(reader_class or "")


class MetadataOwnershipError(ValueError):
    """Raised when a stage attempts to write a metadata field it does not own."""


@dataclass(frozen=True)
class PendingMetadataSuggestion:
    """Minimal pending suggestion awaiting explicit human review."""

    field: PendingField
    value: str | tuple[str, ...]
    stage: SuggestionStage

    def __post_init__(self) -> None:
        if self.field not in ALLOWED_PENDING_FIELDS:
            raise MetadataOwnershipError(f"Unsupported suggestion field: '{self.field}'")
        if self.stage not in ALLOWED_SUGGESTION_STAGES:
            raise MetadataOwnershipError(f"Unsupported suggestion stage: '{self.stage}'")
        if self.field == "alternative_title":
            if not isinstance(self.value, str) or not self.value.strip():
                raise ValueError("alternative_title suggestion must be a non-empty string")
            object.__setattr__(self, "value", self.value.strip())
        else:
            if not isinstance(self.value, tuple) or not self.value:
                raise ValueError(f"{self.field} suggestion must be a non-empty tuple of strings")
            cleaned = _dedupe_non_empty(self.value)
            if not cleaned:
                raise ValueError(f"{self.field} suggestion must contain non-empty strings")
            object.__setattr__(self, "value", cleaned)

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "value": list(self.value) if isinstance(self.value, tuple) else self.value,
            "stage": self.stage,
        }


@dataclass(frozen=True)
class NoteMetadata:
    """Immutable per-input note metadata record (one instance per input_id).

    Separates technical channel provenance (``source_type``, ``reader_id``)
    from epistemic ``Origin`` (``origin_kind``, ``origin_source``) and keeps
    declared note links (``relations``, unverified at Stage 2) strictly
    separate from plain-text ``related_concepts``.
    """

    input_id: str = ""
    input_hash: str = ""
    source_type: str = ""
    reader_id: str = ""
    title: str | None = None
    relations: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    origin_kind: OriginKind = "Unknown"
    origin_source: str | None = None
    registration_date: str | None = None
    invalid_declared_date: bool = False
    related_concepts: tuple[str, ...] = ()
    alternative_title: str | None = None
    open_questions: tuple[str, ...] = ()
    chunk_count: int | None = None
    pending_suggestions: tuple[PendingMetadataSuggestion, ...] = ()

    def __post_init__(self) -> None:
        if self.origin_kind not in ALLOWED_ORIGIN_KINDS:
            raise ValueError(f"Invalid origin_kind: '{self.origin_kind}'")
        if self.origin_kind != "External":
            object.__setattr__(self, "origin_source", None)
        elif isinstance(self.origin_source, str):
            stripped = self.origin_source.strip()
            object.__setattr__(self, "origin_source", stripped or None)
        if self.chunk_count is not None and (
            type(self.chunk_count) is not int or self.chunk_count < 0
        ):
            raise ValueError("chunk_count must be a non-negative int or None")
        if self.registration_date is not None:
            parsed_date = _parse_iso_date(self.registration_date)
            if parsed_date is None:
                raise ValueError("registration_date must be a valid ISO YYYY-MM-DD date or None")
            object.__setattr__(self, "registration_date", parsed_date)
        object.__setattr__(self, "relations", _dedupe_non_empty(self.relations))
        object.__setattr__(self, "tags", _dedupe_tags(self.tags))
        object.__setattr__(self, "related_concepts", _dedupe_non_empty(self.related_concepts))
        object.__setattr__(self, "open_questions", _dedupe_non_empty(self.open_questions))
        object.__setattr__(self, "pending_suggestions", tuple(self.pending_suggestions))
        if isinstance(self.title, str):
            object.__setattr__(self, "title", self.title.strip() or None)
        if isinstance(self.alternative_title, str):
            object.__setattr__(self, "alternative_title", self.alternative_title.strip() or None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_id": self.input_id,
            "input_hash": self.input_hash,
            "source_type": self.source_type,
            "reader_id": self.reader_id,
            "title": self.title,
            "relations": list(self.relations),
            "tags": list(self.tags),
            "origin_kind": self.origin_kind,
            "origin_source": self.origin_source,
            "registration_date": self.registration_date,
            "invalid_declared_date": self.invalid_declared_date,
            "related_concepts": list(self.related_concepts),
            "alternative_title": self.alternative_title,
            "open_questions": list(self.open_questions),
            "chunk_count": self.chunk_count,
            "pending_suggestions": [s.to_dict() for s in self.pending_suggestions],
        }


@dataclass(frozen=True)
class MetadataAuditSummary:
    """Privacy-safe summary for Audit persistence and live SSE telemetry.

    Contains ONLY booleans, counts, allowlisted enums, and allowlisted field
    keys — never raw note text, titles, alternative titles, origin sources,
    relation targets, tag values, concept names, or raw invalid dates.
    """

    has_title: bool
    has_relations: bool
    relations_count: int
    has_tags: bool
    tags_count: int
    has_origin: bool
    origin_kind: OriginKind
    has_origin_source: bool
    has_registration_date: bool
    invalid_declared_date: bool
    has_related_concepts: bool
    related_concepts_count: int
    has_alternative_title: bool
    has_open_questions: bool
    open_questions_count: int
    chunk_count: int | None
    pending_fields: tuple[UnfilledField, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_title": self.has_title,
            "has_relations": self.has_relations,
            "relations_count": self.relations_count,
            "has_tags": self.has_tags,
            "tags_count": self.tags_count,
            "has_origin": self.has_origin,
            "origin_kind": self.origin_kind,
            "has_origin_source": self.has_origin_source,
            "has_registration_date": self.has_registration_date,
            "invalid_declared_date": self.invalid_declared_date,
            "has_related_concepts": self.has_related_concepts,
            "related_concepts_count": self.related_concepts_count,
            "has_alternative_title": self.has_alternative_title,
            "has_open_questions": self.has_open_questions,
            "open_questions_count": self.open_questions_count,
            "chunk_count": self.chunk_count,
            "pending_fields": list(self.pending_fields),
        }


@dataclass(frozen=True)
class MetadataResult:
    """Internal handoff container from Stage 2 Metadata Extraction."""

    note_metadata: NoteMetadata
    metadata_dict: dict[str, Any]
    summary: MetadataAuditSummary


def _dedupe_non_empty(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        if type(item) is not str:
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _dedupe_tags(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        if type(item) is not str:
            continue
        cleaned = item.strip().lstrip("#").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _parse_iso_date(value: Any) -> str | None:
    """Validate strict ISO calendar date ``YYYY-MM-DD`` (accepting ``datetime.date`` only)."""
    if type(value) is datetime.date:
        return value.isoformat()
    if type(value) is not str:
        return None
    stripped = value.strip()
    if not _ISO_DATE_PATTERN.fullmatch(stripped):
        return None
    try:
        datetime.date.fromisoformat(stripped)
    except ValueError:
        return None
    return stripped


def parse_origin(raw: Any) -> tuple[OriginKind, str | None]:
    """Deterministically parse epistemic ``Origin``. Never guesses.

    - Exact ``Personal`` / ``شخصی`` -> ``("Personal", None)``
    - ``External: <non-empty>`` / ``خارجی: <non-empty>`` -> ``("External", "<source>")``
    - Anything else (absent, empty, ``Unknown``, prose) -> ``("Unknown", None)``
    """
    if type(raw) is not str:
        return ("Unknown", None)
    stripped = raw.strip()
    if not stripped:
        return ("Unknown", None)
    lowered = stripped.lower()
    if lowered in _PERSONAL_VALUES:
        return ("Personal", None)
    for prefix in _EXTERNAL_PREFIXES:
        if lowered.startswith(prefix):
            remainder = stripped[len(prefix):].strip()
            if remainder:
                return ("External", remainder)
            return ("Unknown", None)
    return ("Unknown", None)


def _resolve_registration_date(
    declared_value: Any,
    *,
    has_declared_value: bool,
    caller_date: str | None,
) -> tuple[str | None, bool]:
    """Apply date precedence: valid declared ISO wins; else caller-injected date."""
    fallback = _parse_iso_date(caller_date) if caller_date is not None else None
    if not has_declared_value:
        return (fallback, False)
    parsed_declared = _parse_iso_date(declared_value)
    if parsed_declared is not None:
        return (parsed_declared, False)
    return (fallback, True)


def build_metadata_audit_summary(metadata: NoteMetadata) -> MetadataAuditSummary:
    """Project ``NoteMetadata`` to its privacy-safe audit/SSE summary."""
    pending: list[UnfilledField] = []
    if not metadata.relations:
        pending.append("relations")
    if not metadata.tags:
        pending.append("tags")
    if not metadata.related_concepts:
        pending.append("related_concepts")
    if not metadata.alternative_title:
        pending.append("alternative_title")
    if not metadata.open_questions:
        pending.append("open_questions")
    if metadata.chunk_count is None:
        pending.append("chunk_count")
    return MetadataAuditSummary(
        has_title=bool(metadata.title),
        has_relations=bool(metadata.relations),
        relations_count=len(metadata.relations),
        has_tags=bool(metadata.tags),
        tags_count=len(metadata.tags),
        has_origin=metadata.origin_kind != "Unknown",
        origin_kind=metadata.origin_kind,
        has_origin_source=bool(metadata.origin_kind == "External" and metadata.origin_source),
        has_registration_date=bool(metadata.registration_date),
        invalid_declared_date=bool(metadata.invalid_declared_date),
        has_related_concepts=bool(metadata.related_concepts),
        related_concepts_count=len(metadata.related_concepts),
        has_alternative_title=bool(metadata.alternative_title),
        has_open_questions=bool(metadata.open_questions),
        open_questions_count=len(metadata.open_questions),
        chunk_count=metadata.chunk_count,
        pending_fields=tuple(pending),
    )


def sanitize_metadata_summary(raw: Any) -> dict[str, Any]:
    """Return a strict allowlisted copy of a metadata summary dict, or ``{}``."""
    if type(raw) is not dict:
        return {}
    bool_keys = (
        "has_title",
        "has_relations",
        "has_tags",
        "has_origin",
        "has_origin_source",
        "has_registration_date",
        "invalid_declared_date",
        "has_related_concepts",
        "has_alternative_title",
        "has_open_questions",
    )
    int_keys = (
        "relations_count",
        "tags_count",
        "related_concepts_count",
        "open_questions_count",
    )
    out: dict[str, Any] = {}
    for key in bool_keys:
        val = raw.get(key)
        if type(val) is bool:
            out[key] = val
    for key in int_keys:
        val = raw.get(key)
        if type(val) is int and val >= 0:
            out[key] = val
    origin_kind = raw.get("origin_kind")
    if type(origin_kind) is str and origin_kind in ALLOWED_ORIGIN_KINDS:
        out["origin_kind"] = origin_kind
    chunk_count = raw.get("chunk_count")
    if chunk_count is None:
        if "chunk_count" in raw:
            out["chunk_count"] = None
    elif type(chunk_count) is int and chunk_count >= 0:
        out["chunk_count"] = chunk_count
    pending = raw.get("pending_fields")
    if isinstance(pending, (list, tuple)):
        out["pending_fields"] = [
            f for f in pending if type(f) is str and f in ALLOWED_UNFILLED_FIELDS
        ]
    return out


def _normalize_target_fields(value: Any) -> frozenset[PendingField]:
    if value == "all":
        return frozenset(ALLOWED_PENDING_FIELDS)
    if isinstance(value, str):
        items = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = tuple(value)
    else:
        raise ValueError("accept/reject target must be 'all' or field name(s)")
    resolved: set[PendingField] = set()
    for item in items:
        if type(item) is not str or item not in ALLOWED_PENDING_FIELDS:
            raise MetadataOwnershipError(f"Unsupported pending metadata field: '{item}'")
        resolved.add(item)  # type: ignore[arg-type]
    return frozenset(resolved)


def _validate_non_empty_str_seq(field_name: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError(f"{field_name} update must be a non-empty sequence of strings")
    cleaned = _dedupe_non_empty(value)
    if not cleaned:
        raise ValueError(f"{field_name} update must contain non-empty strings")
    return cleaned


def complete_metadata(
    metadata: NoteMetadata,
    stage: str,
    updates: Mapping[str, Any],
) -> NoteMetadata:
    """Pure stage-owned completion helper returning a new frozen ``NoteMetadata``.

    Enforces ``METADATA_FIELD_OWNERS`` strictly:
    - rejects unknown stages and unowned fields with ``MetadataOwnershipError``;
    - prevents ``chunking`` from overwriting ``chunk_count`` once set;
    - keeps ``relation_analysis`` and ``llm_synthesis`` proposals strictly inside
      ``pending_suggestions`` without mutating declared fields until human review;
    - allows ``human_review`` to ``accept``, ``edit`` (editable fields only, never
      immutable provenance), or ``reject`` pending suggestions.
    """
    if not isinstance(metadata, NoteMetadata):
        raise TypeError("metadata must be a NoteMetadata")
    if not isinstance(updates, Mapping):
        raise TypeError("updates must be a mapping")
    allowed_keys = METADATA_FIELD_OWNERS.get(stage)
    if allowed_keys is None:
        raise MetadataOwnershipError(f"Unknown metadata owner stage: '{stage}'")
    for key in updates:
        if key not in allowed_keys:
            raise MetadataOwnershipError(
                f"Stage '{stage}' does not own metadata field '{key}'"
            )

    if stage == "chunking":
        if "chunk_count" not in updates:
            return metadata
        if metadata.chunk_count is not None:
            raise MetadataOwnershipError(
                "Stage 'chunking' cannot overwrite chunk_count once it is set"
            )
        chunk_count = updates["chunk_count"]
        if type(chunk_count) is not int or chunk_count < 0:
            raise ValueError("chunk_count must be a non-negative int")
        return replace(metadata, chunk_count=chunk_count)

    if stage == "relation_analysis":
        if "relations" not in updates:
            return metadata
        suggested = _validate_non_empty_str_seq("relations", updates["relations"])
        suggestion = PendingMetadataSuggestion(
            field="relations",
            value=suggested,
            stage="relation_analysis",
        )
        return replace(
            metadata,
            pending_suggestions=metadata.pending_suggestions + (suggestion,),
        )

    if stage == "llm_synthesis":
        new_suggestions: list[PendingMetadataSuggestion] = []
        for field_name in ("tags", "related_concepts", "alternative_title", "open_questions"):
            if field_name not in updates:
                continue
            raw_val = updates[field_name]
            if field_name == "alternative_title":
                if type(raw_val) is not str or not raw_val.strip():
                    raise ValueError("alternative_title suggestion must be a non-empty string")
                val: str | tuple[str, ...] = raw_val.strip()
            elif field_name == "tags":
                cleaned_tags = _dedupe_tags(raw_val)
                if not isinstance(raw_val, (list, tuple)) or not cleaned_tags:
                    raise ValueError("tags suggestion must be a non-empty sequence of strings")
                val = cleaned_tags
            elif field_name == "open_questions":
                if not isinstance(raw_val, (list, tuple)):
                    raise ValueError("open_questions suggestion must be a sequence of 0-3 strings")
                if len(raw_val) == 0:
                    continue
                if len(raw_val) > MAX_OPEN_QUESTION_SUGGESTIONS:
                    raise ValueError(
                        f"open_questions allows at most {MAX_OPEN_QUESTION_SUGGESTIONS} suggestions"
                    )
                cleaned_qs: list[str] = []
                for q in raw_val:
                    if type(q) is not str:
                        raise ValueError("each open_questions item must be a string")
                    qs = q.strip()
                    if not qs or "\n" in qs or "\r" in qs or len(qs) > MAX_OPEN_QUESTION_CHARS:
                        raise ValueError(
                            "each open_questions item must be one short non-empty sentence"
                        )
                    if qs not in cleaned_qs:
                        cleaned_qs.append(qs)
                val = tuple(cleaned_qs)
            else:
                val = _validate_non_empty_str_seq(field_name, raw_val)
            new_suggestions.append(
                PendingMetadataSuggestion(
                    field=field_name,  # type: ignore[arg-type]
                    value=val,
                    stage="llm_synthesis",
                )
            )
        if not new_suggestions:
            return metadata
        return replace(
            metadata,
            pending_suggestions=metadata.pending_suggestions + tuple(new_suggestions),
        )

    # stage == "human_review"
    cur_relations = metadata.relations
    cur_tags = metadata.tags
    cur_related = metadata.related_concepts
    cur_alt_title = metadata.alternative_title
    cur_open_questions = metadata.open_questions
    cur_title = metadata.title
    cur_origin_kind = metadata.origin_kind
    cur_origin_source = metadata.origin_source
    cur_reg_date = metadata.registration_date
    cur_pending = list(metadata.pending_suggestions)

    if "reject" in updates:
        reject_fields = _normalize_target_fields(updates["reject"])
        cur_pending = [s for s in cur_pending if s.field not in reject_fields]

    if "accept" in updates:
        accept_fields = _normalize_target_fields(updates["accept"])
        remaining: list[PendingMetadataSuggestion] = []
        for s in cur_pending:
            if s.field not in accept_fields:
                remaining.append(s)
                continue
            if s.field == "relations" and isinstance(s.value, tuple):
                cur_relations = _dedupe_non_empty(cur_relations + s.value)
            elif s.field == "tags" and isinstance(s.value, tuple):
                cur_tags = _dedupe_tags(cur_tags + s.value)
            elif s.field == "related_concepts" and isinstance(s.value, tuple):
                cur_related = _dedupe_non_empty(cur_related + s.value)
            elif s.field == "open_questions" and isinstance(s.value, tuple):
                cur_open_questions = _dedupe_non_empty(cur_open_questions + s.value)
            elif s.field == "alternative_title" and isinstance(s.value, str):
                cur_alt_title = s.value
        cur_pending = remaining

    if "edit" in updates:
        edit_map = updates["edit"]
        if not isinstance(edit_map, Mapping):
            raise TypeError("human_review 'edit' update must be a mapping")
        for edit_key in edit_map:
            if edit_key not in _EDITABLE_HUMAN_REVIEW_FIELDS:
                raise MetadataOwnershipError(
                    f"Stage 'human_review' cannot edit immutable or unknown field '{edit_key}'"
                )
        if "title" in edit_map:
            raw_t = edit_map["title"]
            if raw_t is not None and type(raw_t) is not str:
                raise ValueError("title must be a string or None")
            cur_title = raw_t.strip() or None if isinstance(raw_t, str) else None
        if "relations" in edit_map:
            raw_r = edit_map["relations"]
            if not isinstance(raw_r, (list, tuple)):
                raise ValueError("relations must be a sequence of strings")
            cur_relations = _dedupe_non_empty(raw_r)
        if "tags" in edit_map:
            raw_tags = edit_map["tags"]
            if not isinstance(raw_tags, (list, tuple)):
                raise ValueError("tags must be a sequence of strings")
            cur_tags = _dedupe_tags(raw_tags)
        if "related_concepts" in edit_map:
            raw_rc = edit_map["related_concepts"]
            if not isinstance(raw_rc, (list, tuple)):
                raise ValueError("related_concepts must be a sequence of strings")
            cur_related = _dedupe_non_empty(raw_rc)
        if "alternative_title" in edit_map:
            raw_at = edit_map["alternative_title"]
            if raw_at is not None and type(raw_at) is not str:
                raise ValueError("alternative_title must be a string or None")
            cur_alt_title = raw_at.strip() or None if isinstance(raw_at, str) else None
        if "open_questions" in edit_map:
            raw_oq = edit_map["open_questions"]
            if not isinstance(raw_oq, (list, tuple)):
                raise ValueError("open_questions must be a sequence of strings")
            cur_open_questions = _dedupe_non_empty(raw_oq)
        if "origin_kind" in edit_map:
            ok = edit_map["origin_kind"]
            if type(ok) is not str or ok not in ALLOWED_ORIGIN_KINDS:
                raise ValueError("origin_kind must be Personal, External, or Unknown")
            cur_origin_kind = ok  # type: ignore[assignment]
            if cur_origin_kind != "External":
                cur_origin_source = None
        if "origin_source" in edit_map:
            osrc = edit_map["origin_source"]
            if osrc is not None and type(osrc) is not str:
                raise ValueError("origin_source must be a string or None")
            cur_origin_source = (
                osrc.strip() or None
                if (isinstance(osrc, str) and cur_origin_kind == "External")
                else None
            )
        if "registration_date" in edit_map:
            rd = edit_map["registration_date"]
            if rd is None or (type(rd) is str and not rd.strip()):
                cur_reg_date = None
            else:
                parsed_rd = _parse_iso_date(rd)
                if parsed_rd is None:
                    raise ValueError("registration_date must be a valid ISO YYYY-MM-DD date or None")
                cur_reg_date = parsed_rd

    return replace(
        metadata,
        title=cur_title,
        relations=cur_relations,
        tags=cur_tags,
        origin_kind=cur_origin_kind,
        origin_source=cur_origin_source,
        registration_date=cur_reg_date,
        related_concepts=cur_related,
        alternative_title=cur_alt_title,
        open_questions=cur_open_questions,
        pending_suggestions=tuple(cur_pending),
    )


def render_metadata_block(
    metadata: NoteMetadata,
    staging_language: StagingLanguage = "fa",
) -> str:
    """Render ``NoteMetadata`` in a single language (``staging_language``: ``"fa"`` or ``"en"``).

    Never mixes languages. Preserves declared titles, sources, and values
    verbatim. Omits empty optional sections. Always emits Origin / منشأ.
    Not wired to Staging output in this substage.
    """
    if not isinstance(metadata, NoteMetadata):
        raise TypeError("metadata must be a NoteMetadata")
    if type(staging_language) is not str or staging_language not in ALLOWED_STAGING_LANGUAGES:
        raise ValueError(f"staging_language must be 'fa' or 'en', got {staging_language!r}")
    labels = _METADATA_LABELS_BY_LANG[staging_language]
    sections: list[str] = []

    if metadata.relations:
        links = "\n".join(f"[[{link}]]" for link in metadata.relations)
        sections.append(f"{labels['relations']}:\n{links}")

    if metadata.tags:
        tag_line = " ".join(f"#{tag.lstrip('#')}" for tag in metadata.tags if tag.lstrip("#"))
        if tag_line:
            sections.append(f"{labels['tags']}:\n{tag_line}")

    if metadata.origin_kind == "External" and metadata.origin_source:
        origin_line = f"{labels['origin_external_prefix']}{metadata.origin_source}"
    elif metadata.origin_kind == "Personal":
        origin_line = labels["origin_personal"]
    else:
        origin_line = labels["origin_unknown"]
    sections.append(f"{labels['origin']}:\n{origin_line}")

    if metadata.registration_date:
        sections.append(f"{labels['registration_date']}:\n{metadata.registration_date}")

    if metadata.related_concepts:
        concepts = "\n".join(metadata.related_concepts)
        sections.append(f"{labels['related_concepts']}:\n{concepts}")

    if metadata.alternative_title:
        sections.append(f"{labels['alternative_title']}:\n{metadata.alternative_title}")

    if metadata.open_questions:
        questions = "\n".join(metadata.open_questions)
        sections.append(f"{labels['open_questions']}:\n{questions}")

    return "\n\n".join(sections)


def _frontmatter_list(value: Any, *, strip_hash: bool = False) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [part.strip() for part in re.split(r"[,;\n]", value) if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = [item for item in value if type(item) is str]
    else:
        return ()
    return _dedupe_tags(items) if strip_hash else _dedupe_non_empty(items)


def _extract_note_metadata(
    *,
    parsed: Any = None,
    input_id: str = "",
    input_hash: str = "",
    source_type: str = "",
    reader_id: str = "",
    chunk_count: int | None = None,
    registration_date: str | None = None,
) -> NoteMetadata:
    title: str | None = None
    relations: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    raw_origin: Any = ""
    declared_date: Any = None
    has_declared_date = False
    related_concepts: tuple[str, ...] = ()
    alternative_title: str | None = None
    open_questions: tuple[str, ...] = ()

    if parsed is not None:
        p_title = getattr(parsed, "title", "")
        if type(p_title) is str and p_title.strip():
            title = p_title.strip()

        p_relations = getattr(parsed, "relations", ())
        relations = _dedupe_non_empty(p_relations)

        p_tags = getattr(parsed, "tags", ())
        tags = _dedupe_tags(p_tags)

        p_origin = getattr(parsed, "origin", "")
        if type(p_origin) is str and p_origin.strip():
            raw_origin = p_origin.strip()

        p_related = getattr(parsed, "related_concepts", ())
        related_concepts = _dedupe_non_empty(p_related)

        p_alt = getattr(parsed, "alternative_title", "")
        if type(p_alt) is str and p_alt.strip():
            alternative_title = p_alt.strip()

        p_open_q = getattr(parsed, "open_questions", ())
        open_questions = _dedupe_non_empty(p_open_q)

        p_reg = getattr(parsed, "registration_date", "")
        if type(p_reg) is str and p_reg.strip():
            declared_date = p_reg.strip()
            has_declared_date = True

        fm = getattr(parsed, "frontmatter", None)
        if type(fm) is dict:
            if not relations:
                for key in ("relations", "relation"):
                    if key in fm:
                        relations = _frontmatter_list(fm[key])
                        if relations:
                            break
            if not tags and "tags" in fm:
                tags = _frontmatter_list(fm["tags"], strip_hash=True)
            if not raw_origin and "origin" in fm:
                raw_origin = fm["origin"]
            if not related_concepts:
                for key in ("also_related_to", "related_concepts"):
                    if key in fm:
                        related_concepts = _frontmatter_list(fm[key])
                        if related_concepts:
                            break
            if not alternative_title and "alternative_title" in fm:
                fm_alt = fm["alternative_title"]
                if type(fm_alt) is str and fm_alt.strip():
                    alternative_title = fm_alt.strip()
            if not open_questions and "open_questions" in fm:
                open_questions = _frontmatter_list(fm["open_questions"])
            if not has_declared_date and "registration_date" in fm:
                fm_date = fm["registration_date"]
                if fm_date is not None and not (type(fm_date) is str and not fm_date.strip()):
                    declared_date = fm_date
                    has_declared_date = True

    origin_kind, origin_source = parse_origin(raw_origin)
    resolved_date, invalid_declared = _resolve_registration_date(
        declared_date,
        has_declared_value=has_declared_date,
        caller_date=registration_date,
    )

    resolved_chunk_count = (
        chunk_count
        if (chunk_count is not None and type(chunk_count) is int and chunk_count >= 0)
        else None
    )

    return NoteMetadata(
        input_id=str(input_id or ""),
        input_hash=str(input_hash or ""),
        source_type=str(source_type or ""),
        reader_id=str(reader_id or ""),
        title=title,
        relations=relations,
        tags=tags,
        origin_kind=origin_kind,
        origin_source=origin_source,
        registration_date=resolved_date,
        invalid_declared_date=invalid_declared,
        related_concepts=related_concepts,
        alternative_title=alternative_title,
        open_questions=open_questions,
        chunk_count=resolved_chunk_count,
    )


class MetadataExtractor:
    """Deterministically extracts file-level and structured note metadata."""

    def extract_structured(
        self,
        *,
        parsed: Any = None,
        input_id: str = "",
        input_hash: str = "",
        source_type: str = "",
        reader_id: str = "",
        chunk_count: int | None = None,
        registration_date: str | None = None,
        require_provenance: bool = False,
    ) -> NoteMetadata:
        clean_id = input_id.strip() if type(input_id) is str else ""
        clean_hash = input_hash.strip() if type(input_hash) is str else ""
        if require_provenance and (not clean_id or not clean_hash):
            missing = []
            if not clean_id:
                missing.append("input_id")
            if not clean_hash:
                missing.append("input_hash")
            raise MetadataExtractionError(
                f"Missing required provenance field(s): {', '.join(missing)}",
                error_code="missing_input_provenance",
                source_type=str(source_type or ""),
                reader_id=str(reader_id or ""),
            )
        return _extract_note_metadata(
            parsed=parsed,
            input_id=clean_id,
            input_hash=clean_hash,
            source_type=source_type,
            reader_id=reader_id,
            chunk_count=chunk_count,
            registration_date=registration_date,
        )

    def extract(
        self,
        source: str,
        reader: str = "",
        chunk_count: int | None = None,
        input_id: str = "",
        input_hash: str = "",
        parsed: Any = None,
        registration_date: str | None = None,
        source_type: str = "",
        reader_id: str = "",
        require_provenance: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        resolved_reader_id = str(reader_id or extra.get("reader_id") or "")
        resolved_source_type = str(source_type or extra.get("source_type") or "")
        note_meta = self.extract_structured(
            parsed=parsed,
            input_id=input_id,
            input_hash=input_hash,
            source_type=resolved_source_type,
            reader_id=resolved_reader_id,
            chunk_count=chunk_count,
            registration_date=registration_date,
            require_provenance=require_provenance,
        )
        summary = build_metadata_audit_summary(note_meta)

        path = Path(source)
        meta: dict[str, Any] = {
            "source": str(source),
            "file_name": path.name,
            "extension": path.suffix,
        }
        if reader:
            meta["reader"] = str(reader)
        if chunk_count is not None and chunk_count > 0:
            meta["chunk_count"] = int(chunk_count)
        if input_id:
            meta["input_id"] = str(input_id)
        if input_hash:
            meta["input_hash"] = str(input_hash)
        if resolved_reader_id:
            meta["reader_id"] = resolved_reader_id
        if resolved_source_type:
            meta["source_type"] = resolved_source_type
        for k, v in extra.items():
            if v is not None and k not in meta:
                meta[k] = v
        meta["note_metadata"] = note_meta.to_dict()
        meta["metadata_summary"] = summary.to_dict()
        return meta
