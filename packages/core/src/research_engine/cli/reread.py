"""`research-engine documents reread` — re-read scanned pages with several OCR readers.

For a document whose text is a scanned book's OCR (today: an Internet Archive
scan), re-reads the chosen pages with every reader available, writes the
consensus into the text with a mark on every dispute, and — with
``--replace`` — swaps the document for the corrected one through
``replace_document``, so citations move with the text. Without ``--replace``
it writes the replacement payload and a report and changes nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path  # noqa: TC003 - typer reads annotations at runtime
from typing import Any
from uuid import UUID

import typer
from rich.console import Console
from rich.markup import escape

console = Console(stderr=True)

#: The modules whose documents are plain OCR text that prose windows chunk.
PLAIN_PARSERS = {"plain_text"}
#: Chunkers whose passages are windows over plain text, the shape a re-read writes.
PROSE_CHUNKERS = {"prose_window"}


def _offsets_file(path: Path) -> list[tuple[int, int]]:
    """``start`` or ``start end`` per line; blank lines and ``#`` comments skipped."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        start = int(parts[0])
        out.append((start, int(parts[1]) if len(parts) > 1 else start + 1))
    return out


def reread(
    document_id: str = typer.Argument(..., help="The document to re-read."),
    page: list[int] = typer.Option(
        [], "--page", help="Scan page index (the n of page/n<N>.jpg). Repeatable."
    ),
    at: list[int] = typer.Option(
        [], "--at", help="Re-read the page holding this character offset. Repeatable."
    ),
    quote: list[str] = typer.Option(
        [], "--quote", help="Re-read the page(s) holding this exact text. Repeatable."
    ),
    offsets_file: Path | None = typer.Option(
        None,
        "--offsets-file",
        exists=True,
        dir_okay=False,
        help="Character offsets: a start, or a start and an end, per line.",
    ),
    identifier: str | None = typer.Option(
        None, "--identifier", help="Internet Archive identifier; default: the one the text names."
    ),
    cache_dir: Path | None = typer.Option(
        None,
        "--cache-dir",
        help="Where page images and index files are kept (default: <data dir>/ocr-reread/ia).",
    ),
    download: bool = typer.Option(
        False, "--download", help="Fetch what is not cached from the Internet Archive."
    ),
    reading_cache: Path | None = typer.Option(
        None,
        "--reading-cache",
        help=(
            "Where each reader's reading of each page image is kept, so a re-run reads "
            "nothing twice (default: <data dir>/ocr-reread/readings)."
        ),
    ),
    tessdata_dir: Path | None = typer.Option(
        None, "--tessdata-dir", help="Folder holding Tesseract's fra.traineddata."
    ),
    tesseract_lang: str = typer.Option("fra", "--tesseract-lang"),
    no_tesseract: bool = typer.Option(False, "--no-tesseract"),
    kraken: str | None = typer.Option(
        None, "--kraken", help="The kraken executable (in its own environment)."
    ),
    kraken_model: Path | None = typer.Option(
        None, "--kraken-model", help="Kraken recognition model, e.g. CATMuS-Print."
    ),
    kraken_device: str | None = typer.Option(None, "--kraken-device", help="e.g. cuda:0"),
    other_scan: list[str] = typer.Option(
        [], "--other-scan", help="Another Internet Archive scan of the same edition. Repeatable."
    ),
    vlm: str | None = typer.Option(
        None, "--vlm", help="Ollama vision model that may pick among candidates, e.g. gemma3:4b."
    ),
    ollama_host: str = typer.Option("http://127.0.0.1:11434", "--ollama-host"),
    judge_only_chosen: bool = typer.Option(
        False,
        "--judge-only-chosen",
        help=(
            "Give --vlm and --claude, and --export-disputes, only the disputes that touch the "
            "places chosen with --at, --quote or --offsets-file; the rest of each page is still "
            "compared and marked."
        ),
    ),
    claude: bool = typer.Option(
        False,
        "--claude",
        help="Let Claude pick among candidates for short spans. Public-domain books only: page crops are sent to Anthropic.",
    ),
    claude_model: str | None = typer.Option(None, "--claude-model"),
    adjudications: Path | None = typer.Option(
        None,
        "--adjudications",
        exists=True,
        dir_okay=False,
        help="Choices for exported disputes: {id: option letter}.",
    ),
    export_disputes: Path | None = typer.Option(
        None,
        "--export-disputes",
        help="Write every dispute no rule settled, with a page crop, to this folder.",
    ),
    vocabulary: list[Path] = typer.Option(
        [],
        "--vocabulary",
        exists=True,
        dir_okay=False,
        help="Trusted text whose words count as attested. Repeatable.",
    ),
    min_readers: int = typer.Option(
        3, "--min-readers", help="Fewer readers than this on a page marks the whole page uncertain."
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        help="Folder for payload.json and report.json (default: <data dir>/ocr-reread/<document id>).",
    ),
    replace: bool = typer.Option(
        False, "--replace", help="Replace the document with the corrected text (moves citations)."
    ),
    update_source_file: bool = typer.Option(
        False,
        "--update-source-file",
        help="After --replace, write the corrected text to the document's source file, keeping the original under <data dir>/ocr-reread/originals.",
    ),
) -> None:
    """Re-read pages of a scanned document with several OCR readers and store their consensus.

    Text every reader agrees on is kept as it is. Every disagreement is settled
    by rules that may only choose among the readers' own candidates (a
    majority of all but one reader, a word attested elsewhere in the book, a
    judge looking at the page) or left as it was; either way it is marked in
    the document's transcription assessment, with every candidate.
    """
    options = dict(locals())
    report = asyncio.run(_reread(UUID(document_id), options))
    typer.echo(json.dumps(report["summary"], indent=2, ensure_ascii=False))


