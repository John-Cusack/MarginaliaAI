"""Find page breaks a stored page table is missing, by asking the PDF.

Docling joins a paragraph that runs over a page break into one item. Until
2026-12-27 only the item's first page was recorded, so everything after the
break, up to the next item, was filed under the page before; where a paragraph
ran across a whole page, that page was missing from the table altogether. In
*The World and the Prophets* that was 27 pages of 174.

`docling_converter` now records every page an item touches. This is for books
converted before it did. Converting them again would re-chunk and re-embed each
one to move a number, so the text is left alone and compared with the PDF it came
from: eight words in a row that occur once in the stored text and on one page of
the PDF say which page that spot is on.
"""

from __future__ import annotations

import re
from itertools import groupby
from typing import TYPE_CHECKING

from research_engine.services.text.pages import PageTable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_WORD = re.compile(r"[^\W_]+")
#: Words in a row that identify a place. Shorter runs repeat too often.
_RUN = 8
#: Places in a row that must agree before a page break is believed. One or two
#: can be a caption or a table that the reader placed elsewhere.
_AGREEING = 4
#: How far past its recorded page a joined paragraph is allowed to reach.
_REACH = 3


def _words(text: str) -> tuple[list[str], list[int]]:
    found = [(m.group().casefold(), m.start()) for m in _WORD.finditer(text)]
    return [word for word, _ in found], [start for _, start in found]


def _once(words: Sequence[str]) -> dict[tuple[str, ...], int | None]:
    """Each run of words to where it starts, or None when it occurs again."""
    seen: dict[tuple[str, ...], int | None] = {}
    for at in range(len(words) - _RUN + 1):
        run = tuple(words[at : at + _RUN])
        seen[run] = None if run in seen else at
    return seen


def realign(
    text: str, pages: Sequence[dict], page_texts: Sequence[str]
) -> list[dict]:
    """*pages* with the page breaks it is missing; *page_texts* is page 1 onward.

    Breaks are only added, inside the stretch the table gives to one page. What
    it already records came from the parser's own layout and is kept.
    """
    if PageTable.from_metadata({"pages": list(pages)}) is None:
        return list(pages)
    words, starts = _words(text)
    printed = [_words(page)[0] for page in page_texts]

    #: Run of words to (page index, position on that page); None when it is on
    #: more than one page or repeats on one.
    where: dict[tuple[str, ...], tuple[int, int] | None] = {}
    for index, page_words in enumerate(printed):
        for run, at in _once(page_words).items():
            where[run] = None if at is None or run in where else (index, at)

    evidence: list[tuple[int, int, int]] = []  # word index, page number, place on page
    for run, at in _once(words).items():
        if at is not None and (found := where.get(run)) is not None:
            evidence.append((at, found[0] + 1, found[1]))
    evidence.sort()

    ordered = sorted(pages, key=lambda boundary: boundary["char_start"])
    result: list[dict] = []
    cursor = 0
    for number, boundary in enumerate(ordered):
        recorded, begin = boundary["page"], boundary["char_start"]
        end = (
            ordered[number + 1]["char_start"] if number + 1 < len(ordered) else len(text)
        )
        _append(result, begin, recorded)
        while cursor < len(evidence) and starts[evidence[cursor][0]] < begin:
            cursor += 1
        inside = []
        while cursor < len(evidence) and starts[evidence[cursor][0]] < end:
            inside.append(evidence[cursor])
            cursor += 1
        inside = [e for e in inside if recorded <= e[1] <= recorded + _REACH]
        for page, group in groupby(inside, key=lambda e: e[1]):
            agreeing = list(group)
            if len(agreeing) < _AGREEING or page == result[-1]["page"]:
                continue
            at, _, place = agreeing[0]
            # A run is only unique from some word on; step back over the words
            # that still match, to the first one printed on the page.
            floor = result[-1]["char_start"]
            while (
                at > 0
                and place > 0
                and starts[at - 1] > floor
                and words[at - 1] == printed[page - 1][place - 1]
            ):
                at, place = at - 1, place - 1
            _append(result, starts[at], page)
    return with_labels(result, {b["page"]: b["label"] for b in ordered if b.get("label")})


def with_labels(pages: Sequence[dict], labels: Mapping[int, str]) -> list[dict]:
    """*pages* with the printed number of each page that has one in *labels*.

    What the table said before is dropped: *labels* is the whole truth.
    """
    table = []
    for boundary in pages:
        entry = {key: value for key, value in boundary.items() if key != "label"}
        if label := labels.get(boundary["page"]):
            entry["label"] = label
        table.append(entry)
    return table


def _append(table: list[dict], start: int, page: int) -> None:
    if table and table[-1]["page"] == page:
        return
    if table and table[-1]["char_start"] == start:
        table[-1] = {"char_start": start, "page": page}
        return
    table.append({"char_start": start, "page": page})
