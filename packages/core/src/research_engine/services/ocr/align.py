"""Align every reading of a page against the base reading; find the disputes.

The base is the reading already in the library (the Internet Archive's OCR):
its raw text is what the document holds now, so disputes are located in it
and corrections are written into it, keeping its line breaks and layout
wherever the readers agree.

Each other reading is aligned against the base in comparison form, token by
token (a token is a word or one punctuation mark). Token equality is exact
character equality in comparison form, which is symmetric, so aligning A to B
and B to A find the same agreements: the two-way character alignment of design
§7.4. A word that one reader has and another lacks is a disagreement, not a
non-event; so is a token one reader splits in two.

A *dispute* is a maximal run of base tokens (possibly empty, for text only
some readers saw) outside which every reader agrees with the base. Because the
tokens on either side of a dispute are equal in every reading, each reading's
own words for the dispute are exactly what lies between those two anchors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher

from research_engine.services.ocr.normalize import Normalized, Token, comparison_form, tokenize

#: A box on the page image, in pixels: left, top, right, bottom.
Box = tuple[int, int, int, int]


def union(boxes: list[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


@dataclass
class Reading:
    """One reader's text of one page."""

    reader: str
    raw: str
    #: Where each raw character is on the page image, for readers that know
    #: (None for a character with no ink, such as a space). Used only to show
    #: a judge the place a dispute is about.
    char_boxes: list[Box | None] | None = None
    form: Normalized = field(init=False)
    tokens: list[Token] = field(init=False)
    #: One box per token, the union of its characters' boxes.
    boxes: list[Box | None] | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.form = comparison_form(self.raw)
        self.tokens = tokenize(self.form)
        if self.char_boxes is None:
            return
        if len(self.char_boxes) != len(self.raw):
            raise ValueError(
                f"{self.reader}: {len(self.char_boxes)} boxes for {len(self.raw)} characters"
            )
        boxes: list[Box | None] = []
        for token in self.tokens:
            start, end = self.form.raw_span(token.start, token.end)
            inked = [b for b in self.char_boxes[start:end] if b is not None]
            boxes.append(union(inked) if inked else None)
        self.boxes = boxes

    def segment_text(self, start: int, end: int) -> str:
        """Comparison-form text of tokens ``[start, end)``; empty when none."""
        if start >= end:
            return ""
        return self.form.text[self.tokens[start].start : self.tokens[end - 1].end]

    def segment_raw(self, start: int, end: int) -> tuple[int, int] | None:
        """Raw span of tokens ``[start, end)``; None when the run is empty."""
        if start >= end:
            return None
        return self.form.raw_span(self.tokens[start].start, self.tokens[end - 1].end)


@dataclass(frozen=True)
class Dispute:
    """Base tokens ``[start, end)`` and each reading's tokens for them."""

    start: int
    end: int
    #: reader -> (first token, end token) in that reader's own tokens.
    segments: dict[str, tuple[int, int]]


@dataclass
class Alignment:
    base: Reading
    others: list[Reading]
    disputes: list[Dispute]

    @property
    def readings(self) -> list[Reading]:
        return [self.base, *self.others]

    def reading(self, name: str) -> Reading:
        for reading in self.readings:
            if reading.reader == name:
                return reading
        raise KeyError(name)


def _pairwise(base: Reading, other: Reading) -> tuple[list[tuple[int, int]], dict[int, int]]:
    """Disagreeing base intervals, and base token -> other token where equal."""
    matcher = SequenceMatcher(
        None, [t.text for t in base.tokens], [t.text for t in other.tokens], autojunk=False
    )
    intervals: list[tuple[int, int]] = []
    anchors: dict[int, int] = {}
    for op, i1, i2, j1, _j2 in matcher.get_opcodes():
        if op == "equal":
            for k in range(i2 - i1):
                anchors[i1 + k] = j1 + k
        else:
            intervals.append((i1, i2))
    return intervals, anchors


def _widen(interval: tuple[int, int], n: int) -> tuple[int, int]:
    """Give an insertion a base token to stand on.

    Text a reader has between two base tokens is anchored to the token after
    it (or, at the very end, the token before), so that every dispute replaces
    some base text and a correction never has to invent a word boundary.
    """
    start, end = interval
    if start < end:
        return interval
    if end < n:
        return start, end + 1
    if start > 0:
        return start - 1, end
    return interval  # an empty base: the whole page is one insertion


def _merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def align(base: Reading, others: list[Reading]) -> Alignment:
    """Align *others* against *base* and return every dispute, in page order."""
    n = len(base.tokens)
    all_intervals: list[tuple[int, int]] = []
    anchor_maps: dict[str, dict[int, int]] = {}
    for other in others:
        intervals, anchors = _pairwise(base, other)
        anchor_maps[other.reader] = anchors
        all_intervals.extend(_widen(i, n) for i in intervals)

    disputes = []
    for start, end in _merge(all_intervals):
        segments = {base.reader: (start, end)}
        for other in others:
            anchors = anchor_maps[other.reader]
            seg_start = anchors[start - 1] + 1 if start > 0 else 0
            seg_end = anchors[end] if end < n else len(other.tokens)
            segments[other.reader] = (seg_start, seg_end)
        disputes.append(Dispute(start=start, end=end, segments=segments))
    return Alignment(base=base, others=others, disputes=disputes)
