"""The local models as files: on disk or not, and the download policy around them.

A 2.3 GB download inside an MCP call looks like a hung server. So a search
never downloads; bulk work may, and says so; and `models pull` does it on
purpose, with the size said first.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from research_engine.adapters.inference import models
from research_engine.adapters.inference.routing import (
    CPU_RERANK_HINT,
    LazyEmbedding,
    LazyReranker,
)
from research_engine.cli import models as models_cli
from research_engine.domain.errors import EmbeddingUnavailable, RerankUnavailable

pytestmark = pytest.mark.unit


class FakeLocal:
    """A local adapter: identity known, weights not loaded, cache state settable."""

    model_name, model_version, dim = "BAAI/bge-m3", "1.0", 1024

    def __init__(self, *, cached: bool) -> None:
        self.cached = cached
        self.loaded = False
        self.loads = 0
        self.calls = 0

    def is_cached(self) -> bool:
        return self.cached

    async def load(self) -> None:
        self.loads += 1
        self.loaded = True

    async def embed(self, text):
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts):
        self.calls += 1
        self.loaded = True
        return [[0.1] * self.dim for _ in texts]

    async def rerank(self, query, passage_ids, texts, k):
        self.calls += 1
        return [(pid, 1.0) for pid in passage_ids[:k]]


class TestCacheFacts:
    def test_sizes_are_known_for_the_defaults(self) -> None:
        assert models.download_size("BAAI/bge-m3") == "2.3 GB"
        assert models.download_size("someone/other") == "several GB"

    def test_the_hint_names_the_command_and_the_size(self) -> None:
        hint = models.not_downloaded_hint("BAAI/bge-m3", "embedding")
        assert "research-engine models pull" in hint
        assert "2.3 GB" in hint
        assert "not fetched during a search" in hint

    def test_format_bytes(self) -> None:
        assert models.format_bytes(2_290_000_000) == "2.29 GB"
        assert models.format_bytes(400_000_000) == "400 MB"

    def test_is_cached_is_false_without_the_hub_library(self, monkeypatch) -> None:
        import sys

        monkeypatch.setitem(sys.modules, "huggingface_hub", None)
        assert models.is_cached("BAAI/bge-m3") is False
        assert models.cached_size_bytes("BAAI/bge-m3") is None


class TestQueryPathNeverDownloads:
    @pytest.mark.asyncio
    async def test_an_uncached_model_degrades_the_search_with_the_hint(self) -> None:
        inner = FakeLocal(cached=False)
        query = LazyEmbedding("BAAI/bge-m3", 1024, lambda: inner, download=False)

        with pytest.raises(EmbeddingUnavailable, match="models pull"):
            await query.embed("mishpat")
        assert inner.calls == 0

    @pytest.mark.asyncio
    async def test_bulk_may_download_and_says_so_once(self, caplog) -> None:
        inner = FakeLocal(cached=False)
        bulk = LazyEmbedding("BAAI/bge-m3", 1024, lambda: inner, download=True)

        await bulk.embed_batch(["a"])
        await bulk.embed_batch(["b"])

        assert inner.calls == 2
        assert bulk._announced  # noqa: SLF001

    @pytest.mark.asyncio
    async def test_a_cached_model_runs_on_the_query_path(self) -> None:
        inner = FakeLocal(cached=True)
        query = LazyEmbedding("BAAI/bge-m3", 1024, lambda: inner, download=False)

        assert len(await query.embed("mishpat")) == 1024
        assert inner.calls == 1

    @pytest.mark.asyncio
    async def test_once_loaded_the_cache_is_not_asked_again(self) -> None:
        inner = FakeLocal(cached=True)
        inner.loaded = True
        inner.cached = False  # a cache cleared under a running process changes nothing
        query = LazyEmbedding("BAAI/bge-m3", 1024, lambda: inner, download=False)

        await query.embed("x")
        assert inner.calls == 1


class TestRerankerBounds:
    @pytest.mark.asyncio
    async def test_an_uncached_reranker_is_skipped_with_the_hint(self) -> None:
        inner = FakeLocal(cached=False)
        lazy = LazyReranker("BAAI/bge-reranker-v2-m3", lambda: inner, timeout=30)

        with pytest.raises(RerankUnavailable, match="models pull"):
            await lazy.rerank("q", [], ["t"], 1)

    @pytest.mark.asyncio
    async def test_the_default_provider_skips_reranking_on_a_cpu(self, monkeypatch) -> None:
        """48.8 s of a 49.1 s search, measured. The default must not cost that."""
        monkeypatch.setattr(models, "accelerator", lambda: None)
        inner = FakeLocal(cached=True)
        lazy = LazyReranker("m", lambda: inner, timeout=30, allow_cpu=False)

        with pytest.raises(RerankUnavailable, match="no GPU"):
            await lazy.rerank("q", [], ["t"], 1)
        # Decided once; later searches do not re-probe torch.
        monkeypatch.setattr(models, "accelerator", lambda: "cuda")
        with pytest.raises(RerankUnavailable):
            await lazy.rerank("q", [], ["t"], 1)
        assert inner.calls == 0
        assert "RE_RERANKER_PROVIDER=local_bge" in CPU_RERANK_HINT

    @pytest.mark.asyncio
    async def test_an_explicit_provider_reranks_on_a_cpu(self, monkeypatch) -> None:
        monkeypatch.setattr(models, "accelerator", lambda: None)
        inner = FakeLocal(cached=True)
        lazy = LazyReranker("m", lambda: inner, timeout=30, allow_cpu=True)

        assert await lazy.rerank("q", ["a"], ["t"], 1) == [("a", 1.0)]
        assert inner.loads == 1

    @pytest.mark.asyncio
    async def test_an_accelerator_reranks_under_the_default(self, monkeypatch) -> None:
        monkeypatch.setattr(models, "accelerator", lambda: "mps")
        inner = FakeLocal(cached=True)
        lazy = LazyReranker("m", lambda: inner, timeout=30, allow_cpu=False)

        assert await lazy.rerank("q", ["a"], ["t"], 1) == [("a", 1.0)]

    @pytest.mark.asyncio
    async def test_a_slow_rerank_is_abandoned_for_this_search(self) -> None:
        import asyncio

        class Slow(FakeLocal):
            async def rerank(self, query, passage_ids, texts, k):
                await asyncio.sleep(0.2)
                return []

        lazy = LazyReranker("m", lambda: Slow(cached=True), timeout=0.01)

        with pytest.raises(RerankUnavailable, match="longer than 0s"):
            await lazy.rerank("q", ["a"], ["t"], 1)

    @pytest.mark.asyncio
    async def test_loading_happens_outside_the_timeout(self) -> None:
        """A first-call load that outlasts the timeout must not disable reranking."""
        import asyncio

        class SlowLoad(FakeLocal):
            async def load(self) -> None:
                await asyncio.sleep(0.05)
                self.loaded = True

        lazy = LazyReranker("m", lambda: SlowLoad(cached=True), timeout=0.01)

        assert await lazy.rerank("q", ["a"], ["t"], 1) == [("a", 1.0)]


class TestPullCommand:
    def _settings(self, **overrides):
        base = {
            "embedding_provider": "local_bge",
            "reranker_provider": "local_bge",
            "embedding_model": "BAAI/bge-m3",
            "reranker_model": "BAAI/bge-reranker-v2-m3",
            "resolved_inference_base_url": None,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_pulls_only_what_is_missing_and_says_the_size_first(self, monkeypatch) -> None:
        monkeypatch.setattr(models_cli, "local_inference_installed", lambda: True)
        monkeypatch.setattr(models, "is_cached", lambda name: name == "BAAI/bge-m3")
        monkeypatch.setattr(
            models,
            "cached_size_bytes",
            lambda name: 2_290_000_000 if name == "BAAI/bge-m3" else None,
        )
        pulled: list[tuple[str, str]] = []
        lines: list[str] = []

        ok = models_cli.pull_models(
            self._settings(),
            echo=lines.append,
            download=lambda name, kind: pulled.append((name, kind)),
        )

        assert ok
        assert pulled == [("BAAI/bge-reranker-v2-m3", "reranker")]
        assert any("already downloaded" in line for line in lines)
        assert any("Downloading BAAI/bge-reranker-v2-m3 (2.3 GB)" in line for line in lines)

    def test_without_the_extra_there_is_nothing_to_pull(self, monkeypatch) -> None:
        monkeypatch.setattr(models_cli, "local_inference_installed", lambda: False)
        lines: list[str] = []

        assert models_cli.pull_models(self._settings(), echo=lines.append) is False
        assert "local-inference" in lines[0]

    def test_remote_configurations_have_no_local_targets(self, monkeypatch) -> None:
        monkeypatch.setattr(models_cli, "local_inference_installed", lambda: True)
        settings = self._settings(embedding_provider="remote_api", reranker_provider="remote_api")

        assert models_cli.local_targets(settings) == []
        lines: list[str] = []
        assert models_cli.pull_models(settings, echo=lines.append) is True
        assert "nothing to download" in lines[0]


class TestOneCopyOfEachModel:
    """transformers fetches a converted second copy of bge-m3 unless told not to."""

    def test_pulling_turns_the_second_download_off_first(self, monkeypatch) -> None:
        import os
        import sys

        monkeypatch.delenv("DISABLE_SAFETENSORS_CONVERSION", raising=False)
        seen: list[str | None] = []
        fake = SimpleNamespace(
            SentenceTransformer=lambda *_a, **_k: seen.append(
                os.environ.get("DISABLE_SAFETENSORS_CONVERSION")
            )
        )
        monkeypatch.setitem(sys.modules, "sentence_transformers", fake)

        models.pull_model("BAAI/bge-m3", "embedding")

        assert seen == ["true"]

    def test_an_operators_own_setting_wins(self, monkeypatch) -> None:
        import os

        monkeypatch.setenv("DISABLE_SAFETENSORS_CONVERSION", "false")
        models.prevent_duplicate_download()
        assert os.environ["DISABLE_SAFETENSORS_CONVERSION"] == "false"


def test_an_intel_mac_is_told_why_and_not_to_install_anything(monkeypatch) -> None:
    monkeypatch.setattr(models_cli, "pytorch_available", lambda: False)
    hint = models_cli.install_hint()
    assert "Intel" in hint
    assert "pip install" not in hint
