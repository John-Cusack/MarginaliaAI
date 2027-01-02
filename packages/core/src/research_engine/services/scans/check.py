"""Find what has to be scanned again, while the book is still on the desk.

Reads a folder of page pictures and says which pages are missing, which lost
text, and which copy of a page to use. The scan folder is only ever read: what
the check learns goes into the book's own folder (`manifest_dir`), where the
later steps find it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Protocol

from pydantic import ValidationError

from research_engine.domain.errors import ConfigurationError
from research_engine.domain.scans import (
    BookManifest,
    ScanFinding,
    ScannedPicture,
    ScanReport,
    Severity,
)
from research_engine.services.scans import pictures, sequence
from research_engine.services.scans.pictures import PageReading, Signals
from research_engine.services.scans.sequence import Label, Placed, parse_label

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from research_engine.adapters.ocr.tesseract import Word

PICTURES = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
#: Change when `pictures` measures something differently: old results are redone.
_MEASURES = 1

# The limits below were set on two books of about 210 pages each (see the design).
#: Lines running off one side that mean the page was cut.
_LINES_CUT = 3
#: Letters running off one side, and the tilt that with them means the same.
_LETTERS_CUT, _TILT_WITH_LETTERS = 3, 5.0
#: Tilt worth a look by itself.
_TILT = 5.5
#: Ink a page has when there is text on it, and the words that should be read.
_INK, _FEW_WORDS = 0.02, 10
#: Sharpness against the book's median, on pages with this many words.
_BLUR, _ENOUGH_WORDS = 0.25, 60
#: Share of the text area under a finger.
_COVERED = 0.01
#: A picture this much wider than tall is two pages; one a little less wide is,
#: when it has this many times the words of the book's ordinary pages.
_SPREAD, _MAYBE_SPREAD, _SPREAD_WORDS = 1.33, 1.25, 1.5
#: Shared three-word runs that make two pictures the same page.
_SAME_SHARE, _SAME_MIN = 0.4, 20


class WordReader(Protocol):
    name: str

    def settings(self) -> str: ...

    async def words(self, png: bytes) -> list[Word]: ...


@dataclass
class _Picture:
    index: int
    name: str
    sha256: str
    signals: Signals
    reading: PageReading
    #: kind -> what is wrong, for the faults that lose text.
    faults: dict[str, str] = field(default_factory=dict)
    placed: Placed | None = None
    #: The earlier picture that shows the same words.
    same_as: int | None = None
    spread: bool = False
    #: An operator's ruling, from the manifest.
    ruling: ScannedPicture | None = None
    replaced_by: str | None = None
    dropped: str | None = None

    @property
    def label(self) -> Label | None:
        return self.placed.label if self.placed else None

    @property
    def number(self) -> str:
        """"91" from "image00091.jpg": how the scanner app shows it."""
        digits = re.findall(r"\d+", Path(self.name).stem)
        return digits[-1].lstrip("0") or "0" if digits else self.name


def manifest_dir(data_dir: Path, folder: Path) -> Path:
    """Where what is known about *folder* is kept.

    The folder's name, and enough of its path to keep two `scans` apart.
    """
    name = re.sub(r"[^\w.-]+", "-", folder.name).strip("-.") or "book"
    where = hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:8]
    return data_dir / "scans" / f"{name}-{where}"


def list_pictures(folder: Path) -> list[Path]:
    return sorted(
        p for p in folder.iterdir() if p.suffix.lower() in PICTURES and p.is_file()
    )


def _load_manifest(path: Path) -> BookManifest | None:
    if not path.exists():
        return None
    try:
        return BookManifest.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        # It may hold an operator's corrections: never start over on top of it.
        raise ConfigurationError(
            f"{path} cannot be read as a book manifest. Correct it, or move it away "
            f"to start again. ({exc.error_count()} problem(s); first: {exc.errors()[0]['msg']})"
        ) from exc


def _write(path: Path, text: str) -> None:
    """Whole or not at all: an interrupted run must not lose corrections."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)


