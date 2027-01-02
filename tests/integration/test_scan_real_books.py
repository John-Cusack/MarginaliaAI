"""`scan check` on the two books its limits were set on.

Their pages are in copyright, so the pictures are not in the repository. Run
where they are, with the scanner app's folder named:

    RE_TEST_SCANS=~/CZURScannerDoc uv run pytest tests/integration/test_scan_real_books.py

The faults below were found by eye before the check existed. About a minute a book.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

ROOT = Path(os.environ.get("RE_TEST_SCANS", "/nonexistent")).expanduser()
EARLY_CHURCH = ROOT / "2026_12_26_15_11_12"
PEACEABLE = ROOT / "2027_01_01_09_40_38"

pytestmark = pytest.mark.skipif(
    not (EARLY_CHURCH.is_dir() and PEACEABLE.is_dir() and shutil.which("tesseract")),
    reason="needs RE_TEST_SCANS and Tesseract",
)


async def _check(tmp_path: Path, source: Path, first: int, last: int):
    from research_engine.adapters.ocr.tesseract import TesseractReader
    from research_engine.services.scans.check import check_folder

    folder = tmp_path / "book"
    folder.mkdir()
    for n in range(first, last + 1):
        (folder / f"image{n:05d}.jpg").symlink_to(source / f"image{n:05d}.jpg")
    return await check_folder(folder, tmp_path / "data", TesseractReader(lang="eng"))


def _rescans(report) -> list[tuple[str, str | None]]:
    return [(f.kind, f.pages) for f in report.of("rescan")]


async def test_the_peaceable_kingdom(tmp_path) -> None:
    report = await _check(tmp_path, PEACEABLE, 1, 206)
    assert _rescans(report) == [
        ("missing", "xii–xiii"),
        ("cut", "56–57"),
        ("cut", "66–67"),
        ("cut", "72–73"),
        ("cut", "156–157"),
    ]
    for n in range(207, 217):
        name = f"image{n:05d}.jpg"
        (tmp_path / "book" / name).symlink_to(PEACEABLE / name)

    from research_engine.adapters.ocr.tesseract import TesseractReader
    from research_engine.services.scans.check import check_folder

    after = await check_folder(tmp_path / "book", tmp_path / "data", TesseractReader(lang="eng"))
    assert _rescans(after) == []
    assert after.pages == ["i–xxvi", "1–179"]


async def test_the_early_church_before_its_skipped_pages_were_added(tmp_path) -> None:
    report = await _check(tmp_path, EARLY_CHURCH, 60, 269)
    assert _rescans(report) == [
        ("missing", "100–101"),
        ("missing", "104–105"),
        ("missing", "112–113"),
        ("missing", "162–163"),
    ]


async def test_the_early_church_whole_folder(tmp_path) -> None:
    report = await _check(tmp_path, EARLY_CHURCH, 1, 279)
    assert _rescans(report) == []
    assert report.pages == ["1–215"]
