"""Input stage processing, validation, provenance, safety boundaries, and evaluation.

The Input stage is the authoritative entry milestone of the LivingAuthenticity workflow.
It enforces:
1. Source selection: accepts only explicitly approved interactive sources (currently 'chat_input').
2. Type determination: resolves content type as 'text'.
3. Structural validation: non-empty, within size bounds (MAX_TEXT_BYTES = 1_000_000), valid UTF-8, no raw control chars.
4. Meaningful research content: deterministic detection of punctuation-only, repeated-character spam, and fragment noise.
5. Clarification: surfaces ambiguous single-token inputs as NEEDS_CLARIFICATION rather than presuming intent.
6. Provenance & Identification: assigns stable input_id, computes input_hash (sha256), records metadata.
7. Safety checks: verifies operating mode and path boundaries without reading arbitrary files or bypassing guards.
8. Audit privacy: never persists raw private input text into the audit log.
"""
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import hashlib
import re
from typing import TypeGuard
import unicodedata
import uuid

from src.living_authenticity.knowledge.governance.audit.clock import local_now_iso
from src.living_authenticity.knowledge.modes import OPERATING_MODES

ACCEPTED_SOURCE_TYPES = frozenset({"chat_input"})
ACCEPTED_INPUT_TYPES = frozenset({"text"})
SOURCE_ALLOWED_INPUT_TYPES: dict[str, frozenset[str]] = {
    "chat_input": frozenset({"text"}),
}
MAX_TEXT_BYTES = 1_000_000
MAX_INPUT_ID_LENGTH = 64
MAX_SOURCE_TYPE_LENGTH = 64
MAX_INPUT_TYPE_LENGTH = 64
DEFAULT_MIN_LETTERS = 50
_INTERNAL_INPUT_ID_SENTINELS = frozenset({
    "inp-invalid",
    "inp-cancelled",
    "inp-empty",
    "inp-encoding-err",
    "inp-control-err",
    "inp-oversized",
})
# U+0640 ARABIC TATWEEL is a visual elongation glyph, not an authentic letter.
# Other Unicode Lm modifier letters (across Latin, CJK, phonetic scripts, etc.) remain counted.
EXCLUDED_LETTER_CODEPOINTS = frozenset({"\u0640"})


def is_supported_source_type(value: object) -> TypeGuard[str]:
    """Return True iff value is an explicitly supported Stage 1 input source."""
    return isinstance(value, str) and value in ACCEPTED_SOURCE_TYPES


def is_valid_input_id(value: object) -> TypeGuard[str]:
    """Return True iff value satisfies the Stage 1 input_id contract (Option A).

    Preserves the caller-supplied ``inp-`` prefix convention while rejecting:
    non-strings, leading/trailing/embedded whitespace, missing ``inp-`` prefix,
    bare ``"inp-"``, values longer than MAX_INPUT_ID_LENGTH (64), internal error
    sentinels, colon delimiters, and ASCII control characters.
    """
    if not isinstance(value, str):
        return False
    if value != value.strip():
        return False
    if not value.startswith("inp-") or len(value) <= 4:
        return False
    if len(value) > MAX_INPUT_ID_LENGTH:
        return False
    if value in _INTERNAL_INPUT_ID_SENTINELS:
        return False
    if ":" in value:
        return False
    for ch in value:
        if ch.isspace():
            return False
        code = ord(ch)
        if code < 32 or code == 127:
            return False
    return True


def _sanitize_source_type(value: object, max_length: int = MAX_SOURCE_TYPE_LENGTH) -> str:
    """Sanitize and length-bound an untrusted source_type value for logs, events, and audits."""
    from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

    if value is None:
        return "none"
    if not isinstance(value, str):
        return f"invalid_type_{type(value).__name__}"[:max_length]
    cleaned = sanitize_diagnostic_text(value).strip()
    if not cleaned:
        return "empty"
    cleaned = re.sub(r"[:\s]+", "_", cleaned)
    cleaned = cleaned[:max_length]
    return cleaned or "empty"


