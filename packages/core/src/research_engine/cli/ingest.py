"""CLI ingest commands."""

from __future__ import annotations

import asyncio

# Typer resolves these annotations at runtime to build the CLI options, so
# Path must exist at runtime and cannot move into a TYPE_CHECKING block.
from pathlib import Path  # noqa: TC003

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

ingest_app = typer.Typer()
console = Console()

#: Failed files printed in full; past this the count stands.
SHOWN_FAILURES = 20


@ingest_app.callback(invoke_without_command=True)
def ingest(
    sources: list[Path] = typer.Argument(..., help="Files or directories to ingest."),
    plugin: str | None = typer.Option(
        None, "--plugin", "-p", help="Hint a specific ingestion module."
    ),
    concurrency: int = typer.Option(4, "--concurrency", "-c", help="Parallel ingestion workers."),
):
    """Ingest documents from files or directories."""
    asyncio.run(_ingest(sources, plugin, concurrency))


async def _ingest(sources: list[Path], plugin: str | None, concurrency: int):
    import asyncio
    import contextlib

    from research_engine.adapters.inference.gpu_host import (
        GpuHostError,
        ensure_gpu_host_ready,
        watch_gpu_host,
    )
    from research_engine.composition import build_container
    from research_engine.config import load_settings
    from research_engine.domain.errors import (
        EmbeddingUnavailable,
        EmbeddingUnsupported,
        IngestRefused,
    )
    from research_engine.modules.requirements import (
        access_fix,
        access_refused,
        describe_missing,
        files_under,
        missing_support,
    )

    refused = access_refused(sources)
    if refused is not None:
        console.print(f"[red]This computer did not let the engine open {escape(str(refused))}.[/red]")
        console.print(access_fix())
        raise typer.Exit(code=1)

    # Before the database is touched: which of these files cannot be parsed
    # by this install, said once per extra rather than once per file.
    files = files_under(sources)
    missing = missing_support(files)
    if missing:
        for line in describe_missing(missing):
            console.print(f"[yellow]{escape(line)}[/yellow]")
        if all(f.suffix.lower() in missing for f in files):
            console.print("[red]None of these files can be parsed until that is installed.[/red]")
            raise typer.Exit(code=1)
        console.print("Those files will be skipped as failed; the rest continue.\n")

    settings = load_settings(ingest_concurrency=concurrency)
    # Wake the GPU host before touching the database, so a cold card fails
    # here with one line rather than mid-run. Never stops anything: the
    # server idle-exits on its own, which is what makes overlapping ingests
    # safe.
    try:
        gpu_status = await ensure_gpu_host_ready(settings)
    except GpuHostError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    container = await build_container(settings)
    # The run's own CPU phases (OCR on scanned pages) are silent for longer
    # than --idle-exit-after, and the server cannot tell an ingest is coming
    # back — so keep watch until the run ends. Skipped means local mode, in
    # which there is nothing to keep up.
    watcher: asyncio.Task | None = None
    stop_watch = asyncio.Event()
    if gpu_status != "skipped":
        watcher = asyncio.create_task(watch_gpu_host(settings, stop_watch))
    try:
        # The embedder is built on first use. Build it now, so a missing
        # `local-inference` extra is one line here and not a failure after
        # every document has been parsed.
        text_only = False
        try:
            container.inference.ensure_bulk_ready()
        except EmbeddingUnsupported as exc:
            text_only = True
            console.print(f"[yellow]Storing text for keyword search. {escape(str(exc))}[/yellow]")
        except EmbeddingUnavailable as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=1) from exc
        with Progress(
            TextColumn("{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
        ) as progress:
            task = progress.add_task("Ingesting", total=len(files) or None)

            def on_progress(stats: dict) -> None:
                done = stats["ok"] + stats["skipped"] + stats["failed"]
                progress.update(task, total=stats["total"] or None, completed=done)

            try:
                stats = await container.ingestion.ingest_paths(
                    sources, plugin_hint=plugin, on_progress=on_progress
                )
            except IngestRefused as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                raise typer.Exit(code=1) from exc
            progress.update(task, completed=stats["total"], total=stats["total"] or None)

        _print_summary(stats, text_only=text_only)
    finally:
        if watcher is not None:
            stop_watch.set()
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        await container.close()


def _print_summary(stats: dict, *, text_only: bool = False) -> None:
    console.print("\n[bold green]Ingestion complete:[/bold green]")
    console.print(f"  Total:   {stats['total']}")
    console.print(f"  OK:      {stats['ok']}")
    console.print(f"  Skipped: {stats['skipped']}")
    console.print(f"  Failed:  {stats['failed']}")
    failures = stats.get("failures") or []
    for failure in failures[:SHOWN_FAILURES]:
        console.print(f"    [red]{escape(failure['source'])}[/red]: {escape(failure['error'])}")
    if stats["failed"] > len(failures[:SHOWN_FAILURES]):
        console.print(
            f"    ... and {stats['failed'] - len(failures[:SHOWN_FAILURES])} more; "
            "every reason is in the ingestion_items table."
        )
    gaps = stats.get("embedding_gaps") or 0
    if gaps and not text_only:
        console.print(
            f"  [yellow]{gaps} passage(s) were stored without a vector.[/yellow] "
            "Run `research-engine embeddings backfill` to embed them."
        )
