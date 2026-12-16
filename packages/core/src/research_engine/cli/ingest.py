"""CLI ingest commands."""

from __future__ import annotations

import asyncio

# Typer resolves these annotations at runtime to build the CLI options, so
# Path must exist at runtime and cannot move into a TYPE_CHECKING block.
from pathlib import Path  # noqa: TC003

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress

ingest_app = typer.Typer()
console = Console()


@ingest_app.callback(invoke_without_command=True)
def ingest(
    sources: list[Path] = typer.Argument(..., help="Files or directories to ingest."),
    plugin: str | None = typer.Option(None, "--plugin", "-p", help="Hint a specific ingestion module."),
    concurrency: int = typer.Option(4, "--concurrency", "-c", help="Parallel ingestion workers."),
):
    """Ingest documents from files or directories."""
    asyncio.run(_ingest(sources, plugin, concurrency))


async def _ingest(sources: list[Path], plugin: str | None, concurrency: int):
    from research_engine.adapters.inference.gpu_host import (
        GpuHostError,
        ensure_gpu_host_ready,
    )
    from research_engine.composition import build_container
    from research_engine.config import load_settings
    from research_engine.domain.errors import EmbeddingUnavailable, IngestRefused

    settings = load_settings(ingest_concurrency=concurrency)
    # Wake the GPU host before touching the database, so a cold card fails
    # here with one line rather than mid-run. Never stops anything: the
    # server idle-exits on its own, which is what makes overlapping ingests
    # safe.
    try:
        await ensure_gpu_host_ready(settings)
    except GpuHostError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    container = await build_container(settings)
    try:
        # The embedder is built on first use. Build it now, so a missing
        # `local-inference` extra is one line here and not a failure after
        # every document has been parsed.
        try:
            container.inference.ensure_bulk_ready()
        except EmbeddingUnavailable as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=1) from exc
        with Progress(console=console) as progress:
            task = progress.add_task("Ingesting...", total=None)
            try:
                stats = await container.ingestion.ingest_paths(sources, plugin_hint=plugin)
            except IngestRefused as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                raise typer.Exit(code=1) from exc
            progress.update(task, completed=True)

        console.print("\n[bold green]Ingestion complete:[/bold green]")
        console.print(f"  Total:   {stats['total']}")
        console.print(f"  OK:      {stats['ok']}")
        console.print(f"  Skipped: {stats['skipped']}")
        console.print(f"  Failed:  {stats['failed']}")
    finally:
        await container.close()
