"""`scan check` on made-up pages: the pictures are drawn, the reader is a stand-in.

No page of a real book is in the repository. The stand-in "reads" a picture by
looking up what was drawn on it, so these tests need no Tesseract.
"""

from __future__ import annotations

import hashlib
import json
import random
from typing import TYPE_CHECKING

import pytest

cv2 = pytest.importorskip("cv2")
import numpy as np  # noqa: E402

from research_engine.adapters.ocr.tesseract import Word  # noqa: E402
from research_engine.domain.errors import ConfigurationError  # noqa: E402
from research_engine.services.scans import pictures  # noqa: E402
from research_engine.services.scans.check import check_folder, manifest_dir  # noqa: E402

if TYPE_CHECKING:
    from pathlib import Path

WIDTH, HEIGHT = 700, 1000


class DrawnPages:
    """Draws pages into a folder and then plays the reader for them."""

    name = "drawn"

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir()
        self.known: dict[str, list[Word]] = {}
        self.reads = 0
        self.taken = 0

    def settings(self) -> str:
        return "v1"

    async def words(self, png: bytes) -> list[Word]:
        self.reads += 1
        return self.known[hashlib.sha256(png).hexdigest()]

    def page(
        self,
        number: str | None,
        *,
        text: int | None = None,
        shift: int = 0,
        blur: float = 0,
        finger: bool = False,
        width: int = WIDTH,
        blank: bool = False,
    ) -> str:
        """Take a picture. *text* seeds the words: the same seed, the same page."""
        self.taken += 1
        rng = random.Random(text if text is not None else f"page {number} {self.taken}")
        image = np.full((HEIGHT, width, 3), 235, np.uint8)
        # No two pictures of a camera are the same to the byte.
        image[self.taken % HEIGHT, 0] = 200
        words: list[Word] = []

        def put(word: str, x: int, y: int, line: int) -> int:
            size = 11 * len(word)
            left, right = max(0, x), min(width, x + size)
            if right - left > 8:
                cv2.putText(image, word, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (20, 20, 20), 2)
                words.append(Word(word, left, y - 16, right - left, 20, 95.0, (1, 1, line)))
            return x + size + 12

        if number:
            put(number, 330, 40, 0)
        for line in range(0 if blank else 25):
            x = 60 + shift
            for _ in range(7):
                x = put("".join(rng.choices("abdeghknop", k=5)), x, 100 + 34 * line, line + 1)
        if finger:
            cv2.rectangle(image, (200, 400), (500, 620), (120, 140, 205), -1)
        if blur:
            image = cv2.GaussianBlur(image, (0, 0), blur)
        name = f"image{self.taken:05d}.png"
        cv2.imwrite(str(self.folder / name), image)
        png, _ = pictures.for_reader(pictures.load(self.folder / name))
        self.known[hashlib.sha256(png).hexdigest()] = words
        return name


@pytest.fixture
def book(tmp_path: Path) -> DrawnPages:
    return DrawnPages(tmp_path / "scans")


async def run(book: DrawnPages, tmp_path: Path):
    return await check_folder(book.folder, tmp_path / "data", book, workers=4)


def manifest(book: DrawnPages, tmp_path: Path) -> dict:
    path = manifest_dir(tmp_path / "data", book.folder) / "book.json"
    return json.loads(path.read_text())


def found(report, severity: str) -> list[tuple[str, str | None]]:
    return [(f.kind, f.pages) for f in report.of(severity)]


async def test_a_good_scan_has_nothing_to_rescan(book, tmp_path) -> None:
    for n in range(1, 13):
        book.page(str(n))
    report = await run(book, tmp_path)
    assert report.findings == []
    assert report.pages == ["1–12"]
    assert (report.labels_read, report.labels_inferred) == (12, 0)


async def test_missing_cut_and_repeated_pages_are_told_apart(book, tmp_path) -> None:
    for n in range(1, 5):
        book.page(str(n))
    for n in range(7, 20):
        # The book lay askew: the left page's lines run into the seam.
        book.page(str(n), text=n, shift=200 if n == 10 else 0)
        if n == 15:
            book.page("14", text=14)
            book.page("15", text=15)
    report = await run(book, tmp_path)
    assert found(report, "rescan") == [("missing", "5–6"), ("cut", "10–11")]
    assert found(report, "ignored") == [("duplicate", "14–15")]
    assert report.of("look") == []


