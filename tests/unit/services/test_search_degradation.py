"""A search whose reranker is unreachable answers anyway, and says it did.

The alternative behaviours are both worse. Raising loses an answer the engine
can still give from fused rankings in 291 ms. Falling back to a CPU
cross-encoder costs 48.8 s of a 49.1 s search, measured, with no indication of
why. Returning fused results and flagging them degrades in quality, visibly,
rather than in latency, invisibly.
"""

import uuid
from types import SimpleNamespace

import pytest

from research_engine.adapters.inference.routing import QueryEmbeddingWithFallback
from research_engine.domain.errors import EmbeddingUnavailable, RerankUnavailable
from research_engine.domain.passages import SearchQuery
from research_engine.services.search.hybrid import HybridSearchService

IDS = [uuid.uuid4() for _ in range(4)]
DOC = uuid.uuid4()


class FakePassages:
    async def vector_search(self, vec, model, version, candidates, k):
        return [(pid, 1.0 - i * 0.1) for i, pid in enumerate(IDS[:k])]

    async def keyword_search(self, text, lang, candidates, k):
        return [(pid, 0.5) for pid in IDS[:k]]

    def __init__(self) -> None:
        self.get_many_calls = 0

    def _passage(self, pid):
        index = IDS.index(pid) if pid in IDS else 0
        return SimpleNamespace(
            id=pid,
            document_id=DOC,
            text=f"passage {pid}",
            metadata={},
            locator={},
            char_start=index * 100,
            char_end=index * 100 + 60,
            node_id=None,
        )

    async def get(self, pid):
        return self._passage(pid)

    async def get_many(self, passage_ids):
        self.get_many_calls += 1
        return [self._passage(pid) for pid in passage_ids]


class FakeEmbedding:
    model_name, model_version, dim = "BAAI/bge-m3", "1.0", 1024

    async def embed(self, text):
        return [0.1] * self.dim


class DeadReranker:
    async def rerank(self, query, passage_ids, texts, k):
        raise RerankUnavailable("gpu-host is asleep")


class ReversingReranker:
    async def rerank(self, query, passage_ids, texts, k):
        return [(pid, float(i)) for i, pid in enumerate(reversed(passage_ids))][:k]


def _service(reranker):
    return HybridSearchService(
        passages=FakePassages(), embedding=FakeEmbedding(), reranker=reranker
    )


@pytest.mark.asyncio
async def test_unreachable_reranker_still_returns_results():
    result = await _service(DeadReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=True)
    )

    assert len(result.hits) == 3
    assert result.degraded == ["rerank_unavailable"]


@pytest.mark.asyncio
async def test_degraded_results_keep_fusion_order():
    """Falling back to the RRF ranking is the point — not an arbitrary order."""
    fused = await _service(DeadReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=False)
    )
    degraded = await _service(DeadReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=True)
    )

    assert [h.passage_id for h in degraded.hits] == [h.passage_id for h in fused.hits]


@pytest.mark.asyncio
async def test_a_working_reranker_leaves_no_degradation_marker():
    result = await _service(ReversingReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=True)
    )

    assert result.degraded == []
    assert result.hits[0].score_breakdown.rerank is not None


@pytest.mark.asyncio
async def test_reranking_actually_reorders_when_it_works():
    """Guards the degradation path from passing vacuously: if rerank never
    changed the order, the two branches would be indistinguishable."""
    working = await _service(ReversingReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=True)
    )
    degraded = await _service(DeadReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=True)
    )

    assert [h.passage_id for h in working.hits] != [h.passage_id for h in degraded.hits]


class RecordingReranker:
    """Captures what the cross-encoder was actually given."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def rerank(self, query, passage_ids, texts, k):
        self.texts = list(texts)
        return [(pid, 1.0 - i * 0.01) for i, pid in enumerate(passage_ids)][:k]


@pytest.mark.asyncio
async def test_the_candidate_set_is_read_once_not_once_per_hit():
    """Guards the read path against regressing to N+1.

    It previously issued one SELECT per id in each of two places — 50 single-row
    queries for a reranked k=20 search, 20 of them re-reading rows already read
    for the cross-encoder. Nothing about the returned results would look wrong if
    that came back, which is why it needs a test rather than a review.
    """
    passages = FakePassages()
    service = HybridSearchService(
        passages=passages, embedding=FakeEmbedding(), reranker=ReversingReranker()
    )

    await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=True))

    assert passages.get_many_calls == 1


@pytest.mark.asyncio
async def test_the_reranker_is_given_chunk_text():
    """Ranking must not depend on anything the read path adds.

    Expansion happens after this point, on the way out. If a future refactor let
    a widened window reach the cross-encoder, scores would silently change and
    every stored evaluation baseline would be wrong.
    """
    reranker = RecordingReranker()
    service = HybridSearchService(
        passages=FakePassages(), embedding=FakeEmbedding(), reranker=reranker
    )

    await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=True))

    assert reranker.texts
    assert all(t.startswith("passage ") for t in reranker.texts)


class UnreachableRemoteEmbedding:
    """The GPU host is down: every call raises, like the real client."""

    model_name, model_version, dim = "BAAI/bge-m3", "1.0", 1024

    async def embed_batch(self, texts):
        raise EmbeddingUnavailable("john-super-server is asleep")


class LocalFallbackEmbedding:
    """The laptop's own bge-m3, standing in for the 2.3 GB load."""

    model_name, model_version, dim = "BAAI/bge-m3", "1.0", 1024

    async def embed(self, text):
        return [0.1] * self.dim

    async def embed_batch(self, texts):
        return [[0.1] * self.dim for _ in texts]


