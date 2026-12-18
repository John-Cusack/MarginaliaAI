"""Find a word's entry in the reference works stored here.

Search finds what a lexicon says; it is poor at finding the entry itself.
Keyword search compares letters, and the books do not print a headword the way
anyone types it: LSJ marks vowel length (φῐλία), stars entries its supplement
changed (✪ ἀντίτῠπος) and notes quantity beside them (φίλημα [ῐ]); Lexham
appends the genitive (κόσμος -ου); TDNT daggers († φίλος); NIDNTTE heads one
article with a whole family. So this compares words rather than strings, with
accents, breathings, length marks and Hebrew points removed from both sides.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from uuid import UUID

    from research_engine.domain.nodes import DocumentNode, TitledNode

#: Runs of letters. Digits are left out because lexicons set them against a
#: headword to number its homographs (אהב1) or to key it to Strong's.
_WORD = re.compile(r"[^\W\d_]+")
#: Printed inside compounds (ἀδεισιδαι-μονία), and never typed in a query.
_HYPHENS = re.compile("[-\u00ad\u2010\u2011]")
#: Headings read per lookup. A word this common in headings has its entries
#: among the first of them; what is cut is ordinary titles that mention it.
_MAX_CANDIDATES = 2_000


def fold(text: str) -> str:
    """*text* without the marks that vary between a printed and a typed word."""
    bare = "".join(
        ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn"
    )
    return bare.lower().replace("ς", "σ")


def words(text: str) -> tuple[str, ...]:
    """The folded words of *text*, in order."""
    return tuple(_WORD.findall(fold(text)))


def match_heading(
    sought: tuple[str, ...], heading: str
) -> Literal["headword", "listed"] | None:
    """How *heading* answers a search for *sought*, if it does.

    ``headword`` when the heading opens with it, ``listed`` when it comes later:
    one of the family an article covers, or a word in an ordinary title.
    """
    if not sought:
        return None
    found: Literal["listed"] | None = None
    for printed in {heading, _HYPHENS.sub("", heading)}:
        have = words(printed)
        if have[: len(sought)] == sought:
            return "headword"
        if any(have[i : i + len(sought)] == sought for i in range(1, len(have))):
            found = "listed"
    return found


@dataclass(frozen=True)
class Entry:
    """One stored entry for the word."""

    node: DocumentNode
    work: str | None
    source: str
    match: Literal["headword", "listed"]


@dataclass(frozen=True)
class EntryResult:
    """What the library holds for the word. *entries* may be cut to a limit."""

    entries: list[Entry] = field(default_factory=list)
    total: int = 0
    #: More headings had the letters than were read, so *total* is a minimum.
    capped: bool = False
    #: Titles the ``work`` filter matched; None when no filter was given.
    works: list[str] | None = None


class EntryLookup:
    """Looks words up in the headings of stored works."""

    def __init__(self, nodes: Any, documents: Any) -> None:
        self._nodes = nodes
        self._documents = documents

    async def find(self, headword: str, *, work: str | None = None, limit: int = 12) -> EntryResult:
        """Every entry for *headword*, best first, optionally in one *work*.

        Raises:
            ValueError: *headword* has no letters to look up.
        """
        sought = words(headword)
        if not sought:
            raise ValueError(f"{headword!r} has no letters to look up")

        titles: list[str] | None = None
        if work is not None:
            titles = await self._documents.find_work_titles(work)
            if not titles:
                return EntryResult(works=[])

        candidates = await self._nodes.find_by_heading_letters(
            "".join(sought), work=work, limit=_MAX_CANDIDATES
        )
        entries = _outermost(_latest(_matched(sought, candidates)))
        entries.sort(key=lambda e: (e.match != "headword", len(e.node.title or "")))
        return EntryResult(
            entries=entries[:limit],
            total=len(entries),
            capped=len(candidates) >= _MAX_CANDIDATES,
            works=titles,
        )


def _matched(sought: tuple[str, ...], candidates: list[TitledNode]) -> list[tuple[Entry, Any]]:
    out = []
    for c in candidates:
        match = match_heading(sought, c.node.title or "")
        if match is not None:
            out.append((Entry(c.node, c.work, c.source, match), c.ingested_at))
    return out


def _latest(found: list[tuple[Entry, Any]]) -> list[Entry]:
    """One copy of each article, from the latest document that holds it.

    A book ingested over several runs is several documents, and the later ones
    can repeat the outline of the earlier.
    """
    kept: dict[Any, tuple[Entry, Any]] = {}
    for entry, ingested_at in found:
        article = entry.node.metadata.get("article_id")
        key = (entry.source, article) if article else entry.node.id
        if key not in kept or ingested_at > kept[key][1]:
            kept[key] = (entry, ingested_at)
    return [entry for entry, _ in kept.values()]


def _outermost(entries: list[Entry]) -> list[Entry]:
    """Drop the parts of an entry that is already there.

    "C. φίλος in the New Testament" is inside "† φίλος", whose text includes
    it. A part stays when it matches better than what it sits in: the entry for
    a word, inside a chapter that only mentions it.
    """
    by_document: dict[UUID, dict[str, Entry]] = {}
    for entry in entries:
        by_document.setdefault(entry.node.document_id, {})[entry.node.path] = entry

    def is_part(entry: Entry) -> bool:
        around = by_document[entry.node.document_id]
        path = entry.node.path
        while "." in path:
            path = path.rsplit(".", 1)[0]
            outer = around.get(path)
            if outer is not None and (outer.match == "headword" or entry.match == "listed"):
                return True
        return False

    return [entry for entry in entries if not is_part(entry)]