async def test_rescans_added_to_the_folder_settle_the_list(book, tmp_path) -> None:
    for n in (*range(1, 5), *range(7, 20)):
        book.page(str(n), shift=200 if n == 10 else 0)
    assert found(await run(book, tmp_path), "rescan")
    first_reads = book.reads

    for n in (5, 6, 10, 11):
        book.page(str(n))
    report = await run(book, tmp_path)
    assert report.of("rescan") == []
    assert report.pages == ["1–19"]
    assert found(report, "ignored") == [("replaced", "10–11")]
    # Only the new pictures were read.
    assert book.reads == first_reads + 4

    pages = {p["image"]: p for p in manifest(book, tmp_path)["pages"]}
    assert pages["image00008.png"]["label"] == "10"
    assert pages["image00008.png"]["replaced_by"] == "image00020.png"


async def test_blurred_covered_and_blank_pages(book, tmp_path) -> None:
    for n in range(1, 13):
        book.page(
            None if n == 9 else str(n), blur=2.0 if n == 4 else 0, finger=n == 6, blank=n == 9
        )
    report = await run(book, tmp_path)
    assert found(report, "look") == [("blurred", "4"), ("covered", "6")]
    assert found(report, "ignored") == [("blank", "9")]


async def test_two_page_pictures_are_set_aside_and_said_so(book, tmp_path) -> None:
    for _ in range(8):
        book.page(None, width=1500)
    report = await run(book, tmp_path)
    (finding,) = report.findings
    assert (finding.severity, finding.kind) == ("look", "two_pages")
    assert "Curved Books" in finding.message


async def test_an_operators_word_is_kept(book, tmp_path) -> None:
    for n in range(1, 9):
        book.page(str(n))
    book.page(None)
    await run(book, tmp_path)
    path = manifest_dir(tmp_path / "data", book.folder) / "book.json"
    data = json.loads(path.read_text())
    data["title"] = "A Title"
    data["pages"][0] |= {"label_from": "operator", "dropped": "the cover"}
    data["pages"][8] |= {"label_from": "operator", "label": "12"}
    path.write_text(json.dumps(data))

    report = await run(book, tmp_path)
    after = manifest(book, tmp_path)
    assert after["title"] == "A Title"
    assert after["pages"][0]["dropped"] == "the cover"
    assert after["pages"][8]["label"] == "12"
    assert ("missing", "9–11") in found(report, "rescan")


async def test_an_operators_number_holds_for_a_page_that_looks_repeated(book, tmp_path) -> None:
    for n in range(1, 8):
        book.page(str(n), text=n)
    # The same form printed twice in the book, the second time without a number.
    book.page(None, text=7)
    report = await run(book, tmp_path)
    assert found(report, "ignored") == [("duplicate", "7")]
    path = manifest_dir(tmp_path / "data", book.folder) / "book.json"
    data = json.loads(path.read_text())
    data["pages"][7] = {
        "image": data["pages"][7]["image"],
        "sha256": data["pages"][7]["sha256"],
        "label": "8",
        "label_from": "operator",
    }
    path.write_text(json.dumps(data))
    report = await run(book, tmp_path)
    assert report.pages == ["1–8"]
    assert report.findings == []


async def test_a_broken_manifest_is_never_written_over(book, tmp_path) -> None:
    book.page("1")
    path = manifest_dir(tmp_path / "data", book.folder) / "book.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"pages": [')
    with pytest.raises(ConfigurationError, match="cannot be read"):
        await run(book, tmp_path)
    assert path.read_text() == '{"pages": ['


async def test_readings_kept_by_another_version_are_done_again(book, tmp_path) -> None:
    for n in range(1, 4):
        book.page(str(n))
    await run(book, tmp_path)
    cache = manifest_dir(tmp_path / "data", book.folder) / "readings.json"
    for stale in ('{"key": "1|old", "pictures": {"x": {}}}', "{", "[]"):
        cache.write_text(stale)
        assert (await run(book, tmp_path)).pages == ["1–3"]
    assert book.reads == 12


async def test_the_scan_folder_is_only_read(book, tmp_path) -> None:
    for n in range(1, 6):
        book.page(str(n))

    def state() -> dict[str, tuple[bytes, int]]:
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in book.folder.iterdir()}

    before = state()
    await run(book, tmp_path)
    assert state() == before


async def test_a_file_that_is_no_picture_is_named(book, tmp_path) -> None:
    book.page("1")
    (book.folder / "image00002.jpg").write_bytes(b"not a picture")
    with pytest.raises(ValueError, match=r"image00002\.jpg"):
        await run(book, tmp_path)


async def test_an_empty_folder_says_so(book, tmp_path) -> None:
    with pytest.raises(ConfigurationError, match="no pictures"):
        await run(book, tmp_path)


async def test_without_the_extra_the_install_command_is_given(
    book, tmp_path, monkeypatch
) -> None:
    book.page("1")
    monkeypatch.setitem(__import__("sys").modules, "cv2", None)
    with pytest.raises(ConfigurationError, match=r"marginalia-ai\[scan\]"):
        await run(book, tmp_path)
