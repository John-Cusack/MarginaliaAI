"""The page numbers a PDF's own pages show.

``page`` in a document's page table counts the pages of the file. This finds
what is printed on them, so a quotation can be cited to the page a reader with
the book would turn to.

One number at the edge of a page proves little: it can be a chapter, a footnote
or a year. What is believed is a count that goes on from page to page, and only
where most of the file follows one. Otherwise nothing is returned, because a
wrong page number is worse than none.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Any

import structlog

from research_engine.services.scans.sequence import Label, counts, fit, parse_label

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

logger = structlog.get_logger()

#: Numerals, and the printed number less the page's place in the file.
_Count = tuple[str, int]

#: Lines at the top and at the bottom of a page where its number may stand.
_EDGE_LINES = 2
#: Pages that must show their number before a count is believed.
_ENOUGH = 3
#: A second count with the same numerals (a journal issue bound into a volume, a
#: new numbering after the front matter) has to be at least this much of the
#: longest one. Numbered lists and tables of years make short ones.
_SHARE_OF_LONGEST = 0.1
#: A shorter one is still the book's own when it is only this far from the
#: longest: a page is missing from the file, or is in it twice.
_SLIPPED = 4
#: Two counts on the same pages are both real from this share of the longer.
_BESIDE = 0.5
#: Of the pages that show a number at all, how many must follow the counts kept.
_AGREEING = 0.6
#: Of all pages, how many must show a number that fits.
_COVERED = 0.25
#: "193–207", which articles print on their first page and archives on the cover.
_RANGE = re.compile(r"(?<![\d.–-])([1-9]\d{0,3})\s?[–-]\s?\d{1,4}(?![\d–-])")
_AROUND = "\"'“”‘’|[](){}_=~*—–-·•"


def printed_pages(
    offers: Sequence[Collection[Label]], openings: Collection[int] = ()
) -> dict[int, str]:
    """Page of the file (from 1) to its printed number, for the pages known.

    *offers* holds, for each page, every number that could be the printed one.
    *openings* are the numbers the file itself says an article starts on.
    """
    offers = _without_added_count(offers)
    runs = [run for run in counts(offers) if len(run) >= 2]
    support: Counter[_Count] = Counter()
    for run in runs:
        support[_count(*run[0])] += len(run)
    longest: dict[str, _Count] = {}
    for key, _ in support.most_common():
        longest.setdefault(key[0], key)
    kept = {
        key
        for key, pages in support.items()
        if pages >= _ENOUGH
        and (
            pages >= _SHARE_OF_LONGEST * support[longest[key[0]]]
            or abs(key[1] - longest[key[0]][1]) <= _SLIPPED
        )
    }
    believed = [
        [label for label in labels if (label.style, label.value - at) in kept]
        for at, labels in enumerate(offers)
    ]
    agreeing = sum(bool(labels) for labels in believed)
    offering = sum(bool(labels) for labels in offers)
    if not agreeing or agreeing < max(_AGREEING * offering, _COVERED * len(offers)):
        return {}
    placed = fit(believed).placed
    first = next(at for at, page in enumerate(placed) if page and page.how == "read")
    opening = placed[first]
    assert opening is not None
    if opening.label.value > first + 1:
        # An article from p. 193 on. Its first page often shows no number, and
        # neither does a cover sheet before it. Only the stated range ("pp.
        # 193–207") tells them apart.
        stated = openings if opening.label.style == "arabic" else ()
        starts = [first - (opening.label.value - n) for n in stated]
        start = max((at for at in starts if 0 <= at <= first), default=first)
        placed[:start] = [None] * start
    for run in runs:
        # Pages that keep another count are not numbered by this one.
        if _count(*run[0]) not in kept and len(run) >= _ENOUGH:
            for at in range(run[0][0], run[-1][0] + 1):
                placed[at] = None
    return {
        at + 1: str(page.label)
        for at, page in enumerate(placed)
        if page is not None and not (page.how == "inferred" and _denied(page.label, offers[at]))
    }


def _denied(label: Label, offered: Collection[Label]) -> bool:
    """Whether a page shows a number so close to *label* that one of them is wrong.

    Not asked of roman numerals: a contents page is full of them.
    """
    return (
        label.style == "arabic"
        and label not in offered
        and any(
            other.style == "arabic" and abs(other.value - label.value) <= _SLIPPED
            for other in offered
        )
    )


def _count(at: int, label: Label) -> _Count:
    return label.style, label.value - at


def _without_added_count(offers: Sequence[Collection[Label]]) -> Sequence[Collection[Label]]:
    """*offers* without the page numbers an archive stamped beside the printed ones.

    A reprint of pp. 174–178 of a journal can say "1" to "5" at its foot. The
    higher count is the publication's: a file is always numbered from 1.
    """
    offering: dict[_Count, set[int]] = {}
    for at, labels in enumerate(offers):
        for label in labels:
            offering.setdefault(_count(at, label), set()).add(at)
    arabic = {
        key: pages
        for key, pages in offering.items()
        if key[0] == "arabic" and len(pages) >= _ENOUGH
    }
    added = {
        low
        for low, pages in arabic.items()
        for high, others in arabic.items()
        if low[1] <= 1 < high[1] and len(pages & others) >= _BESIDE * len(pages)
    }
    return [
        [label for label in labels if _count(at, label) not in added]
        for at, labels in enumerate(offers)
    ]


def printed_pages_of(path: Path) -> dict[int, str]:
    """The printed numbers of the PDF at *path*; empty when it does not tell."""
    try:
        import pymupdf
    except ImportError:
        return {}
    try:
        with pymupdf.open(str(path)) as pdf:
            front = " ".join(pdf[at].get_text() for at in range(min(2, len(pdf))))
            openings = {int(n) for n in _RANGE.findall(front)}
            return printed_pages([_offered(page) for page in pdf], openings)
    except Exception as exc:  # noqa: BLE001 - numbers are an extra; the text matters
        logger.warning("printed_pages_unreadable", path=str(path), error=str(exc))
        return {}


def _offered(page: Any) -> set[Label]:
    """Numbers standing at the end of a piece of text in the page's edge lines."""
    pieces: dict[tuple[int, int], list[tuple[float, float, float, str]]] = {}
    for x0, y0, _, y1, word, block, line, _ in page.get_text("words"):
        pieces.setdefault((block, line), []).append((x0, y0, y1, word))
    # A page number and the running title beside it are often separate pieces
    # of text, which makes one printed line look like two.
    lines: list[tuple[float, list[list[str]]]] = []
    for top, bottom, tokens in sorted(
        (
            min(y0 for _, y0, _, _ in words),
            max(y1 for _, _, y1, _ in words),
            [word for *_, word in sorted(words)],
        )
        for words in pieces.values()
    ):
        if lines and (top + bottom) / 2 < lines[-1][0]:
            lines[-1][1].append(tokens)
        else:
            lines.append((bottom, [tokens]))
    offered = set()
    for _, beside in [*lines[:_EDGE_LINES], *lines[-_EDGE_LINES:]]:
        for tokens in beside:
            for token in (tokens[0], tokens[-1]):
                if (label := parse_label(token.strip().strip(_AROUND).lower())) is not None:
                    offered.add(label)
    return offered
