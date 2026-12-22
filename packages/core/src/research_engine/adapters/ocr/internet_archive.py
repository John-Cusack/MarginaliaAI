"""The Internet Archive as a source of page text, page images and other scans.

Everything fetched is cached under one folder per item, and nothing is fetched
unless the caller allows downloads: a re-read run without them works from the
cache alone and says what it is missing. Requests are spaced out, one at a
time, as the Archive asks of automated clients.

What is read, per item:

* ``metadata`` — the item's file list (file names do not always follow the
  identifier) and its OCR engine.
* page texts — ``_hocr_searchtext.txt.gz`` cut by ``_hocr_pageindex.json.gz``,
  or, for items that have no page index, the pages of ``_djvu.xml``.
* leaves — which scanned leaf each page of text comes from, which page image
  shows it and its printed page number. The hOCR has one page per image in the
  processed JP2 zip, whose file names carry leaf numbers (read from the zip's
  listing; a zip may start at leaf 1 or skip one), and DjVu XML names its leaf
  (``usemap``); the images number only the leaves shown to readers, so covers,
  colour cards and foldouts shift them.
  ``_page_numbers.json`` lists those leaves in order with their printed page
  numbers; ``_scandata.xml`` (``addToAccessFormats``) is the fallback.
* page images — ``/download/<id>/page/n<N>.jpg``, one page at a time.
* full text — the search text (or ``_djvu.txt``) of *another* scan of the same
  edition, which is a reader of its own: another copy, another scanner,
  another OCR run.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from research_engine.adapters.ocr import PageRequest, PageText, ReaderFailed

BASE = "https://archive.org"
USER_AGENT = "MarginaliaAI-ocr-reread/1 (+https://github.com/John-Cusack/MarginaliaAI)"
#: Seconds between two requests to the Archive.
PAUSE = 1.0

SOURCE_LINE = re.compile(r"archive\.org/details/([A-Za-z0-9._-]+)")


class DownloadRefused(RuntimeError):
    """A file is not in the cache and downloads were not allowed."""


def identifier_from_text(text: str) -> str | None:
    """The Internet Archive identifier a library text names in its first lines."""
    match = SOURCE_LINE.search(text[:2000])
    return match.group(1) if match else None


def header_end(text: str) -> int:
    """Where the library's own header (title, ``Source:`` line) ends, 0 if none.

    A re-read never writes over it: it is not on any page of the scan, and
    the ``Source:`` line is how the next re-read finds the item.
    """
    match = SOURCE_LINE.search(text[:2000])
    if not match:
        return 0
    end = text.find("\n", match.end())
    return len(text) if end < 0 else end + 1


def _safe_xml(data: bytes) -> ET.Element:
    """Parse XML from the Archive, refusing entity declarations outright."""
    if b"<!ENTITY" in data[:100_000]:
        raise ValueError("refusing XML that declares entities")
    data = re.sub(rb"<!DOCTYPE[^>]*>", b"", data, count=1)
    return ET.fromstring(data)


def djvu_xml_pages(data: bytes) -> list[str]:
    """Page texts from a DjVu XML file: one string per OBJECT, lines kept."""
    root = _safe_xml(data)
    pages = []
    for obj in root.iter("OBJECT"):
        lines = []
        for line in obj.iter("LINE"):
            words = [w.text or "" for w in line.iter("WORD")]
            lines.append(" ".join(w for w in words if w))
        pages.append("\n".join(lines))
    return pages


def djvu_xml_leaves(data: bytes) -> list[int | None]:
    """The leaf number of each DjVu XML page, from its ``usemap`` (``<id>_0012.djvu``)."""
    root = _safe_xml(data)
    leaves: list[int | None] = []
    for obj in root.iter("OBJECT"):
        match = re.search(r"_(\d+)\.djvu$", obj.get("usemap", ""))
        leaves.append(int(match.group(1)) if match else None)
    return leaves


def zip_leaves(listing: str) -> list[int]:
    """Leaf numbers of the page images in a JP2 (or JPEG) zip, from its file listing."""
    return sorted({int(n) for n in re.findall(r"_(\d{4,})\.(?:jp2|jpg)\b", listing)})


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def scandata_shown(data: bytes) -> list[tuple[int, str | None]]:
    """The leaves shown in the item's page images, in order, with printed page numbers."""
    root = _safe_xml(data)
    shown: list[tuple[int, str | None]] = []
    for page in root.iter():
        if _local(page.tag) != "page":
            continue
        leaf = page.get("leafNum") or ""
        if not leaf.isdigit():
            continue
        fields = {_local(child.tag): (child.text or "").strip() for child in page}
        if fields.get("addToAccessFormats", "true").lower() == "false":
            continue
        shown.append((int(leaf), fields.get("pageNumber") or None))
    return shown


