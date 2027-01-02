"""Correct the page labels on passages already stored.

Until 2026-12-27 a passage was labelled with the page its *section* started on.
The right page was never lost: each document keeps the table of where its pages
begin, and each passage its own offsets, so the label can be worked out again
without the source file, a re-chunk or an embedding.

The table itself can lack a page break that falls inside a paragraph (see
`page_tables`), and the numbers printed on the pages (see `printed_pages`).
Finding those does need the source, so it is a separate step, taken only when
the file is still the one the document was made from.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
import structlog

from research_engine.adapters.storage.postgres.schema import (
    document_texts,
    documents,
    passages,
)
from research_engine.domain.errors import describe_exception
from research_engine.services.ingestion.page_tables import realign, with_labels
from research_engine.services.ingestion.printed_pages import printed_pages_of
from research_engine.services.text.pages import PageTable

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

logger = structlog.get_logger()


@dataclass
class PageLabelReport:
    dry_run: bool = False
    documents_examined: int = 0
    documents_corrected: int = 0
    passages_examined: int = 0
    #: Passages that named the wrong first page, or none.
    pages_corrected: int = 0
    #: Passages whose first page was right and that now also say where they end.
    ends_added: int = 0
    #: Passages that now carry the number printed on their page, and the
    #: documents whose printed numbers were found.
    printed_added: int = 0
    documents_printed: int = 0
    #: The furthest any label was from its passage, in pages.
    furthest: int = 0
    #: Documents compared with their PDF, and those whose table it changed.
    sources_read: int = 0
    tables_corrected: int = 0
    #: Page breaks recorded where there was none, or moved to where the page
    #: really turns.
    breaks_corrected: int = 0
    #: Documents whose PDF is gone, has changed, or has no text of its own.
    sources_unusable: int = 0
    failures: dict[str, str] = field(default_factory=dict)


class PageLabelService:
    """Relabels passages from their document's page table. Changes no text."""

    def __init__(self, engine: AsyncEngine, passage_repo: Any) -> None:
        self._engine = engine
        self._passages = passage_repo

    async def repair(
        self,
        document_ids: Sequence[UUID] | None = None,
        *,
        dry_run: bool = False,
        from_source: bool = False,
    ) -> PageLabelReport:
        report = PageLabelReport(dry_run=dry_run)
        for document_id in await self._documents_with_pages(document_ids):
            try:
                await self._repair_one(document_id, report, from_source=from_source)
            except Exception as exc:  # noqa: BLE001 - one bad document must not stop the run
                logger.error(
                    "page_label_repair_failed",
                    document_id=str(document_id),
                    error=describe_exception(exc),
                )
                report.failures[str(document_id)] = describe_exception(exc)
        return report

    async def _documents_with_pages(
        self, document_ids: Sequence[UUID] | None
    ) -> list[UUID]:
        stmt = (
            sa.select(documents.c.id)
            .where(sa.func.json_typeof(documents.c.metadata["pages"]) == "array")
            .order_by(documents.c.id)
        )
        if document_ids:
            stmt = stmt.where(documents.c.id.in_(list(document_ids)))
        async with self._engine.connect() as conn:
            return [row[0] for row in await conn.execute(stmt)]

    async def _missing_breaks(self, document: Any, report: PageLabelReport) -> list[dict] | None:
        """The document's page table with the breaks its PDF shows, if any are missing."""
        found = await asyncio.to_thread(
            _pages_of_same_file, document.source, document.content_hash
        )
        if found is None:
            report.sources_unusable += 1
            return None
        page_texts, printed = found
        async with self._engine.connect() as conn:
            text = (
                await conn.execute(
                    sa.select(document_texts.c.text).where(
                        document_texts.c.document_id == document.id
                    )
                )
            ).scalar_one_or_none()
        if text is None:
            report.sources_unusable += 1
            return None
        report.sources_read += 1
        before = document.metadata["pages"]
        after = await asyncio.to_thread(realign, text, before, page_texts)
        if printed:
            after = with_labels(after, printed)
            report.documents_printed += after != before
        return after if after != before else None

    async def _repair_one(
        self, document_id: UUID, report: PageLabelReport, *, from_source: bool
    ) -> None:
        async with self._engine.connect() as conn:
            document = (
                await conn.execute(
                    sa.select(
                        documents.c.id,
                        documents.c.source,
                        documents.c.content_hash,
                        documents.c.metadata,
                    ).where(documents.c.id == document_id)
                )
            ).one()
            metadata = document.metadata
            rows = (
                await conn.execute(
                    sa.select(
                        passages.c.id,
                        passages.c.char_start,
                        passages.c.char_end,
                        passages.c.locator,
                    )
                    .where(
                        passages.c.document_id == document_id,
                        passages.c.char_start.is_not(None),
                        passages.c.char_end.is_not(None),
                    )
                    .order_by(passages.c.position)
                )
            ).all()
        report.documents_examined += 1
        report.passages_examined += len(rows)
        if PageTable.from_metadata(metadata) is None:
            return
        if from_source and (found := await self._missing_breaks(document, report)):
            known = {(b["char_start"], b["page"]) for b in metadata["pages"]}
            corrected_breaks = sum((b["char_start"], b["page"]) not in known for b in found)
            metadata = {**metadata, "pages": found}
            if not report.dry_run:
                async with self._engine.begin() as conn:
                    await conn.execute(
                        documents.update()
                        .where(documents.c.id == document_id)
                        .values(metadata=metadata)
                    )
            report.tables_corrected += corrected_breaks > 0
            report.breaks_corrected += corrected_breaks
        table = PageTable.from_metadata(metadata)
        assert table is not None

        updates: list[tuple[UUID, dict]] = []
        corrected = ends = printed = furthest = 0
        for row in rows:
            before = dict(row.locator or {})
            after = table.locate(before, row.char_start, row.char_end)
            if after == before:
                continue
            updates.append((row.id, after))
            printed += before.get("page_label") != after.get("page_label")
            if before.get("page") == after.get("page"):
                ends += before.get("page_end") != after.get("page_end")
                continue
            corrected += 1
            if isinstance(before.get("page"), int):
                furthest = max(furthest, abs(after["page"] - before["page"]))
        if not updates:
            return
        if not report.dry_run:
            await self._passages.set_locators(updates)
        # Counted after the write, so a document that failed is not reported
        # as one that was corrected.
        report.documents_corrected += 1
        report.pages_corrected += corrected
        report.ends_added += ends
        report.printed_added += printed
        report.furthest = max(report.furthest, furthest)


def _pages_of_same_file(
    source: str, content_hash: bytes
) -> tuple[list[str], dict[int, str]] | None:
    """Each page's text and the printed numbers, if *source* is the very PDF used.

    A file replaced since would give the pages of a different edition, with
    nothing in the result to show it.
    """
    path = Path(source)
    if path.suffix.lower() != ".pdf" or not path.is_file():
        return None
    if hashlib.sha256(path.read_bytes()).digest() != content_hash:
        return None
    try:
        import pymupdf
    except ImportError:
        return None
    with pymupdf.open(str(path)) as pdf:
        texts = [page.get_text("text") for page in pdf]
    if not any(text.strip() for text in texts):
        return None
    return texts, printed_pages_of(path)
