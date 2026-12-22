"""Re-read chosen pages of a scanned document and build its replacement.

The document's text stays as it is everywhere except the pages re-read; on
those, the base reading (the text the library already holds) is aligned with
every other reader, agreed text is kept untouched, and each dispute is settled
or left uncertain by the consensus rules (`consensus`). The result is a new
canonical text, a transcription assessment marking every dispute, and a
record of which pages were re-read by whom: the payload `replace_document`
takes, so citations move with the text.

The assessment is written ``complete=False``: only the re-read pages were
compared, and the rest of the book is still a single reader's OCR. Marks from
an earlier re-read of other pages are carried over to their new offsets;
marks on a page being re-read again are replaced by the new ones.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

from research_engine.adapters.ocr import PageRequest, ReaderFailed
from research_engine.services.ocr.align import Reading, align
from research_engine.services.ocr.consensus import PageConsensus, assemble, decide
from research_engine.services.ocr.normalize import NORMALIZATION_VERSION

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from research_engine.adapters.ocr import PageReader
    from research_engine.adapters.ocr.internet_archive import InternetArchive
    from research_engine.services.ocr.consensus import Rule
    from research_engine.services.ocr.pages import PageSpan

#: Bump when the readers' combination, the rules or the splice change.
PIPELINE_VERSION = "1"
ASSESSOR = "marginalia-ocr-consensus"
#: Name of the base reader: the text the library already holds.
BASE_READER = "library"
#: A reader whose tokens cover less of the library page than this is taken to
#: have read some other page (a wrong image, a misplaced other scan), and is
#: dropped from the page rather than flooding it with disputes.
MIN_AGREEMENT = 0.4
#: Pages shorter than this many tokens are too short to judge agreement on.
AGREEMENT_MIN_TOKENS = 30
#: When every image reader reads another page, the page images this far
#: either side of the mapped one are tried, nearest first.
IMAGE_SEARCH = 3
OTHER_PAGE = "it seems to read another page"


def agreement(base: Reading, other: Reading) -> float:
    """Share of the base reading's tokens that the other reading has, in order."""
    a = [t.text for t in base.tokens]
    if not a:
        return 1.0
    b = [t.text for t in other.tokens]
    blocks = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks) / len(a)


@dataclass
class PageOutcome:
    index: int
    label: str | None
    #: The page's raw span in the *old* document text.
    start: int
    end: int
    readings: dict[str, str] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    consensus: PageConsensus | None = None
    skipped: str | None = None
    #: The page image the image readers read.
    image: str | None = None
    #: How far that image is from the one the item's leaf data names, when
    #: the readers found the page on a neighbouring image instead.
    image_shift: int = 0
    seconds: float = 0.0


def pages_for_offsets(spans: Sequence[PageSpan], offsets: Sequence[tuple[int, int]]) -> list[int]:
    """Indexes of the located pages that intervals ``(start, end)`` touch."""
    wanted: set[int] = set()
    for start, end in offsets:
        for span in spans:
            if span.start is None or span.end is None:
                continue
            if span.start < max(end, start + 1) and start < span.end:
                wanted.add(span.page)
    return sorted(wanted)


