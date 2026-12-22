"""`replace_document`, against real Postgres.

Each test builds an "old OCR" document with cited spans and replaces it with a
corrected transcription. All text is synthetic.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
import sqlalchemy as sa

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.repositories import (
    PGCitationRepo,
    PGClaimRepo,
    PGDocumentNodeRepo,
    PGDocumentRepo,
    PGDocumentTextRepo,
    PGEditionRepo,
    PGIngestionRunRepo,
    PGPassageRepo,
    PGTextAssessmentRepo,
    PGWorkBlockRepo,
    PGWorkLinkRepo,
    PGWorkRevisionRepo,
)
from research_engine.adapters.storage.postgres.schema import (
    anchors,
    block_source_links,
    citation_items,
    document_replacements,
    documents,
    ingestion_runs,
    source_spans,
)
from research_engine.domain.assessments import (
    MarkKind,
    TranscriptionAssessmentDraft,
    UncertainSpanDraft,
)
from research_engine.domain.citations import CitationItemDraft, OccurrenceDraft
from research_engine.domain.claims import AnchorDraft, AnchorRole, AnchorVerifyStatus
from research_engine.domain.passages import PassageDraft
from research_engine.domain.works import BlockSourceLinkDraft, WorkBlockDraft
from research_engine.mcp.tools import get_document
from research_engine.services.ingestion.dispatch import ModuleDispatcher
from research_engine.services.ingestion.orchestrator import IngestionOrchestrator
from research_engine.services.ingestion.replace import DocumentReplacer
from research_engine.services.verification import QuoteVerifier
from research_engine.services.verification.transcription import TranscriptionService
from research_engine.testing import new_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.testing import Corpus

pytestmark = [pytest.mark.integration]

PARA_A = (
    "In the spring of that year the parish clerk kept a careful ledger of every "
    "traveller who crossed the bridge, noting the hour, the weather and the toll. "
)
PARA_B = (
    "Far to the south the miners struck a seam of copper so rich that the "
    "village emptied within a month and the chapel bell was sold for its metal. "
)
PARA_C = (
    "The harvest failed twice in succession, and the ledgers of the granary show "
    "rations cut by a third before the relief carts finally came over the hills. "
)
PARA_D = (
    "Nobody in the valley remembered a winter so long; the river froze to the "
    "bottom and the mill stood silent from Martinmas until well after Easter. "
)
BURNED = "The bishop read the letter twice and burned it."
ROAD_TYPED = 'the "old road" north'

#: The old OCR: "form" where the page says "from", straight quotes, one line.
OLD = (
    PARA_A + "The clerk came form the city at dawn. " + PARA_B + PARA_C
    + "He carried a new form of letter for the bishop. " + PARA_D
    + BURNED + ' Then he took the "old road" north. '
)
#: The corrected transcription: "from", curly quotes, a line break in the quote.
NEW = (
    PARA_A + "The clerk came from the city at dawn. " + PARA_B + PARA_C
    + "He carried a new form of letter for the bishop. " + PARA_D
    + BURNED + " Then he took the “old\nroad” north. "
)
#: A repeated capture: the old OCR holds one sentence twice.
BELL = "A second bell rang out over the square."
OLD_DUP = PARA_A + PARA_B + BELL + " " + BELL + " " + PARA_C + PARA_D
NEW_DUP = PARA_A + PARA_B + BELL + " " + PARA_C + PARA_D


class FakeEmbedding:
    model_name = "fake-embedding"
    model_version = "1.0"
    dim = 1024

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(t) % 7)] * self.dim for t in texts]

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]


def _transcriptions(engine: AsyncEngine) -> TranscriptionService:
    return TranscriptionService(
        PGTextAssessmentRepo(engine),
        PGDocumentTextRepo(engine),
        transaction_factory=lambda: transaction(engine),
    )


def _orchestrator(engine: AsyncEngine) -> IngestionOrchestrator:
    return IngestionOrchestrator(
        docs=PGDocumentRepo(engine),
        passages=PGPassageRepo(engine),
        embedding=FakeEmbedding(),
        ingestion_runs=PGIngestionRunRepo(engine),
        dispatcher=ModuleDispatcher(),
        engine=engine,
        document_texts=PGDocumentTextRepo(engine),
        document_nodes=PGDocumentNodeRepo(engine),
        editions=PGEditionRepo(engine),
        transcriptions=_transcriptions(engine),
    )


def _replacer(engine: AsyncEngine) -> DocumentReplacer:
    return DocumentReplacer(engine=engine, orchestrator=_orchestrator(engine))


def _drafts(text: str) -> list[PassageDraft]:
    """One passage per ~200 characters, cut at spaces, each with a page."""
    drafts, start, position = [], 0, 0
    while start < len(text):
        end = text.find(" ", start + 200)
        end = len(text) if end < 0 else end + 1
        drafts.append(
            PassageDraft(
                position=position,
                char_start=start,
                char_end=end,
                text=text[start:end],
                chunker="test",
                chunker_version="1.0",
                locator={"page": str(position + 1)},
            )
        )
        start, position = end, position + 1
    return drafts


async def _old_document(engine: AsyncEngine, corpus: Corpus, text: str) -> tuple[UUID, str]:
    source = f"test://kindle/{new_id()}"
    result = await _orchestrator(engine).ingest_drafts(
        "Ledger (old OCR)", "generic", _drafts(text), source=source, full_text=text
    )
    return corpus.adopt(UUID(result["document_id"])), source


async def _span(corpus: Corpus, doc_id: UUID, text: str, quote: str, occurrence: int = 0):
    at = -1
    for _ in range(occurrence + 1):
        at = text.index(quote, at + 1)
    return await corpus.add_span(doc_id, at, at + len(quote))


async def _anchor(engine: AsyncEngine, corpus: Corpus, span_id: UUID, quote: str) -> UUID:
    claim = await corpus.add_claim(f"WP7-{new_id().hex[:12]}")
    async with transaction(engine) as tx:
        anchor = await PGClaimRepo(engine).add_anchor(
            tx,
            claim.id,
            AnchorDraft(
                role=AnchorRole.SUPPORTS,
                quoted_text=quote,
                source_span_id=span_id,
                verify_status=AnchorVerifyStatus.EXACT,
                verified_at=datetime.now(UTC),
            ),
        )
    return anchor.id


async def _block(engine: AsyncEngine, corpus: Corpus) -> tuple[UUID, UUID]:
    """A work with one paragraph block; returns (revision_id, block_id)."""
    _, revision = await corpus.add_work(f"wp7-{new_id().hex[:12]}")
    async with transaction(engine) as tx:
        block = await PGWorkBlockRepo(engine).upsert(
            tx,
            revision.id,
            WorkBlockDraft(
                revision_id=revision.id, block_key=new_id(), block_type="paragraph"
            ),
            expected_updated_at=None,
        )
    return revision.id, block.id


async def _cite(engine: AsyncEngine, block_id: UUID, span_id: UUID, quote: str) -> UUID:
    async with transaction(engine) as tx:
        occurrence = await PGCitationRepo(engine).insert_occurrence(
            tx, OccurrenceDraft(block_id=block_id, citation_key=new_id())
        )
        await PGCitationRepo(engine).insert_item(
            tx,
            CitationItemDraft(
                occurrence_id=occurrence.id,
                edition_key="WP7-TEST-EDITION",
                source_span_id=span_id,
                quoted_text=quote,
                verify_status="exact",
            ),
        )
    return occurrence.id


async def _link(engine: AsyncEngine, block_id: UUID, span_id: UUID) -> None:
    async with transaction(engine) as tx:
        await PGWorkLinkRepo(engine).add_source_link(
            tx,
            BlockSourceLinkDraft(block_id=block_id, source_span_id=span_id, relation="discusses"),
        )


async def _replace(engine: AsyncEngine, corpus: Corpus, old_id: UUID, source: str, **kw: Any):
    text = kw.pop("text", NEW)
    report = await (kw.pop("replacer", None) or _replacer(engine)).replace_document(
        old_id,
        title="Ledger (verified)",
        document_type="generic",
        passage_drafts=_drafts(text),
        full_text=text,
        bundle_digest=kw.pop("bundle_digest", "bundle-1"),
        source=source,
        **kw,
    )
    corpus.adopt(report.new_document_id)
    return report


async def _span_row(engine: AsyncEngine, span_id: UUID) -> Any:
    async with engine.connect() as conn:
        return (
            await conn.execute(source_spans.select().where(source_spans.c.id == span_id))
        ).first()


async def _document(engine: AsyncEngine, doc_id: UUID) -> Any:
    async with engine.connect() as conn:
        return (await conn.execute(documents.select().where(documents.c.id == doc_id))).first()


async def test_every_span_moves_and_the_old_document_is_deleted(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    """Exact and normalized spans move; normalized maps back to raw offsets."""
    old_id, source = await _old_document(engine, corpus, OLD)
    burned = await _span(corpus, old_id, OLD, BURNED)
    road = await _span(corpus, old_id, OLD, ROAD_TYPED)
    burned_anchor = await _anchor(engine, corpus, burned.id, BURNED)
    road_anchor = await _anchor(engine, corpus, road.id, ROAD_TYPED)
    _, block_id = await _block(engine, corpus)
    await _cite(engine, block_id, burned.id, BURNED)
    await _link(engine, block_id, road.id)
    run = await PGIngestionRunRepo(engine).start_run({"paths": [source]})
    corpus.track(ingestion_runs, run.id)
    await PGIngestionRunRepo(engine).add_item(run.id, source, "ok")
    async with engine.begin() as conn:
        await conn.execute(
            sa.text("UPDATE core.ingestion_items SET document_id = :d WHERE run_id = :r"),
            {"d": old_id, "r": run.id},
        )
    assessment = TranscriptionAssessmentDraft(
        assessor="kindle-reocr",
        version="test-1",
        spans=[
            UncertainSpanDraft(
                char_start=NEW.index("copper"),
                char_end=NEW.index("copper") + 6,
                kind=MarkKind.uncertain,
                reason="readers split",
            )
        ],
    )

    try:
        report = await _replace(engine, corpus, old_id, source, assessment=assessment)

        assert report.state == "old_deleted"
        assert report.unplaced == [] and report.frozen == []
        assert report.ingestion_items_repointed == 1
        assert await _document(engine, old_id) is None
        new_id = report.new_document_id
        moves = {move.span_id: move for move in report.moved}
        assert moves[burned.id].tier == "exact"
        assert moves[road.id].tier == "normalized"

        burned_row = await _span_row(engine, burned.id)
        road_row = await _span_row(engine, road.id)
        assert burned_row.document_id == new_id
        assert NEW[burned_row.char_start : burned_row.char_end] == BURNED
        # The normalized match is stored in the new text's raw offsets, and the
        # stored slice is the new text byte for byte — curly quotes, line break.
        assert road_row.document_id == new_id
        assert road_row.quoted_text == NEW[road_row.char_start : road_row.char_end]
        assert road_row.quoted_text == "the “old\nroad” north"
        assert road_row.passage_id is not None

        async with engine.connect() as conn:
            tiers = dict(
                (
                    await conn.execute(
                        sa.select(anchors.c.id, anchors.c.verify_status).where(
                            anchors.c.id.in_([burned_anchor, road_anchor])
                        )
                    )
                ).all()
            )
            item_status = (
                await conn.execute(
                    sa.select(citation_items.c.verify_status).where(
                        citation_items.c.source_span_id == burned.id
                    )
                )
            ).scalar_one()
            item_doc = (
                await conn.execute(
                    sa.text("SELECT document_id FROM core.ingestion_items WHERE run_id = :r"),
                    {"r": run.id},
                )
            ).scalar_one()
        assert tiers == {burned_anchor: "exact", road_anchor: "normalized"}
        assert item_status == "exact"
        assert item_doc == new_id
        stored = await _transcriptions(engine).get(new_id)
        assert stored is not None and stored.spans[0].reason == "readers split"
    finally:
        async with engine.begin() as conn:
            await conn.execute(ingestion_runs.delete().where(ingestion_runs.c.id == run.id))


async def test_form_from_swap_is_rejected_and_the_old_document_superseded(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    """The cited OCR error "form" exists in the new text only somewhere else.

    The textual match is real — "a new form of letter" — but its context is
    another paragraph, and the place the context does match now reads "from".
    Re-anchoring there would silently move the citation to a different
    sentence, so it is refused and the old document is kept, superseded.
    """
    old_id, source = await _old_document(engine, corpus, OLD)
    formed = await _span(corpus, old_id, OLD, "form")
    burned = await _span(corpus, old_id, OLD, BURNED)
    await _anchor(engine, corpus, formed.id, "form")

    report = await _replace(engine, corpus, old_id, source)

    assert report.state == "old_superseded"
    (unplaced,) = report.unplaced
    assert unplaced.span_id == formed.id
    assert unplaced.reason == "context_mismatch"
    assert unplaced.candidates == 1
    assert [move.span_id for move in report.moved] == [burned.id]
    formed_row = await _span_row(engine, formed.id)
    assert (formed_row.document_id, formed_row.char_start) == (old_id, formed.char_start)
    old = await _document(engine, old_id)
    assert old.superseded_by == report.new_document_id

    # Default discovery no longer lands on the superseded text; naming it does,
    # with a warning.
    verifier = QuoteVerifier(
        PGDocumentTextRepo(engine), PGPassageRepo(engine), PGDocumentRepo(engine)
    )
    gone = await PGDocumentTextRepo(engine).find_documents_containing(
        "the clerk came form the city"
    )
    assert old_id not in gone
    named = await verifier.verify("came form the city", old_id)
    assert named.verified
    assert named.warnings == ["SOURCE_SUPERSEDED"]
    assert named.location is not None
    assert named.location.superseded_by == report.new_document_id
    kw_hits = {pid for pid, _ in await PGPassageRepo(engine).keyword_search("clerk", None, None, 500)}
    old_passages = {p.id for p in await PGPassageRepo(engine).get_by_document(old_id)}
    new_passages = {
        p.id for p in await PGPassageRepo(engine).get_by_document(report.new_document_id)
    }
    assert new_passages & kw_hits
    assert old_passages and not old_passages & kw_hits
    shown = await get_document.handler(
        SimpleNamespace(
            document_repo=PGDocumentRepo(engine), passage_repo=PGPassageRepo(engine)
        ),
        document_id=str(old_id),
    )
    assert shown["warnings"] == ["SOURCE_SUPERSEDED"]
    existing = await _orchestrator(engine).find_existing(source=source)
    assert {row["document_id"]: row["superseded_by"] for row in existing} == {
        str(old_id): str(report.new_document_id),
        str(report.new_document_id): None,
    }


async def test_collisions_coalesce_and_rewire_every_citer(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    """A sentence captured twice in the old OCR lands on one span row."""
    old_id, source = await _old_document(engine, corpus, OLD_DUP)
    first = await _span(corpus, old_id, OLD_DUP, BELL, occurrence=0)
    second = await _span(corpus, old_id, OLD_DUP, BELL, occurrence=1)
    first_anchor = await _anchor(engine, corpus, first.id, BELL)
    second_anchor = await _anchor(engine, corpus, second.id, BELL)
    _, block_id = await _block(engine, corpus)
    occurrence = await _cite(engine, block_id, second.id, BELL)
    await _link(engine, block_id, first.id)
    await _link(engine, block_id, second.id)

    report = await _replace(engine, corpus, old_id, source, text=NEW_DUP)

    assert report.state == "old_deleted"
    moves = {move.span_id: move for move in report.moved}
    assert moves[first.id].coalesced_into is None
    assert moves[second.id].coalesced_into == first.id
    assert await _span_row(engine, second.id) is None
    survivor = await _span_row(engine, first.id)
    assert NEW_DUP[survivor.char_start : survivor.char_end] == BELL
    async with engine.connect() as conn:
        anchor_spans = set(
            (
                await conn.execute(
                    sa.select(anchors.c.source_span_id).where(
                        anchors.c.id.in_([first_anchor, second_anchor])
                    )
                )
            ).scalars()
        )
        item_span = (
            await conn.execute(
                sa.select(citation_items.c.source_span_id).where(
                    citation_items.c.occurrence_id == occurrence
                )
            )
        ).scalar_one()
        links = (
            await conn.execute(
                sa.select(block_source_links.c.source_span_id).where(
                    block_source_links.c.block_id == block_id
                )
            )
        ).scalars().all()
    assert anchor_spans == {first.id}
    assert item_span == first.id
    assert links == [first.id]


async def test_a_span_a_frozen_revision_cites_is_never_moved(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    old_id, source = await _old_document(engine, corpus, OLD)
    sealed = await _span(corpus, old_id, OLD, BURNED)
    loose = await _span(corpus, old_id, OLD, ROAD_TYPED)
    revision_id, block_id = await _block(engine, corpus)
    await _cite(engine, block_id, sealed.id, BURNED)
    async with transaction(engine) as tx:
        await PGWorkRevisionRepo(engine).freeze(tx, revision_id, b"\x00" * 32)

    report = await _replace(engine, corpus, old_id, source)

    assert report.state == "old_superseded"
    assert report.frozen == [sealed.id]
    assert [move.span_id for move in report.moved] == [loose.id]
    row = await _span_row(engine, sealed.id)
    assert (row.document_id, row.char_start, row.char_end, row.quoted_text) == (
        old_id, sealed.char_start, sealed.char_end, sealed.quoted_text,
    )
    assert (await _document(engine, old_id)).superseded_by == report.new_document_id


async def test_a_retried_replace_is_idempotent(engine: AsyncEngine, corpus: Corpus) -> None:
    old_id, source = await _old_document(engine, corpus, OLD)
    await _span(corpus, old_id, OLD, BURNED)

    first = await _replace(engine, corpus, old_id, source)
    again = await _replace(engine, corpus, old_id, source)

    assert first.idempotent is False
    assert again.idempotent is True
    assert again.model_dump(exclude={"idempotent"}) == first.model_dump(exclude={"idempotent"})
    async with engine.connect() as conn:
        replacements = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(document_replacements)
                .where(document_replacements.c.old_id == old_id)
            )
        ).scalar_one()
        copies = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(documents)
                .where(documents.c.source == source)
            )
        ).scalar_one()
    assert replacements == 1
    assert copies == 1


async def test_concurrent_replace_calls_serialize(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    old_id, source = await _old_document(engine, corpus, OLD)
    span = await _span(corpus, old_id, OLD, BURNED)

    one, two = await asyncio.gather(
        _replace(engine, corpus, old_id, source),
        _replace(engine, corpus, old_id, source),
    )

    assert one.new_document_id == two.new_document_id
    assert sorted([one.idempotent, two.idempotent]) == [False, True]
    assert (await _span_row(engine, span.id)).document_id == one.new_document_id
    async with engine.connect() as conn:
        copies = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(documents)
                .where(documents.c.source == source)
            )
        ).scalar_one()
    assert copies == 1


async def test_a_failure_midway_leaves_the_old_document_intact(
    engine: AsyncEngine, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_id, source = await _old_document(engine, corpus, OLD)
    span = await _span(corpus, old_id, OLD, BURNED)
    replacer = _replacer(engine)

    async def explode(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("disk on fire")

    # After the new document is written and every span has moved: the last
    # step before commit.
    monkeypatch.setattr(replacer, "_retire_old", explode)

    with pytest.raises(RuntimeError, match="disk on fire"):
        await replacer.replace_document(
            old_id,
            title="Ledger (verified)",
            document_type="generic",
            passage_drafts=_drafts(NEW),
            full_text=NEW,
            bundle_digest="bundle-1",
            source=source,
        )

    row = await _span_row(engine, span.id)
    assert (row.document_id, row.char_start, row.char_end) == (
        old_id, span.char_start, span.char_end,
    )
    old = await _document(engine, old_id)
    assert old is not None and old.superseded_by is None
    async with engine.connect() as conn:
        copies = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(documents)
                .where(documents.c.source == source)
            )
        ).scalar_one()
        recorded = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(document_replacements)
                .where(document_replacements.c.old_id == old_id)
            )
        ).scalar_one()
    assert copies == 1  # only the old one
    assert recorded == 0


async def test_replacing_with_the_stored_text_is_refused(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    from research_engine.services.ingestion.replace import ReplacementRefused

    old_id, source = await _old_document(engine, corpus, OLD)

    with pytest.raises(ReplacementRefused) as refused:
        await _replacer(engine).replace_document(
            old_id,
            title="Same",
            document_type="generic",
            passage_drafts=_drafts(OLD),
            full_text=OLD,
            bundle_digest="bundle-same",
            source=source,
        )
    assert refused.value.code == "unchanged_text"