def is_supported_input_type(value: object) -> TypeGuard[str]:
    """Return True iff value is an explicitly supported Stage 1 input type."""
    return isinstance(value, str) and value in ACCEPTED_INPUT_TYPES


def is_input_type_allowed_for_source(source_type: object, input_type: object) -> bool:
    """Return True iff input_type is explicitly permitted for source_type."""
    return (
        is_supported_source_type(source_type)
        and is_supported_input_type(input_type)
        and input_type in SOURCE_ALLOWED_INPUT_TYPES.get(source_type, frozenset())
    )


def _sanitize_input_type(value: object, max_length: int = MAX_INPUT_TYPE_LENGTH) -> str:
    """Sanitize and length-bound an untrusted input_type value for logs, events, and audits."""
    from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

    if value is None:
        return "none"
    if not isinstance(value, str):
        return f"invalid_type_{type(value).__name__}"[:max_length]
    cleaned = sanitize_diagnostic_text(value).strip()
    if not cleaned:
        return "empty"
    cleaned = re.sub(r"[:\s]+", "_", cleaned)
    cleaned = cleaned[:max_length]
    return cleaned or "empty"


def build_unsupported_input_type_result(
    input_type: object,
    source_type: object = "chat_input",
    operating_mode: object = "personal_vault",
    input_text: object = None,
    input_id: object = None,
    run_id: str = "",
    max_bytes: int = MAX_TEXT_BYTES,
) -> "InputEvaluationResult":
    """Construct a fail-closed InputEvaluationResult for an unsupported input_type.

    Never fabricates ``"inp-invalid"``, never leaks raw input text, and only hashes
    bounded UTF-8 text when within ``max_bytes``.
    """
    safe_type = _sanitize_input_type(input_type)
    safe_source = (
        source_type
        if is_supported_source_type(source_type)
        else _sanitize_source_type(source_type)
    )
    content_hash = ""
    if isinstance(input_text, str) and input_text:
        try:
            encoded = input_text.encode("utf-8")
            if len(encoded) <= max_bytes:
                content_hash = hashlib.sha256(encoded).hexdigest()
        except UnicodeEncodeError:
            content_hash = ""

    resolved_input_id = f"inp-{content_hash[:12]}" if content_hash else ""

    reason = f"unsupported input_type '{safe_type}': only 'text' is currently accepted"
    return InputEvaluationResult(
        outcome=InputOutcome.REJECTED,
        valid=False,
        can_proceed=False,
        input_id=resolved_input_id,
        run_id=run_id,
        source_type=safe_source,
        operating_mode=str(operating_mode),
        content_type=safe_type,
        validation_status="invalid",
        classification_category="structural_invalidity",
        reason=reason,
        error_code="unsupported_input_type",
        message_key="input.error.unsupported_input_type",
        recovery_options=(),
        suggested_action="",
        content_hash=content_hash,
    )


def build_unsupported_source_result(
    source_type: object,
    operating_mode: object = "personal_vault",
    input_text: object = None,
    input_id: object = None,
    run_id: str = "",
    max_bytes: int = MAX_TEXT_BYTES,
) -> "InputEvaluationResult":
    """Construct a fail-closed InputEvaluationResult for an unsupported source_type.

    Never fabricates ``"inp-invalid"``, never leaks raw input text, and only hashes
    bounded UTF-8 text when within ``max_bytes``.
    """
    safe_source = _sanitize_source_type(source_type)
    content_hash = ""
    if isinstance(input_text, str) and input_text:
        try:
            encoded = input_text.encode("utf-8")
            if len(encoded) <= max_bytes:
                content_hash = hashlib.sha256(encoded).hexdigest()
        except UnicodeEncodeError:
            content_hash = ""

    resolved_input_id = f"inp-{content_hash[:12]}" if content_hash else ""

    reason = f"unsupported source_type '{safe_source}': only 'chat_input' is currently accepted"
    return InputEvaluationResult(
        outcome=InputOutcome.REJECTED,
        valid=False,
        can_proceed=False,
        input_id=resolved_input_id,
        run_id=run_id,
        source_type=safe_source,
        operating_mode=str(operating_mode),
        content_type="",
        validation_status="invalid",
        classification_category="structural_invalidity",
        reason=reason,
        error_code="unsupported_source_type",
        message_key="input.error.unsupported_source",
        recovery_options=(),
        suggested_action="",
        content_hash=content_hash,
    )


