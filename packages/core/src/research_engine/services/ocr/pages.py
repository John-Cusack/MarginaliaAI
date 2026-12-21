"""Which characters of a document a scanned page holds.

The library text of a scanned book is the scan's own OCR, run together: no
page breaks survive in it. The scan's page index (for the Internet Archive,
``_hocr_searchtext.txt.gz`` with ``_hocr_pageindex.json.gz``) has the same
OCR cut into pages, and another scan of the edition has another OCR of the
same words. Two such texts are aligned as wholes, the way patience diff
aligns two files: runs of `GRAM` words that occur exactly once in each text
are paired, the longest chain of pairs in the same order in both is kept, and
a position between two anchors is carried across by aligning only the words
between them. A running head repeated on every page never anchors anything,
so a damaged head cannot pull a page onto its neighbour.

A page with text but too few anchors of its own is reported unlocated, never
guessed: a re-read written over the wrong characters would replace good text
with a neighbouring page.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from difflib import SequenceMatcher

from research_engine.services.ocr.normalize import Normalized, comparison_form, tokenize

#: Words in an anchor: a run that occurs once in each text.
GRAM = 5
#: Anchors a page must hold to count as found (fewer if it is too short).
MIN_ANCHORS = 3
#: Words either side of a gap between anchors beyond which it is not aligned.
MAX_GAP = 4000
#: A page found in another text must hold this share (or more, up to the
#: inverse) of the base page's words; anything else is another page or a gap.
LENGTH_RATIO = (0.6, 1.6)


@dataclass(frozen=True)
class PageSpan:
    page: int
    #: Half-open raw character range in the document, or None if unlocated.
    start: int | None
    end: int | None
    #: The page index has no text for this page (a blank leaf, a plate).
    empty: bool = False


def _unique_grams(words: list[str], n: int) -> dict[tuple[str, ...], int]:
    """Each run of *n* words that occurs exactly once, and where."""
    seen: dict[tuple[str, ...], int] = {}
    repeated: set[tuple[str, ...]] = set()
    for i in range(len(words) - n + 1):
        gram = tuple(words[i : i + n])
        if gram in seen:
            repeated.add(gram)
        else:
            seen[gram] = i
    for gram in repeated:
        del seen[gram]
    return seen


def _longest_chain(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The longest run of *pairs* (sorted by first item) increasing in the second."""
    tails: list[int] = []
    tail_at: list[int] = []
    previous = [-1] * len(pairs)
    for k, (_, j) in enumerate(pairs):
        pos = bisect_left(tails, j)
        if pos == len(tails):
            tails.append(j)
            tail_at.append(k)
        else:
            tails[pos] = j
            tail_at[pos] = k
        previous[k] = tail_at[pos - 1] if pos else -1
    chain = []
    k = tail_at[-1] if tail_at else -1
    while k >= 0:
        chain.append(pairs[k])
        k = previous[k]
    return chain[::-1]


