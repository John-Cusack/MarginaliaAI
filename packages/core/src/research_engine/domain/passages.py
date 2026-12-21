"""Passage and search domain types."""

from __future__ import annotations

import calendar
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from research_engine.domain.assessments import TranscriptionReport
from research_engine.domain.common import FusionMode
from research_engine_sdk import PassageDraft as PassageDraft


class Passage(BaseModel):
    """A chunk of a document — the unit of retrieval."""

    id: UUID
    document_id: UUID
    position: int
    char_start: int | None = None
    char_end: int | None = None
    locator: dict[str, Any] = Field(default_factory=dict)
    text: str
    token_count: int | None = None
    chunker: str
    chunker_version: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    #: The structural node containing this passage, when the document has a
    #: tree. None for corpora ingested before nodes existed.
    node_id: UUID | None = None
    content_hash: bytes
    created_at: datetime




class PassageWindow(BaseModel):
    """The expanded read of a hit — more than matched, bounded by structure.

    Not what was ranked. The chunk is, and it is still on the hit as ``text``.
    This is what a person or an agent should *read*: a chunk boundary is where
    the ingester happened to cut, which in a lexicon lands mid-definition and in
    a monograph mid-argument.

    Keeps the same invariant ``PassageDraft`` keeps —
    ``text == canonical_text[char_start:char_end]`` — so a window can be quoted
    and re-located exactly like a passage can.
    """

    text: str
    char_start: int
    char_end: int
    #: How the boundaries were chosen. ``node`` means the window *is* one
    #: structural node and `read_node` would add nothing; anything else means it
    #: is a slice and reading the node would give more.
    source: Literal["node", "node_window", "document_window", "passage"]
    #: The node that bounded the window — not always the passage's own node. A
    #: node narrower than the chunk gets widened inside its parent instead.
    node_id: UUID | None = None
    #: Ancestor titles, root first. The citation for this window.
    breadcrumb: list[str] = Field(default_factory=list)
    #: Measured on the returned text, not on the estimate that sized it.
    approx_tokens: int
    #: The transcription assessment over the *window's* interval, which can
    #: reach marks the matched chunk does not. None when not looked up.
    transcription: TranscriptionReport | None = None


class HitSource(BaseModel):
    """What a hit is cited from — the citation draft for a search result.

    A hit without offsets (`has_offsets` false) or without canonical text is
    not a citation draft: there is nothing to verify a quotation against.
    """

    document_title: str | None = None
    #: The bibliographic join, once a pack writes it at ingest. None until then.
    edition_key: str | None = None
    #: `documents.metadata.edition`, when a pack wrote one.
    edition: str | None = None
    #: `document_texts.parser_version`. None when there is no canonical text.
    parser_version: str | None = None
    has_canonical_text: bool = False
    #: The passage row carries `char_start`/`char_end`. Rows from older
    #: chunkers can lack them, and a hit without offsets cannot be cited.
    has_offsets: bool = False


class PassageHit(BaseModel):
    """A passage returned by search with scores."""

    passage_id: UUID
    document_id: UUID
    score: float
    score_breakdown: ScoreBreakdown | None = None
    source: HitSource | None = None
    #: The chunk that actually matched — what was embedded, ranked and reranked.
    #: Quote this. Read ``window``.
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    locator: dict[str, Any] = Field(default_factory=dict)
    #: The chunk's span in the document's canonical text. Carried so a caller can
    #: widen a hit without re-reading the row; ``None`` on passages written
    #: before offsets were required.
    char_start: int | None = None
    char_end: int | None = None
    node_id: UUID | None = None
    #: ``None`` when the document has no canonical text to widen into, or the
    #: passage has no offsets to widen from.
    window: PassageWindow | None = None
    #: The transcription assessment over the chunk's interval: whether its
    #: text was assessed, and every mark it touches. None when the passage
    #: has no offsets or the service has no assessment store.
    transcription: TranscriptionReport | None = None


class ScoreBreakdown(BaseModel):
    """Breakdown of how the score was computed."""

    vector: float | None = None
    keyword: float | None = None
    rerank: float | None = None
    rrf: float | None = None