def build_client_input_id_rejected_result(
    source_type: object = "chat_input",
    input_type: object = "text",
    operating_mode: object = "personal_vault",
    input_text: object = None,
    run_id: str = "",
    max_bytes: int = MAX_TEXT_BYTES,
) -> "InputEvaluationResult":
    """Construct a fail-closed InputEvaluationResult when a client supplies input_id.

    The backend is the exclusive authority for deriving ``inp-<sha256[:12]>``.
    Never echoes or preserves the client-supplied ``input_id`` and never leaks raw text.
    """
    safe_source = (
        source_type
        if is_supported_source_type(source_type)
        else _sanitize_source_type(source_type)
    )
    safe_type = (
        input_type
        if is_supported_input_type(input_type)
        else _sanitize_input_type(input_type)
    )
    content_hash = ""
    if isinstance(input_text, str) and input_text:
        try:
            encoded = input_text.encode("utf-8")
            if len(encoded) <= max_bytes:
                content_hash = hashlib.sha256(encoded).hexdigest()
        except UnicodeEncodeError:
            content_hash = ""

    resolved_input_id = f"inp-{content_hash[:12]}" if content_hash else ""
    reason = "client-supplied input_id is not allowed; input_id is derived exclusively by the backend"
    return InputEvaluationResult(
        outcome=InputOutcome.REJECTED,
        valid=False,
        can_proceed=False,
        input_id=resolved_input_id,
        run_id=run_id,
        source_type=safe_source,
        operating_mode=str(operating_mode),
        content_type=safe_type,
        validation_status="invalid",
        classification_category="structural_invalidity",
        reason=reason,
        error_code="client_input_id_not_allowed",
        message_key="input.error.client_input_id_not_allowed",
        recovery_options=(),
        suggested_action="",
        content_hash=content_hash,
    )


def build_invalid_source_mode_result(
    source_mode: object,
    source_type: object = "chat_input",
    input_type: object = "text",
    input_text: object = None,
    run_id: str = "",
    max_bytes: int = MAX_TEXT_BYTES,
) -> "InputEvaluationResult":
    """Construct a fail-closed InputEvaluationResult for an invalid source_mode.

    Never leaks raw input text, bounds/sanitizes the supplied mode label, and
    only hashes bounded UTF-8 text when within ``max_bytes``.
    """
    safe_mode = _sanitize_source_type(source_mode)
    safe_source = (
        source_type
        if is_supported_source_type(source_type)
        else _sanitize_source_type(source_type)
    )
    safe_type = (
        input_type
        if is_supported_input_type(input_type)
        else _sanitize_input_type(input_type)
    )
    content_hash = ""
    if isinstance(input_text, str) and input_text:
        try:
            encoded = input_text.encode("utf-8")
            if len(encoded) <= max_bytes:
                content_hash = hashlib.sha256(encoded).hexdigest()
        except UnicodeEncodeError:
            content_hash = ""

    resolved_input_id = f"inp-{content_hash[:12]}" if content_hash else ""
    reason = f"source_mode must be one of: personal_vault, examples (got '{safe_mode}')"
    return InputEvaluationResult(
        outcome=InputOutcome.REJECTED,
        valid=False,
        can_proceed=False,
        input_id=resolved_input_id,
        run_id=run_id,
        source_type=safe_source,
        operating_mode=safe_mode,
        content_type=safe_type,
        validation_status="invalid",
        classification_category="structural_invalidity",
        reason=reason,
        error_code="invalid_source_mode",
        message_key="input.error.invalid_mode",
        recovery_options=(),
        suggested_action="",
        content_hash=content_hash,
    )


