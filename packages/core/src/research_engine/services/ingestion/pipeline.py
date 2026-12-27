"""Ingestion pipeline stage coordination."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

import structlog

from research_engine.domain.documents import DocumentDraft
from research_engine.services.ingestion.chunking.fixed_window import FixedWindowChunker
from research_engine.services.ingestion.chunking.prose_window import ProseWindowChunker
from research_engine.services.ingestion.chunking.structural import StructuralChunker
from research_engine.services.ingestion.chunking.whole_or_paragraph import WholeOrParagraphChunker
from research_engine.services.text.pages import cite_own_pages

if TYPE_CHECKING:
    from pathlib import Path

    from research_engine.domain.passages import PassageDraft

logger = structlog.get_logger()

#: Counts a parser reports about its own structure. Non-zero here with an
#: empty section table means the structure was found and then dropped.
_STRUCTURE_COUNTS = ("heading_count", "section_count", "chapter_count", "div_count")


CORE_CHUNKERS: dict[str, type] = {
    "prose_window": ProseWindowChunker,
    "structural": StructuralChunker,
    "whole_or_paragraph": WholeOrParagraphChunker,
    "fixed_window": FixedWindowChunker,
}


def current_chunker_versions() -> dict[str, str]:
    """Chunker id to the version currently emitted, core plus plugin.

    Used to find passages written by a superseded chunker, which are the ones
    `reindex chunks` has to re-anchor.
    """
    versions = {cid: cls.version for cid, cls in CORE_CHUNKERS.items()}

    from research_engine.plugins.registry import _global_registry

    if _global_registry is not None:
        for cid, factory in _global_registry._chunkers.items():
            chunker = factory() if isinstance(factory, type) else factory
            version = getattr(chunker, "version", None)
            if version is not None:
                versions[cid] = version
    return versions


def get_chunker(chunker_id: str) -> object:
    """Resolve a chunker by ID."""
    chunkers = CORE_CHUNKERS
    cls = chunkers.get(chunker_id)
    if cls is None:
        # Check plugin-registered chunkers
        from research_engine.plugins.registry import _global_registry

        if _global_registry is not None:
            try:
                cls = _global_registry.resolve_chunker(chunker_id)
            except Exception:
                cls = None
    if cls is None:
        raise ValueError(f"Unknown chunker: {chunker_id}")
    return cls() if isinstance(cls, type) else cls


def _reported_structure(metadata: dict) -> dict[str, int]:
    """Structure the parser says it found, whether or not it handed any over."""
    return {
        key: value
        for key in _STRUCTURE_COUNTS
        if isinstance(value := metadata.get(key), int) and value > 0
    }


async def run_chunking(
    text: str,
    chunker_id: str,
    metadata: dict | None = None,
    *,
    parser_id: str | None = None,
) -> list[PassageDraft]:
    """Run a chunker on text and return passage drafts, each on its own page.

    Pages are applied here rather than in a chunker because no chunker can get
    them right alone: the structural one is handed sections, and a section knows
    only the page it starts on. Here every chunker's output, Python or Rust,
    passes one place that has both the offsets and the page table.
    """
    drafts = await _run_chunker(text, chunker_id, metadata, parser_id=parser_id)
    return cite_own_pages(drafts, metadata)


async def _run_chunker(
    text: str,
    chunker_id: str,
    metadata: dict | None = None,
    *,
    parser_id: str | None = None,
) -> list[PassageDraft]:
    """Pick the chunker's input and run it.

    The structural chunker needs the parser's section decomposition, which
    arrives in ``metadata["sections"]`` as offset ranges into *text*. When a
    parser supplies none — plain text, or a format with no structure to
    recover — prose windows are the honest fallback rather than a failure.

    That fallback is also how three built-in modules shipped for months
    declaring ``structural`` and handing over nothing: the demotion is invisible
    in the result, because prose windows are perfectly good passages. So it is
    announced. A document that genuinely has no headings is reported at info; a
    parser that counted structure and then dropped it is a defect, and says so.
    """
    chunker = get_chunker(chunker_id)

    if chunker_id == "structural":
        sections = (metadata or {}).get("sections")
        if not sections:
            _report_demotion(metadata or {}, parser_id)
            return await ProseWindowChunker().chunk(text, metadata)
        # The section table addresses this document as a whole; repeating it in
        # every passage's metadata would store it once per passage.
        passage_metadata = {
            key: value for key, value in (metadata or {}).items() if key != "sections"
        }
        sections = _with_leading_section(sections, text, metadata or {})
        return await chunker.chunk(sections, passage_metadata, full_text=text)

    return await chunker.chunk(text, metadata)


def _with_leading_section(sections: list[dict], text: str, metadata: dict) -> list[dict]:
    """Give the text before the first heading a section of its own.

    The structural chunker cuts only the ranges it is handed, and a section
    table starts at the first heading a parser kept. Everything before that —
    a foreword set without a detected heading, an introduction's first page,
    the opening of a report — sat in the stored text and was never a passage,
    so it could not be searched or quoted. On 2026-11-28 that was 197 of 446
    Docling documents, 3.3M characters, including the whole foreword of *The
    Divine Conspiracy*.

    The new section has no heading: nothing in the document names it, and a
    passage should not cite a title it was never given. It carries the page it
    starts on when the parser recorded page boundaries. Only tables with real
    offsets are extended; a table located by text search has no fixed start.
    """
    starts = [section.get("char_start") for section in sections]
    if not starts or not all(isinstance(start, int) for start in starts):
        return sections
    first = min(starts)
    if first <= 0 or not text[:first].strip():
        return sections
    lead: dict = {"char_start": 0, "char_end": first}
    if (page := _page_at(metadata.get("pages"), 0)) is not None:
        lead["page"] = page
    return [lead, *sections]


def _page_at(pages: object, offset: int) -> int | None:
    """The page an offset falls on, from a `[{char_start, page}]` boundary table."""
    if not isinstance(pages, list):
        return None
    found = None
    for boundary in pages:
        if not isinstance(boundary, dict):
            continue
        start, page = boundary.get("char_start"), boundary.get("page")
        if isinstance(start, int) and isinstance(page, int) and start <= offset:
            found = page
    return found


def _report_demotion(metadata: dict, parser_id: str | None) -> None:
    """Say that a document asked for structural chunking and did not get it."""
    common = {
        "parser": parser_id,
        "file": metadata.get("file_name"),
        "chunker": "prose_window",
    }
    if found := _reported_structure(metadata):
        logger.warning(
            "structural_sections_missing",
            **common,
            reported=found,
            detail=(
                "The parser counted structure and then supplied no "
                "metadata['sections'], so it was chunked into prose windows. "
                "Its headings are not addressable and its node tree will be a "
                "bare root. The parser needs to emit a section table."
            ),
        )
        return
    logger.info(
        "structural_sections_absent",
        **common,
        detail=(
            "No sections to chunk on, so prose windows were used. Expected for "
            "a document with no headings; if this format always has them, the "
            "parser is not reporting them."
        ),
    )


def build_document_draft(
    source_path: Path,
    title: str | None,
    document_type: str,
    parser_id: str,
    parser_version: str,
    metadata: dict,
    language: str | None = None,
) -> DocumentDraft:
    """Build a DocumentDraft from parsed data."""
    content_hash = hashlib.sha256(source_path.read_bytes()).digest()
    return DocumentDraft(
        title=title,
        document_type=document_type,
        language=language,
        source=str(source_path.resolve()),
        content_hash=content_hash,
        parser=parser_id,
        parser_version=parser_version,
        metadata=metadata,
    )
