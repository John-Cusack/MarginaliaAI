"""The fixed form OCR readings are compared in, with a map back to raw offsets.

Design §7.4: readings are aligned "after a fixed normalization (Unicode NFC,
ligatures expanded, whitespace collapsed). Case, punctuation, signs, decimals
and accents are significant." Two readers that saw the same ink must compare
equal, and two that saw different ink must not. So this folds only the ways
engines *encode* one printed mark differently:

* NFC, so a decomposed accent equals a precomposed one;
* typographic ligatures expanded (``ﬁ`` → ``fi``); ``œ`` and ``æ`` are French
  letters, not ligatures, and stay;
* one apostrophe, one double quote, one long dash: engines disagree about
  which code point a printed apostrophe is, never about whether it is there;
  guillemets stay distinct from straight quotes, and a hyphen from a dash;
* line-end hyphenation joined when the next line starts lowercase
  (``Bona-\\nparte`` → ``Bonaparte``), the rule quote matching already uses;
* whitespace collapsed to one space, and dropped next to punctuation: French
  print sets a thin space before ``;`` and inside ``« »`` that some engines
  report and some do not, and a space is not ink.

`comparison_form` keeps, for every output character, the raw span it came
from, so a disagreement found in comparison form is located in raw text.
`display_form` is the light version used when a reader's words are written
into the document: the same folding of encodings and hyphenation, but the
reader's own spacing.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

#: Bump whenever `comparison_form` or `display_form` changes for some input:
#: it is recorded with every assessment written from these forms.
NORMALIZATION_VERSION = "1"

LIGATURES = {
    "ﬀ": "ff",
    "ﬁ": "fi",
    "ﬂ": "fl",
    "ﬃ": "ffi",
    "ﬄ": "ffl",
    "ﬅ": "st",
    "ﬆ": "st",
}

#: One code point per printed mark. Guillemets are not folded into ``"``: a
#: French book prints both, and they are different ink.
ENCODINGS = {
    "‘": "'",
    "’": "'",
    "‚": "'",
    "‛": "'",
    "ʼ": "'",
    "´": "'",
    "`": "'",
    "“": '"',
    "”": '"',
    "„": '"',
    "‟": '"',
    "–": "—",
    "―": "—",
    "‒": "—",
    "‐": "-",
    "‑": "-",
    "¬": "-",  # ABBYY's mark for a hyphen at a line end
    "…": "...",
    " ": " ",
    " ": " ",
    " ": " ",
    " ": " ",
    "­": "",  # soft hyphen: never ink
}

#: Characters that may hold a word together across a line end.
HYPHENS = frozenset("-")


@dataclass(frozen=True)
class Normalized:
    """A comparison-form text and, per character, the raw span it came from."""

    text: str
    #: raw_start[i], raw_end[i]: the raw half-open span character i came from.
    raw_start: tuple[int, ...]
    raw_end: tuple[int, ...]

    def raw_span(self, start: int, end: int) -> tuple[int, int]:
        """The raw half-open span behind comparison characters ``[start, end)``."""
        if start >= end:
            raise ValueError("an empty comparison span has no raw extent")
        return self.raw_start[start], self.raw_end[end - 1]


def _clusters(raw: str) -> list[tuple[str, int, int]]:
    """Raw text as (NFC text, raw start, raw end), one entry per base character.

    A base character and the combining marks after it become one cluster, so
    NFC can compose them without losing track of where they were.
    """
    out: list[tuple[str, int, int]] = []
    i = 0
    n = len(raw)
    while i < n:
        j = i + 1
        while j < n and unicodedata.combining(raw[j]):
            j += 1
        out.append((unicodedata.normalize("NFC", raw[i:j]), i, j))
        i = j
    return out


def _fold(raw: str) -> list[tuple[str, int, int]]:
    """One output character per entry, with its raw span; encodings folded."""
    chars: list[tuple[str, int, int]] = []
    for text, start, end in _clusters(raw):
        for ch in text:
            folded = LIGATURES.get(ch, ENCODINGS.get(ch, ch))
            for out in folded:
                chars.append((out, start, end))
    return chars


def _is_word(ch: str) -> bool:
    return ch.isalnum()


def _join_hyphenation(chars: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """Drop a hyphen and the line break after it when a lowercase letter follows.

    ``word-␤word`` with a newline in the whitespace; a hyphen followed only by
    spaces is a hyphen in running text and stays.
    """
    out: list[tuple[str, int, int]] = []
    i = 0
    n = len(chars)
    while i < n:
        ch = chars[i][0]
        if ch in HYPHENS and out and _is_word(out[-1][0]):
            j = i + 1
            newline = False
            while j < n and chars[j][0].isspace():
                newline = newline or chars[j][0] == "\n"
                j += 1
            if newline and j < n and chars[j][0].islower():
                i = j
                continue
        out.append(chars[i])
        i += 1
    return out


def _is_punctuation(ch: str) -> bool:
    return not ch.isalnum() and not ch.isspace()


def _collapse_whitespace(
    chars: list[tuple[str, int, int]], *, drop_by_punctuation: bool
) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    pending: tuple[str, int, int] | None = None
    for entry in chars:
        if entry[0].isspace():
            if pending is None:
                pending = (" ", entry[1], entry[2])
            continue
        if pending is not None:
            keep = bool(out)
            if keep and drop_by_punctuation:
                keep = not (_is_punctuation(out[-1][0]) or _is_punctuation(entry[0]))
            if keep:
                out.append(pending)
            pending = None
        out.append(entry)
    return out


def comparison_form(raw: str) -> Normalized:
    """The form readings are aligned and compared in; see the module docstring."""
    chars = _collapse_whitespace(_join_hyphenation(_fold(raw)), drop_by_punctuation=True)
    return Normalized(
        text="".join(c for c, _, _ in chars),
        raw_start=tuple(s for _, s, _ in chars),
        raw_end=tuple(e for _, _, e in chars),
    )


def display_form(raw: str) -> str:
    """A reader's words as they are written into a document.

    Encodings folded and hyphenation joined like `comparison_form`, but the
    reader's own spacing kept: a line break becomes a space, nothing more.
    """
    chars = _collapse_whitespace(_join_hyphenation(_fold(raw)), drop_by_punctuation=False)
    return "".join(c for c, _, _ in chars)


TOKEN = re.compile(r"\w+|[^\w\s]")


@dataclass(frozen=True)
class Token:
    """A word or a punctuation mark, in comparison-form offsets."""

    text: str
    start: int
    end: int


def tokenize(form: Normalized) -> list[Token]:
    return [Token(m.group(), m.start(), m.end()) for m in TOKEN.finditer(form.text)]
