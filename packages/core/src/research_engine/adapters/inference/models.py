"""The local models as things on disk: whether they are here, how big, where they run.

The two default models are 2.3 GB each. Whether they have been downloaded is
the difference between a search that answers in a second and one that blocks
for minutes on a first run, so the question is asked here, cheaply, before any
model library is imported: the Hugging Face cache is a directory listing.
"""

from __future__ import annotations

from typing import Literal

import structlog

logger = structlog.get_logger()

#: Approximate download size per model, for the message that precedes the
#: download. Unknown models get a hedge rather than a number.
DOWNLOAD_SIZES = {
    "BAAI/bge-m3": "2.3 GB",
    "BAAI/bge-reranker-v2-m3": "2.3 GB",
}

ModelKind = Literal["embedding", "reranker"]


def download_size(model_name: str) -> str:
    return DOWNLOAD_SIZES.get(model_name, "several GB")


def is_cached(model_name: str) -> bool:
    """Whether the model's files are in the Hugging Face cache.

    ``config.json`` stands for the snapshot: sentence-transformers fetches it
    first, so a snapshot without it has never been used. Honours ``HF_HOME``
    and the other cache variables the hub library reads. False when the hub
    library itself is absent, since then nothing could have downloaded it.
    """
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False
    try:
        return isinstance(try_to_load_from_cache(model_name, "config.json"), str)
    except Exception:  # noqa: BLE001 - an unreadable cache reads as empty
        return False


def cached_size_bytes(model_name: str) -> int | None:
    """Bytes the model occupies on disk, or None when it is not cached."""
    try:
        from huggingface_hub import scan_cache_dir
    except ImportError:
        return None
    try:
        info = scan_cache_dir()
    except Exception:  # noqa: BLE001 - a missing or odd cache directory
        return None
    for repo in info.repos:
        if repo.repo_id == model_name and repo.repo_type == "model":
            return int(repo.size_on_disk)
    return None


def format_bytes(size: int) -> str:
    gb = size / 1e9
    return f"{gb:.2f} GB" if gb >= 1 else f"{size / 1e6:.0f} MB"


def not_downloaded_hint(model_name: str, kind: ModelKind) -> str:
    """The one line a user needs when a model has not been fetched yet."""
    what = "embedding" if kind == "embedding" else "reranking"
    return (
        f"The {what} model {model_name} ({download_size(model_name)}) has not "
        f"been downloaded yet. Run `research-engine models pull` once; it is not "
        f"fetched during a search."
    )


def accelerator() -> str | None:
    """``"cuda"``, ``"mps"`` or None.

    Imports torch, which costs seconds, so this belongs where a model is about
    to load anyway and nowhere earlier.
    """
    try:
        import torch
    except ImportError:
        return None
    if torch.cuda.is_available():
        return "cuda"
    mps = getattr(torch.backends, "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return None


_threads_applied = False


def apply_thread_defaults() -> int | None:
    """Keep torch's intra-op threads at the physical core count, once.

    torch already defaults to the physical cores on most builds; this only
    lowers a count that exceeds them, which hyperthreading can produce and
    which measured slower for encode. Explicit `OMP_NUM_THREADS` is the
    operator's decision and is left alone. Returns the count applied, or None.
    """
    global _threads_applied
    if _threads_applied:
        return None
    _threads_applied = True
    import os

    if os.environ.get("OMP_NUM_THREADS") or os.environ.get("MKL_NUM_THREADS"):
        return None
    try:
        import psutil
        import torch
    except ImportError:
        return None
    physical = psutil.cpu_count(logical=False)
    if not physical or torch.get_num_threads() <= physical:
        return None
    torch.set_num_threads(physical)
    logger.debug("torch_threads_set", threads=physical)
    return physical


def prevent_duplicate_download() -> None:
    """Stop transformers fetching bge-m3 a second time in another format.

    The repository publishes its weights only as ``pytorch_model.bin``. Having
    loaded them, transformers starts a background thread that asks the hub for
    a safetensors conversion and downloads that as well: another 2.3 GB that
    nothing here reads. This is the library's own switch for it; a value the
    operator set is left alone. Call it before a model is loaded.
    """
    import os

    os.environ.setdefault("DISABLE_SAFETENSORS_CONVERSION", "true")


def pull_model(model_name: str, kind: ModelKind) -> None:
    """Download a model the way the runtime loads it.

    Constructs the same object the adapters do, so exactly the files they need
    arrive and nothing else; the hub library prints its own progress bars on
    stderr. Blocking; callers run it in a thread or a one-off command.

    Raises:
        ImportError: the `local-inference` extra is not installed.
    """
    prevent_duplicate_download()
    if kind == "embedding":
        from sentence_transformers import SentenceTransformer

        SentenceTransformer(model_name, device="cpu")
    else:
        from sentence_transformers import CrossEncoder

        CrossEncoder(model_name, device="cpu")