class Rereader:
    def __init__(
        self,
        archive: InternetArchive,
        readers: Sequence[PageReader],
        rules: Sequence[Rule],
        *,
        min_readers: int = 3,
    ) -> None:
        self.archive = archive
        self.readers = list(readers)
        self.rules = list(rules)
        self.min_readers = min_readers

    async def _read_all(
        self,
        readers: Sequence[PageReader],
        request: PageRequest,
        base: Reading,
        outcome: PageOutcome,
    ) -> list[Reading]:
        """Each reader's reading of the page, failures noted in *outcome*."""
        others: list[Reading] = []
        for reader in readers:
            if reader.needs_image and request.image is None:
                outcome.failures[reader.name] = "no page image"
                continue
            try:
                text = await reader.read(request)
            except ReaderFailed as exc:
                outcome.failures[reader.name] = str(exc)
                continue
            outcome.readings[reader.name] = text.raw
            reading = Reading(reader.name, text.raw, char_boxes=text.char_boxes)
            share = agreement(base, reading)
            if len(base.tokens) >= AGREEMENT_MIN_TOKENS and share < MIN_AGREEMENT:
                outcome.failures[reader.name] = (
                    f"its text has only {share:.0%} of the library page's words: {OTHER_PAGE}"
                )
                continue
            others.append(reading)
        return others

    async def _search_image(
        self,
        identifier: str,
        page: int,
        request: PageRequest,
        base: Reading,
        probe: PageReader,
    ) -> tuple[int, Path] | None:
        """The nearby page image whose reading agrees with the library page, if any.

        An item's leaf data can be off by a leaf or two; the page's own words
        say which image it is.
        """
        try:
            mapped = await self.archive.image_index(identifier, page)
        except Exception:  # noqa: BLE001 - no leaf data, no search
            return None
        if mapped is None:
            return None
        for distance in range(1, IMAGE_SEARCH + 1):
            for shift in (-distance, distance):
                if mapped + shift < 0:
                    continue
                try:
                    image = await self.archive.image_at(identifier, mapped + shift)
                    text = await probe.read(replace(request, image=image))
                except Exception:  # noqa: BLE001, S112 - that image is not the page
                    continue
                if agreement(base, Reading(probe.name, text.raw)) >= MIN_AGREEMENT:
                    return shift, image
        return None

    async def prepare(self, document_text: str, identifier: str, spans: Sequence[PageSpan]) -> int:
        """Fetch the pages' images and let batch readers read them all in one run.

        Returns how many page readings were made. Anything that fails here is
        tried again, and reported, page by page in `read_page`.
        """
        batch_readers = [r for r in self.readers if hasattr(r, "prepare")]
        if not batch_readers:
            return 0
        requests = []
        for span in spans:
            if span.start is None:
                continue
            try:
                image = await self.archive.page_image(identifier, span.page)
            except Exception:  # noqa: BLE001, S112 - read_page reports it
                continue
            requests.append(
                PageRequest(
                    identifier=identifier,
                    index=span.page,
                    base_text="",
                    image=image,
                    position=span.start / max(1, len(document_text)),
                )
            )
        made = 0
        for reader in batch_readers:
            try:
                made += await reader.prepare(requests)
            except Exception:  # noqa: BLE001, S112 - read_page reads page by page
                continue
        return made

    async def read_page(
        self,
        document_text: str,
        identifier: str,
        span: PageSpan,
        label: str | None,
        *,
        focus: Sequence[tuple[int, int]] | None = None,
    ) -> PageOutcome:
        assert span.start is not None and span.end is not None
        outcome = PageOutcome(index=span.page, label=label, start=span.start, end=span.end)
        started = time.monotonic()
        base_raw = document_text[span.start : span.end]
        outcome.readings[BASE_READER] = base_raw
        image: Path | None = None
        if any(r.needs_image for r in self.readers):
            try:
                image = await self.archive.page_image(identifier, span.page)
                outcome.image = str(image)
            except Exception as exc:  # noqa: BLE001 - reported per page, the run goes on
                outcome.failures["page-image"] = str(exc)
        request = PageRequest(
            identifier=identifier,
            index=span.page,
            base_text=base_raw,
            image=image,
            position=span.start / max(1, len(document_text)),
            document=document_text,
            span=(span.start, span.end),
        )
        base = Reading(BASE_READER, base_raw)
        others = await self._read_all(self.readers, request, base, outcome)
        image_readers = [r for r in self.readers if r.needs_image]
        if (
            image is not None
            and image_readers
            and all(outcome.failures.get(r.name, "").endswith(OTHER_PAGE) for r in image_readers)
        ):
            found = await self._search_image(identifier, span.page, request, base, image_readers[0])
            if found is not None:
                shift, image = found
                outcome.image, outcome.image_shift = str(image), shift
                for r in image_readers:
                    outcome.failures.pop(r.name, None)
                request = replace(request, image=image)
                others += await self._read_all(image_readers, request, base, outcome)

        if not others:
            outcome.skipped = "no reader besides the library produced this page"
            outcome.seconds = time.monotonic() - started
            return outcome
        alignment = align(base, others)
        page_name = f"{identifier}:n{span.page}"
        local = None
        if focus is not None:
            local = [
                (max(0, a - span.start), min(span.end, b) - span.start)
                for a, b in focus
                if a < span.end and b > span.start
            ]
        decisions = await decide(
            alignment,
            self.rules,
            page=page_name,
            image=str(image) if image else None,
            focus=local,
        )
        consensus = assemble(alignment, decisions, page=page_name)
        if 1 + len(others) < self.min_readers and consensus.text:
            from research_engine.services.ocr.consensus import Mark

            consensus.marks.insert(
                0,
                Mark(
                    start=0,
                    end=len(consensus.text),
                    kind="uncertain",
                    candidates=[],
                    reason=(
                        f"only {1 + len(others)} readers produced this page "
                        f"({', '.join(consensus.readers)}); agreement among fewer than "
                        f"{self.min_readers} is not confirmation"
                    ),
                ),
            )
        outcome.consensus = consensus
        outcome.seconds = time.monotonic() - started
        return outcome


