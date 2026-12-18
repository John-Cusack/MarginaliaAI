"""`research-engine models` — the local models on disk, and fetching them on purpose.

The two default models are 2.3 GB each. Left to the runtime they arrive
during the first bulk job, with a log line; a search never fetches them.
This command is the deliberate way: it says what will be downloaded and how
big it is, shows the hub's progress bars, and reports what is already there.
"""

from __future__ import annotations

import time
from importlib.util import find_spec
from typing import TYPE_CHECKING

import typer

from research_engine.adapters.inference import models
from research_engine.installation import NO_LOCAL_INFERENCE, extra_fix, pytorch_available

if TYPE_CHECKING:
    from collections.abc import Callable

models_app = typer.Typer(no_args_is_help=True)


def install_hint() -> str:
    """Why there is nothing to download, and what would change that."""
    if not pytorch_available():
        return f"There is nothing to download: {NO_LOCAL_INFERENCE}."
    return (
        "Local inference is not installed, so there is nothing to download. "
        f"Install it with: {extra_fix('local-inference')}"
    )


def local_targets(settings) -> list[tuple[str, models.ModelKind]]:
    """The models this configuration would run on this machine."""
    targets: list[tuple[str, models.ModelKind]] = []
    if settings.embedding_provider != "remote_api":
        targets.append((settings.embedding_model, "embedding"))
    if settings.reranker_provider in ("local_bge", "auto"):
        targets.append((settings.reranker_model, "reranker"))
    return targets


def local_inference_installed() -> bool:
    return find_spec("sentence_transformers") is not None


def pull_models(
    settings,
    *,
    embedding: bool = True,
    reranker: bool = True,
    echo: Callable[[str], None] = typer.echo,
    download: Callable[[str, models.ModelKind], None] = models.pull_model,
) -> bool:
    """Fetch whichever local models are missing. False when nothing could be fetched."""
    if not local_inference_installed():
        echo(install_hint())
        return False
    wanted = {"embedding": embedding, "reranker": reranker}
    targets = [(name, kind) for name, kind in local_targets(settings) if wanted[kind]]
    if not targets:
        echo("This configuration runs inference on a remote host; nothing to download.")
        return True
    for name, kind in targets:
        size = models.cached_size_bytes(name)
        if size is not None and models.is_cached(name):
            echo(f"{name}: already downloaded ({models.format_bytes(size)} on disk)")
            continue
        echo(f"Downloading {name} ({models.download_size(name)}), one time ...")
        started = time.perf_counter()
        download(name, kind)
        echo(f"  done in {time.perf_counter() - started:.0f}s")
    return True


@models_app.command("status")
def status(
    device: bool = typer.Option(
        True, "--device/--no-device", help="Report the accelerator (imports torch)."
    ),
) -> None:
    """Which models are on disk, how big, and where they would run."""
    from research_engine.config import load_settings

    settings = load_settings()
    installed = local_inference_installed()
    typer.echo(
        "local inference: "
        + ("installed" if installed else f"not installed ({extra_fix('local-inference')})")
    )
    targets = local_targets(settings)
    if not targets:
        typer.echo(
            f"inference host: {settings.resolved_inference_base_url}; no local models are used."
        )
        return
    for name, kind in targets:
        size = models.cached_size_bytes(name)
        if size is not None:
            state = f"downloaded, {models.format_bytes(size)} on disk"
        else:
            state = (
                f"not downloaded ({models.download_size(name)}); run `research-engine models pull`"
            )
        typer.echo(f"{kind:<10} {name}: {state}")
    if installed and device:
        found = models.accelerator()
        typer.echo(f"accelerator: {found or 'none; models run on the CPU'}")


@models_app.command("pull")
def pull(
    embedding: bool = typer.Option(True, "--embedding/--no-embedding"),
    reranker: bool = typer.Option(True, "--reranker/--no-reranker"),
) -> None:
    """Download the local models now, instead of during the first ingest.

    Idempotent: a model already on disk is reported, not fetched again.
    """
    from research_engine.config import load_settings

    if not pull_models(load_settings(), embedding=embedding, reranker=reranker):
        raise typer.Exit(code=1)