def count_letters(text: str) -> int:
    """Count authentic Unicode letters (NFC-normalized category L, excluding U+0640 Tatweel)."""
    if not isinstance(text, str):
        return 0
    normalized = unicodedata.normalize("NFC", text)
    return sum(
        1
        for ch in normalized
        if unicodedata.category(ch).startswith("L") and ch not in EXCLUDED_LETTER_CODEPOINTS
    )


def count_tokens(text: str) -> int:
    """Count textual tokens (words/lexemes, including Persian with ZWNJ) in text."""
    if not isinstance(text, str):
        return 0
    return len(re.findall(r"[\w\u200c]+", text, flags=re.UNICODE))


class InputOutcome(str, Enum):
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    STOPPED = "STOPPED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class InputProvenance:
    """Provenance and identification metadata for submitted input."""

    input_id: str
    input_hash: str
    source_type: str
    resolved_type: str
    byte_length: int
    char_length: int
    timestamp: str
    operating_mode: str
    run_id: str = ""
    input_type: str = ""


@dataclass(frozen=True)
class InputEvaluationResult:
    """Authoritative evaluation, validation, and safety outcome for the Input stage."""

    outcome: InputOutcome
    valid: bool
    can_proceed: bool
    input_id: str
    run_id: str = ""
    source_type: str = "chat_input"
    operating_mode: str = "examples"
    content_type: str = "text"
    validation_status: str = "valid"
    classification_category: str = "research_input"
    error_code: str = ""
    reason: str = ""
    message_key: str = ""
    recovery_options: tuple[str, ...] = ()
    suggested_action: str = ""
    content_hash: str = ""
    provenance: InputProvenance | None = None


# Backward-compatible alias for existing consumers
InputValidationResult = InputEvaluationResult


def _is_punctuation_or_symbol_only(text: str) -> bool:
    """Return True if text contains only punctuation, symbols, Tatweel, or whitespace (no letters or digits)."""
    stripped = text.strip()
    if not stripped:
        return False
    for ch in stripped:
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N") and ch not in EXCLUDED_LETTER_CODEPOINTS:
            return False
    return True


def _is_repeated_char_spam(text: str) -> bool:
    """Detect repeated character spam (e.g. 'aaaaaaaaaa', 'سسسسسسسسسسس', '1111111111111')."""
    compact = "".join(text.split())
    if len(compact) >= 10:
        distinct = set(compact)
        if len(distinct) == 1:
            return True
        if len(distinct) <= 2 and len(compact) >= 14:
            return True
    match = re.search(r"(.)\1{11,}", text)
    if match and len(compact) > 0 and (len(match.group(0)) / len(compact)) >= 0.7:
        return True
    return False


def _is_repeated_fragment_noise(text: str) -> bool:
    """Detect repeated fragment noise / keyboard mashing (e.g. 'asdfasdfasdfasdf', 'qwertyqwertyqwerty')."""
    compact = "".join(text.split())
    if len(compact) < 10:
        return False
    for k in range(2, 9):
        if len(compact) >= 3 * k:
            reps = len(compact) // k
            if reps >= 3:
                pattern = compact[:k]
                if pattern * reps == compact[:reps * k] and (reps * k) / len(compact) >= 0.8:
                    return True
    return False


def _is_ambiguous_single_token(text: str) -> bool:
    """Detect isolated single character or ambiguous minimal token (e.g. 'a', 'x', '1', 'a.', '(x)') that requires clarification."""
    stripped = text.strip()
    if not stripped:
        return False
    if len(stripped) == 1 and (unicodedata.category(stripped)[0] in ("L", "N")):
        return True
    inner = "".join(ch for ch in stripped if unicodedata.category(ch)[0] in ("L", "N"))
    if len(inner) == 1 and len(stripped) <= 4:
        return True
    return False


def _contains_disallowed_control_chars(text: str) -> bool:
    """Check for null bytes, ASCII DEL (0x7F), or raw non-whitespace ASCII control characters."""
    for ch in text:
        code = ord(ch)
        if code == 0 or code == 127:
            return True
        if code < 32 and ch not in ("\t", "\n", "\r"):
            return True
    return False


