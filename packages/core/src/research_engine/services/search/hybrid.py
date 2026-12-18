"""Hybrid search service with filter pushdown and parallel retrieval."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

from research_engine.domain.common import FusionMode
from research_engine.domain.errors import EmbeddingUnavailable, RerankUnavailable
from research_engine.domain.passages import (
    PassageHit,
    ScoreBreakdown,
    SearchQuery,
    SearchResult,
)
from research_engine.services.search.fusion import rrf_fuse, weighted_fuse
from research_engine.services.search.langconfig import pg_config

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from research_engine.domain.filter_extension import FilterExtension
    from research_engine.domain.passages import Passage
    from research_engine.ports.embedding import EmbeddingPort
    from research_engine.ports.repositories import PassageRepo
    from research_engine.ports.reranker import RerankerPort
    from research_engine.services.search.hit_source import HitSourceReader
    from research_engine.services.search.windows import PassageWindowReader

logger = structlog.get_logger()


class HybridSearchService:
    def __init__(
        self,
        passages: PassageRepo,
        embedding: EmbeddingPort,
        reranker: RerankerPort,
        get_filter_extensions: Callable[[], dict[str, FilterExtension]] | None = None,
        windows: PassageWindowReader | None = None,
        hit_sources: HitSourceReader | None = None,
        get_unsearchable_types: Callable[[], list[str]] | None = None,
    ) -> None:
        self._passages = passages
        self._embedding = embedding
        self._reranker = reranker
        self._get_filter_extensions = get_filter_extensions
        #: Container types whose units are documents of their own — a collected
        #: volume whose letters were split out. A search that names no document
        #: types leaves them out, or every letter would be found twice: once as
        #: itself and once inside the volume. A callable, read per search, so a
        #: pack enabled after start-up takes effect.
        self._get_unsearchable_types = get_unsearchable_types
        # Optional so a service can be constructed without the document-text and
        # node repositories — tests do, and a corpus with no canonical text has
        # nothing to widen into. The composition root always supplies one, so
        # expansion is on in practice rather than opt-in.
        self._windows = windows
        # Same story: the citation draft needs the document and text tables,
        # which unit fakes do not have. Always set in practice.
        self._hit_sources = hit_sources
        # Once per process: the first keyword-only answer explains itself in
        # the log, the thousandth would bury everything else.
        self._warned_embedding = False
        self._warned_rerank = False

    async def find_passages(self, query: SearchQuery) -> SearchResult:
        # Stage 1: Build candidate set from filters
        candidate_ids: list[UUID] | None = None
        filters_applied: dict = {}

        # An explicit language restricts keyword search to that stemmer; without
        # one, keyword_search spans every language present in the corpus. Never
        # assume English — the corpus is multilingual and bge-m3 is too.
        lang_config = (
            pg_config(query.filters.language)
            if query.filters and query.filters.language
            else None
        )

        # Containers are left out unless the caller named document types —
        # naming one is how a container is searched on purpose.
        excluded: list[str] = []
        if not (query.filters and query.filters.document_types):
            excluded = list(self._get_unsearchable_types() if self._get_unsearchable_types else [])
            if query.filters and query.filters.exclude_document_types:
                excluded = sorted(set(excluded) | set(query.filters.exclude_document_types))

        if query.filters:
            filter_dict = query.filters.model_dump(exclude_none=True)
            # extension_logic has a non-None default, so it is present even when
            # nothing is actually being filtered. On its own it narrows nothing;
            # treating it as a filter would run a full-corpus candidate scan and
            # report a filter that did no work. An exclusion on its own is the
            # same: it is applied inside the vector and keyword queries instead.
            if filter_dict.keys() - {"extension_logic", "exclude_document_types"}:
                if excluded:
                    filter_dict["exclude_document_types"] = excluded
                exts = self._get_filter_extensions() if self._get_filter_extensions else None
                candidate_ids = await self._passages.filter_candidate_ids(
                    filter_dict,
                    filter_extensions=exts,
                )
                filters_applied = filter_dict
                if not candidate_ids:
                    return SearchResult(hits=[], total_candidates=0, applied_filters=filters_applied)

        total_candidates = len(candidate_ids) if candidate_ids else 0
        # Only the unfiltered path needs the exclusion passed down: a candidate
        # list has already applied it.
        unfiltered_exclusion = excluded if candidate_ids is None else None
        if excluded:
            filters_applied = {**filters_applied, "exclude_document_types": excluded}
        degraded: list[str] = []
        notes: list[str] = []

        # Handle single-mode searches
        if query.fusion_mode == FusionMode.vector_only:
            query_vec = await self._embedding.embed(query.text)
            vec_hits = await self._passages.vector_search(
                query_vec, self._embedding.model_name, self._embedding.model_version,
                candidate_ids, query.k if not query.rerank else query.rerank_n,
                **_exclusion(unfiltered_exclusion),
            )
            fused = [(pid, s, {"vector": s}) for pid, s in vec_hits]
        elif query.fusion_mode == FusionMode.keyword_only:
            kw_hits = await self._passages.keyword_search(
                query.text, lang_config, candidate_ids,
                query.k if not query.rerank else query.rerank_n,
                **_exclusion(unfiltered_exclusion),
            )
            fused = [(pid, s, {"keyword": s}) for pid, s in kw_hits]
        else:
            # Stage 2: Parallel vector + keyword retrieval
            try:
                query_vec = await self._embedding.embed(query.text)
            except EmbeddingUnavailable as exc:
                # Keyword search alone is a worse answer than a fused one, and
                # a far better one than none. The vector half is missing when
                # the GPU host is down or the local model is not installed;
                # neither is a reason to leave the question unanswered, and
                # `degraded` tells the caller which half they got.
                if not self._warned_embedding:
                    logger.warning(
                        "embedding_unavailable_keyword_only",
                        error=str(exc),
                        detail="Searches answer from keyword matching alone until "
                        "embedding is available again.",
                    )
                    self._warned_embedding = True
                kw_hits = await self._passages.keyword_search(
                    query.text, lang_config, candidate_ids,
                    query.k if not query.rerank else query.rerank_n,
                    **_exclusion(unfiltered_exclusion),
                )
                fused = [(pid, s, {"keyword": s}) for pid, s in kw_hits]
                degraded.append("embedding_unavailable")
                notes.append(f"Keyword matching only: {exc}")
            else:
                vec_task = asyncio.create_task(
                    self._passages.vector_search(
                        query_vec, self._embedding.model_name, self._embedding.model_version,
                        candidate_ids, query.k_vec,
                        **_exclusion(unfiltered_exclusion),
                    )
                )
                kw_task = asyncio.create_task(
                    self._passages.keyword_search(
                        query.text, lang_config, candidate_ids, query.k_kw,
                        **_exclusion(unfiltered_exclusion),
                    )
                )
                vec_hits, kw_hits = await asyncio.gather(vec_task, kw_task)

                # Stage 3: Fusion
                if query.fusion_mode == FusionMode.weighted:
                    fused = weighted_fuse(vec_hits, kw_hits, alpha=query.alpha)
                else:
                    fused = rrf_fuse(vec_hits, kw_hits)

        # Stage 4: Optional rerank
        top_n = fused[:query.rerank_n] if query.rerank else fused[:query.k]
        final_items = top_n[:query.k]

        # One read for the whole candidate set, reused by both the reranker and
        # hydration. What the reranker receives is chunk text and only chunk
        # text: the expanded window is a read-side concern, and letting it reach
        # the cross-encoder would make ranking depend on it.
        top_ids = [pid for pid, _, _ in top_n]
        loaded = {p.id: p for p in await self._passages.get_many(top_ids)}

        if query.rerank and top_n:
            top_texts = [
                loaded[pid].text if pid in loaded else "" for pid in top_ids
            ]
            try:
                reranked = await self._reranker.rerank(
                    query.text, top_ids, top_texts, query.k,
                )
            except RerankUnavailable as exc:
                # Return the fused ranking rather than nothing. Reranking
                # refines an ordering that is already useful, so an unreachable
                # cross-encoder should cost precision, not the whole answer —
                # and `degraded` means the caller can tell the difference.
                if not self._warned_rerank:
                    logger.warning(
                        "rerank_skipped",
                        error=str(exc),
                        candidates=len(top_n),
                        detail="Returning fused results unreranked; said once, "
                        "every result carries the marker.",
                    )
                    self._warned_rerank = True
                degraded.append("rerank_unavailable")
                notes.append(f"Not reranked: {exc}")
            else:
                # Merge rerank scores with existing breakdowns
                breakdown_map = {pid: bd for pid, _, bd in top_n}
                final_items = []
                for pid, rerank_score in reranked:
                    bd = breakdown_map.get(pid, {})
                    bd["rerank"] = rerank_score
                    final_items.append((pid, rerank_score, bd))

        # Stage 5: Hydrate
        hits = await self._hydrate(final_items, loaded)

        return SearchResult(
            hits=hits,
            total_candidates=total_candidates,
            applied_filters=filters_applied,
            degraded=degraded,
            notes=notes,
        )

    async def similar_to(
        self, passage_id: UUID, k: int = 20, candidate_ids: list[UUID] | None = None
    ) -> list[PassageHit]:
        """Find passages similar to a given passage."""
        embedding = await self._passages.get_embedding(
            passage_id, self._embedding.model_name, self._embedding.model_version,
        )
        if not embedding:
            return []

        excluded = (
            self._get_unsearchable_types()
            if candidate_ids is None and self._get_unsearchable_types
            else None
        )
        hits = await self._passages.vector_search(
            embedding, self._embedding.model_name, self._embedding.model_version,
            candidate_ids, k + 1,  # +1 to exclude self
            **_exclusion(excluded),
        )
        # Exclude self
        hits = [(pid, s) for pid, s in hits if pid != passage_id][:k]
        return await self._hydrate([(pid, s, {"vector": s}) for pid, s in hits])

    async def _hydrate(
        self,
        items: list[tuple[UUID, float, dict]],
        loaded: dict[UUID, Passage] | None = None,
    ) -> list[PassageHit]:
        """Turn ranked ids into hits.

        *loaded* is the candidate set `find_passages` already read. `similar_to`
        has no such set and passes nothing, so the fetch happens here instead —
        one query either way, never one per hit.
        """
        if loaded is None:
            loaded = {
                p.id: p for p in await self._passages.get_many([i[0] for i in items])
            }
        found = [(i, loaded[i[0]]) for i in items if i[0] in loaded]
        # After ranking, never before: the window is what a reader reads, and
        # letting it reach the cross-encoder would make scores depend on it.
        windows = (
            await self._windows.read([p for _, p in found]) if self._windows else {}
        )
        # The citation draft, batched across the page the same way.
        sources = (
            await self._hit_sources.read([p for _, p in found])
            if self._hit_sources
            else {}
        )

        hits = []
        for (pid, score, breakdown), passage in found:
            hits.append(
                PassageHit(
                    passage_id=pid,
                    document_id=passage.document_id,
                    score=score,
                    score_breakdown=ScoreBreakdown(
                        vector=breakdown.get("vector") or breakdown.get("list_0", {}).get("score"),
                        keyword=breakdown.get("keyword") or breakdown.get("list_1", {}).get("score"),
                        rerank=breakdown.get("rerank"),
                        rrf=score if "list_0" in breakdown else None,
                    ),
                    text=passage.text,
                    metadata=passage.metadata,
                    locator=passage.locator,
                    char_start=passage.char_start,
                    char_end=passage.char_end,
                    node_id=passage.node_id,
                    window=windows.get(pid),
                    source=sources.get(pid),
                )
            )
        return hits


def _exclusion(types: list[str] | None) -> dict[str, list[str]]:
    """The exclusion keyword, only when there is something to exclude.

    Passed as a keyword only when non-empty, so a passage repository that
    predates it — a test double, an older adapter — still works for every
    search that excludes nothing.
    """
    return {"exclude_document_types": types} if types else {}