@dataclass
class Spliced:
    text: str
    #: Marks in new-text offsets, as `UncertainSpanDraft` dicts.
    marks: list[dict[str, Any]]
    #: One record per re-read page, in new-text offsets, for document metadata.
    pages: list[dict[str, Any]]


def _shift(position: int, edits: Sequence[tuple[int, int, int]]) -> int | None:
    """Where an old offset lands in the new text; None inside a replaced page.

    *edits* are ``(old_start, old_end, new_length)``, sorted and disjoint.
    """
    delta = 0
    for old_start, old_end, new_length in edits:
        if position < old_start:
            break
        if position < old_end:
            return None
        delta += new_length - (old_end - old_start)
    return position + delta


def splice(
    document_text: str,
    outcomes: Sequence[PageOutcome],
    *,
    previous_marks: Sequence[dict[str, Any]] = (),
    previous_pages: Sequence[dict[str, Any]] = (),
) -> Spliced:
    """Write each page's consensus into the document and gather the marks."""
    done = sorted((o for o in outcomes if o.consensus is not None), key=lambda o: o.start)
    edits = [(o.start, o.end, len(o.consensus.text)) for o in done]  # type: ignore[union-attr]

    def moved(start: int, end: int) -> tuple[int, int] | None:
        new_start = _shift(start, edits)
        if end <= start:
            return None if new_start is None else (new_start, new_start)
        last = _shift(end - 1, edits)
        if new_start is None or last is None:
            return None  # on a page re-read now: what it says now replaces it
        return new_start, last + 1

    marks: list[dict[str, Any]] = []
    for mark in previous_marks:
        span = moved(mark["char_start"], mark["char_end"])
        if span is not None:
            marks.append({**mark, "char_start": span[0], "char_end": span[1]})
    pages: list[dict[str, Any]] = []
    for record in previous_pages:
        span = moved(record["char_start"], record["char_end"])
        if span is not None:
            pages.append({**record, "char_start": span[0], "char_end": span[1]})

    pieces: list[str] = []
    cursor = 0
    length = 0
    for outcome in done:
        consensus = outcome.consensus
        assert consensus is not None
        before = document_text[cursor : outcome.start]
        pieces.append(before)
        length += len(before)
        page_start = length
        pieces.append(consensus.text)
        length += len(consensus.text)
        cursor = outcome.end
        for mark in consensus.marks:
            marks.append(
                {
                    "char_start": page_start + mark.start,
                    "char_end": page_start + mark.end,
                    "kind": mark.kind,
                    "candidates": mark.candidates,
                    "reason": f"{consensus.page}: {mark.reason}",
                }
            )
        kinds = [m.kind for m in consensus.marks]
        pages.append(
            {
                "page_index": outcome.index,
                "page_label": outcome.label,
                "char_start": page_start,
                "char_end": length,
                "readers": consensus.readers,
                "failed": outcome.failures,
                "disputes": len(consensus.decisions),
                "tie_break": kinds.count("tie_break"),
                "uncertain": kinds.count("uncertain"),
                "run_new": True,
            }
        )
    pieces.append(document_text[cursor:])
    marks.sort(key=lambda m: (m["char_start"], m["char_end"]))
    pages.sort(key=lambda p: p["char_start"])
    return Spliced(text="".join(pieces), marks=marks, pages=pages)


def reread_metadata(
    previous: dict[str, Any] | None,
    *,
    identifier: str,
    readers: dict[str, str],
    pages: list[dict[str, Any]],
) -> dict[str, Any]:
    """The ``ocr_reread`` entry for the document's metadata."""
    runs = list((previous or {}).get("runs", []))
    runs.append(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "pipeline": PIPELINE_VERSION,
            "normalization": NORMALIZATION_VERSION,
            "readers": readers,
            "pages": sorted({p["page_index"] for p in pages if p.get("run_new")}),
        }
    )
    return {
        "identifier": identifier,
        "runs": runs,
        "pages": [{k: v for k, v in p.items() if k != "run_new"} for p in pages],
    }


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance; the strings compared here are a dispute long."""
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def reader_errors(consensus: PageConsensus) -> dict[str, int]:
    """Character edits separating each reader from the consensus on one page.

    Outside disputes every reader equals the consensus, so a reader's distance
    is the sum over disputes of its candidate against the chosen one.
    """
    errors = {name: 0 for name in consensus.readers}
    for decision in consensus.decisions:
        chosen = decision.candidates[decision.chosen].key
        for candidate in decision.candidates:
            distance = edit_distance(candidate.key, chosen)
            for reader in candidate.readers:
                errors[reader] += distance
    return errors
