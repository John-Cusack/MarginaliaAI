"""Embedding offloaded to a GPU host over HTTP.

Runs `research-engine embed-server` on a machine with a fast card and points the
engine at it, so a laptop with a small GPU stops being the constraint on
corpus-wide work.

**Fallback deliberately means "fail", not "embed locally".** The vidgen TTS
offload falls back to local synthesis when its server is unreachable, and that is
right for audio: the voice changes slightly and the run completes. Embeddings are
not like that. A vector is only comparable to vectors from the same model, so
silently switching models mid-run would write points that no index can relate to
each other — undetectable by any constraint, and visible only as search slowly
getting worse. When the server is unreachable this raises, the batch fails, and
`research-engine embeddings backfill` picks it up later against a model that is
known to match.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import httpx
import structlog

from research_engine.adapters.embedding.wire import (
    RETRY_SMALLER_BATCH_HEADER,
    RETRY_SMALLER_BATCH_VALUE,
    EmbedRequest,
    EmbedResponse,
    HealthResponse,
    ModelMismatch,
)
from research_engine.domain.errors import EmbeddingUnavailable, describe_exception

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = structlog.get_logger()

#: Consecutive failures before the circuit opens and calls fail fast instead of
#: each waiting out the timeout. A corpus-wide run issues thousands of calls;
#: without this, a server that died mid-run costs `timeout x batches` before
#: anyone notices.
FAILURE_THRESHOLD = 3


class RemoteEmbeddingClient:
    """An EmbeddingPort backed by a remote `research-engine embed-server`.

    Model identity is verified once, on the first call, against the server's
    ``/health``. Until that handshake succeeds no vector is stored.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        dim: int = 1024,
        *,
        model_version: str = "1.0",
        timeout: float = 120.0,
        api_key: str | None = None,
        failure_threshold: int = FAILURE_THRESHOLD,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model_name = model
        self._model_version = model_version
        self._dim = dim
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=self._base_url, headers=headers, timeout=timeout
        )
        self._verified: bool | None = None
        self._consecutive_failures = 0
        self._failure_threshold = failure_threshold
        self._lock = asyncio.Lock()

    # --- EmbeddingPort -----------------------------------------------------

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def dim(self) -> int:
        return self._dim

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        # Before the handshake, not after. `_ensure_verified` dials /health, so
        # checking the circuit second meant a corpus run against a powered-off
        # host paid a connect timeout per batch — the exact cost the breaker
        # exists to avoid.
        await self._check_circuit()
        await self._ensure_verified()
        await self._check_circuit()

        payload = EmbedRequest(
            texts=list(texts),
            expect_model=self._model_name,
            expect_dim=self._dim,
        )
        try:
            resp = await self._client.post("/embeddings", json=payload.model_dump())
            resp.raise_for_status()
        except httpx.TransportError as exc:
            # Never reached the server, so batch size had nothing to do with it.
            self._consecutive_failures += 1
            raise EmbeddingUnavailable(
                f"Cannot reach the embedding server at {self._base_url}: "
                f"{describe_exception(exc)}"
            ) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                raise ModelMismatch(
                    self._model_name,
                    exc.response.text,
                ) from exc
            may_retry_smaller = (
                exc.response.headers.get(RETRY_SMALLER_BATCH_HEADER)
                == RETRY_SMALLER_BATCH_VALUE
            )
            if may_retry_smaller:
                raise
            self._consecutive_failures += 1
            if exc.response.status_code in {408, 429, 502, 503, 504}:
                raise EmbeddingUnavailable(
                    f"Embedding server {self._base_url} returned "
                    f"{exc.response.status_code}: {exc.response.text[:200]}"
                ) from exc
            raise
        except Exception:
            self._consecutive_failures += 1
            raise
        self._consecutive_failures = 0

        result = EmbedResponse.model_validate(resp.json())
        self._assert_matches(result.model_name, result.model_version, result.dim)
        if len(result.embeddings) != len(texts):
            raise RuntimeError(
                f"Remote server returned {len(result.embeddings)} embeddings for "
                f"{len(texts)} texts."
            )
        return result.embeddings

    async def _check_circuit(self) -> None:
        """Fail fast while the server is down — but never latch.

        A tripped breaker used to be permanent. This check raises before
        `_ensure_verified` runs, and the counter resets only on a successful
        batch — which is exactly what the breaker prevents — so a single outage
        killed the in-process embedder for the life of the process. The GPU host
        here idle-exits and is woken on demand, so an outage is routine rather
        than exceptional, and the symptom was misleading: every plugin store
        (`logos.ingest_book`, `kindle.ingest_book`, the academic-journal workers)
        reported `embedding_unavailable` while `research-engine ingest` from a
        fresh CLI embedded the same texts fine.

        So when tripped, dial `/health` once — the cheap probe the handshake
        already uses, and the one call whose failure is a genuine "the server is
        not there". An answer means the outage is over and the batch proceeds.
        """
        if self._consecutive_failures < self._failure_threshold:
            return
        try:
            await self.health()
        except Exception as exc:
            raise EmbeddingUnavailable(
                f"Remote embedding server {self._base_url} failed "
                f"{self._consecutive_failures} times consecutively and its health "
                f"check still fails ({describe_exception(exc)}); refusing further "
                f"calls. Fix the server, or set "
                f"RE_EMBEDDING_PROVIDER=local_bge to embed on this machine, "
                f"then run `research-engine embeddings backfill`."
            ) from exc
        logger.info(
            "remote_embedding_recovered",
            base_url=self._base_url,
            consecutive_failures=self._consecutive_failures,
        )
        self._consecutive_failures = 0

    def reset_circuit(self) -> None:
        """Close the breaker and redo the handshake on the next call.

        The breaker has no half-open state of its own: once open it stays
        open for the life of the process. That is right for a batch, and wrong
        for a long-lived server whose GPU host idle-exits and is started again
        — so whoever starts the host calls this once it reports warm.
        """
        self._consecutive_failures = 0
        self._verified = None

    async def close(self) -> None:
        await self._client.aclose()

    # --- Handshake ---------------------------------------------------------

    async def health(self) -> HealthResponse:
        resp = await self._client.get("/health", timeout=10.0)
        resp.raise_for_status()
        return HealthResponse.model_validate(resp.json())

    async def _ensure_verified(self) -> None:
        """Confirm once that the server serves the model this corpus uses."""
        if self._verified:
            return
        async with self._lock:
            if self._verified:
                return
            try:
                health = await self.health()
            except httpx.TransportError as exc:
                # The handshake is the first call a run makes, so an
                # unreachable host fails here rather than in `embed_batch`.
                self._consecutive_failures += 1
                raise EmbeddingUnavailable(
                    f"Cannot reach the embedding server at {self._base_url}: "
                    f"{describe_exception(exc)}. Check the host is powered on "
                    f"and `research-engine embed-server` is running."
                ) from exc
            except httpx.HTTPStatusError as exc:
                self._consecutive_failures += 1
                raise EmbeddingUnavailable(
                    f"Embedding server {self._base_url} health check returned "
                    f"{exc.response.status_code}: {exc.response.text[:200]}"
                ) from exc
            self._assert_matches(health.model_name, health.model_version, health.dim)
            self._verified = True
            logger.info(
                "remote_embedding_verified",
                base_url=self._base_url,
                model=health.model_name,
                dim=health.dim,
                device=health.device,
                concurrency=health.concurrency,
            )

    def _assert_matches(self, name: str, version: str, dim: int) -> None:
        if name != self._model_name:
            raise ModelMismatch(self._model_name, name)
        if dim != self._dim:
            raise ModelMismatch(
                f"{self._model_name} (dim {self._dim})",
                f"{name} (dim {dim})",
                "Dimension disagreement would be caught by the vector(N) column; "
                "a same-dimension model mismatch would not.",
            )
        if version != self._model_version:
            # Not fatal on its own — a version bump may be a packaging change —
            # but it is exactly the kind of drift that explains a later recall
            # regression, so it must not pass silently.
            logger.warning(
                "remote_embedding_version_drift",
                expected=self._model_version,
                actual=version,
            )


#: Backwards-compatible alias. The old name described a stub that spoke a
#: generic OpenAI-shaped API and verified nothing.
RemoteAPIEmbedding = RemoteEmbeddingClient