def process_input(
    input_text: object,
    source_type: str = "chat_input",
    source_mode: str = "personal_vault",
    input_id: str | None = None,
    run_id: str = "",
    max_bytes: int = MAX_TEXT_BYTES,
    min_letters: int = DEFAULT_MIN_LETTERS,
    observer: Callable[[dict], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    input_type: object = "text",
) -> InputEvaluationResult:
    """Authoritatively evaluate and validate submitted input, enforcing safety boundaries.

    Returns an InputEvaluationResult with explicit outcome (ACCEPTED, REJECTED, NEEDS_CLARIFICATION, STOPPED).
    Only ACCEPTED allows downstream processing (can_proceed=True).
    """
    from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

    def _emit(operation: str, phase: str, message: str, extra: dict | None = None) -> None:
        if observer is None or not callable(observer):
            return
        payload = {
            "kind": "status",
            "stage": "input",
            "operation": operation,
            "phase": phase,
            "message": sanitize_diagnostic_text(message),
        }
        if run_id:
            payload["run_id"] = run_id
        if extra:
            for k, v in extra.items():
                if k not in payload:
                    payload[k] = sanitize_diagnostic_text(v) if isinstance(v, str) else v
        try:
            observer(payload)
        except Exception:
            # Observer isolation: do not let observer exceptions break input validation
            pass

    def _is_canc() -> bool:
        if should_cancel is None:
            return False
        try:
            return bool(should_cancel()) if callable(should_cancel) else bool(should_cancel)
        except Exception:
            return False

    # 1. Substage 1: source_selection
    if _is_canc():
        return InputEvaluationResult(
            outcome=InputOutcome.STOPPED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-cancelled",
            run_id=run_id,
            source_type=str(source_type),
            operating_mode=str(source_mode),
            content_type="",
            validation_status="stopped",
            classification_category="cancellation",
            reason="run cancelled by user request",
            error_code="stopped_by_user",
            message_key="ui.recovery.stoppedTitle",
            recovery_options=("fix_input", "stop"),
        )

    _emit("source_selection", "started", "selecting input source and validating operating mode")

    if not is_supported_source_type(source_type):
        rej = build_unsupported_source_result(
            source_type=source_type,
            operating_mode=source_mode,
            input_text=input_text,
            input_id=input_id,
            run_id=run_id,
            max_bytes=max_bytes,
        )
        _emit(
            "source_selection",
            "failed",
            rej.reason,
            extra={"error_code": rej.error_code, "source_type": rej.source_type},
        )
        return rej

    if not isinstance(source_mode, str) or source_mode not in OPERATING_MODES:
        _emit(
            "source_selection",
            "failed",
            f"invalid source_mode '{source_mode}': must be one of {', '.join(sorted(OPERATING_MODES))}",
            extra={"error_code": "invalid_source_mode"},
        )
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-invalid",
            run_id=run_id,
            source_type=source_type,
            operating_mode=str(source_mode),
            content_type="",
            validation_status="invalid",
            classification_category="structural_invalidity",
            reason=f"invalid source_mode '{source_mode}': must be one of {', '.join(sorted(OPERATING_MODES))}",
            error_code="invalid_source_mode",
            message_key="input.error.invalid_mode",
            recovery_options=(),
            suggested_action="",
        )

    _emit(
        "source_selection",
        "completed",
        f"source selected: {source_type} (mode: {source_mode})",
        extra={"source_type": source_type, "operating_mode": source_mode},
    )

    # 2. Substage 2: encoding_boundary
    if _is_canc():
        return InputEvaluationResult(
            outcome=InputOutcome.STOPPED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-cancelled",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_type="",
            validation_status="stopped",
            classification_category="cancellation",
            reason="run cancelled by user request",
            error_code="stopped_by_user",
            message_key="ui.recovery.stoppedTitle",
            recovery_options=("fix_input", "stop"),
        )

    _emit("encoding_boundary", "started", "verifying input type, encoding boundaries, character structure, and size limits")

    if not is_supported_input_type(input_type) or not is_input_type_allowed_for_source(source_type, input_type):
        rej = build_unsupported_input_type_result(
            input_type=input_type,
            source_type=source_type,
            operating_mode=source_mode,
            input_text=input_text,
            input_id=input_id,
            run_id=run_id,
            max_bytes=max_bytes,
        )
        _emit(
            "encoding_boundary",
            "failed",
            rej.reason,
            extra={"error_code": rej.error_code, "input_type": rej.content_type},
        )
        return rej

    if not isinstance(input_text, str):
        _emit("encoding_boundary", "failed", f"input must be a text string, got {type(input_text).__name__}", extra={"error_code": "invalid_input_type"})
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-invalid",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_type="",
            validation_status="invalid",
            classification_category="structural_invalidity",
            reason=f"input must be a text string, got {type(input_text).__name__}",
            error_code="invalid_input_type",
            message_key="input.error.invalid_type",
            recovery_options=(),
            suggested_action="",
        )

    if not input_text.strip():
        _emit("encoding_boundary", "failed", "input text is required and cannot be empty or whitespace-only", extra={"error_code": "empty_input"})
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-empty",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            validation_status="invalid",
            classification_category="structural_invalidity",
            reason="input text is required and cannot be empty or whitespace-only",
            error_code="empty_input",
            message_key="input.error.empty",
            recovery_options=(),
            suggested_action="",
        )

    try:
        encoded_bytes = input_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        _emit("encoding_boundary", "failed", f"input contains invalid character encoding: {exc}", extra={"error_code": "encoding_error"})
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-encoding-err",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            validation_status="invalid",
            classification_category="structural_invalidity",
            reason=f"input contains invalid character encoding: {exc}",
            error_code="encoding_error",
            message_key="input.error.encoding",
            recovery_options=(),
            suggested_action="",
        )

    if _contains_disallowed_control_chars(input_text):
        _emit("encoding_boundary", "failed", "input contains unsupported control characters or null bytes", extra={"error_code": "unsupported_control_chars"})
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-control-err",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            validation_status="invalid",
            classification_category="structural_invalidity",
            reason="input contains unsupported control characters or null bytes",
            error_code="unsupported_control_chars",
            message_key="input.error.control_chars",
            recovery_options=(),
            suggested_action="",
        )

    if len(encoded_bytes) > max_bytes:
        _emit("encoding_boundary", "failed", f"input text size ({len(encoded_bytes)} bytes) exceeds maximum limit ({max_bytes} bytes)", extra={"error_code": "size_limit_exceeded"})
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-oversized",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            validation_status="invalid",
            classification_category="resource_boundary_exceeded",
            reason=f"input text size ({len(encoded_bytes)} bytes) exceeds maximum limit ({max_bytes} bytes)",
            error_code="size_limit_exceeded",
            message_key="input.error.oversized",
            recovery_options=(),
            suggested_action="",
        )

    _emit(
        "encoding_boundary",
        "completed",
        f"input type verified ({input_type}); encoding verified: valid UTF-8, {len(encoded_bytes)} bytes",
        extra={"input_type": input_type},
    )

    # 3. Substage 3: provenance_id
    if _is_canc():
        return InputEvaluationResult(
            outcome=InputOutcome.STOPPED,
            valid=False,
            can_proceed=False,
            input_id=input_id or "inp-cancelled",
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            validation_status="stopped",
            classification_category="cancellation",
            reason="run cancelled by user request",
            error_code="stopped_by_user",
            message_key="ui.recovery.stoppedTitle",
            recovery_options=("fix_input", "stop"),
        )

    _emit("provenance_id", "started", "establishing content hash and stable provenance identifier")
    content_hash = hashlib.sha256(encoded_bytes).hexdigest()
    resolved_input_id = f"inp-{content_hash[:12]}"

    _emit(
        "provenance_id",
        "completed",
        f"provenance established: {resolved_input_id}",
        extra={
            "input_id": resolved_input_id,
            "input_hash": content_hash,
            "content_hash": content_hash,
        },
    )

    # 4. Substage 4: letter_count_check
    if _is_canc():
        return InputEvaluationResult(
            outcome=InputOutcome.STOPPED,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="stopped",
            classification_category="cancellation",
            reason="run cancelled by user request",
            error_code="stopped_by_user",
            message_key="ui.recovery.stoppedTitle",
            recovery_options=("fix_input", "stop"),
        )

    effective_min_letters = min_letters
    _emit("letter_count_check", "started", f"evaluating authentic letter count (threshold: {effective_min_letters} letters)")

    if _is_punctuation_or_symbol_only(input_text):
        _emit(
            "letter_count_check",
            "failed",
            "input contains only punctuation or symbols without authentic letters",
            extra={"error_code": "punctuation_only", "letter_count": 0},
        )
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="invalid",
            classification_category="punctuation_only_noise",
            reason="input contains only punctuation or symbols without textual research content",
            error_code="punctuation_only",
            message_key="input.error.punctuation_only",
            recovery_options=(),
            suggested_action="",
        )

    letter_count = count_letters(input_text)
    token_count = count_tokens(input_text)

    if _is_ambiguous_single_token(input_text):
        _emit(
            "letter_count_check",
            "failed",
            f"ambiguous single token requires clarification (letters: {letter_count})",
            extra={"error_code": "clarification_needed", "letter_count": letter_count},
        )
        return InputEvaluationResult(
            outcome=InputOutcome.NEEDS_CLARIFICATION,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="clarification_required",
            classification_category="ambiguous_input",
            reason="input is ambiguous or too brief; please provide additional context",
            error_code="clarification_needed",
            message_key="input.error.clarification_needed",
            recovery_options=(),
            suggested_action="",
        )

    if letter_count < effective_min_letters:
        _emit(
            "letter_count_check",
            "failed",
            f"insufficient letter count: {letter_count} < {effective_min_letters}",
            extra={"error_code": "insufficient_letter_count", "letter_count": letter_count},
        )
        return InputEvaluationResult(
            outcome=InputOutcome.NEEDS_CLARIFICATION,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="clarification_required",
            classification_category="insufficient_content",
            reason=(
                f"more data is needed for evaluation: minimum {effective_min_letters} authentic letters required "
                f"(found {letter_count} letters, {token_count} tokens)"
            ),
            error_code="insufficient_letter_count",
            message_key="input.error.insufficient_letters",
            recovery_options=(),
            suggested_action="",
        )

    _emit(
        "letter_count_check",
        "completed",
        f"letter count verified: {letter_count} authentic letters (threshold: {effective_min_letters})",
        extra={"letter_count": letter_count},
    )

    # 5. Substage 5: noise_defense
    if _is_canc():
        return InputEvaluationResult(
            outcome=InputOutcome.STOPPED,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="stopped",
            classification_category="cancellation",
            reason="run cancelled by user request",
            error_code="stopped_by_user",
            message_key="ui.recovery.stoppedTitle",
            recovery_options=("fix_input", "stop"),
        )

    _emit("noise_defense", "started", "analyzing text for repetitive spam and non-research noise patterns")

    if _is_repeated_char_spam(input_text):
        _emit(
            "noise_defense",
            "failed",
            "repetitive character noise detected",
            extra={"error_code": "repeated_char_noise"},
        )
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="invalid",
            classification_category="repetition_noise",
            reason="input contains repetitive character sequences without meaningful textual content",
            error_code="repeated_char_noise",
            message_key="input.error.repeated_chars",
            recovery_options=(),
            suggested_action="",
        )

    if _is_repeated_fragment_noise(input_text):
        _emit(
            "noise_defense",
            "failed",
            "repetitive fragment noise detected",
            extra={"error_code": "repeated_fragment_noise"},
        )
        return InputEvaluationResult(
            outcome=InputOutcome.REJECTED,
            valid=False,
            can_proceed=False,
            input_id=resolved_input_id,
            run_id=run_id,
            source_type=source_type,
            operating_mode=source_mode,
            content_hash=content_hash,
            validation_status="invalid",
            classification_category="fragment_noise",
            reason="input contains repetitive fragment noise without meaningful textual content",
            error_code="repeated_fragment_noise",
            message_key="input.error.repeated_fragment",
            recovery_options=(),
            suggested_action="",
        )

    _emit("noise_defense", "completed", "noise defense passed: authentic research text structure confirmed")

    # Valid research content: establish provenance and authorize entry
    provenance = InputProvenance(
        input_id=resolved_input_id,
        input_hash=content_hash,
        source_type=source_type,
        resolved_type="text",
        byte_length=len(encoded_bytes),
        char_length=len(input_text),
        timestamp=local_now_iso(),
        operating_mode=source_mode,
        run_id=run_id,
        input_type=input_type,
    )
    return InputEvaluationResult(
        outcome=InputOutcome.ACCEPTED,
        valid=True,
        can_proceed=True,
        input_id=resolved_input_id,
        run_id=run_id,
        source_type=source_type,
        operating_mode=source_mode,
        content_type=input_type,
        content_hash=content_hash,
        validation_status="valid",
        classification_category="research_input",
        provenance=provenance,
        suggested_action="proceed",
    )