def page_numbers_shown(data: Any) -> list[tuple[int, str | None]] | None:
    """The same list from ``_page_numbers.json``, None if it lacks leaf numbers."""
    pages = data.get("pages") if isinstance(data, dict) else None
    if not isinstance(pages, list):
        return None
    shown: list[tuple[int, str | None]] = []
    for page in pages:
        leaf = page.get("leafNum") if isinstance(page, dict) else None
        if not isinstance(leaf, int):
            return None
        shown.append((leaf, str(page.get("pageNumber") or "") or None))
    return shown


@dataclass(frozen=True)
class Leaf:
    """Where one page of an item's text sits among its scanned leaves."""

    leaf: int
    #: N of ``/page/n<N>.jpg``; None when the leaf is not among the page images.
    image: int | None
    #: The printed page number, None where there is none.
    label: str | None


def leaf_map(
    text_leaves: list[int | None], shown: list[tuple[int, str | None]] | None
) -> list[Leaf]:
    """Join the text's pages to the page images by leaf number.

    Without a list of shown leaves the only guess left is that text page N is
    image N, which holds for scans with no hidden leaves.
    """
    if shown is None:
        return [
            Leaf(leaf=i if leaf is None else leaf, image=i, label=None)
            for i, leaf in enumerate(text_leaves)
        ]
    position = {leaf: (n, label) for n, (leaf, label) in enumerate(shown)}
    out = []
    for i, leaf in enumerate(text_leaves):
        number = i if leaf is None else leaf
        image, label = position.get(number, (None, None))
        out.append(Leaf(leaf=number, image=image, label=label))
    return out


def search_text_pages(search_text: str, page_index: list[Any]) -> list[str]:
    """Cut the search text into pages; each index entry starts ``[start, end, ...]``."""
    return [search_text[int(entry[0]) : int(entry[1])] for entry in page_index]


