"""Input stage contract and processing exports."""
from .processor import (
    ACCEPTED_SOURCE_TYPES,
    DEFAULT_MIN_LETTERS,
    MAX_TEXT_BYTES,
    InputEvaluationResult,
    InputOutcome,
    InputProvenance,
    InputValidationResult,
    count_letters,
    count_tokens,
    process_input,
    record_input_failure_audit,
)

__all__ = [
    "ACCEPTED_SOURCE_TYPES",
    "DEFAULT_MIN_LETTERS",
    "MAX_TEXT_BYTES",
    "InputEvaluationResult",
    "InputOutcome",
    "InputProvenance",
    "InputValidationResult",
    "count_letters",
    "count_tokens",
    "process_input",
    "record_input_failure_audit",
]

