"""Input stage contract and processing exports."""
from .processor import (
    ACCEPTED_SOURCE_TYPES,
    DEFAULT_MIN_LETTERS,
    MAX_INPUT_ID_LENGTH,
    MAX_TEXT_BYTES,
    InputEvaluationResult,
    InputOutcome,
    InputProvenance,
    InputValidationResult,
    build_unsupported_source_result,
    count_letters,
    count_tokens,
    is_supported_source_type,
    is_valid_input_id,
    process_input,
    record_input_failure_audit,
)

__all__ = [
    "ACCEPTED_SOURCE_TYPES",
    "DEFAULT_MIN_LETTERS",
    "MAX_INPUT_ID_LENGTH",
    "MAX_TEXT_BYTES",
    "InputEvaluationResult",
    "InputOutcome",
    "InputProvenance",
    "InputValidationResult",
    "build_unsupported_source_result",
    "count_letters",
    "count_tokens",
    "is_supported_source_type",
    "is_valid_input_id",
    "process_input",
    "record_input_failure_audit",
]