async def _examine(
    files: list[Path],
    reader: WordReader,
    cache_file: Path,
    workers: int,
    progress: Callable[[int, int], None] | None,
) -> list[_Picture]:
    """Measure and read every picture, or take it from the last run."""
    # The names as well: results kept by another version may hold other fields.
    kept = ",".join(f.name for kind in (Signals, PageReading) for f in fields(kind))
    key = f"{_MEASURES}|{kept}|{reader.name}|{reader.settings()}"
    try:
        stored = json.loads(cache_file.read_text(encoding="utf-8"))
        cache = stored["pictures"] if stored["key"] == key else {}
    except (OSError, ValueError, KeyError, TypeError):
        cache = {}
    limit = asyncio.Semaphore(workers)
    done = 0

    async def one(index: int, path: Path) -> _Picture:
        nonlocal done
        async with limit:
            data = await asyncio.to_thread(path.read_bytes)
            sha = hashlib.sha256(data).hexdigest()
            if sha not in cache:
                image = await asyncio.to_thread(pictures.load, path)
                png, grey = await asyncio.to_thread(pictures.for_reader, image)
                words = await reader.words(png)
                signals = await asyncio.to_thread(pictures.measure, image, grey, words)
                reading = pictures.digest(words, grey.shape[1])
                cache[sha] = {"signals": asdict(signals), "reading": asdict(reading)}
            done += 1
            if progress:
                progress(done, len(files))
        entry = cache[sha]
        signals, reading = Signals(**entry["signals"]), PageReading(**entry["reading"])
        # JSON has no tuples.
        signals.ink_at_edge = tuple(signals.ink_at_edge)  # type: ignore[assignment]
        reading.lines_cut = tuple(reading.lines_cut)  # type: ignore[assignment]
        return _Picture(index, path.name, sha, signals, reading)

    try:
        found = await asyncio.gather(*(one(i, path) for i, path in enumerate(files)))
    finally:
        # What was read is kept, also when a later picture fails.
        if cache:
            _write(cache_file, json.dumps({"key": key, "pictures": cache}))
    return list(found)


def _mark_spreads(found: list[_Picture]) -> None:
    def ratio(p: _Picture) -> float:
        return p.signals.width / max(1, p.signals.height)

    words = [p.reading.words for p in found if ratio(p) < _MAYBE_SPREAD]
    usual = median([n for n in words if n >= _FEW_WORDS] or [0])
    for p in found:
        p.spread = ratio(p) >= _SPREAD or (
            ratio(p) >= _MAYBE_SPREAD and 0 < usual * _SPREAD_WORDS <= p.reading.words
        )


def _faults(picture: _Picture) -> dict[str, str]:
    signals, reading = picture.signals, picture.reading
    tilt = abs(signals.tilt or 0.0)
    tilted = f" (book tilted {tilt:.0f}°)" if tilt >= _TILT_WITH_LETTERS else ""
    if max(reading.lines_cut) >= _LINES_CUT or (
        max(signals.ink_at_edge) >= _LETTERS_CUT and tilt >= _TILT_WITH_LETTERS
    ):
        return {"cut": f"text runs off the side of the picture{tilted}"}
    if signals.ink >= _INK and reading.words < _FEW_WORDS:
        return {"unreadable": f"there is print, but none of it could be read{tilted}"}
    return {}


def _mark_same(singles: list[_Picture]) -> None:
    """Link each picture to the first one that shows the same words."""
    runs = [
        {tuple(p.reading.text[i : i + 3]) for i in range(len(p.reading.text) - 2)}
        for p in singles
    ]
    where: dict[tuple[str, ...], list[int]] = {}
    for n, (picture, mine) in enumerate(zip(singles, runs, strict=True)):
        if picture.ruling:
            # It has a number of its own, whatever it looks like.
            continue
        shared: dict[int, int] = {}
        for run in mine:
            for m in where.get(run, ()):
                shared[m] = shared.get(m, 0) + 1
        for m, count in sorted(shared.items()):
            if count >= _SAME_MIN and count >= _SAME_SHARE * min(len(mine), len(runs[m])):
                picture.same_as = singles[m].index
                break
        else:
            for run in mine:
                where.setdefault(run, []).append(n)


def _number_pages(book: list[_Picture]) -> tuple[list[Label], list[tuple[str, int]]]:
    """Give the pictures their page numbers; return the pages no picture shows."""
    by_index = {p.index: p for p in book}
    _mark_same(book)
    first = [p for p in book if p.same_as is None]
    offers = []
    for picture in first:
        labels = {parse_label(token) for token in picture.reading.numbers}
        offers.append([label for label in labels if label is not None])
    doubtful = {n for n, p in enumerate(first) if p.reading.words < _FEW_WORDS}
    fit = sequence.fit(offers, doubtful)

    # An operator's word goes over everything.
    for n, picture in enumerate(first):
        ruling = picture.ruling
        if ruling and ruling.label and (label := parse_label(ruling.label)):
            fit.placed[n] = Placed(label, "read")

    def spoilt() -> set[Label]:
        return {
            label
            for n, picture in enumerate(first)
            if picture.faults and (here := fit.placed[n])
            for label in here.label.spread
        }

    lost, _ = sequence.missing(fit)
    sequence.fill(fit, offers, [*lost, *spoilt()])
    lost, unclear = sequence.missing(fit)
    for picture, here in zip(first, fit.placed, strict=True):
        picture.placed = here
    for picture in book:
        if picture.same_as is not None:
            picture.placed = by_index[picture.same_as].placed
    return lost, [(f"{gap.after} and {gap.before}", count) for gap, count in unclear]


