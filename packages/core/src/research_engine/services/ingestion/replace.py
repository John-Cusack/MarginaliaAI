"""`replace_document`: swap a document for a better transcription of itself.

A re-OCR produces a new canonical text for a book the corpus already holds,
and the old text is cited: claim anchors, work citation items and block source
links all point at `evidence.source_spans` rows addressing it. Re-ingesting
beside it would leave every citation on the worse text; deleting it would be
refused by the spans (RESTRICT) or, forced, would orphan the research.

So replacement is one operation, in one transaction, under an advisory lock on
the old document's id:

1. Ingest the new document inside the outer transaction.
2. For each span on the old document, find the corresponding occurrence in the
   new text from the quoted text *plus* its surrounding context (±200 old
   characters) and page locator. Every candidate is enumerated; only a unique
   context-consistent match is accepted. A normalized match is mapped back to
   raw offsets and the whole slice re-checked.
3. Every citer of the span (anchors, citation items, block links) is
   re-verified at the destination with its own full quote, never by searching
   elsewhere.
4. Two spans landing on the same coordinates are coalesced: citers are
   rewired onto the surviving row.
5. Spans cited by a frozen or published work revision never move — moving
   would change what a sealed revision rests on without changing its hash.
6. `ingestion_items` follow the document; extractions and mentions on the old
   passages go with them when the old document is deleted.
7. If every span moved, the old document is deleted. Otherwise it is kept,
   marked `superseded_by` the new one, and the unplaced spans are reported.

The call is idempotent by `(old_id, bundle_digest)`: the first completed
replacement is recorded with its report, and a retry returns that report.
"""

from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID  # noqa: TC003 - pydantic needs it at runtime

