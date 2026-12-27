"""Take NUL characters out of a parsed document without moving anything else.

Postgres text cannot hold NUL, and PDF text layers carry one now and then where
a glyph has no character. A parser hands over the text together with offsets
into it: where each page starts, where each section starts and ends. Removing a
character moves everything after it, so the offsets have to move too. When they
did not, passages began some letters late, a passage at the top of a page could
be given the page before, and the last section ran past the end of the text.
"""

from __future__ import annotations

from bisect import bisect_left
from typing import Any

NUL = "\x00"

#: The offset tables parsers put in a document's metadata, and the keys in each
#: entry that are offsets into the document's text.
_OFFSET_TABLES = ("pages", "sections")
_OFFSET_KEYS = ("char_start", "char_end")


def without_nul(text: str, metadata: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """*text* with every NUL removed, and *metadata* with its offsets still right.

    Strings inside the metadata lose theirs as well, since a heading comes from
    the same text layer. The arguments are not changed.
    """
    metadata = _clean(metadata)
    if NUL not in text:
        return text, metadata

    removed = [index for index, character in enumerate(text) if character == NUL]
    for name in _OFFSET_TABLES:
        for entry in metadata.get(name) or ():
            if not isinstance(entry, dict):
                continue
            for key in _OFFSET_KEYS:
                if isinstance(entry.get(key), int):
                    entry[key] -= bisect_left(removed, entry[key])
    return text.replace(NUL, ""), metadata


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace(NUL, "")
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value