def _spread_faults(book: list[_Picture]) -> None:
    """A page cut at the seam spoils the one beside it: they are scanned together."""
    at = {p.index: p for p in book}
    for picture in [p for p in book if "cut" in p.faults and p.label]:
        label = picture.label
        assert label is not None
        left, right = label.spread
        k, other = (1, right) if label == left else (-1, left)
        beside = at.get(picture.index + k)
        if beside and beside.label == other:
            beside.faults = {"cut": picture.faults["cut"]}


def _choose_copies(book: list[_Picture], say: Callable[..., None]) -> None:
    """Where a page was scanned more than once, pick the copy to use."""
    copies: dict[Label, list[_Picture]] = {}
    for picture in book:
        if picture.label and not picture.dropped:
            copies.setdefault(picture.label, []).append(picture)
    replaced: list[tuple[_Picture, _Picture]] = []
    repeated: list[tuple[_Picture, _Picture]] = []
    for shots in copies.values():
        if len(shots) < 2:
            continue
        ruled = [p for p in shots if p.ruling]
        good = ruled or [p for p in shots if not p.faults]
        # The first good one. With none good, the last: it was taken to do better.
        use = good[0] if good else shots[-1]
        for other in shots:
            if other is use:
                continue
            if other.faults:
                other.replaced_by = use.name
                replaced.append((other, use))
            else:
                other.dropped = f"duplicate of {use.name}"
                repeated.append((other, use))
    for kind, pairs, text in (
        ("replaced", replaced, "spoilt the first time; using the rescan"),
        ("duplicate", repeated, "scanned more than once; using one copy"),
    ):
        if pairs:
            say("ignored", kind, [old for old, _ in pairs], text, also=[new for _, new in pairs])


def _groups(items: Iterable[_Picture]) -> list[list[_Picture]]:
    """Runs of neighbouring pictures, so that a spread is one line in the report."""
    groups: list[list[_Picture]] = []
    for picture in sorted(items, key=lambda p: p.index):
        if groups and groups[-1][-1].index + 1 == picture.index:
            groups[-1].append(picture)
        else:
            groups.append([picture])
    return groups


def _numbers(items: Iterable[_Picture]) -> str:
    parts = []
    for group in _groups(items):
        first, last = group[0].number, group[-1].number
        parts.append(first if len(group) == 1 else f"{first}–{last}")
    return ", ".join(parts)