import sqlalchemy as sa
import structlog
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from uuid_utils import uuid7

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.schema import (
    anchors,
    block_source_links,
    citation_items,
    citation_occurrences,
    document_replacements,
    document_texts,
    documents,
    ingestion_items,
    passages,
    source_spans,
    work_blocks,
    work_revisions,
)
from research_engine.domain.errors import NotFoundError, ResearchEngineError
from research_engine.services.text.pages import PageTable
from research_engine.services.verification.quote import (
    _normalize_for_matching,
    _normalize_with_map,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.domain.assessments import TranscriptionAssessmentDraft
    from research_engine.ports.repositories import Transaction
    from research_engine.services.ingestion.orchestrator import IngestionOrchestrator

logger = structlog.get_logger()

#: Old-text characters either side of a span that a candidate must agree with.
CONTEXT_CHARS = 200
#: Similarity (0..1) of folded context a candidate needs to count as the same
#: place. A corrected transcription changes some characters around a quote;
#: a different place in the book changes nearly all of them.
MIN_CONTEXT_SIMILARITY = 0.6
#: Beyond this many textual occurrences a span's quote is a common phrase and
#: context scoring is not worth the time; such a span is reported, not moved.
MAX_CANDIDATES = 2000


@dataclass(frozen=True)
class PageNames:
    """What one page is called: its place in the file, and the printed number."""

    page: str | None = None
    label: str | None = None

    def may_be(self, other: PageNames) -> bool:
        """Whether this can be the same page of the book as *other*.

        The printed number decides when both have one. A book put back together
        from two files has every page at another place, and no page renumbered.
        """
        if self.label is not None and other.label is not None:
            return self.label == other.label
        if self.page is not None and other.page is not None:
            return self.page == other.page
        return True

UnplacedReason = Literal[
    "not_found",
    "context_mismatch",
    "ambiguous",
    "too_many_candidates",
    "citer_unverified",
]


class ReplacementRefused(ResearchEngineError, ValueError):
    """The replacement was refused before anything was written."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SpanMove(BaseModel):
    span_id: UUID
    from_start: int
    from_end: int
    to_start: int
    to_end: int
    tier: Literal["exact", "normalized"]
    #: Set when the destination already had a span row: this span's citers
    #: were rewired onto that row and this one was deleted.
    coalesced_into: UUID | None = None


class UnplacedSpan(BaseModel):
    span_id: UUID
    char_start: int
    char_end: int
    reason: UnplacedReason
    #: Textual occurrences found in the new text, before context.
    candidates: int = 0


class ReplacementReport(BaseModel):
    old_document_id: UUID
    new_document_id: UUID
    bundle_digest: str
    state: Literal["old_deleted", "old_superseded"]
    passage_count: int = 0
    moved: list[SpanMove] = Field(default_factory=list)
    unplaced: list[UnplacedSpan] = Field(default_factory=list)
    #: Spans left in place because a frozen or published revision cites them.
    frozen: list[UUID] = Field(default_factory=list)
    citers_reverified: int = 0
    ingestion_items_repointed: int = 0
    #: Why the old document could not be deleted although every span moved,
    #: e.g. a pack table still references it. None otherwise.
    delete_blocked: str | None = None
    #: True when this answer is the recorded result of an earlier call.
    idempotent: bool = False

    @property
    def old_document_deleted(self) -> bool:
        return self.state == "old_deleted"


class Placement(BaseModel):
    """Where one old span lands in the new text, or why it does not."""

    start: int | None = None
    end: int | None = None
    tier: Literal["exact", "normalized"] | None = None
    reason: UnplacedReason | None = None
    candidates: int = 0

    @property
    def placed(self) -> bool:
        return self.start is not None


class FoldedText:
    """A text folded once for matching, with the map back to raw offsets."""

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.folded, self._map = _normalize_with_map(raw)

    def raw_span(self, at: int, length: int) -> tuple[int, int]:
        return self._map[at], self._map[at + length - 1] + 1


def _occurrences(haystack: str, needle: str) -> list[int]:
    """Every start offset of *needle* in *haystack*, overlapping ones included."""
    found: list[int] = []
    if not needle:
        return found
    at = haystack.find(needle)
    while at >= 0:
        found.append(at)
        at = haystack.find(needle, at + 1)
    return found


def _similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _context_score(
    old_text: str, old_start: int, old_end: int, new_text: str, new_start: int, new_end: int
) -> float:
    """How alike the folded surroundings are, weighted by how much there is.

    Folded first, so a typographic correction (curly quotes, dashes, a joined
    hyphenation) is not a difference. Each side is weighted by the length of
    old context it had, so a span at the very start of a book is judged on the
    context that follows it.
    """
    old_before = _normalize_for_matching(old_text[max(0, old_start - CONTEXT_CHARS) : old_start])
    old_after = _normalize_for_matching(old_text[old_end : old_end + CONTEXT_CHARS])
    new_before = _normalize_for_matching(new_text[max(0, new_start - CONTEXT_CHARS) : new_start])
    new_after = _normalize_for_matching(new_text[new_end : new_end + CONTEXT_CHARS])
    weight_before, weight_after = len(old_before), len(old_after)
    if weight_before + weight_after == 0:
        return 1.0
    return (
        _similarity(old_before, new_before) * weight_before
        + _similarity(old_after, new_after) * weight_after
    ) / (weight_before + weight_after)


def place_span(
    old_text: str,
    old_start: int,
    old_end: int,
    quoted: str,
    new: FoldedText,
    *,
    old_page: PageNames | None = None,
    page_at: Callable[[int], PageNames | None] | None = None,
) -> Placement:
    """Find the one place in *new* that corresponds to the old span.

    Candidates are every exact occurrence of the quoted text plus every
    occurrence modulo typography, mapped back to raw offsets and re-checked as
    whole slices. A candidate is consistent when its folded context agrees with
    the old context and, where both sides carry a page, its page is the old
    span's page. Exactly one consistent candidate places the span; none or
    several do not.
    """
    if not quoted:
        return Placement(reason="not_found")
    folded_quote = _normalize_for_matching(quoted)
    candidates: dict[tuple[int, int], Literal["exact", "normalized"]] = {}
    for at in _occurrences(new.raw, quoted):
        candidates[(at, at + len(quoted))] = "exact"
    if folded_quote:
        for at in _occurrences(new.folded, folded_quote):
            start, end = new.raw_span(at, len(folded_quote))
            if (start, end) in candidates:
                continue
            # The whole slice, not just its folded image at this offset.
            if _normalize_for_matching(new.raw[start:end]) == folded_quote:
                candidates[(start, end)] = (
                    "exact" if new.raw[start:end] == quoted else "normalized"
                )
    if not candidates:
        return Placement(reason="not_found")
    if len(candidates) > MAX_CANDIDATES:
        return Placement(reason="too_many_candidates", candidates=len(candidates))

    consistent = []
    for (start, end), tier in candidates.items():
        if old_page is not None and page_at is not None:
            page = page_at(start)
            if page is not None and not old_page.may_be(page):
                continue
        score = _context_score(old_text, old_start, old_end, new.raw, start, end)
        if score >= MIN_CONTEXT_SIMILARITY:
            consistent.append((start, end, tier))
    if not consistent:
        return Placement(reason="context_mismatch", candidates=len(candidates))
    if len(consistent) > 1:
        return Placement(reason="ambiguous", candidates=len(candidates))
    start, end, tier = consistent[0]
    return Placement(start=start, end=end, tier=tier, candidates=len(candidates))


def reverify_quote(
    quote: str, destination: str, prior_tier: str | None
) -> Literal["exact", "normalized", "near"] | None:
    """A citer's own quote against the destination slice, and nothing else.

    Returns the tier the citer now holds there, or None when the quote no
    longer verifies. A `near` citer matched only a prefix when it was written,
    so it re-verifies while the destination is still a prefix of its quote.
    """
    quote = quote.strip()
    if quote == destination:
        return "exact"
    folded_quote = _normalize_for_matching(quote)
    folded_dest = _normalize_for_matching(destination)
    if folded_quote == folded_dest:
        return "normalized"
    if prior_tier == "near" and folded_dest and folded_quote.startswith(folded_dest):
        return "near"
    return None


def _page(locator: dict[str, Any] | None) -> PageNames | None:
    page, label = ((locator or {}).get(key) for key in ("page", "page_label"))
    if page is None and label is None:
        return None
    return PageNames(
        None if page is None else str(page), None if label is None else str(label)
    )


def _page_in(table: PageTable | None, offset: int) -> PageNames | None:
    if table is None or (page := table.page_at(offset)) is None:
        return None
    return PageNames(str(page), table.label_of(page))


class DocumentReplacer:
    def __init__(
        self,
        *,
        engine: AsyncEngine,
        orchestrator: IngestionOrchestrator,
    ) -> None:
        self._engine = engine
        self._orchestrator = orchestrator

    async def replace_document(
        self,
        old_document_id: UUID,
        *,
        title: str,
        document_type: str,
        passage_drafts: list[Any],
        full_text: str,
        bundle_digest: str,
        source: str = "",
        metadata: dict[str, Any] | None = None,
        language: str | None = None,
        node_drafts: list[Any] | None = None,
        assessment: TranscriptionAssessmentDraft | None = None,
    ) -> ReplacementReport:
        if not bundle_digest:
            raise ValueError("bundle_digest is required: it is what makes a retry safe.")
        for draft in passage_drafts:
            if draft.text != full_text[draft.char_start : draft.char_end]:
                raise ValueError(
                    f"passage {draft.position} text does not match its canonical span"
                )
        async with transaction(self._engine) as tx:
            await tx.conn.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"replace_document:{old_document_id}"},
            )
            prior = (
                await tx.conn.execute(
                    sa.select(document_replacements.c.report).where(
                        document_replacements.c.old_id == old_document_id,
                        document_replacements.c.bundle_digest == bundle_digest,
                    )
                )
            ).scalar_one_or_none()
            if prior is not None:
                return ReplacementReport.model_validate({**prior, "idempotent": True})

            old = (
                await tx.conn.execute(
                    documents.select()
                    .where(documents.c.id == old_document_id)
                    .with_for_update()
                )
            ).first()
            if old is None:
                raise NotFoundError("document", old_document_id)
            if old.superseded_by is not None:
                raise ReplacementRefused(
                    "already_superseded",
                    f"Document {old_document_id} is already superseded by "
                    f"{old.superseded_by}; replace that document instead.",
                )
            if (
                bytes(old.content_hash) == hashlib.sha256(full_text.encode()).digest()
                and old.source == source
            ):
                raise ReplacementRefused(
                    "unchanged_text",
                    "The replacement text is the stored text. To record a new "
                    "assessment of it, re-ingest with the assessment instead.",
                )
            old_text = (
                await tx.conn.execute(
                    sa.select(document_texts.c.text).where(
                        document_texts.c.document_id == old_document_id
                    )
                )
            ).scalar_one_or_none()

            ingested = await self._orchestrator.ingest_drafts(
                title,
                document_type,
                passage_drafts,
                source=source,
                metadata=metadata,
                language=language,
                full_text=full_text,
                node_drafts=node_drafts,
                assessment=assessment,
                tx=tx,
            )
            if ingested.get("skipped"):
                raise ReplacementRefused(
                    "duplicate",
                    f"The replacement is already document {ingested['document_id']}.",
                )
            new_id = UUID(ingested["document_id"])
            report = ReplacementReport(
                old_document_id=old_document_id,
                new_document_id=new_id,
                bundle_digest=bundle_digest,
                state="old_superseded",
                passage_count=int(ingested.get("passage_count", 0)),
            )

            await self._move_spans(tx, old_document_id, old_text, new_id, full_text, report)
            report.ingestion_items_repointed = (
                await tx.conn.execute(
                    ingestion_items.update()
                    .where(ingestion_items.c.document_id == old_document_id)
                    .values(document_id=new_id)
                )
            ).rowcount
            # Anything the old document had itself superseded now points at
            # its replacement, so the chain survives the old row's deletion.
            await tx.conn.execute(
                documents.update()
                .where(documents.c.superseded_by == old_document_id)
                .values(superseded_by=new_id)
            )
            await self._retire_old(tx, old_document_id, new_id, report)
            await tx.conn.execute(
                document_replacements.insert().values(
                    id=UUID(str(uuid7())),
                    old_id=old_document_id,
                    new_id=new_id,
                    bundle_digest=bundle_digest,
                    state=report.state,
                    report=report.model_dump(mode="json"),
                )
            )
        logger.info(
            "document_replaced",
            old_document_id=str(old_document_id),
            new_document_id=str(new_id),
            state=report.state,
            moved=len(report.moved),
            unplaced=len(report.unplaced),
            frozen=len(report.frozen),
        )
        return report

    # --- spans ---------------------------------------------------------------

    async def _move_spans(
        self,
        tx: Transaction,
        old_id: UUID,
        old_text: str | None,
        new_id: UUID,
        new_text: str,
        report: ReplacementReport,
    ) -> None:
        conn = tx.conn
        spans = (
            await conn.execute(
                source_spans.select()
                .where(source_spans.c.document_id == old_id)
                .order_by(source_spans.c.char_start, source_spans.c.char_end)
                .with_for_update()
            )
        ).all()
        if not spans:
            return
        if old_text is None:  # pragma: no cover - spans require stored text
            raise ReplacementRefused(
                "no_canonical_text",
                f"Document {old_id} has cited spans but no canonical text to "
                "read their context from.",
            )
        span_ids = [span.id for span in spans]
        frozen = await self._frozen_span_ids(conn, span_ids)
        old_pages = await self._old_pages(conn, old_id, spans)
        new_table = await self._page_table(conn, new_id)
        new_passages = (
            await conn.execute(
                sa.select(
                    passages.c.id,
                    passages.c.char_start,
                    passages.c.char_end,
                    passages.c.locator,
                    passages.c.created_at,
                )
                .where(passages.c.document_id == new_id)
                .order_by(passages.c.char_start)
            )
        ).all()
        parser = (
            await conn.execute(
                sa.select(document_texts.c.parser, document_texts.c.parser_version).where(
                    document_texts.c.document_id == new_id
                )
            )
        ).first()

        def page_at(offset: int) -> PageNames | None:
            if (page := _page_in(new_table, offset)) is not None:
                return page
            for row in new_passages:
                if row.char_start is not None and row.char_start <= offset < row.char_end:
                    return _page(row.locator)
            return None

        def best_passage(start: int, end: int) -> UUID | None:
            best, width = None, 0
            for row in new_passages:
                if row.char_start is None:
                    continue
                overlap = min(row.char_end, end) - max(row.char_start, start)
                if overlap > width:
                    best, width = row.id, overlap
            return best

        folded_new = FoldedText(new_text)
        landed: dict[tuple[int, int], UUID] = {}
        for span in spans:
            if span.id in frozen:
                report.frozen.append(span.id)
                continue
            placement = place_span(
                old_text,
                span.char_start,
                span.char_end,
                span.quoted_text,
                folded_new,
                old_page=old_pages.get(span.id),
                page_at=page_at,
            )
            if not placement.placed:
                assert placement.reason is not None
                report.unplaced.append(
                    UnplacedSpan(
                        span_id=span.id,
                        char_start=span.char_start,
                        char_end=span.char_end,
                        reason=placement.reason,
                        candidates=placement.candidates,
                    )
                )
                continue
            assert placement.start is not None and placement.end is not None
            assert placement.tier is not None
            destination = new_text[placement.start : placement.end]
            tiers = await self._reverify_citers(conn, span.id, destination)
            if tiers is None:
                report.unplaced.append(
                    UnplacedSpan(
                        span_id=span.id,
                        char_start=span.char_start,
                        char_end=span.char_end,
                        reason="citer_unverified",
                        candidates=placement.candidates,
                    )
                )
                continue
            report.citers_reverified += await self._write_tiers(conn, tiers)
            coordinates = (placement.start, placement.end)
            survivor = landed.get(coordinates)
            if survivor is None:
                await conn.execute(
                    source_spans.update()
                    .where(source_spans.c.id == span.id)
                    .values(
                        document_id=new_id,
                        char_start=placement.start,
                        char_end=placement.end,
                        quoted_text=destination,
                        parser=parser[0] if parser else None,
                        parser_version=parser[1] if parser else None,
                        passage_id=best_passage(placement.start, placement.end),
                    )
                )
                landed[coordinates] = span.id
            else:
                await self._coalesce(conn, span.id, survivor)
            report.moved.append(
                SpanMove(
                    span_id=span.id,
                    from_start=span.char_start,
                    from_end=span.char_end,
                    to_start=placement.start,
                    to_end=placement.end,
                    tier=placement.tier,
                    coalesced_into=survivor,
                )
            )

    async def _frozen_span_ids(self, conn: Any, span_ids: Sequence[UUID]) -> set[UUID]:
        """Spans a non-draft work revision cites, through an item or a link."""
        sealed = work_revisions.c.state != "draft"
        cited = (
            sa.select(citation_items.c.source_span_id)
            .join(
                citation_occurrences,
                citation_occurrences.c.id == citation_items.c.occurrence_id,
            )
            .join(work_blocks, work_blocks.c.id == citation_occurrences.c.block_id)
            .join(work_revisions, work_revisions.c.id == work_blocks.c.revision_id)
            .where(citation_items.c.source_span_id.in_(span_ids), sealed)
        )
        linked = (
            sa.select(block_source_links.c.source_span_id)
            .join(work_blocks, work_blocks.c.id == block_source_links.c.block_id)
            .join(work_revisions, work_revisions.c.id == work_blocks.c.revision_id)
            .where(block_source_links.c.source_span_id.in_(span_ids), sealed)
        )
        rows = (await conn.execute(sa.union(cited, linked))).all()
        return {row[0] for row in rows}

    async def _page_table(self, conn: Any, document_id: UUID) -> PageTable | None:
        metadata = (
            await conn.execute(
                sa.select(documents.c.metadata).where(documents.c.id == document_id)
            )
        ).scalar_one_or_none()
        return PageTable.from_metadata(metadata)

    async def _old_pages(
        self, conn: Any, old_id: UUID, spans: Sequence[Any]
    ) -> dict[UUID, PageNames]:
        """The page each old span starts on, where the old document says.

        Measured at the span's start on both sides, so a quotation running
        over a page break is compared page-of-start to page-of-start. The page
        table is asked first: a passage's label is where the passage starts,
        which is the wrong page for a span further down it.
        """
        table = await self._page_table(conn, old_id)
        rows = (
            await conn.execute(
                sa.select(passages.c.char_start, passages.c.char_end, passages.c.locator)
                .where(passages.c.document_id == old_id, passages.c.char_start.is_not(None))
                .order_by(passages.c.char_start)
            )
        ).all()
        found: dict[UUID, PageNames] = {}
        for span in spans:
            if (at := _page_in(table, span.char_start)) is not None:
                found[span.id] = at
                continue
            for row in rows:
                if row.char_start <= span.char_start < row.char_end:
                    page = _page(row.locator)
                    if page is not None:
                        found[span.id] = page
                    break
        return found

    async def _reverify_citers(
        self, conn: Any, span_id: UUID, destination: str
    ) -> list[tuple[Any, Any, str]] | None:
        """Each quoting citer's new tier, or None if any citer fails.

        Block source links carry no quote of their own; they follow the span.
        """
        tiers: list[tuple[Any, Any, str]] = []
        for row in (
            await conn.execute(
                sa.select(anchors.c.id, anchors.c.quoted_text, anchors.c.verify_status).where(
                    anchors.c.source_span_id == span_id
                )
            )
        ).all():
            tier = reverify_quote(row.quoted_text, destination, row.verify_status)
            if tier is None:
                return None
            tiers.append((anchors, anchors.c.id == row.id, tier))
        for row in (
            await conn.execute(
                sa.select(
                    citation_items.c.occurrence_id,
                    citation_items.c.position,
                    citation_items.c.quoted_text,
                    citation_items.c.verify_status,
                ).where(
                    citation_items.c.source_span_id == span_id,
                    citation_items.c.quoted_text.is_not(None),
                )
            )
        ).all():
            tier = reverify_quote(row.quoted_text, destination, row.verify_status)
            if tier is None:
                return None
            tiers.append(
                (
                    citation_items,
                    sa.and_(
                        citation_items.c.occurrence_id == row.occurrence_id,
                        citation_items.c.position == row.position,
                    ),
                    tier,
                )
            )
        return tiers

    async def _write_tiers(self, conn: Any, tiers: list[tuple[Any, Any, str]]) -> int:
        now = datetime.now(UTC)
        for table, where, tier in tiers:
            await conn.execute(
                table.update().where(where).values(verify_status=tier, verified_at=now)
            )
        return len(tiers)

    async def _coalesce(self, conn: Any, span_id: UUID, survivor: UUID) -> None:
        """Rewire every citer of *span_id* onto *survivor*, then drop the row."""
        await conn.execute(
            anchors.update()
            .where(anchors.c.source_span_id == span_id)
            .values(source_span_id=survivor)
        )
        await conn.execute(
            citation_items.update()
            .where(citation_items.c.source_span_id == span_id)
            .values(source_span_id=survivor)
        )
        # The link key is (block, span, relation): a block linking both rows
        # under one relation keeps the survivor's link, not two.
        kept = block_source_links.alias("kept")
        duplicate = sa.exists().where(
            kept.c.block_id == block_source_links.c.block_id,
            kept.c.relation == block_source_links.c.relation,
            kept.c.source_span_id == survivor,
        )
        await conn.execute(
            block_source_links.delete().where(
                block_source_links.c.source_span_id == span_id, duplicate
            )
        )
        await conn.execute(
            block_source_links.update()
            .where(block_source_links.c.source_span_id == span_id)
            .values(source_span_id=survivor)
        )
        await conn.execute(source_spans.delete().where(source_spans.c.id == span_id))

    # --- the old document ------------------------------------------------------

    async def _retire_old(
        self, tx: Transaction, old_id: UUID, new_id: UUID, report: ReplacementReport
    ) -> None:
        """Delete the old document when nothing is left on it; else supersede."""
        conn = tx.conn
        if not report.unplaced and not report.frozen:
            try:
                async with conn.begin_nested():
                    await conn.execute(documents.delete().where(documents.c.id == old_id))
            except IntegrityError as exc:
                # Something outside core still references it — a pack table.
                # Keeping it superseded is always safe; deleting it was only tidy.
                report.delete_blocked = str(exc.orig).splitlines()[0]
            else:
                report.state = "old_deleted"
                return
        await conn.execute(
            documents.update().where(documents.c.id == old_id).values(superseded_by=new_id)
        )
        report.state = "old_superseded"
