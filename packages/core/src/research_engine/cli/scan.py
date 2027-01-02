"""`research-engine scan` — books scanned at home."""

from __future__ import annotations

import asyncio
from pathlib import Path  # noqa: TC003 - typer reads annotations at runtime
from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.markup import escape

if TYPE_CHECKING:
    from research_engine.domain.scans import ScanReport

scan_app = typer.Typer(no_args_is_help=True)
console = Console()

_SECTIONS = (
    ("rescan", "red", "Scan these again:"),
    ("look", "yellow", "Look at these:"),
    ("ignored", "dim", "Sorted out, nothing to do:"),
)


@scan_app.callback()
def _root() -> None:
    """Books scanned at home."""


@scan_app.command("check")
def check(
    folder: Path = typer.Argument(
        None, help="The folder of page pictures. Default: the CZUR app's newest one."
    ),
    lang: str = typer.Option("eng", "--lang", help="Tesseract language of the book."),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """List the pages to scan again, before the book is put away.

    Finds missing and repeated pages, text cut off at the side, and pages that
    are tilted, blurred or under a finger. Add the rescans to the same folder
    and run it again: they take the place of the spoilt pages.

    The pictures are never changed.
    """
    from research_engine.adapters.ocr import ReaderFailed, ReaderUnavailable
    from research_engine.adapters.scans.czur import SCAN_ROOT, latest_scan_folder
    from research_engine.domain.errors import ConfigurationError

    if folder is None:
        folder = latest_scan_folder()
        if folder is None:
            raise typer.BadParameter(f"no scans found in {SCAN_ROOT}; name the folder to check")
    if not folder.is_dir():
        raise typer.BadParameter(f"{folder} is not a folder")
    try:
        report = asyncio.run(_check(folder, lang, quiet=json_output))
    except (ConfigurationError, ReaderUnavailable, ReaderFailed, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if json_output:
        print(report.model_dump_json(indent=2))
    else:
        _print(report)


async def _check(folder: Path, lang: str, *, quiet: bool) -> ScanReport:
    from research_engine.adapters.ocr.tesseract import TesseractReader
    from research_engine.config import load_settings
    from research_engine.services.scans.check import check_folder

    reader = TesseractReader(lang=lang)
    await reader.check()
    data_dir = load_settings().data_dir
    if quiet or not console.is_terminal:
        return await check_folder(folder, data_dir, reader)
    with console.status(f"Reading {escape(folder.name)}…") as status:

        def progress(done: int, total: int) -> None:
            status.update(f"Reading {escape(folder.name)}: {done} of {total} pictures")

        return await check_folder(folder, data_dir, reader, progress=progress)


def _print(report: ScanReport) -> None:
    pages = " and ".join(report.pages) if len(report.pages) < 3 else ", ".join(report.pages)
    console.print(f"\n{escape(report.source_dir)}", highlight=False, soft_wrap=True)
    console.print(
        f"{report.pictures} pictures, "
        + (f"pages {pages}" if pages else "no page numbers could be read"),
        highlight=False,
    )
    if report.labels_inferred:
        console.print(
            f"[dim]Page number read on {report.labels_read} pages, worked out from the "
            f"pages around it on {report.labels_inferred}.[/dim]",
            highlight=False,
        )
    for severity, colour, heading in _SECTIONS:
        found = [finding for finding in report.findings if finding.severity == severity]
        if not found:
            continue
        console.print(f"\n[{colour}][bold]{heading}[/bold][/{colour}]")
        for finding in found:
            where = f"page{'s' if _many(finding.pages) else ''} {finding.pages}: " if finding.pages else ""
            console.print(f"  {escape(where + finding.message)}", highlight=False, soft_wrap=True)
    if not report.of("rescan"):
        last = f" The last page found is {report.pages[-1].split('–')[-1]}." if report.pages else ""
        console.print(f"\n[green]Nothing to scan again.[/green]{last}", highlight=False)
    console.print(f"\n[dim]Page list: {escape(report.manifest)}[/dim]", highlight=False, soft_wrap=True)


def _many(pages: str) -> bool:
    return "–" in pages or "," in pages