def assess(found: list[_Picture]) -> tuple[list[ScanFinding], list[_Picture]]:
    """Everything after the measuring: no files, no programs, only judgement."""
    findings: list[ScanFinding] = []

    def say(
        severity: Severity,
        kind: str,
        about: list[_Picture],
        text: str,
        *,
        also: list[_Picture] | None = None,
    ) -> None:
        labels = [p.label for p in about if p.label]
        shown = _numbers(about) + (f" → {_numbers(also)}" if also else "")
        many = len(about) > 1 or bool(also)
        findings.append(
            ScanFinding(
                severity=severity,
                kind=kind,
                pages=", ".join(sequence.ranges(labels)) or None,
                pictures=[p.name for p in about],
                message=f"{text}; picture{'s' if many else ''} {shown}",
            )
        )

    _mark_spreads(found)
    for picture in found:
        ruling = picture.ruling
        if ruling and ruling.dropped:
            picture.dropped = ruling.dropped
        if not picture.spread:
            picture.faults = _faults(picture)
    spreads = [p for p in found if p.spread and not p.dropped]
    book = [p for p in found if not p.spread and not p.dropped]

    lost, unclear = _number_pages(book)
    if lost:
        for pages in sequence.ranges(lost):
            one = "–" not in pages
            findings.append(
                ScanFinding(
                    severity="rescan",
                    kind="missing",
                    pages=pages,
                    message=f"{'this page is' if one else 'these pages are'} in no picture",
                )
            )
    for between, count in unclear:
        findings.append(
            ScanFinding(
                severity="rescan",
                kind="missing",
                message=f"{count} page{'s' if count > 1 else ''} missing somewhere between {between}",
            )
        )
    _spread_faults(book)
    _choose_copies(book, say)

    used = [p for p in book if not p.dropped and not p.replaced_by]
    numbered = [p for p in book if p.label]
    first_numbered = min((p.index for p in numbered), default=0)
    last_main = max((p.index for p in numbered), default=0)
    extra = [
        p
        for p in used
        if not p.label
        and first_numbered < p.index < last_main
        and (p.faults or p.reading.words < _FEW_WORDS)
    ]
    unnumbered = [
        p
        for p in used
        if not p.label
        and not p.faults
        and p.index > first_numbered
        and p.reading.words >= _FEW_WORDS
    ]
    if extra and not unclear:
        # Nothing is missing around them, so the page was shot again.
        for p in extra:
            p.dropped = "extra shot; the pages around it are complete"
        say("ignored", "extra", extra, "extra shots; no page is missing there")
        extra = []
    for kind in ("cut", "unreadable"):
        # Before the first page there is the cover, which need not be readable.
        bad = [
            p
            for p in used
            if kind in p.faults
            and not p.dropped
            and (kind == "cut" or p.label or p.index > first_numbered)
        ]
        for group in _groups(p for p in bad if p.label):
            say("rescan", kind, group, group[0].faults[kind])
        # Missing pages are listed by number above. What has none is most often
        # a stray shot, and nobody can be told which page to scan again.
        for group in _groups(p for p in bad if not p.label):
            say("look", kind, group, f"{group[0].faults[kind]}; its page number is unknown")

    if unnumbered:
        say("look", "unnumbered", unnumbered, "no page number could be worked out")
    fine = [p for p in used if not p.faults and not p.dropped]
    sharp = [p.signals.sharpness for p in fine if p.reading.words >= _ENOUGH_WORDS]
    usual = median(sharp) if sharp else 0.0
    checks: tuple[tuple[str, Callable[[_Picture], bool], str], ...] = (
        (
            "tilted",
            lambda p: abs(p.signals.tilt or 0) >= _TILT,
            "the book was tilted, but no text seems to be cut",
        ),
        (
            "blurred",
            lambda p: p.reading.words >= _ENOUGH_WORDS and p.signals.sharpness < _BLUR * usual,
            "much less sharp than the rest of the book",
        ),
        ("covered", lambda p: p.signals.covered >= _COVERED, "a finger may be covering words"),
    )
    for kind, wrong, text in checks:
        for group in _groups(p for p in fine if wrong(p)):
            say("look", kind, group, text)
    blank = [p for p in fine if p.label and not p.reading.words]
    if blank:
        # A hopelessly blurred page looks just like an empty one from here.
        say("ignored", "blank", blank, "no text was found; fine if these are blank in the book")
    if spreads:
        mostly = len(spreads) > len(book)
        for p in spreads:
            p.dropped = "shows two pages at once"
        say(
            "look" if mostly else "ignored",
            "two_pages",
            spreads,
            "two pages in one picture; only one-page pictures are checked"
            + (". In the CZUR app, choose Curved Books and scan again" if mostly else ""),
        )
    return findings, used


async def check_folder(
    folder: Path,
    data_dir: Path,
    reader: WordReader,
    *,
    workers: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> ScanReport:
    """Check *folder* and write its manifest. The folder itself is only read."""
    files = list_pictures(folder)
    if not files:
        raise ConfigurationError(f"There are no pictures in {folder}.")
    home = manifest_dir(data_dir, folder)
    path = home / "book.json"
    before = _load_manifest(path)
    workers = workers or max(1, min(12, (os.cpu_count() or 2) - 2))
    found = await _examine(files, reader, home / "readings.json", workers, progress)

    rulings = {
        page.sha256: page for page in (before.pages if before else []) if page.label_from == "operator"
    }
    for picture in found:
        picture.ruling = rulings.get(picture.sha256)
    findings, used = assess(found)

    entries = []
    for picture in found:
        if picture.ruling:
            entries.append(picture.ruling.model_copy(update={"image": picture.name}))
            continue
        entries.append(
            ScannedPicture(
                image=picture.name,
                sha256=picture.sha256,
                label=str(picture.label) if picture.label else None,
                label_from=picture.placed.how if picture.placed else None,
                replaced_by=picture.replaced_by,
                dropped=picture.dropped,
            )
        )
    manifest = BookManifest(
        title=before.title if before else None,
        author=before.author if before else None,
        source_dir=str(folder),
        pages=entries,
    )
    _write(path, manifest.model_dump_json(indent=2, exclude_none=True) + "\n")
    shown = [p for p in used if p.label]
    order = {"rescan": 0, "look": 1, "ignored": 2}
    return ScanReport(
        source_dir=str(folder),
        manifest=str(path),
        pictures=len(files),
        pages=sequence.ranges(p.label for p in shown if p.label),
        labels_read=sum(1 for p in shown if p.placed and p.placed.how == "read"),
        labels_inferred=sum(1 for p in shown if p.placed and p.placed.how == "inferred"),
        findings=sorted(findings, key=lambda f: order[f.severity]),
    )