class TokenMap:
    """Carries word positions of text *a* to text *b* through unique anchors."""

    def __init__(self, a: list[str], b: list[str], n: int = GRAM) -> None:
        self.a, self.b, self.n = a, b, n
        in_b = _unique_grams(b, n)
        pairs = sorted((i, in_b[g]) for g, i in _unique_grams(a, n).items() if g in in_b)
        chain = _longest_chain(pairs)
        self.ai = [i for i, _ in chain]
        self.bj = [j for _, j in chain]

    def anchors(self, lo: int, hi: int) -> int:
        """How many anchors start at a position in ``[lo, hi)`` of *a*."""
        return bisect_left(self.ai, hi) - bisect_left(self.ai, lo)

    def map(self, p: int) -> int | None:
        """Where position *p* of *a* falls in *b*; None if no anchor is near enough.

        Between two anchors the words are aligned directly. A gap longer than
        `MAX_GAP` (an excerpt cut from a whole volume, a missing chapter) is
        aligned only near the anchor *p* is closer to. Words that match
        nothing are given to the side they most likely belong to: before the
        first anchor, a position lands where matching text begins (so a page
        does not take in a title or note that precedes the scan's text);
        elsewhere it is counted back from the next anchor.
        """
        if p >= len(self.a):
            return len(self.b)
        k = bisect_right(self.ai, p) - 1
        if k >= 0 and p < self.ai[k] + self.n:
            return self.bj[k] + p - self.ai[k]
        a_lo, b_lo = (self.ai[k] + self.n, self.bj[k] + self.n) if k >= 0 else (0, 0)
        if k + 1 < len(self.ai):
            a_hi, b_hi = self.ai[k + 1], self.bj[k + 1]
        else:
            a_hi, b_hi = len(self.a), len(self.b)
        b_lo = min(b_lo, b_hi)
        front = k < 0
        if a_hi - a_lo > MAX_GAP or b_hi - b_lo > MAX_GAP:
            if p - a_lo <= a_hi - p:
                if k < 0:
                    return None
                a_hi, b_hi = min(a_hi, a_lo + MAX_GAP), min(b_hi, b_lo + MAX_GAP)
            else:
                if k + 1 >= len(self.ai):
                    return None
                a_lo, b_lo = max(a_lo, a_hi - MAX_GAP), max(b_lo, b_hi - MAX_GAP)
                front = True  # the window's left edge is a cut, not an anchor
            if not a_lo <= p < a_hi:
                return None
        off = p - a_lo
        matcher = SequenceMatcher(None, self.a[a_lo:a_hi], self.b[b_lo:b_hi], autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if i1 <= off < i2:
                if tag == "equal":
                    return b_lo + j1 + off - i1
                if front:
                    return b_lo + j2
                return b_lo + max(j1, j2 - (i2 - off))
        return b_hi


def clip_to(spans: list[PageSpan], floor: int) -> list[PageSpan]:
    """Spans with nothing before *floor* (a header the library added to the text)."""
    out = []
    for span in spans:
        if span.start is None or span.start >= floor:
            out.append(span)
        elif span.end is not None and span.end <= floor:
            out.append(PageSpan(span.page, None, None, empty=span.empty))
        else:
            out.append(PageSpan(span.page, floor, span.end, empty=span.empty))
    return out


def _words(form: Normalized) -> list[str]:
    return [t.text for t in tokenize(form)]


def locate_pages(document: str, pages: list[str]) -> list[PageSpan]:
    """Raw character ranges of *pages* in *document*, in page order."""
    doc_form = comparison_form(document)
    doc_tokens = tokenize(doc_form)
    page_words = [_words(comparison_form(text)) for text in pages]
    bounds = [0]
    for words in page_words:
        bounds.append(bounds[-1] + len(words))
    tmap = TokenMap([w for words in page_words for w in words], [t.text for t in doc_tokens])

    def raw_at(t: int) -> int:
        return len(document) if t >= len(doc_tokens) else doc_form.raw_start[doc_tokens[t].start]

    found = []
    for k, words in enumerate(page_words):
        need = min(MIN_ANCHORS, max(1, len(words) - GRAM + 1))
        found.append(bool(words) and tmap.anchors(bounds[k], bounds[k + 1]) >= need)

    spans: list[PageSpan] = []
    for k, words in enumerate(page_words):
        if not words:
            spans.append(PageSpan(k, None, None, empty=True))
            continue
        start = tmap.map(bounds[k]) if found[k] else None
        if start is None:
            spans.append(PageSpan(k, None, None))
            continue
        following = next((m for m in range(k + 1, len(pages)) if page_words[m]), None)
        if following is None:
            spans.append(PageSpan(k, raw_at(start), len(document)))
            continue
        # A page that runs into an unlocated page with text has no known end.
        end = tmap.map(bounds[following]) if found[following] else None
        spans.append(PageSpan(k, raw_at(start), None if end is None else raw_at(end)))
    return spans


class PageFinder:
    """Finds spans of a document in another OCR of the same edition."""

    def __init__(self, document: str, other: str) -> None:
        doc_form = comparison_form(document)
        doc_tokens = tokenize(doc_form)
        self._doc_starts = [doc_form.raw_start[t.start] for t in doc_tokens]
        self._other = comparison_form(other)
        self._other_tokens = tokenize(self._other)
        self.tmap = TokenMap([t.text for t in doc_tokens], [t.text for t in self._other_tokens])

    def find(self, start: int, end: int) -> tuple[int, int] | None:
        """The raw span of the other text holding document characters ``[start, end)``."""
        t0 = bisect_left(self._doc_starts, start)
        t1 = bisect_left(self._doc_starts, end)
        words = t1 - t0
        if words < 2 * GRAM or self.tmap.anchors(t0, t1) < MIN_ANCHORS:
            return None
        o0, o1 = self.tmap.map(t0), self.tmap.map(t1)
        if o0 is None or o1 is None or o1 <= o0:
            return None
        if not LENGTH_RATIO[0] <= (o1 - o0) / words <= LENGTH_RATIO[1]:
            return None
        first, last = self._other_tokens[o0], self._other_tokens[o1 - 1]
        return self._other.raw_start[first.start], self._other.raw_end[last.end - 1]
