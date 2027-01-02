"""The `scan` command, the CZUR folder, and the reader's word boxes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from typer.testing import CliRunner

from research_engine.adapters.ocr import ReaderUnavailable
from research_engine.adapters.ocr.tesseract import TesseractReader, parse_words
from research_engine.adapters.scans.czur import latest_scan_folder
from research_engine.cli.main import app

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def _session(root: Path, name: str, pictures: int = 1) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    for n in range(pictures):
        (folder / f"image{n + 1:05d}.jpg").touch()
    return folder


def test_the_newest_session_with_pictures_is_the_default(tmp_path) -> None:
    _session(tmp_path, "2026_12_26_15_11_12")
    newest = _session(tmp_path, "2027_01_01_09_40_38")
    _session(tmp_path, "2027_01_02_08_00_00", pictures=0)
    _session(tmp_path, "sane_bak")
    assert latest_scan_folder(tmp_path) == newest


def test_no_scanner_app_no_folder(tmp_path) -> None:
    assert latest_scan_folder(tmp_path / "none") is None


def test_a_folder_that_is_not_there(tmp_path) -> None:
    result = runner.invoke(app, ["scan", "check", str(tmp_path / "gone")])
    assert result.exit_code == 2


def test_a_missing_tesseract_is_reported_with_how_to_install_it(tmp_path, monkeypatch) -> None:
    async def absent(self) -> str:
        raise ReaderUnavailable("Tesseract 5 is not installed. Install it.")

    monkeypatch.setattr(TesseractReader, "check", absent)
    folder = _session(tmp_path, "book")
    result = runner.invoke(app, ["scan", "check", str(folder)])
    assert result.exit_code == 1
    assert "Tesseract 5 is not installed" in result.output
    assert "Traceback" not in result.output


def test_words_keep_their_line_and_place() -> None:
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    rows = [
        "4\t1\t1\t1\t1\t0\t10\t10\t90\t12\t-1\t",
        "5\t1\t1\t1\t1\t1\t10\t10\t40\t12\t96.5\tSocial",
        "5\t1\t1\t1\t2\t1\t10\t30\t40\t12\t31\t\"",
        "5\t1\t1\t1\t2\t2\t60\t30\t40\t12\t90\t ",
    ]
    first, second = parse_words("\n".join([header, *rows]))
    assert (first.text, first.left, first.confidence, first.line) == ("Social", 10, 96.5, (1, 1, 1))
    assert second.line == (1, 1, 2)
