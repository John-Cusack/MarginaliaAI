"""Transcription assessments: which parts of a canonical text are not certified.

An OCR'd book is a transcription, and a transcription can be wrong in ways a
born-digital text cannot. A reader that marks what it could not confirm hands
core a list of character spans; core keeps them against the canonical text and
reports them wherever an interval of that text is handed back: a verified
quotation, a search hit, an expanded window, a passage read in context.

Two answers must never be confused, and the report keeps them apart:

* ``assessed=False`` — nobody has vouched for this text (no assessment, an
  incomplete one, or one written against text that has since changed).
* ``assessed=True`` with no overlaps — the text was assessed and nothing in
  this interval is marked.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic needs it at runtime
from typing import Any, Literal
from uuid import UUID  # noqa: TC003 - pydantic needs it at runtime

from pydantic import BaseModel, Field

from research_engine_sdk import MarkKind as MarkKind
from research_engine_sdk import TranscriptionAssessmentDraft as TranscriptionAssessmentDraft
from research_engine_sdk import UncertainSpanDraft as UncertainSpanDraft

#: Why ``assessed`` is false, or ``assessed`` when it is true.
AssessmentStatus = Literal["assessed", "not_assessed", "incomplete", "stale"]


class UncertainSpan(BaseModel):
    """A stored mark, in half-open canonical offsets."""

    char_start: int
    char_end: int
    kind: MarkKind
    candidates: list[Any] | None = None
    reason: str | None = None


class TranscriptionAssessment(BaseModel):
    id: UUID
    document_id: UUID
    #: Hex SHA-256 of the UTF-8 canonical text the marks address.
    text_digest: str
    assessor: str
    version: str
    complete: bool
    created_at: datetime | None = None
    spans: list[UncertainSpan] = Field(default_factory=list)


class TranscriptionReport(BaseModel):
    """What the assessment says about one interval of canonical text."""

    #: True only for a complete assessment of the text as it is stored now.
    assessed: bool
    status: AssessmentStatus
    #: Every mark touching the interval. Empty when the stored assessment is
    #: stale, because its offsets address text that is no longer there.
    overlaps: list[UncertainSpan] = Field(default_factory=list)

    @classmethod
    def not_assessed(cls) -> TranscriptionReport:
        return cls(assessed=False, status="not_assessed")


def mark_touches(mark_start: int, mark_end: int, start: int, end: int) -> bool:
    """Whether a mark bears on the half-open interval ``[start, end)``.

    A non-empty mark bears on it when the two overlap. A zero-width mark (a
    gap with no placeholder text) sits *between* two characters; it bears on
    the interval when it sits anywhere from the interval's start to its end
    inclusive, because a quotation that ends where ink went unread may be
    missing its last words. Over-reporting a gap costs a glance; missing one
    costs a misquotation.
    """
    if mark_start == mark_end:
        return start <= mark_start <= end
    return mark_start < end and mark_end > start
