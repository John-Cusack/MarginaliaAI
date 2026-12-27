"""SDK ingestion client backed by the core orchestration boundary."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_engine.adapters.inference.gpu_host import GpuHostError
from research_engine.domain.errors import EmbeddingUnavailable
from research_engine.domain.nodes import DocumentNodeDraft
from research_engine.services.ingestion.pipeline import run_chunking
from research_engine.services.ingestion.structure import node_tree_for
from research_engine_sdk import NodeDraft, PassageDraft

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

    from research_engine.plugins.registry import PluginRegistry
    from research_engine.services.ingestion.orchestrator import IngestionOrchestrator
    from research_engine.services.ingestion.replace import DocumentReplacer
    from research_engine_sdk import TranscriptionAssessmentDraft


class IngestionServiceAdapter:
    """Apply SDK DTOs and full-text ingest requests to core transactions.

    Every store a plugin makes embeds, so each one first wakes the GPU host —
    the same bracket the `ingest` CLI runs, here because a plugin tool
    (`logos.ingest_book`, say) reaches the embedder through this adapter and
    nowhere else. Before it, a Logos ingest against an idle-exited server
    walked the whole book and then stopped at `embedding_unavailable` with the
    host sitting right there. A wake that fails is raised as
    `EmbeddingUnavailable`, which plugins already treat as "keep the
    checkpoint, re-run later".
    """

    def __init__(
        self,
        orchestrator: IngestionOrchestrator,
        registry: PluginRegistry,
        *,
        ensure_embedder: Callable[[], Awaitable[object]] | None = None,
        replacer: DocumentReplacer | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self._registry = registry
        self._ensure_embedder = ensure_embedder
        self._replacer = replacer

    async def _wake_embedder(self) -> None:
        # Called after the request is validated, so a malformed store never
        # spends a GPU warm-up.
        if self._ensure_embedder is None:
            return
        try:
            await self._ensure_embedder()
        except GpuHostError as exc:
            raise EmbeddingUnavailable(str(exc)) from exc

    async def ingest_paths(
        self, paths: list[Path], hint: str | None = None
    ) -> dict[str, Any]:
        await self._wake_embedder()
        return await self._orchestrator.ingest_paths(
            [Path(path) for path in paths], plugin_hint=hint
        )

    async def ingest_document(
        self,
        *,
        title: str,
        document_type: str,
        text: str,
        source: str = "",
        metadata: dict[str, Any] | None = None,
        language: str | None = None,
        sections: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self._registry.validate_document_type(document_type)
        definition = self._registry.list_document_types().get(document_type, {})
        chunker_id = definition.get("default_chunker", "prose_window")

        chunk_metadata = dict(metadata or {})
        if sections and chunker_id == "structural":
            chunk_metadata["sections"] = sections
        drafts = await run_chunking(
            text,
            chunker_id,
            chunk_metadata,
            parser_id="plugin_document",
        )
        node_drafts = (
            node_tree_for(text, title=title, sections=sections)
            if sections
            else None
        )
        await self._wake_embedder()
        return await self._orchestrator.ingest_drafts(
            title,
            document_type,
            drafts,
            source=source,
            metadata=metadata,
            language=language,
            full_text=text,
            node_drafts=node_drafts,
        )

    async def ingest_drafts(
        self,
        title: str,
        document_type: str,
        passage_drafts: list[PassageDraft],
        *,
        source: str = "",
        metadata: dict[str, Any] | None = None,
        language: str | None = None,
        full_text: str | None = None,
        node_drafts: list[NodeDraft] | None = None,
        assessment: TranscriptionAssessmentDraft | None = None,
    ) -> dict[str, Any]:
        self._registry.validate_document_type(document_type)
        if full_text is not None:
            check_passages_against_text(passage_drafts, full_text)
        kwargs: dict[str, Any] = {}
        if assessment is not None:
            kwargs["assessment"] = assessment
        await self._wake_embedder()
        return await self._orchestrator.ingest_drafts(
            title,
            document_type,
            passage_drafts,
            source=source,
            metadata=metadata,
            language=language,
            full_text=full_text,
            node_drafts=_core_nodes(node_drafts),
            **kwargs,
        )

    async def replace_document(
        self,
        old_document_id: UUID,
        *,
        title: str,
        document_type: str,
        passage_drafts: list[PassageDraft],
        full_text: str,
        bundle_digest: str,
        source: str = "",
        metadata: dict[str, Any] | None = None,
        language: str | None = None,
        node_drafts: list[NodeDraft] | None = None,
        assessment: TranscriptionAssessmentDraft | None = None,
    ) -> dict[str, Any]:
        if self._replacer is None:  # pragma: no cover - wiring error
            raise RuntimeError("replace_document is not wired in this container")
        self._registry.validate_document_type(document_type)
        await self._wake_embedder()
        report = await self._replacer.replace_document(
            old_document_id,
            title=title,
            document_type=document_type,
            passage_drafts=passage_drafts,
            full_text=full_text,
            bundle_digest=bundle_digest,
            source=source,
            metadata=metadata,
            language=language,
            node_drafts=_core_nodes(node_drafts),
            assessment=assessment,
        )
        return {
            **report.model_dump(mode="json"),
            "old_document_deleted": report.old_document_deleted,
        }

    async def find_existing(
        self, *, source: str | None = None, source_pattern: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._orchestrator.find_existing(
            source=source, source_pattern=source_pattern
        )


def check_passages_against_text(passage_drafts: list[Any], full_text: str) -> None:
    """Every passage must be exactly the slice of the canonical text it names."""
    for draft in passage_drafts:
        if draft.text != full_text[draft.char_start : draft.char_end]:
            raise ValueError(
                f"passage {draft.position} text does not match its canonical span"
            )


def _core_nodes(node_drafts: list[Any] | None) -> list[DocumentNodeDraft] | None:
    if not node_drafts:
        return None
    return [
        DocumentNodeDraft.model_validate(
            draft.model_dump() if isinstance(draft, NodeDraft) else draft
        )
        for draft in node_drafts
    ]
