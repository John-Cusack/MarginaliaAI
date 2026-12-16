"""Where inference runs, and what happens when that place is unreachable.

A single ``RE_EMBEDDING_BASE_URL`` used to decide three unrelated things at
once: where compute happens (a placement decision, and a genuinely dynamic one
— a desktop sleeps), which model is authoritative (a corpus invariant that must
never drift), and whether a failure is fatal (a per-call-site policy). Setting
the URL silently answered all three, and the only way to answer the first one
differently was to delete the address.

This module separates them.

**Placement** is `*_provider`, and the mode wins over the URL's presence, so
`local_bge` is an off switch you can flip without losing the host address.

**Model identity** is not defended here at all, because it is already defended
better elsewhere: `passage_embeddings` is keyed by `(passage_id, model,
model_version)` and search only ever reads rows matching the live embedder. A
wrong-model vector does not corrupt the index, it lands in a namespace nothing
queries. What genuinely needs catching is a backend that *lies* about its
identity, and that is the `/health` handshake's job.

**Failure policy** is the part worth thinking about, and it is not the
read/write split it first appears to be. Falling back to a backend that passes
the same identity handshake is safe — local and remote bge-m3 were measured
bit-identical, `max|Δ| = 0.00e+00`. What differs is the *cost of degrading*:

- A query embedding is one short string. Falling back costs a model load and
  then 66 ms. Search stays up; nobody needs to know.
- A corpus-wide embed is 255k passages. Falling back turns hours on a 3090 into
  days on a laptop. That must stop and say so, not quietly downgrade.
- A rerank has a third option the others do not: skip it. On a host without a
  working accelerator, reranking 30 candidates measured 48.8 s of a 49.1 s
  search. Both obvious answers are bad — failing the search outright, or
  silently spending 49 seconds — so the search degrades in *quality, visibly*
  instead of in *latency, invisibly*.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import structlog

from research_engine.adapters.inference import models
from research_engine.domain.errors import (
    ConfigurationError,
    EmbeddingUnavailable,
    EmbeddingUnsupported,
    RerankUnavailable,
)
from research_engine.installation import NO_LOCAL_INFERENCE, NO_PYTORCH, pytorch_available

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from uuid import UUID

    from research_engine.adapters.inference.gpu_host import QueryPathWaker
    from research_engine.config.settings import Settings
    from research_engine.ports.embedding import EmbeddingPort
    from research_engine.ports.reranker import RerankerPort

logger = structlog.get_logger()


class Workload(StrEnum):
    """What a caller is doing, which is what decides the failure policy."""

    #: One short text, a person waiting. Degrading beats failing.
    QUERY = "query"
    #: Corpus-wide, unattended, results are stored. Failing beats degrading,
    #: because a silent downgrade here costs days and nobody is watching.
    BULK = "bulk"


class QueryEmbeddingWithFallback:
    """Remote embedding that falls back to local rather than failing a search.

    Only ever wired into the query path. The local model is built on first need,
    not up front, so a healthy remote setup never pays the 2.3 GB load.

    Safe because both ends run the model named by `RE_EMBEDDING_MODEL` and the
    remote end has proved it on `/health`; the vectors are interchangeable. It
    is `EmbeddingUnavailable` alone that triggers this — a `ModelMismatch` is a
    misconfiguration, and quietly papering over it is how a corpus ends up half
    embedded by something nobody chose.
    """

    def __init__(
        self,
        remote: EmbeddingPort,
        build_local: Callable[[], EmbeddingPort],
        *,
        base_url: str,
    ) -> None:
        self._remote = remote
        self._build_local = build_local
        self._local: EmbeddingPort | None = None
        self._base_url = base_url
        self._warned = False

    @property
    def model_name(self) -> str:
        return self._remote.model_name

    @property
    def model_version(self) -> str:
        return self._remote.model_version

    @property
    def dim(self) -> int:
        return self._remote.dim

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            return await self._remote.embed_batch(list(texts))
        except EmbeddingUnavailable as exc:
            if not self._warned:
                # Once per process. A warning on every keystroke-fast query
                # would bury the one line that explains the slowdown.
                logger.warning(
                    "query_embedding_fell_back_to_local",
                    base_url=self._base_url,
                    error=str(exc),
                    detail="Queries are being embedded on this machine. Corpus "
                    "ingestion still requires the GPU host and will refuse to "
                    "run without it.",
                )
                self._warned = True
            if self._local is None:
                self._local = self._build_local()
            return await self._local.embed_batch(list(texts))


#: Appended to a query-path outage when a wake is under way, so the caller
#: knows the failure is temporary and roughly how long to wait.
WAKE_HINT = "The GPU host is being started; retry in about a minute."


class WakeOnUnavailableEmbedding:
    """Query embedding that starts the GPU host when it finds it down.

    The outage still propagates — to `QueryEmbeddingWithFallback` under
    `auto`, or to the caller under `remote_api` — but the next query after
    warm-up finds the host up instead of the process staying degraded.
    """

    def __init__(self, inner: EmbeddingPort, waker: QueryPathWaker) -> None:
        self._inner = inner
        self._waker = waker

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def model_version(self) -> str:
        return self._inner.model_version

    @property
    def dim(self) -> int:
        return self._inner.dim

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        try:
            return await self._inner.embed_batch(list(texts))
        except EmbeddingUnavailable as exc:
            if not self._waker.poke("query_embedding_unavailable"):
                raise
            raise EmbeddingUnavailable(f"{exc} {WAKE_HINT}") from exc


class WakeOnUnavailableReranker:
    """Reranking that starts the GPU host when it finds it down.

    The search still returns unreranked and flagged for this query; the wake
    is for the ones after it.
    """

    def __init__(self, inner: RerankerPort, waker: QueryPathWaker) -> None:
        self._inner = inner
        self._waker = waker

    async def rerank(
        self, query: str, passage_ids: list[UUID], texts: list[str], k: int
    ) -> list[tuple[UUID, float]]:
        try:
            return await self._inner.rerank(query, passage_ids, texts, k)
        except RerankUnavailable:
            self._waker.poke("rerank_unavailable")
            raise


class LazyEmbedding:
    """A local embedder that is built on first use, not at startup.

    Building `LocalBGEEmbedding` imports sentence-transformers and torch, which
    measured 7.3 s of a 9 s command start, and fails outright when the
    `local-inference` extra is not installed. Neither belongs on the path to the
    MCP handshake: a server that cannot embed can still verify quotes, read
    documents, report corpus statistics and answer keyword searches. So the
    identity (name, version, dimension) is known up front, from settings, and
    the model is built the first time a text actually needs embedding.

    A build that fails raises `EmbeddingUnavailable` carrying the install hint,
    which is the signal `HybridSearchService` already degrades on and the bulk
    paths already stop on. The cause is preserved as `__cause__`.

    ``download`` is the one policy that differs between the two paths that
    share a local model. The bulk path (ingest, backfill) may fetch the 2.3 GB
    on first use, with a line saying so; a long job is the place for it. The
    query path may not: a search that silently blocks for minutes inside an
    MCP call looks like a hung server, so it degrades to keyword matching and
    names `models pull` instead.
    """

    def __init__(
        self,
        model_name: str,
        dim: int,
        build: Callable[[], EmbeddingPort],
        *,
        download: bool = True,
    ) -> None:
        self._model_name = model_name
        self._dim = dim
        self._build = build
        self._download = download
        self._inner: EmbeddingPort | None = None
        self._announced = False

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._inner.model_version if self._inner is not None else "1.0"

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def loaded(self) -> bool:
        """Whether the real adapter exists yet (its weights may still be unloaded)."""
        return self._inner is not None

    def ensure_ready(self) -> EmbeddingPort:
        """Build the adapter now, so a long job fails here rather than mid-run.

        Raises:
            EmbeddingUnavailable: the local inference extra is not installed.
        """
        if self._inner is None:
            try:
                self._inner = self._build()
            except ConfigurationError as exc:
                raise EmbeddingUnavailable(str(exc)) from exc
        return self._inner

    def _ready_to_run(self) -> EmbeddingPort:
        """The inner adapter, once the download question is settled."""
        inner = self.ensure_ready()
        if getattr(inner, "loaded", True):
            return inner
        is_cached = getattr(inner, "is_cached", None)
        if is_cached is not None and not is_cached():
            if not self._download:
                raise EmbeddingUnavailable(
                    models.not_downloaded_hint(self._model_name, "embedding")
                )
            if not self._announced:
                logger.info(
                    "model_download_started",
                    model=self._model_name,
                    size=models.download_size(self._model_name),
                    detail="One-time download into the Hugging Face cache; "
                    "`research-engine models pull` does this ahead of time.",
                )
                self._announced = True
        return inner

    async def embed(self, text: str) -> list[float]:
        return await self._ready_to_run().embed(text)

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        return await self._ready_to_run().embed_batch(list(texts))


#: Why a default install skips reranking on a CPU, said once per process.
CPU_RERANK_HINT = (
    "Reranking is skipped: no GPU or Apple accelerator was found, and the "
    "cross-encoder on a CPU costs about a minute per search. Results are in "
    "fused order. Set RE_RERANKER_PROVIDER=local_bge to run it anyway, or "
    "RE_RERANKER_PROVIDER=none to turn it off and silence this."
)


class LazyReranker:
    """A local reranker built on first use, and bounded in what it may cost.

    Three things make the search return its fused ranking, flagged
    `rerank_unavailable`, instead of failing or stalling:

    - a build that fails (the extra is not installed);
    - a model that is not downloaded (reranking is query-path only, so it
      never downloads; `models pull` does);
    - a CPU-only machine when the provider was left at its default, because
      the cross-encoder measured 48.8 s of a 49.1 s search there. An explicit
      ``RE_RERANKER_PROVIDER=local_bge`` is taken as informed consent.

    And one bounds the cost when it does run: a call slower than ``timeout``
    is abandoned for this search. The thread finishes its work unobserved; the
    person has their answer.
    """

    def __init__(
        self,
        model_name: str,
        build: Callable[[], RerankerPort],
        *,
        timeout: float | None = None,
        allow_cpu: bool = True,
    ) -> None:
        self._model_name = model_name
        self._build = build
        self._timeout = timeout
        self._allow_cpu = allow_cpu
        self._inner: RerankerPort | None = None
        self._cpu_refused = False
        self._warned_cpu = False

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return "1.0"

    @property
    def loaded(self) -> bool:
        return self._inner is not None

    def ensure_ready(self) -> RerankerPort:
        if self._inner is None:
            try:
                self._inner = self._build()
            except ConfigurationError as exc:
                raise RerankUnavailable(str(exc)) from exc
        return self._inner

    async def _ready_to_run(self) -> RerankerPort:
        inner = self.ensure_ready()
        if self._cpu_refused:
            raise RerankUnavailable(CPU_RERANK_HINT)
        if not getattr(inner, "loaded", True):
            is_cached = getattr(inner, "is_cached", None)
            if is_cached is not None and not is_cached():
                raise RerankUnavailable(
                    models.not_downloaded_hint(self._model_name, "reranker")
                )
            if not self._allow_cpu and models.accelerator() is None:
                self._cpu_refused = True
                if not self._warned_cpu:
                    logger.warning("rerank_skipped_on_cpu", detail=CPU_RERANK_HINT)
                    self._warned_cpu = True
                raise RerankUnavailable(CPU_RERANK_HINT)
            load = getattr(inner, "load", None)
            if load is not None:
                # Outside the timeout: loading is one-time and slow, and a
                # timeout that fired on it would skip reranking forever.
                await load()
        return inner

    async def rerank(
        self, query: str, passage_ids: list[UUID], texts: list[str], k: int
    ) -> list[tuple[UUID, float]]:
        if not texts:
            return []
        inner = await self._ready_to_run()
        call = inner.rerank(query, passage_ids, texts, k)
        if self._timeout is None:
            return await call
        try:
            return await asyncio.wait_for(call, self._timeout)
        except TimeoutError as exc:
            raise RerankUnavailable(
                f"Reranking {len(texts)} candidates took longer than "
                f"{self._timeout:.0f}s and was skipped for this search; results "
                f"are in fused order. Lower rerank_n, or set "
                f"RE_RERANKER_PROVIDER=none."
            ) from exc


@dataclass
class InferenceBackends:
    """The adapters the composition root wires in, plus how to shut them down."""

    query_embedding: EmbeddingPort
    bulk_embedding: EmbeddingPort
    reranker: RerankerPort
    summary: str
    closeables: list[Any] = field(default_factory=list)

    def ensure_bulk_ready(self) -> None:
        """Fail now if corpus-wide embedding cannot run at all.

        For the lazily built local embedder this imports the adapter and so
        reports a missing `local-inference` extra before any document is
        parsed. Remote clients have no cheap equivalent and are left alone;
        their first batch reports an unreachable host in the same way.

        Raises:
            EmbeddingUnsupported: it never can on this computer. An ingest may
                go on and store text alone.
            EmbeddingUnavailable: the embedder cannot be built.
        """
        ensure = getattr(self.bulk_embedding, "ensure_ready", None)
        if ensure is not None:
            ensure()

    async def close(self) -> None:
        for target in self.closeables:
            closer = getattr(target, "close", None)
            if closer is None:
                continue
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001 - shutdown must not raise
                logger.warning("inference_close_failed", error=str(exc))


def build_inference(settings: Settings) -> InferenceBackends:
    """Build embedding and reranking adapters according to the configured modes."""
    from research_engine.adapters.embedding.remote_api import RemoteEmbeddingClient
    from research_engine.adapters.reranker.noop import NoopReranker
    from research_engine.adapters.reranker.remote_api import RemoteReranker

    base_url = settings.resolved_inference_base_url
    if settings.inference_base_url is None and settings.embedding_base_url:
        logger.info(
            "inference_base_url_deprecated_alias",
            detail="RE_EMBEDDING_BASE_URL still works; RE_INFERENCE_BASE_URL is "
            "the current name, since one server now serves both models.",
        )

    api_key = (
        settings.embedding_api_key.get_secret_value()
        if settings.embedding_api_key
        else None
    )

    # Shared and lazy: the local model is 2.3 GB, and the query-fallback path
    # and a local bulk path must not each load their own copy.
    _local_cache: dict[str, EmbeddingPort] = {}

    def local_embedding() -> EmbeddingPort:
        try:
            from research_engine.adapters.embedding.local_bge import LocalBGEEmbedding
        except ImportError as exc:
            if not pytorch_available():
                raise EmbeddingUnsupported(f"{NO_LOCAL_INFERENCE}.") from exc
            raise ConfigurationError(
                "Local embedding support is not installed. Install "
                "marginalia-ai[local-inference] or set "
                "RE_EMBEDDING_PROVIDER=remote_api."
            ) from exc
        if "e" not in _local_cache:
            _local_cache["e"] = LocalBGEEmbedding(
                settings.embedding_model,
                settings.embedding_dim,
                batch_size=settings.embedding_batch_size,
            )
        return _local_cache["e"]

    def lazy_local(*, download: bool) -> LazyEmbedding:
        return LazyEmbedding(
            settings.embedding_model,
            settings.embedding_dim,
            local_embedding,
            download=download,
        )

    closeables: list[Any] = []
    waker = _query_path_waker(settings)
    if waker is not None:
        closeables.append(waker)
    embed_mode = _resolve_mode(
        settings.embedding_provider, base_url, what="embedding"
    )

    if embed_mode == "local_bge":
        # Built on first use: the import alone is most of a command's start-up,
        # and a missing extra must not keep the server from its handshake. Two
        # wrappers around one model: bulk work may download it, a query may not.
        bulk_embedding = lazy_local(download=True)
        query_embedding = lazy_local(download=False)
        embed_summary = f"embedding local ({settings.embedding_model}), loaded on first use"
    else:
        assert base_url is not None  # _resolve_mode guarantees it
        remote = RemoteEmbeddingClient(
            base_url,
            settings.embedding_model,
            settings.embedding_dim,
            timeout=settings.embedding_timeout,
            api_key=api_key,
        )
        closeables.append(remote)
        # Bulk never falls back, in either remote mode. A corpus run that
        # silently moved to the laptop would finish next week.
        bulk_embedding = remote
        query_remote: EmbeddingPort = remote
        if waker is not None:
            waker.on_ready(remote.reset_circuit)
            query_remote = WakeOnUnavailableEmbedding(remote, waker)
        if embed_mode == "auto":
            query_embedding = QueryEmbeddingWithFallback(
                query_remote, lambda: lazy_local(download=False), base_url=base_url
            )
            embed_summary = f"embedding {base_url}, queries fall back to local"
        else:
            query_embedding = query_remote
            embed_summary = f"embedding {base_url} (no fallback)"

    rerank_mode = _resolve_mode(
        settings.reranker_provider, base_url, what="reranker"
    )

    if rerank_mode == "none":
        reranker: RerankerPort = NoopReranker()
        rerank_summary = "reranking disabled"
    elif rerank_mode == "local_bge":

        def local_reranker() -> RerankerPort:
            try:
                from research_engine.adapters.reranker.local_bge import LocalBGEReranker
            except ImportError as exc:
                if not pytorch_available():
                    raise RerankUnavailable(
                        f"{NO_PYTORCH}. Results are in fused order; "
                        "RE_RERANKER_PROVIDER=none silences this."
                    ) from exc
                raise ConfigurationError(
                    "Local reranking support is not installed. Install "
                    "marginalia-ai[local-inference], set "
                    "RE_RERANKER_PROVIDER=remote_api, or disable reranking "
                    "with RE_RERANKER_PROVIDER=none."
                ) from exc
            return LocalBGEReranker(settings.reranker_model)

        # A provider the person set is a choice; the default is not, and on a
        # CPU the default would cost a minute per search. See `LazyReranker`.
        chosen = "reranker_provider" in settings.model_fields_set
        reranker = LazyReranker(
            settings.reranker_model,
            local_reranker,
            timeout=settings.reranker_timeout,
            allow_cpu=chosen,
        )
        rerank_summary = f"reranking local ({settings.reranker_model}), loaded on first use"
        if not chosen:
            rerank_summary += ", skipped without an accelerator"
    else:
        assert base_url is not None
        remote_reranker = RemoteReranker(
            base_url,
            settings.reranker_model,
            timeout=settings.reranker_timeout,
            api_key=api_key,
            # `remote_api` insists on that host; `auto` merely prefers it, so a
            # server too old to offer /rerank degrades rather than erroring.
            require_capability=rerank_mode == "remote_api",
        )
        closeables.append(remote_reranker)
        reranker = remote_reranker
        if waker is not None:
            waker.on_ready(remote_reranker.reset_circuit)
            reranker = WakeOnUnavailableReranker(remote_reranker, waker)
        # Both remote modes behave the same at call time: an outage means the
        # search returns unreranked and flagged. They differ only in what
        # happens with no URL configured, which `_resolve_mode` has settled.
        rerank_summary = f"reranking {base_url}, skipped if unreachable"

    summary = f"{embed_summary}; {rerank_summary}"
    if waker is not None:
        summary += "; queries start the GPU host when it is down"
    logger.info("inference_configured", summary=summary)
    return InferenceBackends(
        query_embedding=query_embedding,
        bulk_embedding=bulk_embedding,
        reranker=reranker,
        summary=summary,
        closeables=closeables,
    )


def _query_path_waker(settings: Settings) -> QueryPathWaker | None:
    """A waker when queries may start the host here, else None."""
    from research_engine.adapters.inference.gpu_host import (
        QueryPathWaker,
        wakes_on_query,
    )

    if not wakes_on_query(settings):
        return None
    return QueryPathWaker(settings)


def _resolve_mode(mode: str, base_url: str | None, *, what: str) -> str:
    """Settle a configured mode against whether a host address actually exists.

    `remote_api` without an address is a contradiction the operator has to fix.
    `auto` without one is not — it means "offload if you can", and there is
    nothing to offload to, so it resolves to local and says so.
    """
    if mode in {"local_bge", "none"}:
        if base_url:
            logger.debug(
                "inference_base_url_ignored",
                what=what,
                mode=mode,
                detail=f"RE_{what.upper()}_PROVIDER={mode} overrides the "
                f"configured host. The address is kept, not used.",
            )
        return mode
    if base_url:
        return mode
    if mode == "remote_api":
        raise ConfigurationError(
            f"RE_{what.upper()}_PROVIDER=remote_api but no host is configured. "
            f"Set RE_INFERENCE_BASE_URL to a `research-engine embed-server`, "
            f"e.g. http://john-super-server:9882 — or set the provider to "
            f"'auto' to run locally when no host is reachable."
        )
    logger.info(
        "inference_auto_resolved_local",
        what=what,
        detail="RE_INFERENCE_BASE_URL is unset, so 'auto' runs on this machine.",
    )
    return "local_bge"
