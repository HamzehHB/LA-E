from dataclasses import dataclass, field
from typing import Any


@dataclass
class ParsedNote:

    note_type: str

    title: str

    body: str

    relations: list[str] = field(default_factory=list)

    tags: list[str] = field(default_factory=list)

    additional_notes: str = ""

    open_questions: list[str] = field(default_factory=list)

    origin: str = ""

    status: str = ""

    conflicts: list[str] = field(default_factory=list)

    frontmatter: dict[str, Any] = field(default_factory=dict)

    headings: list[tuple[int, str]] = field(default_factory=list)

    structural_issues: list[str] = field(default_factory=list)

    related_concepts: list[str] = field(default_factory=list)

    alternative_title: str = ""

    registration_date: str = ""