async def _build_readers(
    options: dict[str, Any], archive: Any, reading_cache: Path
) -> tuple[list[Any], dict[str, str]]:
    from research_engine.adapters.ocr import ReaderUnavailable
    from research_engine.adapters.ocr.cache import CachedReader
    from research_engine.adapters.ocr.internet_archive import OtherScanReader
    from research_engine.adapters.ocr.kraken import KrakenReader
    from research_engine.adapters.ocr.tesseract import TesseractReader

    readers: list[Any] = []
    versions: dict[str, str] = {}
    candidates: list[Any] = []
    if not options["no_tesseract"]:
        candidates.append(
            TesseractReader(lang=options["tesseract_lang"], tessdata_dir=options["tessdata_dir"])
        )
    if options["kraken"] or options["kraken_model"]:
        if not options["kraken_model"]:
            raise typer.BadParameter("--kraken needs --kraken-model")
        candidates.append(
            KrakenReader(
                model=options["kraken_model"],
                executable=options["kraken"] or "kraken",
                device=options["kraken_device"],
            )
        )
    for reader in candidates:
        try:
            versions[reader.name] = await reader.check()
        except ReaderUnavailable as exc:
            console.print(f"[yellow]{reader.name} left out: {escape(str(exc))}[/yellow]")
            continue
        signature = f"{reader.name}|{versions[reader.name]}|{reader.settings()}"
        readers.append(CachedReader(reader, reading_cache, signature))
    for ident in options["other_scan"]:
        reader = OtherScanReader(archive, ident)
        try:
            versions[reader.name] = await archive.ocr_engine(ident)
        except Exception as exc:  # noqa: BLE001 - a missing scan drops that reader only
            console.print(f"[yellow]{reader.name} left out: {escape(str(exc))}[/yellow]")
            continue
        readers.append(reader)
    return readers, versions


def _build_rules(
    options: dict[str, Any], text: str, container: Any
) -> tuple[list[Any], list[dict[str, Any]]]:
    from research_engine.adapters.ocr.judges import (
        ClaudeJudge,
        FileJudge,
        OllamaJudge,
        export_dispute,
    )
    from research_engine.services.ocr.consensus import (
        ChooserRule,
        MajorityRule,
        VocabularyRule,
        vocabulary_from,
    )

    texts = [text] + [
        p.read_text(encoding="utf-8", errors="replace") for p in options["vocabulary"]
    ]
    rules: list[Any] = []
    if options["adjudications"]:
        # Whoever wrote them looked at the page: they may overrule a majority.
        rules.append(
            ChooserRule(FileJudge(options["adjudications"]), structural_too=True, max_chars=None)
        )
    rules += [MajorityRule(), VocabularyRule(vocabulary_from(texts))]
    if options["vlm"]:
        rules.append(
            ChooserRule(
                OllamaJudge(options["vlm"], options["ollama_host"]),
                may_overrule=False,
                focus_only=options["judge_only_chosen"],
            )
        )
    if options["claude"]:
        rules.append(
            ChooserRule(
                ClaudeJudge(container.llm, options["claude_model"]),
                focus_only=options["judge_only_chosen"],
            )
        )
    exported: list[dict[str, Any]] = []
    folder = options["export_disputes"]
    if folder is not None:

        class Export:
            name = "export"

            async def choose(self, ctx: Any) -> None:
                if ctx.focus or not options["judge_only_chosen"]:
                    exported.append(export_dispute(ctx, folder))
                return None

        rules.append(Export())
    return rules, exported


