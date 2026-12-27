from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from research_engine.adapters.event_client import EventServiceAdapter
from research_engine.adapters.inference.gpu_host import GpuHostError
from research_engine.adapters.ingestion_client import IngestionServiceAdapter
from research_engine.domain.events import Event as CoreEvent
from research_engine.domain.events import EventFilter as CoreEventFilter
from research_engine.domain.events import TimelineBucket as CoreTimelineBucket
from research_engine.plugins.loader import LoadedPlugin, PluginLoader
from research_engine.plugins.registry import PluginRegistry
from research_engine_sdk import EmbeddingUnavailable as SDKEmbeddingUnavailable
from research_engine_sdk import (
    Event,
    EventClient,
    EventFilter,
    IngestionClient,
    PassageDraft,
    PluginContext,
    PluginPermissions,
)


def test_ingestion_adapter_conforms_to_sdk_protocol() -> None:
    adapter = IngestionServiceAdapter(AsyncMock(), PluginRegistry())
    assert isinstance(adapter, IngestionClient)


async def test_full_text_ingest_uses_registered_chunker_and_canonical_text() -> None:
    registry = PluginRegistry()
    registry.register_document_type(
        "letter", {"default_chunker": "whole_or_paragraph"}, "history"
    )
    orchestrator = AsyncMock()
    orchestrator.ingest_drafts.return_value = {
        "document_id": "doc-1",
        "passage_count": 1,
        "node_count": 2,
    }
    adapter = IngestionServiceAdapter(orchestrator, registry)
    text = "# Letter\n\nDear reader."

    result = await adapter.ingest_document(
        title="Letter",
        document_type="letter",
        text=text,
        source="fixture:letter",
        sections=[
            {
                "char_start": 0,
                "char_end": len(text),
                "heading": "Letter",
                "level": 1,
            }
        ],
    )

    assert result["document_id"] == "doc-1"
    call = orchestrator.ingest_drafts.await_args
    assert call.kwargs["full_text"] == text
    assert call.args[2][0].text == text
    assert call.kwargs["node_drafts"][0].node_type == "document"
    assert call.kwargs["node_drafts"][1].title == "Letter"


def _book_adapter(ensure_embedder, events: list[str] | None = None):
    registry = PluginRegistry()
    registry.register_document_type("logos_book", {}, "logos")
    orchestrator = AsyncMock()

    async def store(*args, **kwargs):
        if events is not None:
            events.append("store")
        return {"document_id": "doc-1"}

    orchestrator.ingest_drafts.side_effect = store
    adapter = IngestionServiceAdapter(
        orchestrator, registry, ensure_embedder=ensure_embedder
    )
    return adapter, orchestrator


def _draft(text: str, start: int = 0) -> PassageDraft:
    return PassageDraft(
        position=0,
        char_start=start,
        char_end=start + len(text),
        text=text,
        chunker="test",
        chunker_version="1",
    )


async def test_plugin_store_wakes_the_gpu_host_before_embedding() -> None:
    # A Logos ingest reaches the embedder only through this adapter, so this
    # is the bracket that keeps it from walking a whole book into a server
    # that idle-exited.
    events: list[str] = []

    async def ensure():
        events.append("wake")
        return "started"

    adapter, _ = _book_adapter(ensure, events)
    text = "In the beginning."

    await adapter.ingest_drafts(
        "Book", "logos_book", [_draft(text)], full_text=text
    )

    assert events == ["wake", "store"]


async def test_a_store_rejected_on_its_own_terms_never_wakes_the_gpu() -> None:
    ensure = AsyncMock()
    adapter, orchestrator = _book_adapter(ensure)

    with pytest.raises(ValueError, match="canonical span"):
        await adapter.ingest_drafts(
            "Book", "logos_book", [_draft("elsewhere")], full_text="In the beginning."
        )

    ensure.assert_not_awaited()
    orchestrator.ingest_drafts.assert_not_awaited()


async def test_a_failed_wake_reaches_plugins_as_embedding_unavailable() -> None:
    # Plugins already answer EmbeddingUnavailable by keeping their checkpoint
    # and reporting `embedding_unavailable`; a GpuHostError would escape that
    # and fail the tool outright.
    async def ensure():
        raise GpuHostError("Could not start marginalia-embed.service")

    adapter, orchestrator = _book_adapter(ensure)
    text = "In the beginning."

    with pytest.raises(SDKEmbeddingUnavailable, match="Could not start") as caught:
        await adapter.ingest_drafts(
            "Book", "logos_book", [_draft(text)], full_text=text
        )

    assert isinstance(caught.value.__cause__, GpuHostError)
    orchestrator.ingest_drafts.assert_not_awaited()


def test_event_adapter_conforms_to_sdk_protocol() -> None:
    adapter = EventServiceAdapter(AsyncMock(), lambda: None)
    assert isinstance(adapter, EventClient)


async def test_event_query_accepts_and_returns_sdk_dtos() -> None:
    event = CoreEvent(
        id=uuid4(),
        event_type="letter_sent",
        timestamp_start=datetime(1863, 1, 1, tzinfo=UTC),
        created_at=datetime.now(UTC),
    )
    service = AsyncMock()
    service.query.return_value = (
        [event],
        [CoreTimelineBucket(bucket="1863-01", count=1)],
    )
    adapter = EventServiceAdapter(service, lambda: None)
    actor_id = uuid4()

    events, buckets = await adapter.query(
        EventFilter(event_types=["letter_sent"], actor_entity_ids=[actor_id]),
        group_by="month",
    )

    sent_filter = service.query.await_args.args[0]
    assert isinstance(sent_filter, CoreEventFilter)
    assert sent_filter.actor_entity_ids == [actor_id]
    assert isinstance(events[0], Event)
    assert buckets[0].bucket == "1863-01"


def test_loader_injects_distribution_context(tmp_path) -> None:
    registry = PluginRegistry()
    loader = PluginLoader(
        AsyncMock(),
        registry,
        tmp_path / "plugin-data",
        database_url="postgresql+asyncpg://user:secret@db/research",
    )
    manifest = SimpleNamespace(permissions=PluginPermissions())
    discovery = SimpleNamespace(
        manifest=manifest,
        plugin_id="sample",
        distribution_name="marginalia-ai-plugin-sample",
        distribution_version="1.2.3",
    )
    loader._loaded["sample"] = LoadedPlugin(discovery)

    clients = loader.build_plugin_clients("sample")

    assert isinstance(clients["context"], PluginContext)
    assert clients["context"].plugin_id == "sample"
    assert clients["context"].distribution_version == "1.2.3"
    assert clients["context"].data_dir == (tmp_path / "plugin-data" / "sample").resolve()
    assert clients["context"].data_dir.is_dir()
    database_url = clients["context"].database_url
    assert database_url is not None
    assert database_url.get_secret_value().endswith("@db/research")
    assert "secret" not in repr(clients["context"])
