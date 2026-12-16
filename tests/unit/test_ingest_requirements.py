"""Which files this install can parse, said before the run instead of per failure."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from research_engine.modules import requirements

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _absent(*names: str):
    def find_spec(name: str):
        return None if name in names else object()

    return find_spec


def test_missing_extras_are_reported_once_per_suffix(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(requirements, "find_spec", _absent("pymupdf", "fitz", "docling"))
    for name in ("a.pdf", "b.PDF", "c.txt", "d.docx", "e.epub"):
        (tmp_path / name).write_text("x")

    missing = requirements.missing_support(requirements.files_under([tmp_path]))

    assert set(missing) == {".pdf", ".docx"}
    assert missing[".pdf"].extra == "documents"
    assert missing[".docx"].extra == "document-ai"


def test_installed_extras_report_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(requirements, "find_spec", lambda name: object())
    (tmp_path / "a.pdf").write_text("x")

    assert requirements.missing_support([tmp_path / "a.pdf"]) == {}


def test_the_description_groups_suffixes_by_extra(monkeypatch) -> None:
    missing = {
        ".pdf": requirements.DOCUMENTS_PDF,
        ".epub": requirements.DOCUMENTS_EPUB,
        ".docx": requirements.DOCUMENT_AI,
    }

    lines = requirements.describe_missing(missing)

    assert lines == [
        '.docx files need the document-ai extra: python -m pip install "marginalia-ai[document-ai]"',
        '.epub, .pdf files need the documents extra: python -m pip install "marginalia-ai[documents]"',
    ]


def test_files_under_walks_directories_and_keeps_files(tmp_path: Path) -> None:
    (tmp_path / "deep").mkdir()
    (tmp_path / "deep" / "b.md").write_text("x")
    (tmp_path / "a.txt").write_text("x")

    found = requirements.files_under([tmp_path / "a.txt", tmp_path / "deep", tmp_path / "none"])

    assert found == [tmp_path / "a.txt", tmp_path / "deep" / "b.md"]
