"""Which characters of a document a scanned page holds.

The library text of a scanned book is the scan's own OCR, run together: no
page breaks survive in it. The scan's page index (for the Internet Archive,
``_hocr_searchtext.txt.gz`` with ``_hocr_pageindex.json.gz``) has the same
OCR cut into pages. Each page is located in the document by its opening words,
walking forward, so a page lands after the one before it; its end is where the
next located page starts.

A page whose opening words cannot be found where they should be is reported
unlocated, never guessed: a re-read written over the wrong characters would
replace good text with a neighbouring page.
"""

from __future__ import annotations

from dataclasses import dataclass

from research_engine.services.ocr.normalize import Normalized, comparison_form, tokenize

#: Tokens matched to place a page's opening; shorter n-grams are tried after.
ANCHOR_SIZES = (8, 6, 4)
#: How far past the previous page's start (in document tokens, as a multiple
#: of that page's own length) a page's opening may be looked for.
SEARCH_SLACK = 4


@dataclass(frozen=True)
class PageSpan:
    page: int
    #: Half-open raw character range in the document, or None if unlocated.
    start: int | None
    end: int | None
    #: The page index has no text for this page (a blank leaf, a plate).
    empty: bool = False


def _find(haystack: list[str], needle: list[str], lo: int, hi: int) -> int | None:
    n = len(needle)
    first = needle[0]
    for i in range(lo, max(lo, min(hi, len(haystack) - n + 1))):
        if haystack[i] == first and haystack[i : i + n] == needle:
            return i
    return None


def locate_pages(document: str, pages: list[str]) -> list[PageSpan]:
    """Raw character ranges of *pages* in *document*, in page order."""
    doc_form: Normalized = comparison_form(document)
    doc_tokens = tokenize(doc_form)
    doc_words = [t.text for t in doc_tokens]

    starts: list[int | None] = []
    empty: list[bool] = []
    cursor = 0
    for text in pages:
        words = [t.text for t in tokenize(comparison_form(text))]
        empty.append(not words)
        found = None
        if words:
            hi = cursor + SEARCH_SLACK * max(len(words), 200)
            for size in ANCHOR_SIZES:
                if len(words) < size:
                    continue
                # The opening line may be a damaged running head; try a few
                # offsets into the page before giving up.
                for skip in (0, size, 2 * size, 4 * size):
                    if skip + size > len(words):
                        break
                    hit = _find(doc_words, words[skip : skip + size], cursor, hi)
                    if hit is not None:
                        # Back up over the skipped words when they are there.
                        back = hit - skip
                        if skip and back >= cursor and doc_words[back:hit] == words[:skip]:
                            hit = back
                        elif skip:
                            hit = _backtrack(doc_words, words[:skip], hit, cursor)
                        found = hit
                        break
                if found is not None:
                    break
        starts.append(found)
        if found is not None:
            cursor = found + max(1, len(words) // 2)

    spans: list[PageSpan] = []
    for index, start in enumerate(starts):
        if start is None:
            spans.append(PageSpan(index, None, None, empty=empty[index]))
            continue
        following = [(k, s) for k, s in enumerate(starts[index + 1 :], index + 1) if s is not None]
        raw_start = doc_form.raw_start[doc_tokens[start].start]
        if not following:
            spans.append(PageSpan(index, raw_start, len(document)))
            continue
        nxt_index, nxt = following[0]
        # A page that runs into an unlocated page with text has no known end.
        if any(not empty[k] for k in range(index + 1, nxt_index)):
            spans.append(PageSpan(index, raw_start, None))
            continue
        spans.append(PageSpan(index, raw_start, doc_form.raw_start[doc_tokens[nxt].start]))
    return spans


def _backtrack(doc_words: list[str], opening: list[str], hit: int, floor: int) -> int:
    """Walk back from *hit* over as much of a damaged opening as still matches.

    The page's first words were not found verbatim; keep the located anchor
    but include any of the preceding document words that match the opening's
    tail, so the page does not start mid-line.
    """
    i = hit
    j = len(opening)
    while i > floor and j > 0 and doc_words[i - 1] == opening[j - 1]:
        i -= 1
        j -= 1
    return i


#: Fraction of the other text either side of the expected position searched.
FIND_WINDOW = 0.15
#: A found page must hold this share (or more, up to the inverse) of the
#: base page's tokens to count; anything else is another page or a gap.
LENGTH_RATIO = (0.6, 1.6)


def _occurrences(words: list[str], gram: list[str], lo: int, hi: int) -> list[int]:
    n = len(gram)
    return [
        i
        for i in range(max(0, lo), min(hi, len(words) - n + 1))
        if words[i] == gram[0] and words[i : i + n] == gram
    ]


def find_page(text: str, page: str, *, position: float) -> tuple[int, int] | None:
    """The raw span of *text* holding the same page as *page*, or None.

    For another scan of the same edition: the same words, broken into lines
    the same way, but read by another OCR run. The page's opening and closing
    words are looked for near *position* (0.0–1.0, where the page falls in
    its book); the nearest unambiguous pair that brackets about as many words
    as the page has is the page.
    """
    form = comparison_form(text)
    tokens = tokenize(form)
    words = [t.text for t in tokens]
    page_words = [t.text for t in tokenize(comparison_form(page))]
    if not words or len(page_words) < 8:
        return None
    expected = int(position * len(words))
    window = int(FIND_WINDOW * len(words)) + 4 * len(page_words)
    lo, hi = expected - window, expected + window

    def nearest(candidates: list[int], target: int) -> int | None:
        return min(candidates, key=lambda i: abs(i - target)) if candidates else None

    start = end = None
    for size in ANCHOR_SIZES:
        if len(page_words) < 2 * size:
            continue
        for skip in (0, size, 2 * size):
            gram = page_words[skip : skip + size]
            hit = nearest(_occurrences(words, gram, lo, hi), expected)
            if hit is not None:
                start = max(0, hit - skip)
                break
        if start is not None:
            break
    if start is None:
        return None
    for size in ANCHOR_SIZES:
        if len(page_words) < 2 * size:
            continue
        for skip in (0, size, 2 * size):
            gram = page_words[len(page_words) - skip - size : len(page_words) - skip]
            target = start + len(page_words) - skip - size
            hit = nearest(_occurrences(words, gram, start, start + 2 * len(page_words)), target)
            if hit is not None:
                end = min(len(words), hit + size + skip)
                break
        if end is not None:
            break
    if end is None:
        return None
    ratio = (end - start) / len(page_words)
    if not LENGTH_RATIO[0] <= ratio <= LENGTH_RATIO[1]:
        return None
    raw_start = form.raw_start[tokens[start].start]
    raw_end = form.raw_end[tokens[end - 1].end - 1]
    return raw_start, raw_end
