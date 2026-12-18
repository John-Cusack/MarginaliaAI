"""Where inference runs, and what an unreachable GPU host means.

The behaviour under test is the answer to a question that used to have a bad
one: a single `RE_EMBEDDING_BASE_URL` decided placement, model identity and
failure policy at once, so a sleeping desktop took down search entirely.
"""

from __future__ import annotations

import pytest

from research_engine.adapters.embedding.wire import ModelMismatch
from research_engine.adapters.inference.routing import (
    LazyEmbedding,
    LazyReranker,
    QueryEmbeddingWithFallback,
    build_inference,
)
from research_engine.config.settings import Settings
from research_engine.domain.errors import (
    ConfigurationError,
    EmbeddingUnavailable,
    RerankUnavailable,
)

HOST = "http://gpu-host:9882"


class FakeEmbedding:
    model_name = "BAAI/bge-m3"
    model_version = "1.0"
    dim = 1024

    def __init__(self, raises: Exception | None = None) -> None:
        self.raises = raises
        self.calls = 0

    async def embed_batch(self, texts):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return [[0.5] * self.dim for _ in texts]

    async def embed(self, text):
        return (await self.embed_batch([text]))[0]


class TestPlacement:
    def test_local_mode_ignores_a_configured_host(self):
        """The off switch must not require deleting the address.

        Previously `use_remote = provider == "remote_api" or base_url`, so the
        URL's mere presence forced remote and the only way to disable offload
        was to destroy the setting.
        """
        backends = build_inference(
            Settings(embedding_provider="local_bge", inference_base_url=HOST)
        )
        assert "local" in backends.summary
        # Two wrappers (one may download, one may not) around one shared model.
        assert isinstance(backends.query_embedding, LazyEmbedding)
        assert isinstance(backends.bulk_embedding, LazyEmbedding)
        assert backends.query_embedding._build is backends.bulk_embedding._build  # noqa: SLF001

    def test_remote_without_a_host_is_a_configuration_error(self):
        with pytest.raises(ConfigurationError, match="RE_INFERENCE_BASE_URL"):
            build_inference(Settings(embedding_provider="remote_api"))

    def test_auto_without_a_host_runs_local(self):
        """`auto` means "offload if you can", and here there is nothing to."""
        backends = build_inference(
            Settings(embedding_provider="auto", reranker_provider="auto")
        )
        assert "local" in backends.summary

    def test_auto_gives_query_a_fallback_and_bulk_none(self):
        backends = build_inference(
            Settings(embedding_provider="auto", inference_base_url=HOST)
        )
        assert isinstance(backends.query_embedding, QueryEmbeddingWithFallback)
        # Bulk is the bare remote client: a corpus-wide run that silently moved
        # to a laptop would take days instead of hours, unattended.
        assert not isinstance(backends.bulk_embedding, QueryEmbeddingWithFallback)

    def test_deprecated_embedding_base_url_still_resolves(self):
        settings = Settings(embedding_provider="auto", embedding_base_url=HOST)
        assert settings.resolved_inference_base_url == HOST


class TestQueryFallback:
    @pytest.mark.asyncio
    async def test_falls_back_to_local_when_the_host_is_unreachable(self):
        remote = FakeEmbedding(raises=EmbeddingUnavailable("host is asleep"))
        local = FakeEmbedding()
        routed = QueryEmbeddingWithFallback(
            remote, lambda: local, base_url=HOST
        )

        vector = await routed.embed("mishpat")

        assert len(vector) == 1024
        assert local.calls == 1

    @pytest.mark.asyncio
    async def test_does_not_build_the_local_model_when_remote_works(self):
        """The local model is 2.3 GB. A healthy setup must never pay for it."""
        built = []

        def build_local():
            built.append(True)
            return FakeEmbedding()

        routed = QueryEmbeddingWithFallback(
            FakeEmbedding(), build_local, base_url=HOST
        )
        await routed.embed("mishpat")

        assert built == []

    @pytest.mark.asyncio
    async def test_model_mismatch_is_not_papered_over(self):
        """A wrong model is a misconfiguration, not an outage.

        Falling back here would hide the one failure the handshake exists to
        catch, and hide it permanently, since a mismatch never heals on its own.
        """
        remote = FakeEmbedding(raises=ModelMismatch("bge-m3", "e5-large"))
        routed = QueryEmbeddingWithFallback(
            remote, lambda: FakeEmbedding(), base_url=HOST
        )

        with pytest.raises(ModelMismatch):
            await routed.embed("mishpat")

    @pytest.mark.asyncio
    async def test_bulk_embedding_never_falls_back(self):
        backends = build_inference(
            Settings(embedding_provider="auto", inference_base_url=HOST)
        )
        backends.bulk_embedding._client = None  # force a hard failure  # noqa: SLF001

        with pytest.raises(Exception):  # noqa: B017, PT011 - any failure, never a silent local run
            await backends.bulk_embedding.embed_batch(["x"])