async def _reread(document_id: UUID, options: dict[str, Any]) -> dict[str, Any]:
    from research_engine.adapters.ocr.internet_archive import (
        InternetArchive,
        header_end,
        identifier_from_text,
    )
    from research_engine.composition import build_container
    from research_engine.config import load_settings
    from research_engine.services.ingestion.pipeline import run_chunking
    from research_engine.services.ingestion.structure import node_tree_for
    from research_engine.services.ocr.normalize import NORMALIZATION_VERSION
    from research_engine.services.ocr.pages import clip_to, locate_pages
    from research_engine.services.ocr.reread import (
        ASSESSOR,
        PIPELINE_VERSION,
        Rereader,
        pages_for_offsets,
        reader_errors,
        reread_metadata,
        splice,
    )
    from research_engine.services.verification.transcription import text_digest

    settings = load_settings()
    container = await build_container(settings)
    base_dir = settings.data_dir / "ocr-reread"
    archive = InternetArchive(
        options["cache_dir"] or base_dir / "ia", allow_download=options["download"]
    )
    try:
        doc = await container.docs.get(document_id)
        if doc is None:
            raise typer.BadParameter(f"no document {document_id}")
        if doc.superseded_by is not None:
            raise typer.BadParameter(
                f"{document_id} is superseded by {doc.superseded_by}; re-read that one"
            )
        previous = (doc.metadata or {}).get("ocr_reread")
        if doc.parser not in PLAIN_PARSERS and previous is None:
            # A document put in through `documents replace` records the parser
            # `plugin_direct`; what matters is that its passages are prose windows.
            chunkers = {p.chunker for p in await container.passages.get_by_document(document_id)}
            if not chunkers or not chunkers <= PROSE_CHUNKERS:
                raise typer.BadParameter(
                    f"{document_id} was ingested by {doc.parser}; only plain-text OCR documents "
                    "can be re-read today (their passages are prose windows over the text)."
                )
        text = await container.document_texts.get_text(document_id)
        if text is None:
            raise typer.BadParameter(f"{document_id} has no stored canonical text")
        ident = (
            options["identifier"]
            or (previous or {}).get("identifier")
            or identifier_from_text(text)
        )
        if not ident:
            raise typer.BadParameter("the text names no Internet Archive item; pass --identifier")

        page_texts = await archive.page_texts(ident)
        spans = clip_to(locate_pages(text, page_texts), header_end(text))
        labels = await archive.page_labels(ident)

        intervals = list(zip(options["at"], [a + 1 for a in options["at"]], strict=True))
        for needle in options["quote"]:
            found = text.find(needle)
            if found < 0:
                console.print(f"[yellow]not in the text: {escape(needle[:60])}[/yellow]")
                continue
            intervals.append((found, found + len(needle)))
        if options["offsets_file"]:
            intervals += _offsets_file(options["offsets_file"])
        wanted = sorted(set(options["page"]) | set(pages_for_offsets(spans, intervals)))
        unlocated = [iv for iv in intervals if not pages_for_offsets(spans, [iv])]
        if not wanted:
            raise typer.BadParameter(
                "no page chosen, or none of the chosen places is on a located page"
            )
        # A page an earlier run re-read holds that run's consensus, not the
        # library's reading: reading it again would compare the readers with
        # the consensus under the library's name and drop the earlier marks.
        done_before = {p["page_index"] for p in (previous or {}).get("pages", [])}
        again = [i for i in wanted if i in done_before]
        if again:
            console.print(
                f"[yellow]re-read before, skipped: {', '.join(f'n{i}' for i in again)}. "
                "To read them again, put the document back to its original text first "
                "(`documents replace` with the original --update-source-file kept).[/yellow]"
            )
            wanted = [i for i in wanted if i not in done_before]
            if not wanted:
                raise typer.BadParameter("every chosen page was re-read before")

        readers, versions = await _build_readers(
            options, archive, options["reading_cache"] or base_dir / "readings"
        )
        if not readers:
            raise typer.BadParameter("no reader besides the library's own text is available")
        rules, exported = _build_rules(options, text, container)
        rereader = Rereader(archive, readers, rules, min_readers=options["min_readers"])

        located = [
            spans[i]
            for i in wanted
            if 0 <= i < len(spans) and spans[i].start is not None and spans[i].end is not None
        ]
        made = await rereader.prepare(text, ident, located)
        if made:
            console.print(f"{made} page readings made in batch")
        outcomes = []
        for index in wanted:
            span = spans[index] if 0 <= index < len(spans) else None
            if span is None or span.start is None or span.end is None:
                console.print(f"[yellow]page n{index} is not located in the text; skipped[/yellow]")
                continue
            outcome = await rereader.read_page(
                text, ident, span, labels[index], focus=intervals or None
            )
            outcomes.append(outcome)
            state = outcome.skipped or (
                f"{len(outcome.consensus.decisions)} disputes" if outcome.consensus else "-"
            )
            failed = f" (failed: {', '.join(outcome.failures)})" if outcome.failures else ""
            console.print(f"n{index} [{labels[index] or '-'}]: {state}{failed}")

        assessment = await container.transcriptions.get(document_id)
        carried = []
        if assessment is not None and assessment.text_digest == text_digest(text).hex():
            carried = [s.model_dump(mode="json") for s in assessment.spans]
        spliced = splice(
            text,
            outcomes,
            previous_marks=carried,
            previous_pages=(previous or {}).get("pages", []),
        )
        versions["library"] = await archive.ocr_engine(ident)
        metadata = dict(doc.metadata or {})
        metadata["ocr_reread"] = reread_metadata(
            previous, identifier=ident, readers=versions, pages=spliced.pages
        )
        chunk_metadata = {k: v for k, v in metadata.items() if k != "ocr_reread"}
        passages = await run_chunking(
            spliced.text, "prose_window", chunk_metadata, parser_id="plain_text"
        )
        payload = {
            "title": doc.title or "",
            "document_type": doc.document_type,
            "full_text": spliced.text,
            "source": doc.source,
            "language": doc.language,
            "metadata": metadata,
            "passages": [p.model_dump(mode="json") for p in passages],
            "nodes": [
                n.model_dump(mode="json") for n in node_tree_for(spliced.text, title=doc.title)
            ],
            "assessment": {
                "assessor": ASSESSOR,
                "version": f"{PIPELINE_VERSION}+n{NORMALIZATION_VERSION}",
                "complete": False,
                "spans": spliced.marks,
                "text_digest": text_digest(spliced.text).hex(),
            },
        }

        out = options["out"] or base_dir / str(document_id)
        out.mkdir(parents=True, exist_ok=True)
        payload_bytes = json.dumps(payload, ensure_ascii=False, indent=1).encode()
        (out / "payload.json").write_bytes(payload_bytes)
        errors: dict[str, int] = {}
        chars = 0
        for outcome in outcomes:
            if outcome.consensus is None:
                continue
            from research_engine.services.ocr.normalize import comparison_form

            chars += len(comparison_form(outcome.consensus.text).text)
            for reader, count in reader_errors(outcome.consensus).items():
                errors[reader] = errors.get(reader, 0) + count
        summary: dict[str, Any] = {
            "document_id": str(document_id),
            "identifier": ident,
            "pages": len([o for o in outcomes if o.consensus is not None]),
            "pages_skipped": {f"n{o.index}": o.skipped for o in outcomes if o.skipped},
            "unlocated_offsets": unlocated,
            "readers": versions,
            "marks": {
                "tie_break": sum(1 for m in spliced.marks if m["kind"] == "tie_break"),
                "uncertain": sum(1 for m in spliced.marks if m["kind"] == "uncertain"),
            },
            "compared_characters": chars,
            "cer_against_consensus": {r: round(n / chars, 4) for r, n in errors.items()}
            if chars
            else {},
            "length_change": len(spliced.text) - len(text),
            "readings_reused": {r.name: r.hits for r in readers if hasattr(r, "hits")},
            "exported_disputes": len(exported),
            "judge_inconsistent": {
                rule.name: rule.chooser.inconsistent
                for rule in rules
                if hasattr(getattr(rule, "chooser", None), "inconsistent")
            },
            "judge_refused_against_plurality": {
                rule.name: rule.overruled for rule in rules if getattr(rule, "overruled", 0)
            },
            "downloaded": {
                "files": len(archive.fetched),
                "bytes": sum(n for _, n in archive.fetched),
            },
            "missing_from_cache": archive.missing[:20],
            "payload": str(out / "payload.json"),
        }
        report = {
            "summary": summary,
            "pages": [
                {
                    "index": o.index,
                    "label": o.label,
                    "old_span": [o.start, o.end],
                    "image": o.image,
                    "image_shift": o.image_shift,
                    "readings": o.readings,
                    "failures": o.failures,
                    "skipped": o.skipped,
                    "seconds": round(o.seconds, 1),
                    "decisions": [
                        {
                            "kind": d.kind,
                            "rule": d.rule,
                            "reason": d.reason,
                            "chosen": d.chosen,
                            "candidates": [
                                {"text": c.text, "readers": c.readers} for c in d.candidates
                            ],
                            "box": list(d.box) if d.box else None,
                            "context": list(d.context),
                            "focus": d.focus,
                            "id": d.id,
                        }
                        for d in (o.consensus.decisions if o.consensus else [])
                    ],
                }
                for o in outcomes
            ],
            "exported": exported,
        }
        (out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        if exported:
            (out / "disputes.json").write_text(
                json.dumps(exported, ensure_ascii=False, indent=1), encoding="utf-8"
            )

        if options["replace"]:
            if spliced.text == text:
                summary["replacement"] = "unchanged: every reader agreed with the library's text"
            else:
                summary["replacement"] = await _replace_with(
                    container, settings, document_id, payload, payload_bytes
                )
                if options["update_source_file"] and summary["replacement"].get("new_document_id"):
                    summary["source_file"] = _update_source_file(
                        doc.source, text, spliced.text, base_dir / "originals", document_id
                    )
            (out / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        return report
    finally:
        await archive.close()
        await container.close()


async def _replace_with(
    container: Any, settings: Any, document_id: UUID, payload: dict[str, Any], payload_bytes: bytes
) -> dict[str, Any]:
    """The same path as `research-engine documents replace OLD_ID payload.json`."""
    from research_engine.adapters.inference.gpu_host import ensure_gpu_host_ready
    from research_engine.adapters.ingestion_client import check_passages_against_text
    from research_engine.cli.documents import load_replacement

    await ensure_gpu_host_ready(settings)
    kwargs = load_replacement(payload)
    container.plugin_registry.validate_document_type(kwargs["document_type"])
    check_passages_against_text(kwargs["passage_drafts"], kwargs["full_text"])
    result = await container.document_replacer.replace_document(
        document_id, bundle_digest=hashlib.sha256(payload_bytes).hexdigest(), **kwargs
    )
    return {**result.model_dump(mode="json"), "old_document_deleted": result.old_document_deleted}


def _update_source_file(
    source: str, old_text: str, new_text: str, originals: Path, document_id: UUID
) -> str:
    """Keep the source file in step with the library, so re-ingesting it is a no-op.

    File ingest skips a file whose bytes hash to a stored document's content.
    Left with the old OCR, the file would be ingested again beside its
    corrected replacement.
    """
    path = Path(source)
    if not path.is_file():
        return f"not updated: {source} is not a file"
    if path.read_text(encoding="utf-8") != old_text:
        return f"not updated: {source} no longer holds the replaced text"
    originals.mkdir(parents=True, exist_ok=True)
    backup = originals / f"{document_id}_{path.name}"
    shutil.copy2(path, backup)
    path.write_text(new_text, encoding="utf-8")
    return f"updated; original kept at {backup}"
