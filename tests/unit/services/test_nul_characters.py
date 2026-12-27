"""Removing NUL from a document leaves its pages and sections where they were."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from research_engine.services.ingestion.nul_characters import NUL, without_nul
from research_engine.services.ingestion.orchestrator import IngestionOrchestrator

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _paper(pages: int = 6, nuls_per_page: int = 40) -> tuple[str, dict]:
    """One section a page, each page opening with its own heading and losing NULs."""
    text, page_table, sections = "", [], []
    for number in range(1, pages + 1):
        start = len(text)
        body = f"B.{number} LEMMA {number}\n\n" + (
            f"Sentence on page {number} about the bound. " * 20
        )
        text += body.replace("bound", f"bo{NUL}und", nuls_per_page) + "\n\n"
        page_table.append({"char_start": start, "page": number})
        sections.append(
            {
                "char_start": start,
                "char_end": len(text),
                "heading": f"B.{number} LEMMA{NUL} {number}",
                "level": 1,
                "page": number,
            }
        )
    return text, {"pages": page_table, "sections": sections, "page_count": pages}


def test_every_page_and_section_keeps_its_own_text() -> None:
    text, metadata = _paper()
    clean, moved = without_nul(text, metadata)

    assert NUL not in clean
    for before, after in zip(metadata["sections"], moved["sections"], strict=True):
        original = text[before["char_start"] : before["char_end"]]
        assert clean[after["char_start"] : after["char_end"]] == original.replace(NUL, "")
    for page in moved["pages"]:
        assert clean[page["char_start"] :].startswith(f"B.{page['page']} LEMMA")
    assert moved["sections"][-1]["char_end"] == len(clean)


def test_a_nul_on_the_boundary_itself() -> None:
    text = f"one{NUL}{NUL}two"
    clean, moved = without_nul(
        text,
        {
            "pages": [
                {"char_start": 0, "page": 1},
                {"char_start": 3, "page": 2},
                {"char_start": 5, "page": 3},
            ]
        },
    )

    assert clean == "onetwo"
    assert [page["char_start"] for page in moved["pages"]] == [0, 3, 3]


def test_strings_in_the_metadata_lose_theirs_and_the_original_is_untouched() -> None:
    text, metadata = _paper()
    before = copy.deepcopy(metadata)
    _, moved = without_nul(text, metadata)

    assert moved["sections"][0]["heading"] == "B.1 LEMMA 1"
    assert metadata == before


def test_a_document_without_nul_is_unchanged() -> None:
    text, metadata = "plain text", {"pages": [{"char_start": 0, "page": 1}], "sections": None}
    assert without_nul(text, metadata) == (text, metadata)


@pytest.mark.asyncio
async def test_ingest_cuts_passages_where_sections_start(tmp_path: Path) -> None:
    text, metadata = _paper()

    class Module:
        id, version = "docling", "1.0"

        def default_document_type(self) -> str:
            return "report"

        def default_chunker(self) -> str:
            return "structural"

        async def parse(self, path: Path) -> tuple[str, str, dict]:
            return text, f"A{NUL} paper", metadata

    class Runs:
        async def add_item(self, *args: object, **kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(id=uuid4())

        async def update_item(self, *args: object, **kwargs: object) -> None:
            return None

    class Docs:
        async def find_by_hash(self, *args: object) -> None:
            return None

    class Dispatcher:
        async def dispatch(self, *args: object) -> Module:
            return Module()

    stored: dict = {}

    async def store(**kwargs: object) -> tuple:
        stored.update(kwargs)
        return SimpleNamespace(id=uuid4()), kwargs["passage_drafts"], False, 0

    orchestrator = IngestionOrchestrator(
        docs=Docs(),
        passages=object(),
        embedding=object(),
        ingestion_runs=Runs(),
        dispatcher=Dispatcher(),
        engine=object(),
    )
    orchestrator._store_file_document = store  # type: ignore[method-assign]  # noqa: SLF001
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF")
    stats = {"ok": 0, "skipped": 0, "failed": 0, "embedding_gaps": 0}
    await orchestrator._ingest_one(uuid4(), source, None, stats)  # noqa: SLF001

    assert stats["ok"] == 1
    assert stored["title"] == "A paper"
    opening = [p for p in stored["passage_drafts"] if p.text.startswith("B.")]
    assert [p.text[:9] for p in opening] == [f"B.{n} LEMMA" for n in range(1, 7)]
    for passage in stored["passage_drafts"]:
        assert f"on page {passage.locator['page']} about" in passage.text
        assert stored["full_text"][passage.char_start : passage.char_end] == passage.text
