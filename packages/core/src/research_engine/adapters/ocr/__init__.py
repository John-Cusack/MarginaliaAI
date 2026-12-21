"""OCR readers and judges for `research-engine documents reread`.

Every reader hands back plain text for one page (and, when it knows, where on
the page each character is). None of them is a Python dependency of core: the
engines run as programs (`tesseract`, `kraken`) or services (Ollama), and the
Internet Archive is reached over HTTP. A missing engine is reported by name
with how to install it, and the re-read goes on without that reader.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path  # noqa: TC003 - dataclass field type
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from research_engine.services.ocr.align import Box


class ReaderUnavailable(RuntimeError):
    """The reader cannot run on this computer; the message says what to install."""


class ReaderFailed(RuntimeError):
    """The reader ran and produced nothing usable for this page."""


@dataclass
class PageRequest:
    """One page to read: which book, which page, and what is known of it."""

    identifier: str
    #: The scan's own page index (0-based leaf in the Internet Archive's
    #: page list, the ``n`` in ``page/n<N>.jpg``).
    index: int
    #: The page as the library holds it now: located in the base reading.
    base_text: str
    image: Path | None = None
    #: Where the page falls in the book, 0.0 to 1.0.
    position: float = 0.0
    #: The whole base text and the page's raw span in it, for readers that
    #: must find the page in a text of their own (another scan).
    document: str = ""
    span: tuple[int, int] | None = None


@dataclass
class PageText:
    raw: str
    char_boxes: list[Box | None] | None = None
    #: Free-form notes for the report (engine version, model, timing).
    notes: dict[str, str] = field(default_factory=dict)


class PageReader(Protocol):
    name: str
    #: Whether the reader needs the page image.
    needs_image: bool

    async def read(self, page: PageRequest) -> PageText: ...
