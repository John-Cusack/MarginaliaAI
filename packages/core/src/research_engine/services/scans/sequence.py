"""Which page each picture shows, decided from the numbers printed on the pages.

A page number read off one page is weak evidence: readers take a footnote mark
or a year for one, and miss a third of the real ones. The same count kept up
over many pages is strong evidence. So each picture offers the numbers that
*could* be its page number, and the run of pages that explains most of them
wins. Pages with no readable number take theirs from their neighbours.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Sequence

Style = Literal["roman", "arabic"]
How = Literal["read", "inferred"]

#: What believing in a new count costs, in matching pages. Two pages in a row
#: that agree are enough to start one (a rescanned spread is two pages); one is
#: not.
_SWITCH = 1.5
#: What a picture costs when it offers numbers and none of them fits.
_MISFIT = 0.25
#: Matching pages a count needs before it may number unread pages beyond its
#: last match. Shorter ones are rescans, which stop where they stop.
_ESTABLISHED = 6
#: Matching pages that settle how far the book goes, and how far past that a
#: shorter run may claim to be.
_LONG, _BEYOND = 3, 10

_ROMAN = re.compile(r"(?=[ivxlc])c?(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}


@dataclass(frozen=True)
class Label:
    """A printed page number."""

    style: Style
    value: int

    def __str__(self) -> str:
        return str(self.value) if self.style == "arabic" else _to_roman(self.value)

    @property
    def order(self) -> tuple[bool, int]:
        """Sort key: roman-numbered pages come before the others."""
        return self.style == "arabic", self.value

    def plus(self, n: int) -> Label:
        return Label(self.style, self.value + n)

    @property
    def spread(self) -> tuple[Label, Label]:
        """The two pages seen at once: even on the left, odd on the right."""
        left = self if self.value % 2 == 0 else self.plus(-1)
        return left, left.plus(1)


@dataclass(frozen=True)
class Placed:
    label: Label
    how: How


@dataclass
class Uncertain:
    """Pages between two known ones that cannot be told apart.

    Seven pages should lie between 40 and 48, five pictures do, and none of the
    five has a readable number: two pages are missing, but not which two.
    """

    after: Label
    before: Label
    pictures: list[int]


@dataclass
class Fit:
    placed: list[Placed | None]
    uncertain: list[Uncertain] = field(default_factory=list)
    #: Where the book's own count stops, when it ran long enough to go by:
    #: `fill` numbers the unread pages after it.
    end: tuple[int, Label] | None = None


def _to_roman(value: int) -> str:
    out = ""
    for number, letters in (
        (100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"),
        (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
    ):  # fmt: skip
        while value >= number:
            out, value = out + letters, value - number
    return out


def parse_label(token: str) -> Label | None:
    """*token* as a printed page number, or None.

    Strict on purpose: "12." and "176," are a note's number and the end of a
    reference. A page number stands alone.
    """
    if re.fullmatch(r"[1-9]\d{0,3}", token):
        return Label("arabic", int(token))
    if re.fullmatch(_ROMAN, token):
        digits = [_ROMAN_VALUES[c] for c in token]
        value = sum(
            -d if any(later > d for later in digits[i + 1 : i + 2]) else d
            for i, d in enumerate(digits)
        )
        return Label("roman", value)
    return None


def _anchors(offers: Sequence[Collection[Label]]) -> list[tuple[int, Label]]:
    """The offered numbers that belong to the best set of counts (Viterbi)."""
    support: dict[tuple[Style, int], int] = {}
    for i, labels in enumerate(offers):
        for label in set(labels):
            key = (label.style, label.value - i)
            support[key] = support.get(key, 0) + 1
    states: list[tuple[Style, int] | None] = [None]
    states += [key for key, count in support.items() if count >= 2]
    score = {state: 0.0 if state is None else -_SWITCH for state in states}
    back: list[dict[tuple[Style, int] | None, tuple[Style, int] | None]] = []
    for i, labels in enumerate(offers):
        offered = {(label.style, label.value - i) for label in labels}
        best = max(score, key=lambda state: score[state])
        came: dict[tuple[Style, int] | None, tuple[Style, int] | None] = {}
        new = {}
        for state in states:
            stay = score[state] >= score[best] - _SWITCH
            came[state] = state if stay else best
            fits = 1.0 if state in offered else -_MISFIT if offered and state else 0.0
            new[state] = (score[state] if stay else score[best] - _SWITCH) + fits
        score = new
        back.append(came)
    state = max(score, key=lambda s: score[s])
    found = []
    for i in range(len(offers) - 1, -1, -1):
        if state is not None:
            label = Label(state[0], state[1] + i)
            if label in offers[i]:
                found.append((i, label))
        state = back[i][state]
    return found[::-1]


def counts(offers: Sequence[Collection[Label]]) -> list[list[tuple[int, Label]]]:
    """The stretches over which the pages keep count, as (page index, number)."""
    return _runs(_anchors(offers))


def _runs(anchors: Iterable[tuple[int, Label]]) -> list[list[tuple[int, Label]]]:
    runs: list[list[tuple[int, Label]]] = []
    for i, label in anchors:
        if runs:
            last_i, last = runs[-1][-1]
            if last.plus(i - last_i) == label:
                runs[-1].append((i, label))
                continue
        runs.append([(i, label)])
    return runs


def _believable(runs: list[list[tuple[int, Label]]]) -> list[list[tuple[int, Label]]]:
    """Drop short runs far outside the pages the long ones show the book has."""
    kept = []
    for run in runs:
        style = run[0][1].style
        known = [
            label.value
            for other in runs
            if len(other) >= _LONG
            for _, label in other
            if label.style == style
        ]
        if len(run) < _LONG and known:
            first, last = run[0][1].value, run[-1][1].value
            if last > max(known) + _BEYOND or first < min(known) - _BEYOND:
                continue
        kept.append(run)
    return kept


def fit(
    offers: Sequence[Collection[Label]], doubtful: Collection[int] = ()
) -> Fit:
    """Number the pictures of a book from the page numbers each might show.

    *doubtful* are the pictures with next to no text. Where there are more
    pictures than pages, these are the ones left over.
    """
    placed: list[Placed | None] = [None] * len(offers)
    result = Fit(placed)
    runs = _believable(_runs(_anchors(offers)))
    if not runs:
        return result

    def infer(i: int, label: Label) -> None:
        if label.value >= 1:
            placed[i] = Placed(label, "inferred")

    for run in runs:
        for i, label in run:
            placed[i] = Placed(label, "read")
        for (i, label), (j, _) in zip(run, run[1:], strict=False):
            for k in range(i + 1, j):
                infer(k, label.plus(k - i))

    first_i, first = runs[0][0]
    for k in range(first_i):
        infer(k, first.plus(k - first_i))

    for run, following in zip(runs, [*runs[1:], None], strict=True):
        i, last = run[-1]
        if len(run) >= _ESTABLISHED and (
            following is None or following[0][1].order < last.order
        ):
            result.end = (i, last)
        if following is None:
            break
        j, upcoming = following[0]
        between = list(range(i + 1, j))
        if last.style == upcoming.style and upcoming.value > last.value:
            _fill_jump(result, last, upcoming, between, infer, doubtful)
        elif last.style == "roman" and upcoming.style == "arabic":
            # The text starts at page 1; what is before that is front matter.
            for k in between:
                back = upcoming.plus(k - j)
                infer(k, back if back.value >= 1 else last.plus(k - i))
    return result


def _fill_jump(
    result: Fit,
    last: Label,
    upcoming: Label,
    between: list[int],
    infer: Callable[[int, Label], None],
    doubtful: Collection[int],
) -> None:
    """Pictures between two counts of which the second is further on."""
    wanted = upcoming.value - last.value - 1
    if wanted < len(between):
        # More pictures than pages: some are extra shots.
        between = [k for k in between if k not in doubtful]
        if wanted and len(between) != wanted:
            result.uncertain.append(Uncertain(last, upcoming, between))
            return
    if not between or not wanted:
        return
    lost = wanted - len(between)
    # Pages are lost a spread at a time, so the first lost page is a left one.
    splits = [
        t
        for t in range(len(between) + 1)
        if lost == 0 or (lost % 2 == 0 and (last.value + t + 1) % 2 == 0)
    ]
    if lost == 0 or len(splits) == 1:
        t = splits[0]
        for n, k in enumerate(between):
            infer(k, last.plus(n + 1) if n < t or lost == 0 else last.plus(n + 1 + lost))
        return
    result.uncertain.append(Uncertain(last, upcoming, between))


def missing(result: Fit) -> tuple[list[Label], list[tuple[Uncertain, int]]]:
    """Pages no picture shows, and how many more are lost where it is unclear which."""
    have = {p.label for p in result.placed if p is not None}
    unclear: set[Label] = set()
    counts = []
    for gap in result.uncertain:
        labels = {
            Label(gap.after.style, v) for v in range(gap.after.value + 1, gap.before.value)
        } - have
        unclear |= labels
        unplaced = [i for i in gap.pictures if result.placed[i] is None]
        if len(labels) > len(unplaced):
            counts.append((gap, len(labels) - len(unplaced)))
    lost = []
    styles: tuple[Style, Style] = ("roman", "arabic")
    for style in styles:
        values = [label.value for label in have if label.style == style]
        if not values:
            continue
        # Front matter shows that the scan began before page 1.
        began = style == "arabic" and any(label.style == "roman" for label in have)
        start = 1 if began else min(values)
        lost += [
            label
            for label in (Label(style, v) for v in range(start, max(values)))
            if label not in have and label not in unclear
        ]
    return lost, counts


def fill(
    result: Fit, offers: Sequence[Collection[Label]], wanted: Collection[Label]
) -> None:
    """Give unplaced pictures the pages that are wanted, where they fit.

    A single rescanned page cannot start a count of its own. Its number still
    settles the matter when it is exactly one that is missing or spoilt. The
    page beside it in the same spread follows from it.
    """
    wanted = set(wanted)
    placed = result.placed
    for i, labels in enumerate(offers):
        if placed[i] is None:
            fitting = [label for label in labels if label in wanted]
            if len(fitting) == 1:
                placed[i] = Placed(fitting[0], "read")
    for i, here in enumerate(list(placed)):
        if here is None or here.how != "read" or here.label not in wanted:
            continue
        left, right = here.label.spread
        k, other = (i + 1, right) if here.label == left else (i - 1, left)
        if 0 <= k < len(placed) and placed[k] is None and other in wanted:
            placed[k] = Placed(other, "inferred")
    if result.end:
        # Last, so that rescans at the end of the folder are not counted on into.
        i, last = result.end
        k = i + 1
        while k < len(placed) and placed[k] is None:
            placed[k] = Placed(last.plus(k - i), "inferred")
            k += 1


def ranges(labels: Iterable[Label]) -> list[str]:
    """Labels as a reader writes them: ``["i–xxvi", "1–179"]``."""
    runs: list[list[Label]] = []
    for label in sorted(set(labels), key=lambda x: x.order):
        if runs and runs[-1][-1].plus(1) == label:
            runs[-1].append(label)
        else:
            runs.append([label])
    return [str(r[0]) if len(r) == 1 else f"{r[0]}–{r[-1]}" for r in runs]
