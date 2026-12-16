"""Local BGE-M3 embedding adapter using sentence-transformers."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from sentence_transformers import SentenceTransformer

from research_engine.adapters.inference import models


class LocalBGEEmbedding:
    """bge-m3 on this machine.

    One worker thread does every encode. Four ingest workers each calling
    `encode` at once gave torch four competing thread pools on one CPU, which
    measured slower than one queue; the model is one object, so its calls are
    one queue too.
    """

    def __init__(
        self, model_name: str = "BAAI/bge-m3", dim: int = 1024, *, batch_size: int = 32
    ) -> None:
        self._model_name = model_name
        self._dim = dim
        self._batch_size = batch_size
        self._model: SentenceTransformer | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bge-embed")

    def _ensure_model(self) -> SentenceTransformer:
        if self._model is None:
            models.apply_thread_defaults()
            models.prevent_duplicate_download()
            self._model = SentenceTransformer(self._model_name)
        return self._model

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return "1.0"

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str | None:
        """Where the weights sit once loaded, e.g. ``cpu`` or ``cuda:0``."""
        return str(self._model.device) if self._model is not None else None

    def is_cached(self) -> bool:
        """Whether the weights are on disk, so loading needs no download."""
        return models.is_cached(self._model_name)

    async def load(self) -> None:
        """Load (and on first use, download) the model off the event loop."""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._ensure_model)

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        loop = asyncio.get_running_loop()
        model = await loop.run_in_executor(self._executor, self._ensure_model)
        embeddings = await loop.run_in_executor(
            self._executor,
            partial(
                model.encode,
                list(texts),
                normalize_embeddings=True,
                batch_size=self._batch_size,
            ),
        )
        return [e.tolist()[: self._dim] for e in embeddings]