class InternetArchive:
    def __init__(
        self,
        cache_dir: Path,
        *,
        allow_download: bool = False,
        client: httpx.AsyncClient | None = None,
        pause: float = PAUSE,
    ) -> None:
        self.cache_dir = Path(cache_dir).expanduser()
        self.allow_download = allow_download
        self._client = client
        self._own_client = client is None
        self.pause = pause
        self._last = 0.0
        self._lock = asyncio.Lock()
        #: Every file fetched this run, for the report: (path, bytes).
        self.fetched: list[tuple[str, int]] = []
        #: Every file that was needed and not in the cache.
        self.missing: list[str] = []
        self._text_leaves: dict[str, list[int | None]] = {}
        self._leaves: dict[str, list[Leaf]] = {}

    async def close(self) -> None:
        if self._client is not None and self._own_client:
            await self._client.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT}, timeout=120.0, follow_redirects=True
            )
        return self._client

    def item_dir(self, identifier: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", identifier):
            raise ValueError(f"not an Internet Archive identifier: {identifier!r}")
        return self.cache_dir / identifier

    async def _get(self, url: str, dest: Path) -> Path:
        if dest.exists():
            return dest
        if not self.allow_download:
            self.missing.append(str(dest))
            raise DownloadRefused(f"{dest} is not cached and downloads are off ({url})")
        async with self._lock:
            wait = self.pause - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                for attempt in range(3):
                    response = await self._http().get(url)
                    if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    response.raise_for_status()
                    break
            finally:
                self._last = time.monotonic()
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(response.content)
        part.replace(dest)
        self.fetched.append((str(dest), len(response.content)))
        return dest

    async def metadata(self, identifier: str) -> dict[str, Any]:
        dest = self.item_dir(identifier) / "metadata.json"
        await self._get(f"{BASE}/metadata/{identifier}", dest)
        return json.loads(dest.read_text(encoding="utf-8"))

    @staticmethod
    def file_named(meta: dict[str, Any], fmt: str) -> str | None:
        for entry in meta.get("files", []):
            if entry.get("format") == fmt:
                return entry["name"]
        return None

    async def _item_file(self, identifier: str, name: str) -> Path:
        dest = self.item_dir(identifier) / "files" / Path(name).name
        return await self._get(f"{BASE}/download/{identifier}/{quote(name)}", dest)

    async def ocr_engine(self, identifier: str) -> str:
        meta = await self.metadata(identifier)
        ocr = meta.get("metadata", {}).get("ocr") or ""
        if not ocr and self.file_named(meta, "Abbyy GZ"):
            ocr = "ABBYY FineReader"
        return str(ocr)

    async def page_texts(self, identifier: str) -> list[str]:
        """The item's OCR, one string per page, in page-index order."""
        meta = await self.metadata(identifier)
        index_name = self.file_named(meta, "OCR Page Index")
        text_name = self.file_named(meta, "OCR Search Text")
        if index_name and text_name:
            index = json.loads(
                gzip.decompress((await self._item_file(identifier, index_name)).read_bytes())
            )
            text = gzip.decompress(
                (await self._item_file(identifier, text_name)).read_bytes()
            ).decode("utf-8")
            self._text_leaves[identifier] = await self._hocr_leaves(identifier, meta, len(index))
            return search_text_pages(text, index)
        xml_name = self.file_named(meta, "Djvu XML")
        if xml_name:
            data = (await self._item_file(identifier, xml_name)).read_bytes()
            self._text_leaves[identifier] = djvu_xml_leaves(data)
            return djvu_xml_pages(data)
        raise ReaderFailed(f"{identifier} has neither a page index nor DjVu XML")

    async def _hocr_leaves(self, identifier: str, meta: dict[str, Any], count: int) -> list[int]:
        """The leaf of each hOCR page: one page per image in the processed zip, in order.

        Without the zip's listing, or when it does not have one image per
        page, the leaves are taken to be numbered from 0; a page read from a
        wrong image is then caught by the readers' agreement with the text.
        """
        name = self.file_named(meta, "Single Page Processed JP2 ZIP") or self.file_named(
            meta, "Single Page Processed JPEG ZIP"
        )
        if name:
            dest = self.item_dir(identifier) / "files" / f"{Path(name).name}.listing.html"
            try:
                path = await self._get(f"{BASE}/download/{identifier}/{quote(name)}/", dest)
            except (DownloadRefused, httpx.HTTPError):
                path = None
            if path is not None:
                leaves = zip_leaves(path.read_text(encoding="utf-8", errors="replace"))
                if len(leaves) == count:
                    return leaves
        return list(range(count))

    async def leaves(self, identifier: str) -> list[Leaf]:
        """Leaf, page image and printed page number of each page of the item's text."""
        if identifier in self._leaves:
            return self._leaves[identifier]
        if identifier not in self._text_leaves:
            await self.page_texts(identifier)
        meta = await self.metadata(identifier)
        shown: list[tuple[int, str | None]] | None = None
        name = self.file_named(meta, "Page Numbers JSON")
        if name:
            data = json.loads((await self._item_file(identifier, name)).read_text(encoding="utf-8"))
            shown = page_numbers_shown(data)
        if shown is None:
            name = self.file_named(meta, "Scandata")
            if name:
                shown = scandata_shown((await self._item_file(identifier, name)).read_bytes())
        self._leaves[identifier] = leaf_map(self._text_leaves[identifier], shown)
        return self._leaves[identifier]

    async def page_labels(self, identifier: str) -> list[str | None]:
        """The printed page number of each page of the item's text."""
        return [leaf.label for leaf in await self.leaves(identifier)]

    async def image_index(self, identifier: str, index: int) -> int | None:
        """N of ``page/n<N>.jpg`` for page ``index`` of the item's text."""
        leaves = await self.leaves(identifier)
        if not 0 <= index < len(leaves):
            raise ReaderFailed(f"{identifier} has no text page {index}")
        return leaves[index].image

    async def image_at(self, identifier: str, image: int) -> Path:
        """Page image ``page/n<image>.jpg``, cached."""
        dest = self.item_dir(identifier) / "pages" / f"n{image:04d}.jpg"
        return await self._get(f"{BASE}/download/{identifier}/page/n{image}.jpg", dest)

    async def page_image(self, identifier: str, index: int) -> Path:
        """The scan of page ``index`` of the item's text (not image ``index``)."""
        image = await self.image_index(identifier, index)
        if image is None:
            leaf = (await self.leaves(identifier))[index].leaf
            raise ReaderFailed(f"leaf {leaf} of {identifier} is not among its page images")
        return await self.image_at(identifier, image)

    async def full_text(self, identifier: str) -> str:
        """The item's whole OCR text: the compressed search text when there is one."""
        meta = await self.metadata(identifier)
        name = self.file_named(meta, "OCR Search Text")
        if name:
            data = (await self._item_file(identifier, name)).read_bytes()
            return gzip.decompress(data).decode("utf-8", errors="replace")
        name = self.file_named(meta, "DjVuTXT")
        if not name:
            raise ReaderFailed(f"{identifier} has no OCR text")
        return (await self._item_file(identifier, name)).read_text(
            encoding="utf-8", errors="replace"
        )

    async def search(self, query: str, fields: list[str], rows: int = 100) -> list[dict[str, Any]]:
        """An advanced search; results are cached by query."""
        key = hashlib.sha256(f"{query}|{fields}|{rows}".encode()).hexdigest()[:24]
        dest = self.cache_dir / "_search" / f"{key}.json"
        params = [("q", query), ("rows", str(rows)), ("output", "json")]
        params += [("fl[]", f) for f in fields]
        await self._get(f"{BASE}/advancedsearch.php?{urlencode(params)}", dest)
        return json.loads(dest.read_text(encoding="utf-8"))["response"]["docs"]


class OtherScanReader:
    """Another scan of the same edition, read through its own OCR text.

    The scan's whole text is aligned with the document (see
    `research_engine.services.ocr.pages`) and the page is the span that lines
    up with it; a page that does not line up is a failed reading for this
    reader, never a guess.
    """

    needs_image = False

    def __init__(
        self, archive: InternetArchive, identifier: str, *, name: str | None = None
    ) -> None:
        self.archive = archive
        self.identifier = identifier
        self.name = name or f"ia-other:{identifier}"
        self._text: str | None = None
        self._finder: tuple[str, Any] | None = None

    async def read(self, page: PageRequest) -> PageText:
        from research_engine.services.ocr.pages import PageFinder

        if page.span is None or not page.document:
            raise ReaderFailed("no base text to find the page by")
        if self._text is None:
            self._text = await self.archive.full_text(self.identifier)
        if self._finder is None or self._finder[0] is not page.document:
            self._finder = (page.document, PageFinder(page.document, self._text))
        span = self._finder[1].find(*page.span)
        if span is None:
            raise ReaderFailed(f"page not found in {self.identifier}")
        return PageText(raw=self._text[span[0] : span[1]], notes={"scan": self.identifier})