def record_input_failure_audit(
    audit_writer,
    run_id: str,
    validation_result: InputEvaluationResult,
    operating_mode: str = "examples",
    input_text: object = None,
    resumed_from_run_id: str = "",
    audit_language: str = "en",
):
    """Persist an audit record for an unaccepted Input stage evaluation (REJECTED, NEEDS_CLARIFICATION, STOPPED).

    Uses AuditWriter to append to the 'failed' partition.
    Strictly preserves privacy: NEVER persists raw private input text into the audit log.
    """
    from dataclasses import replace
    from src.living_authenticity.knowledge.governance.audit.narrative import (
        generate_lifecycle_narrative,
    )
    from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
    from src.living_authenticity.localization.config import normalize_language
    from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

    lang = normalize_language(audit_language)
    safe_source = _sanitize_source_type(validation_result.source_type)
    input_hash = validation_result.content_hash
    if not input_hash and isinstance(input_text, str) and input_text:
        try:
            encoded = input_text.encode("utf-8")
            if len(encoded) <= MAX_TEXT_BYTES:
                input_hash = hashlib.sha256(encoded).hexdigest()
        except Exception:
            input_hash = ""

    real_input_id = f"inp-{input_hash[:12]}" if input_hash else ""

    query_source = f"{safe_source}:{real_input_id}" if real_input_id else safe_source
    prov_items: list[str] = [f"source_type:{safe_source}"]
    if validation_result.error_code == "unsupported_input_type":
        prov_items.append(f"input_type:{_sanitize_input_type(validation_result.content_type)}")
    elif validation_result.error_code == "invalid_input_type":
        prov_items.append("input_type:invalid_payload")
    if real_input_id:
        prov_items.append(f"input_id:{real_input_id}")
    provenance = tuple(prov_items)

    if validation_result.outcome == InputOutcome.NEEDS_CLARIFICATION:
        terminal_outcome = "input_clarification_required"
    elif validation_result.outcome == InputOutcome.STOPPED:
        terminal_outcome = "stopped_by_user"
    else:
        terminal_outcome = "input_validation_failed"

    reason_str = sanitize_diagnostic_text(validation_result.reason or "input validation rejected")
    safe_error_code = sanitize_diagnostic_text(validation_result.error_code or "")
    base_record = AuditRecord(
        record_id="aud-" + uuid.uuid4().hex[:12],
        run_id=run_id,
        operating_mode=operating_mode,
        input_hash=input_hash,
        input_hash_source="",
        query_unit_id="",
        query_source=query_source,
        query_position=0,
        proposal_action="",
        terminal_outcome=terminal_outcome,
        validation_result=safe_error_code or terminal_outcome,
        stop_reason=reason_str,
        timestamp=local_now_iso(),
        audit_phase="terminal",
        approval_approved=False,
        execution_attempted=False,
        execution_executed=False,
        errors=(reason_str,),
        provenance=provenance,
        narrative_language=lang,
        resumed_from_run_id=resumed_from_run_id,
    )
    narrative_text = generate_lifecycle_narrative(base_record, language=lang)
    record = replace(base_record, narrative=narrative_text)
    if audit_writer is not None:
        return audit_writer.append(record)
    return None