@pytest.mark.asyncio
async def test_query_while_the_server_is_down_still_answers():
    """The whole degraded query path in one service: remote embedding falls
    back to local, remote reranking is skipped and flagged, hits come back.
    This is what `research-engine search` does with the unit stopped."""
    query_embedding = QueryEmbeddingWithFallback(
        UnreachableRemoteEmbedding(),
        LocalFallbackEmbedding,
        base_url="http://gpu-host:9882",
    )
    service = HybridSearchService(
        passages=FakePassages(),
        embedding=query_embedding,
        reranker=DeadReranker(),
    )

    result = await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=True))

    assert len(result.hits) == 3
    assert result.degraded == ["rerank_unavailable"]


# --- no embedding at all ------------------------------------------------------


class NoEmbedding:
    """Neither the local model nor a host: every embed call raises."""

    model_name, model_version, dim = "BAAI/bge-m3", "1.0", 1024

    async def embed(self, text):
        raise EmbeddingUnavailable("Local embedding support is not installed.")


class KeywordOnlyPassages(FakePassages):
    def __init__(self) -> None:
        super().__init__()
        self.vector_calls = 0

    async def vector_search(self, *args):
        self.vector_calls += 1
        return await super().vector_search(*args)


@pytest.mark.asyncio
async def test_without_embedding_a_hybrid_search_answers_from_keywords():
    """A base install, or a GPU host that is down with no local fallback.

    Keyword matching alone is a worse answer than fusion and a far better one
    than an error, and `degraded` says which the caller got.
    """
    passages = KeywordOnlyPassages()
    service = HybridSearchService(
        passages=passages, embedding=NoEmbedding(), reranker=ReversingReranker()
    )

    result = await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=False))

    assert len(result.hits) == 3
    assert result.degraded == ["embedding_unavailable"]
    assert passages.vector_calls == 0
    assert all(hit.score_breakdown.vector is None for hit in result.hits)


@pytest.mark.asyncio
async def test_without_embedding_reranking_still_applies_to_the_keyword_hits():
    service = HybridSearchService(
        passages=FakePassages(), embedding=NoEmbedding(), reranker=ReversingReranker()
    )

    result = await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=True))

    assert result.degraded == ["embedding_unavailable"]
    assert [hit.passage_id for hit in result.hits] == list(reversed(IDS))[:3]


@pytest.mark.asyncio
async def test_both_halves_down_reports_both():
    service = HybridSearchService(
        passages=FakePassages(), embedding=NoEmbedding(), reranker=DeadReranker()
    )

    result = await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=True))

    assert result.degraded == ["embedding_unavailable", "rerank_unavailable"]
    assert len(result.hits) == 3


@pytest.mark.asyncio
async def test_a_vector_only_search_has_nothing_to_fall_back_to():
    from research_engine.domain.common import FusionMode

    service = _service(ReversingReranker())
    service._embedding = NoEmbedding()  # noqa: SLF001

    with pytest.raises(EmbeddingUnavailable):
        await service.find_passages(
            SearchQuery(text="mishpat", k=3, fusion_mode=FusionMode.vector_only)
        )


@pytest.mark.asyncio
async def test_each_degraded_marker_comes_with_a_note_saying_why():
    """The marker says quality dropped; the note says what restores it."""
    service = HybridSearchService(
        passages=FakePassages(), embedding=NoEmbedding(), reranker=DeadReranker()
    )

    result = await service.find_passages(SearchQuery(text="mishpat", k=3, rerank=True))

    assert result.degraded == ["embedding_unavailable", "rerank_unavailable"]
    assert result.notes == [
        "Keyword matching only: Local embedding support is not installed.",
        "Not reranked: gpu-host is asleep",
    ]


@pytest.mark.asyncio
async def test_a_full_search_has_no_notes():
    result = await _service(ReversingReranker()).find_passages(
        SearchQuery(text="mishpat", k=3, rerank=True)
    )
    assert result.notes == []
