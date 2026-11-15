"""Transcription assessments, against real Postgres.

The assessment is stored per document against the canonical text, so it must
survive the one operation that rebuilds everything passage-shaped (`reindex
chunks`), and it must surface on every interval core hands back: a verified
quote, a search hit, the window read around it, a passage in context.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
import sqlalchemy as sa

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.repositories import (
    PGDocumentNodeRepo,
    PGDocumentRepo,
    PGDocumentTextRepo,
    PGEditionRepo,
    PGIngestionRunRepo,
    PGPassageRepo,
    PGTextAssessmentRepo,
)
from research_engine.adapters.storage.postgres.schema import documents, text_assessments
from research_engine.domain.assessments import (
    MarkKind,
    TranscriptionAssessmentDraft,
    UncertainSpanDraft,
)
from research_engine.domain.common import FusionMode
from research_engine.domain.passages import PassageDraft, SearchQuery
from research_engine.mcp.tools import get_passage_context, verify_quote
from research_engine.services.ingestion.dispatch import ModuleDispatcher
from research_engine.services.ingestion.orchestrator import IngestionOrchestrator
from research_engine.services.ingestion.reindex import ReindexService
from research_engine.services.search.hybrid import HybridSearchService
from research_engine.services.search.windows import PassageWindowReader
from research_engine.services.verification import QuoteVerifier
from research_engine.services.verification.transcription import (
    TranscriptionService,
    text_digest,
)
from research_engine.testing import new_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.testing import Corpus

pytestmark = [pytest.mark.integration]

#: Synthetic, as the build plan requires: no licensed text in fixtures.
TEXT = (
    "Chapter One. The surveyor walked the boundary at dawn and wrote down "
    "every marker stone he passed. Table 1. Stones by parish: Ashby 14, "
    "Brill 9, Cowley 21. He reached the river by noon, where the record "
    "breaks off and the ink is gone. After the gap the hand resumes with "
    "the evening count."
)
TABLE = "Ashby 14, Brill 9, Cowley 21"
GAP_AT = TEXT.index("After the gap")


class FakeEmbedding:
    model_name = "fake-embedding"
    model_version = "1.0"
    dim = 1024

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(t) % 7)] * self.dim for t in texts]

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]


class NoRerank:
    async def rerank(self, *args, **kwargs):  # pragma: no cover - rerank=False
        raise AssertionError("rerank is off in these tests")


def _assessment(**overrides) -> TranscriptionAssessmentDraft:
    start = TEXT.index(TABLE)
    values = {
        "assessor": "kindle-reocr",
        "version": "test-1",
        "complete": True,
        "spans": [
            UncertainSpanDraft(
                char_start=start,
                char_end=start + len(TABLE),
                kind=MarkKind.table_cell,
                reason="table, unverified",
            ),
            UncertainSpanDraft(
                char_start=GAP_AT, char_end=GAP_AT, kind=MarkKind.gap, reason="unread ink"
            ),
        ],
    }
    values.update(overrides)
    return TranscriptionAssessmentDraft(**values)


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


def _drafts(text: str, *, cuts: tuple[int, ...] = ()) -> list[PassageDraft]:
    bounds = [0, *cuts, len(text)]
    return [
        PassageDraft(
            position=index,
            char_start=start,
            char_end=end,
            text=text[start:end],
            chunker="test",
            chunker_version="1.0",
            locator={"page": str(index + 1)},
        )
        for index, (start, end) in enumerate(zip(bounds, bounds[1:], strict=False))
    ]


async def _ingest(
    engine: AsyncEngine,
    corpus: Corpus,
    *,
    assessment: TranscriptionAssessmentDraft | None = None,
    source: str | None = None,
) -> UUID:
    result = await _orchestrator(engine).ingest_drafts(
        "Survey",
        "generic",
        _drafts(TEXT, cuts=(TEXT.index("Table 1."), TEXT.index("He reached"))),
        source=source or f"test://wp7/{new_id()}",
        full_text=TEXT,
        assessment=assessment,
    )
    return corpus.adopt(UUID(result["document_id"]))


def _verifier(engine: AsyncEngine) -> QuoteVerifier:
    return QuoteVerifier(
        document_texts=PGDocumentTextRepo(engine),
        passages=PGPassageRepo(engine),
        documents=PGDocumentRepo(engine),
        transcriptions=_transcriptions(engine),
    )


async def test_ingest_writes_the_assessment_in_the_same_transaction(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    doc_id = await _ingest(engine, corpus, assessment=_assessment())

    stored = await _transcriptions(engine).get(doc_id)

    assert stored is not None
    assert stored.text_digest == text_digest(TEXT).hex()
    assert [(m.kind, m.reason) for m in stored.spans] == [
        (MarkKind.table_cell, "table, unverified"),
        (MarkKind.gap, "unread ink"),
    ]


async def test_a_quote_overlapping_a_mark_reports_it(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    doc_id = await _ingest(engine, corpus, assessment=_assessment())
    verifier = _verifier(engine)

    marked = await verifier.verify("Brill 9, Cowley", doc_id)
    clean = await verifier.verify("walked the boundary at dawn", doc_id)
    across_gap = await verifier.verify("the ink is gone. After the gap", doc_id)

    assert marked.verified  # the tier is untouched by the mark
    assert marked.transcription is not None
    assert marked.transcription.assessed is True
    assert [m.reason for m in marked.transcription.overlaps] == ["table, unverified"]
    assert clean.transcription is not None
    assert clean.transcription.assessed is True
    assert clean.transcription.overlaps == []
    assert across_gap.transcription is not None
    assert [m.kind for m in across_gap.transcription.overlaps] == [MarkKind.gap]

    payload = await verify_quote.handler(
        SimpleNamespace(verification=verifier), text="Brill 9", document_id=str(doc_id)
    )
    assert payload["verified"] is True
    assert payload["transcription"]["assessed"] is True
    assert payload["transcription"]["overlaps"][0]["kind"] == "table_cell"
    assert payload["transcription"]["overlaps"][0]["reason"] == "table, unverified"


async def test_an_unassessed_document_says_not_assessed_rather_than_clean(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    doc_id = await _ingest(engine, corpus)
    incomplete_id = await _ingest(
        engine, corpus, assessment=_assessment(complete=False, spans=[])
    )

    unassessed = await _verifier(engine).verify("walked the boundary", doc_id)
    incomplete = await _verifier(engine).verify("walked the boundary", incomplete_id)

    assert unassessed.transcription is not None
    assert unassessed.transcription.assessed is False
    assert unassessed.transcription.status == "not_assessed"
    assert incomplete.transcription is not None
    assert incomplete.transcription.assessed is False
    assert incomplete.transcription.status == "incomplete"


async def test_an_assessment_of_other_text_reads_as_stale(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    doc_id = await _ingest(engine, corpus, assessment=_assessment())
    async with transaction(engine) as tx:
        await PGDocumentTextRepo(engine).put(
            tx, doc_id, TEXT.replace("dawn", "dusk"), "test", "2.0"
        )

    (report,) = await _transcriptions(engine).reports([(doc_id, 0, len(TEXT))])

    assert report.assessed is False
    assert report.status == "stale"
    assert report.overlaps == []


async def test_marks_survive_reindex_chunks(engine: AsyncEngine, corpus: Corpus) -> None:
    doc_id = await corpus.add_document(language="en")
    # Two 1.0-style passages whose spans do not describe them (the old chunker
    # always wrote char_start 0), so the re-chunk really rebuilds them.
    halves = [TEXT[:120], TEXT[120:]]
    old = [
        PassageDraft(
            position=index,
            char_start=0,
            char_end=len(half),
            text=half,
            chunker="prose_window",
            chunker_version="1.0",
        )
        for index, half in enumerate(halves)
    ]
    async with transaction(engine) as tx:
        await PGDocumentTextRepo(engine).put(tx, doc_id, TEXT, "test", "1.0")
        await PGPassageRepo(engine).insert_many(tx, doc_id, old)
    service = _transcriptions(engine)
    before = await service.update(doc_id, _assessment())

    report = await ReindexService(
        engine, PGPassageRepo(engine), PGDocumentTextRepo(engine), FakeEmbedding()
    ).reindex_chunks([doc_id])

    assert report.documents_reindexed == 1
    after = await service.get(doc_id)
    assert after == before
    rebuilt = await PGPassageRepo(engine).get_by_document(doc_id)
    assert all(p.chunker_version != "1.0" for p in rebuilt)
    reports = await service.reports(
        [(doc_id, p.char_start, p.char_end) for p in rebuilt]
    )
    assert any(m.reason == "table, unverified" for r in reports for m in r.overlaps)


async def test_quality_only_update_replaces_the_assessment_without_a_new_document(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    source = f"test://wp7/{new_id()}"
    first = await _ingest(engine, corpus, assessment=_assessment(), source=source)
    better = _assessment(version="test-2", spans=[])

    result = await _orchestrator(engine).ingest_drafts(
        "Survey",
        "generic",
        _drafts(TEXT),
        source=source,
        full_text=TEXT,
        assessment=better,
    )

    assert result["document_id"] == str(first)
    assert result["skipped"] == "duplicate"
    assert result["assessment_updated"] is True
    async with engine.connect() as conn:
        count = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(documents)
                .where(documents.c.source == source)
            )
        ).scalar_one()
        assessments = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(text_assessments)
                .where(text_assessments.c.document_id == first)
            )
        ).scalar_one()
    assert count == 1
    assert assessments == 1
    stored = await _transcriptions(engine).get(first)
    assert stored is not None
    assert stored.version == "test-2"
    assert stored.spans == []


async def test_an_assessment_past_the_end_of_the_text_is_refused(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    doc_id = await _ingest(engine, corpus)
    beyond = _assessment(
        spans=[
            UncertainSpanDraft(
                char_start=0, char_end=len(TEXT) + 1, kind=MarkKind.uncertain
            )
        ]
    )
    wrong_text = _assessment(text_digest=text_digest("other text").hex())

    with pytest.raises(ValueError, match="runs past the end"):
        await _transcriptions(engine).update(doc_id, beyond)
    with pytest.raises(ValueError, match="does not match"):
        await _transcriptions(engine).update(doc_id, wrong_text)
    assert await _transcriptions(engine).get(doc_id) is None


async def test_search_reports_marks_on_the_hit_and_on_its_expanded_window(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    """The chunk matched is clean; the window read around it reaches the table."""
    word = f"zq{new_id().hex[:10]}"
    text = (
        f"Table 1. Stones by parish: {TABLE}. The surveyor kept a {word} "
        "ledger of the walk and signed each page in the margin by hand."
    )
    cut = text.index("The surveyor")
    result = await _orchestrator(engine).ingest_drafts(
        "Ledger",
        "generic",
        _drafts(text, cuts=(cut,)),
        source=f"test://wp7/{new_id()}",
        full_text=text,
        language="en",
        assessment=TranscriptionAssessmentDraft(
            assessor="kindle-reocr",
            version="test-1",
            spans=[
                UncertainSpanDraft(
                    char_start=text.index(TABLE),
                    char_end=text.index(TABLE) + len(TABLE),
                    kind=MarkKind.table_cell,
                    reason="table, unverified",
                )
            ],
        ),
    )
    corpus.adopt(UUID(result["document_id"]))
    texts = PGDocumentTextRepo(engine)
    search = HybridSearchService(
        passages=PGPassageRepo(engine),
        embedding=FakeEmbedding(),
        reranker=NoRerank(),
        windows=PassageWindowReader(
            document_nodes=PGDocumentNodeRepo(engine),
            document_texts=texts,
            max_tokens=200,
            min_tokens=50,
        ),
        transcriptions=_transcriptions(engine),
    )

    found = await search.find_passages(
        SearchQuery(text=word, fusion_mode=FusionMode.keyword_only, rerank=False, k=5)
    )

    (hit,) = found.hits
    assert hit.char_start == cut
    assert hit.transcription is not None
    assert hit.transcription.assessed is True
    assert hit.transcription.overlaps == []
    assert hit.window is not None
    assert hit.window.char_start < cut
    assert hit.window.transcription is not None
    assert [m.reason for m in hit.window.transcription.overlaps] == ["table, unverified"]


async def test_passage_context_reports_marks_per_passage(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    doc_id = await _ingest(engine, corpus, assessment=_assessment())
    passages = sorted(
        await PGPassageRepo(engine).get_by_document(doc_id), key=lambda p: p.position
    )
    container = SimpleNamespace(
        passage_repo=PGPassageRepo(engine),
        document_repo=PGDocumentRepo(engine),
        transcriptions=_transcriptions(engine),
    )

    payload = await get_passage_context.handler(
        container, passage_id=str(passages[0].id), before=0, after=2
    )

    assert payload["target"]["transcription"]["overlaps"] == []
    table, tail = payload["after"]
    assert [m["kind"] for m in table["transcription"]["overlaps"]] == ["table_cell"]
    # The gap is a zero-width mark inside the third passage.
    assert [m["kind"] for m in tail["transcription"]["overlaps"]] == ["gap"]
    assert payload["warnings"] == []
