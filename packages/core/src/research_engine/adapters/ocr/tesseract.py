"""Tesseract 5 as a page reader, with word boxes.

Runs the `tesseract` program (never a Python binding) and reads its TSV
output, which gives every word with its box: the text for consensus, the
boxes for showing a judge where a dispute is.

For French print the `fra` model from tessdata_best is the one to use; the
`tessdata_dir` option points at a folder holding it when the system's
tessdata has only `eng`.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from research_engine.adapters.ocr import PageRequest, PageText, ReaderFailed, ReaderUnavailable

if TYPE_CHECKING:
    from research_engine.services.ocr.align import Box

INSTALL_HINT = (
    "Tesseract 5 is not installed. On Debian or Ubuntu: `sudo apt install tesseract-ocr`; "
    "on macOS: `brew install tesseract`. For French, put fra.traineddata from "
    "https://github.com/tesseract-ocr/tessdata_best in a folder and pass --tessdata-dir."
)


@dataclass(frozen=True)
class Word:
    """One word with its place on the picture, in pixels."""

    text: str
    left: int
    top: int
    width: int
    height: int
    #: Tesseract's own, 0 to 100.
    confidence: float
    #: Block, paragraph and line: the same for words on one line.
    line: tuple[int, int, int]


def parse_words(tsv: str) -> list[Word]:
    """Every word in Tesseract's TSV output, in reading order."""
    words = []
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5" or not cols[11].strip():
            continue
        left, top, width, height = (int(c) for c in cols[6:10])
        line = (int(cols[2]), int(cols[3]), int(cols[4]))
        words.append(Word(cols[11].strip(), left, top, width, height, float(cols[10]), line))
    return words


def parse_tsv(tsv: str) -> PageText:
    """Text and per-character boxes from Tesseract's TSV output."""
    raw: list[str] = []
    boxes: list[Box | None] = []
    last_line: tuple[str, str, str] | None = None
    last_block: str | None = None
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        word = cols[11].strip()
        if not word:
            continue
        block, par, line = cols[2], cols[3], cols[4]
        left, top, width, height = (int(c) for c in cols[6:10])
        key = (block, par, line)
        if last_line is not None:
            sep = " " if key == last_line else ("\n\n" if block != last_block else "\n")
            raw.append(sep)
            boxes.extend([None] * len(sep))
        box = (left, top, left + width, top + height)
        raw.append(word)
        boxes.extend([box] * len(word))
        last_line, last_block = key, block
    return PageText(raw="".join(raw), char_boxes=boxes)


class TesseractReader:
    needs_image = True

    def __init__(
        self,
        *,
        lang: str = "fra",
        psm: int = 3,
        tessdata_dir: Path | None = None,
        executable: str = "tesseract",
        timeout: float = 300.0,
        name: str | None = None,
    ) -> None:
        self.lang = lang
        self.psm = psm
        self.tessdata_dir = tessdata_dir
        self.executable = executable
        self.timeout = timeout
        self.name = name or f"tesseract-{lang}"

    def settings(self) -> str:
        models = []
        if self.tessdata_dir is not None:
            for code in self.lang.split("+"):
                model = Path(self.tessdata_dir) / f"{code}.traineddata"
                if model.is_file():
                    models.append(f"{model.name}:{model.stat().st_size}")
        return f"lang={self.lang} psm={self.psm} models={','.join(models) or 'system'}"

    def _base_args(self) -> list[str]:
        args = [self.executable]
        if self.tessdata_dir is not None:
            args += ["--tessdata-dir", str(self.tessdata_dir)]
        return args

    async def check(self) -> str:
        """Raise `ReaderUnavailable` unless the program and language are here."""
        if shutil.which(self.executable) is None:
            raise ReaderUnavailable(INSTALL_HINT)
        proc = await asyncio.create_subprocess_exec(
            *self._base_args(),
            "--list-langs",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        langs = {line.strip() for line in out.decode(errors="replace").splitlines()[1:]}
        missing = [code for code in self.lang.split("+") if code not in langs]
        if missing:
            where = self.tessdata_dir or "the system tessdata folder"
            raise ReaderUnavailable(
                f"Tesseract has no {', '.join(missing)} model in {where}. {INSTALL_HINT}"
            )
        version = await asyncio.create_subprocess_exec(
            self.executable,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        text, _ = await version.communicate()
        return text.decode(errors="replace").splitlines()[0].strip()

    def command(self, image: Path) -> list[str]:
        # TSV is asked for by variable, not by the ``tsv`` config file: that file
        # lives in the system tessdata folder, which --tessdata-dir replaces.
        return [
            *self._base_args(),
            str(image),
            "stdout",
            "-l",
            self.lang,
            "--psm",
            str(self.psm),
            "-c",
            "tessedit_create_tsv=1",
            "-c",
            "tessedit_create_txt=0",
        ]

    async def read(self, page: PageRequest) -> PageText:
        if page.image is None:
            raise ReaderFailed("no page image")
        proc = await asyncio.create_subprocess_exec(
            *self.command(page.image),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
        except TimeoutError as exc:
            proc.kill()
            raise ReaderFailed(f"tesseract took longer than {self.timeout:.0f} s") from exc
        if proc.returncode != 0:
            raise ReaderFailed(err.decode(errors="replace").strip()[:300] or "tesseract failed")
        text = parse_tsv(out.decode("utf-8", errors="replace"))
        if not text.raw.strip():
            raise ReaderFailed("tesseract read no text")
        text.notes = {"lang": self.lang, "psm": str(self.psm)}
        return text

    async def words(self, png: bytes) -> list[Word]:
        """The words on a picture held in memory; none is an answer, not a failure.

        One thread per program: whoever reads a book runs several at once, and
        Tesseract's own threads only get in each other's way.
        """
        proc = await asyncio.create_subprocess_exec(
            *self.command(Path("stdin")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(png), self.timeout)
        except TimeoutError as exc:
            proc.kill()
            raise ReaderFailed(f"tesseract took longer than {self.timeout:.0f} s") from exc
        if proc.returncode != 0:
            raise ReaderFailed(err.decode(errors="replace").strip()[:300] or "tesseract failed")
        return parse_words(out.decode("utf-8", errors="replace"))