class TestLazyLocal:
    """The local models are built on first use, not when the container is.

    Importing sentence-transformers was 7.3 s of a 9 s command start and the
    one reason a base install could not reach the MCP handshake. A server that
    cannot embed still verifies quotes and answers keyword searches.
    """

    def test_local_mode_imports_no_model_library(self, monkeypatch):
        import sys

        for name in list(sys.modules):
            if name.startswith(("sentence_transformers", "torch")):
                monkeypatch.delitem(sys.modules, name)
        monkeypatch.setitem(sys.modules, "sentence_transformers", None)

        backends = build_inference(
            Settings(embedding_provider="local_bge", reranker_provider="local_bge")
        )

        assert isinstance(backends.query_embedding, LazyEmbedding)
        assert isinstance(backends.reranker, LazyReranker)
        assert not backends.query_embedding.loaded
        assert "first use" in backends.summary

    def test_identity_is_known_before_the_model_exists(self):
        """Search reads model_name and dim to choose the vector namespace."""
        lazy = LazyEmbedding("BAAI/bge-m3", 1024, lambda: FakeEmbedding())

        assert (lazy.model_name, lazy.dim, lazy.model_version) == ("BAAI/bge-m3", 1024, "1.0")
        assert not lazy.loaded

    @pytest.mark.asyncio
    async def test_the_first_embed_builds_once(self):
        built = []

        def build():
            built.append(True)
            return FakeEmbedding()

        lazy = LazyEmbedding("BAAI/bge-m3", 1024, build)
        await lazy.embed("mishpat")
        await lazy.embed_batch(["a", "b"])

        assert built == [True]
        assert lazy.loaded

    @pytest.mark.asyncio
    async def test_a_missing_extra_is_an_outage_with_the_install_hint(self):
        """The hint arrives on the search that needed the model, chained to its cause."""

        def build():
            raise ConfigurationError("Install marginalia-ai[local-inference].")

        lazy = LazyEmbedding("BAAI/bge-m3", 1024, build)

        with pytest.raises(EmbeddingUnavailable, match=r"local-inference") as caught:
            await lazy.embed("mishpat")
        assert isinstance(caught.value.__cause__, ConfigurationError)

    @pytest.mark.asyncio
    async def test_a_missing_reranker_degrades_rather_than_failing(self):
        def build():
            raise ConfigurationError("Install marginalia-ai[local-inference].")

        lazy = LazyReranker("BAAI/bge-reranker-v2-m3", build)

        with pytest.raises(RerankUnavailable, match=r"local-inference"):
            await lazy.rerank("q", [], ["text"], 1)

    @pytest.mark.asyncio
    async def test_empty_input_never_builds_anything(self):
        lazy = LazyEmbedding("BAAI/bge-m3", 1024, lambda: pytest.fail("built"))
        reranker = LazyReranker("m", lambda: pytest.fail("built"))

        assert await lazy.embed_batch([]) == []
        assert await reranker.rerank("q", [], [], 3) == []

    def test_ensure_bulk_ready_builds_the_local_embedder_up_front(self):
        """Bulk commands call this so a missing extra fails before parsing."""
        backends = build_inference(
            Settings(embedding_provider="local_bge", reranker_provider="none")
        )
        backends.bulk_embedding._build = FakeEmbedding  # noqa: SLF001

        backends.ensure_bulk_ready()

        assert backends.bulk_embedding.loaded

    def test_ensure_bulk_ready_leaves_a_remote_client_alone(self):
        backends = build_inference(
            Settings(
                embedding_provider="remote_api",
                reranker_provider="none",
                inference_base_url=HOST,
            )
        )

        backends.ensure_bulk_ready()  # no network, no error


class TestIntelMac:
    """No PyTorch, ever: distinct from an extra nobody installed yet."""

    @pytest.fixture
    def intel(self, monkeypatch):
        import sys

        from research_engine.adapters.inference import routing

        monkeypatch.setattr(routing, "pytorch_available", lambda: False)
        monkeypatch.setitem(sys.modules, "sentence_transformers", None)
        for name in ("embedding", "reranker"):
            monkeypatch.delitem(
                sys.modules, f"research_engine.adapters.{name}.local_bge", raising=False
            )

    async def test_embedding_is_unsupported_rather_than_unavailable(self, intel) -> None:
        from research_engine.config.settings import Settings
        from research_engine.domain.errors import EmbeddingUnsupported

        backends = build_inference(Settings(_env_file=None, embedding_provider="local_bge"))

        with pytest.raises(EmbeddingUnsupported, match="Intel"):
            backends.ensure_bulk_ready()
        # A search catches the parent class, so it degrades to keywords as before.
        with pytest.raises(EmbeddingUnavailable, match="RE_INFERENCE_BASE_URL"):
            await backends.query_embedding.embed("mishpat")

    async def test_reranking_says_why_and_how_to_silence_it(self, intel) -> None:
        from research_engine.config.settings import Settings

        backends = build_inference(Settings(_env_file=None, reranker_provider="local_bge"))

        with pytest.raises(RerankUnavailable, match="RE_RERANKER_PROVIDER=none"):
            await backends.reranker.rerank("q", [], ["text"], 1)