class SearchQuery(BaseModel):
    """Search query with filters and hybrid options."""

    text: str
    filters: SearchFilters | None = None
    k: int = 20
    k_vec: int = 100
    k_kw: int = 100
    fusion_mode: FusionMode = FusionMode.rrf
    alpha: float = 0.5
    rerank: bool = True
    rerank_n: int = 30


_PERIOD = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")


def date_bound(value: str | date | datetime, *, end: bool = False) -> datetime:
    """The instant a date-range bound stands for.

    A bound names a year, a month, a day or an instant: ``1806``, ``1806-10``,
    ``1806-10-14`` or an ISO timestamp. As a start it is the first instant of
    that period and as an end the last, so a range ending ``1806-10-20``
    includes a letter written on the 20th — whose own date runs to the end of
    that day. A timestamp without a zone is read as UTC.

    The database compares these against ``timestamptz`` columns, and a bound
    handed over as text was never cast: every date-filtered search failed with
    ``operator does not exist: timestamp with time zone >= character varying``.

    Raises:
        ValueError: the value is none of those, or names a day that does not
            exist.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        value = value.isoformat()
    text = str(value).strip()
    try:
        if match := _PERIOD.fullmatch(text):
            year, month, day = (int(g) if g else None for g in match.groups())
            first = datetime(year, month or 1, day or 1, tzinfo=UTC)
            if not end:
                return first
            if day is not None:
                following = first + timedelta(days=1)
            elif month is not None:
                following = first + timedelta(days=calendar.monthrange(year, month)[1])
            else:
                following = first.replace(year=year + 1)
            return following - timedelta(microseconds=1)
        moment = datetime.fromisoformat(text)
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f"{value!r} is not a date: use a year, month, day or ISO timestamp, "
            f"such as 1806, 1806-10 or 1806-10-14"
        ) from exc
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


class SearchFilters(BaseModel):
    """Filters for narrowing search results.

    ``date_range_start`` / ``date_range_end`` take a year, month, day or ISO
    timestamp (see `date_bound`). A passage's date is that of its section when
    the section states one — a letter in a bound volume of correspondence — and
    its document's otherwise.
    """

    document_types: list[str] | None = None
    date_range_start: str | None = None
    date_range_end: str | None = None
    author_entity_id: UUID | None = None
    recipient_entity_id: UUID | None = None
    mentions_entity_ids: list[UUID] | None = None
    metadata: dict[str, Any] | None = None
    language: str | None = None
    extensions: dict[str, Any] | None = None
    extension_logic: Literal["and", "or"] = "and"

    @field_validator("date_range_start", "date_range_end", mode="before")
    @classmethod
    def _bound_is_a_date(cls, value: Any) -> Any:
        """Refuse a bound here, by name, rather than as a database error mid-search."""
        if value is None:
            return None
        if isinstance(value, date):
            return value.isoformat()
        if not isinstance(value, str):
            raise ValueError(f"{value!r} is not a date")
        date_bound(value)
        return value.strip()


class SearchResult(BaseModel):
    """Result of a search operation."""

    hits: list[PassageHit]
    total_candidates: int
    applied_filters: dict[str, Any] = Field(default_factory=dict)
    #: Stages that were skipped because a backend was unreachable, e.g.
    #: ``["rerank_unavailable"]``. Empty means the search ran in full.
    #:
    #: This exists so that degrading is never silent. Reranking is 99.4% of
    #: query latency, so when the GPU host is down the only sensible thing is to
    #: return fused results without it — but results ordered by RRF alone are
    #: measurably different from reranked ones, and a researcher comparing
    #: today's hits against last week's deserves to know which they are looking
    #: at rather than inferring it from a mood.
    degraded: list[str] = Field(default_factory=list)
    #: One sentence per entry in `degraded`, in the same order: why that stage
    #: was skipped and what would restore it ("run `research-engine models
    #: pull`", "the GPU host is asleep"). A marker says that quality dropped; a
    #: note says what to do about it, which is what the agent relays.
    notes: list[str] = Field(default_factory=list)
