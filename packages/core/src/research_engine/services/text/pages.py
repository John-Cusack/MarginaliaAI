"""Which page a stretch of a document's text is printed on.

A parser that sees pages records where each one starts, once per document, as
``metadata["pages"]``: ``[{"char_start": 0, "page": 1}, ...]``. That table is the
only record that knows about every page, so every page a reader is shown is read
from it, at the offset of the thing being cited.

It used to be read from the section instead. A section carries the page it
*starts* on, and each passage cut from it inherited that page, so a quotation on
page 190 of a book was cited to page 150, where its chapter began. On 2026-12-26
that was 47,510 of the 76,979 passages with a page.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from research_engine_sdk import PassageDraft


def _is_int(value: object) -> bool:
    # bool is an int subclass; True is not a page.
    return isinstance(value, int) and not isinstance(value, bool)


class PageTable:
    """A document's page boundaries, looked up by character offset."""

    def __init__(self, boundaries: Sequence[tuple[int, int]]) -> None:
        ordered = sorted(boundaries, key=lambda boundary: boundary[0])
        self._starts = [start for start, _ in ordered]
        self._pages = [page for _, page in ordered]

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, Any] | None) -> PageTable | None:
        """The table a parser left on the document, or None if it left none.

        ``pages`` is also a plain page count in some parsers' metadata. That is
        not a table, and neither is a list with an entry that cannot be read:
        dropping the entry would cite its text to the page before.
        """
        raw = (metadata or {}).get("pages")
        if not isinstance(raw, list) or not raw:
            return None
        boundaries = []
        for entry in raw:
            if not isinstance(entry, dict):
                return None
            start, page = entry.get("char_start"), entry.get("page")
            if not _is_int(start) or not _is_int(page):
                return None
            boundaries.append((start, page))
        return cls(boundaries)

    def page_at(self, offset: int) -> int | None:
        """The page *offset* falls on; None before the first recorded page."""
        index = bisect_right(self._starts, offset) - 1
        return self._pages[index] if index >= 0 else None

    def page_range(self, start: int, end: int) -> tuple[int, int] | None:
        """First and last page of ``[start, end)``; equal when it is one page."""
        first = self.page_at(start)
        if first is None:
            return None
        last = self.page_at(max(start, end - 1))
        # Text is stored in reading order, which can step back a page around a
        # figure or a note. "165-164" is not a range anyone can look up.
        return first, max(first, last if last is not None else first)

    def locate(
        self, locator: Mapping[str, Any] | None, start: int, end: int
    ) -> dict[str, Any]:
        """*locator* with ``page``, and ``page_end`` when the span turns a page.

        A locator is returned as it came when the table says nothing about the
        span, because an unknown page is no reason to forget a known one.
        """
        found = self.page_range(start, end)
        labelled = dict(locator or {})
        if found is None:
            return labelled
        first, last = found
        labelled.pop("page_end", None)
        labelled["page"] = first
        if last != first:
            labelled["page_end"] = last
        return labelled


def cite_own_pages(
    drafts: list[PassageDraft], metadata: Mapping[str, Any] | None
) -> list[PassageDraft]:
    """Give each passage the page it is on, whatever its chunker recorded."""
    table = PageTable.from_metadata(metadata)
    if table is None:
        return drafts
    return [
        draft
        if draft.char_start is None or draft.char_end is None
        else draft.model_copy(
            update={
                "locator": table.locate(draft.locator, draft.char_start, draft.char_end)
            }
        )
        for draft in drafts
    ]
