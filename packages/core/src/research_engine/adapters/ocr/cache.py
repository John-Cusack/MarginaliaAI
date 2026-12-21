"""Readings of page images kept on disk, so a page is read once per reader.

A re-read is often run again on the same pages: to apply adjudications, to add
a reader, to read the next quotes of the same book. The engines are the slow
part (Kraken loads its model for every run, Tesseract takes seconds a page),
so each reading of an image is stored under a key made of the image's SHA-256
and the reader's signature (engine, version, model, settings). The same image
read by the same reader is never read twice; a new model reads afresh.

Readers that can read many pages in one run (`read_batch`, as Kraken can,
loading its model once) are given every page of a document ahead of time by
`prepare`; the rest read page by page and are stored as they go.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from research_engine.adapters.ocr import PageRequest, PageText

if TYPE_CHECKING:
    from pathlib import Path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class CachedReader:
    """Wrap an image reader so its readings are stored under ``root``."""

    needs_image = True

    def __init__(self, reader: Any, root: Path, signature: str) -> None:
        self.reader = reader
        self.name = reader.name
        self.root = root
        self.signature = signature
        self.hits = 0
        self.read_count = 0

    async def check(self) -> str:
        return await self.reader.check()

    def path(self, image: Path) -> Path:
        key = hashlib.sha256(f"{self.signature}\n{_digest(image)}".encode()).hexdigest()[:32]
        folder = re.sub(r"[^A-Za-z0-9._-]", "_", self.name)
        return self.root / folder / f"{key}.json"

    def load(self, image: Path) -> PageText | None:
        path = self.path(image)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        boxes = data.get("char_boxes")
        return PageText(
            raw=data["raw"],
            char_boxes=[tuple(b) if b else None for b in boxes] if boxes is not None else None,
            notes={**data.get("notes", {}), "cached": "yes"},
        )

    def store(self, image: Path, text: PageText) -> None:
        path = self.path(image)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_text(
            json.dumps(
                {
                    "reader": self.name,
                    "signature": self.signature,
                    "image": str(image),
                    "raw": text.raw,
                    "char_boxes": text.char_boxes,
                    "notes": text.notes,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(path)

    async def prepare(self, requests: list[PageRequest]) -> int:
        """Read in one run every requested image not read before; return how many."""
        batch = getattr(self.reader, "read_batch", None)
        if batch is None:
            return 0
        todo = sorted(
            {r.image for r in requests if r.image is not None and not self.path(r.image).is_file()}
        )
        if not todo:
            return 0
        results = await batch(todo)
        for image, text in results.items():
            self.store(image, text)
        self.read_count += len(results)
        return len(results)

    async def read(self, page: PageRequest) -> PageText:
        if page.image is not None:
            cached = self.load(page.image)
            if cached is not None:
                self.hits += 1
                return cached
        text = await self.reader.read(page)
        self.read_count += 1
        if page.image is not None:
            self.store(page.image, text)
        return text
