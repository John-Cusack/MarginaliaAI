"""Stored page labels: found by the health check, corrected by the repair."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.repositories.document_texts import (
    PGDocumentTextRepo,
)
from research_engine.adapters.storage.postgres.repositories.passages import PGPassageRepo
from research_engine.adapters.storage.postgres.schema import documents, passages
from research_engine.services.diagnostics.corpus_check import CorpusChecker
from research_engine.services.ingestion.page_labels import PageLabelService

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.testing import Corpus

pytestmark = pytest.mark.asyncio

PAGES = [
    {"char_start": 0, "page": 150},
    {"char_start": 100, "page": 151},
    {"char_start": 200, "page": 152},
]


async def _mislabelled_book(engine: AsyncEngine, corpus: Corpus) -> tuple[UUID, list[UUID]]:
    """Three passages from one section, all labelled with its first page."""
    doc = await corpus.add_document(metadata={"pages": PAGES, "author": "Sider"})
    ids = [
        await corpus.add_passage(doc, "x" * 60, position=0, char_start=0),
        await corpus.add_passage(doc, "y" * 60, position=1, char_start=70),
        await corpus.add_passage(doc, "z" * 60, position=2, char_start=210),
    ]
    async with engine.begin() as conn:
        for part, pid in enumerate(ids, 1):
            await conn.execute(
                passages.update()
                .where(passages.c.id == pid)
                .values(locator={"heading": "Afterword", "page": 150, "section_part": part})
            )
    return doc, ids


async def _locators(engine: AsyncEngine, ids: list[UUID]) -> list[dict]:
    async with engine.connect() as conn:
        rows = dict(
            (
                await conn.execute(
                    sa.select(passages.c.id, passages.c.locator).where(passages.c.id.in_(ids))
                )
            ).all()
        )
    return [rows[pid] for pid in ids]


async def _flagged(engine: AsyncEngine) -> tuple[int, list[str]]:
    report = await CorpusChecker(engine).run(sample_size=1000)
    check = next(c for c in report.checks if c.name == "passage_page_is_its_own")
    assert not check.skipped
    return check.count, check.samples


async def test_the_repair_gives_each_passage_its_own_page(engine, corpus):
    doc, ids = await _mislabelled_book(engine, corpus)

    report = await PageLabelService(engine, PGPassageRepo(engine)).repair([doc])

    assert await _locators(engine, ids) == [
        {"heading": "Afterword", "page": 150, "section_part": 1},
        {"heading": "Afterword", "page": 150, "page_end": 151, "section_part": 2},
        {"heading": "Afterword", "page": 152, "section_part": 3},
    ]
    assert (report.pages_corrected, report.ends_added, report.furthest) == (1, 1, 2)


async def test_a_dry_run_counts_and_writes_nothing(engine, corpus):
    doc, ids = await _mislabelled_book(engine, corpus)
    before = await _locators(engine, ids)

    report = await PageLabelService(engine, PGPassageRepo(engine)).repair([doc], dry_run=True)

    assert report.pages_corrected == 1
    assert await _locators(engine, ids) == before


async def test_a_second_run_finds_nothing_to_do(engine, corpus):
    doc, _ = await _mislabelled_book(engine, corpus)
    service = PageLabelService(engine, PGPassageRepo(engine))
    await service.repair([doc])

    again = await service.repair([doc])

    assert (again.documents_examined, again.documents_corrected) == (1, 0)


async def test_a_page_count_is_not_mistaken_for_a_page_table(engine, corpus):
    doc = await corpus.add_document(metadata={"pages": 216})
    await corpus.add_passage(doc, "text")

    report = await PageLabelService(engine, PGPassageRepo(engine)).repair([doc])

    assert report.documents_examined == 0
    await _flagged(engine)


async def test_the_health_check_finds_the_wrong_page_and_only_that(engine, corpus):
    before, _ = await _flagged(engine)
    doc, ids = await _mislabelled_book(engine, corpus)

    count, samples = await _flagged(engine)

    assert count == before + 1
    if before == 0:
        assert samples == [str(ids[2])]

    await PageLabelService(engine, PGPassageRepo(engine)).repair([doc])
    assert (await _flagged(engine))[0] == before


async def _book_missing_page_two(engine, corpus, tmp_path, numbers=("", "", "")):
    """A real three-page PDF whose stored table goes from page 1 to page 3."""
    pymupdf = pytest.importorskip("pymupdf")
    printed = [" ".join(f"p{n}w{i}" for i in range(40)) for n in (1, 2, 3)]
    path = tmp_path / "book.pdf"
    with pymupdf.open() as pdf:
        for text, number in zip(printed, numbers, strict=True):
            page = pdf.new_page()
            page.insert_textbox((50, 50, 500, 700), text)
            if number:
                page.insert_text((280, 780), number)
        pdf.save(path)
    text = f"{printed[0]} {printed[1]}\n\n{printed[2]}"
    doc = await corpus.add_document(
        source=str(path),
        metadata={
            "author": "Nibley",
            "pages": [
                {"char_start": 0, "page": 1},
                {"char_start": text.index("p3w0"), "page": 3},
            ],
        },
    )
    async with transaction(engine) as tx:
        await PGDocumentTextRepo(engine).put(tx, doc, text, "test", "1.0")
    at = text.index("p2w5 ")
    pid = await corpus.add_passage(doc, text[at : at + 60], char_start=at)
    return doc, pid, path, text


async def _set_hash(engine, doc, digest: bytes) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            documents.update().where(documents.c.id == doc).values(content_hash=digest)
        )


async def _metadata(engine, doc) -> dict:
    async with engine.connect() as conn:
        return (
            await conn.execute(sa.select(documents.c.metadata).where(documents.c.id == doc))
        ).scalar_one()


async def test_a_page_missing_from_the_table_is_read_from_the_pdf(engine, corpus, tmp_path):
    doc, pid, path, text = await _book_missing_page_two(engine, corpus, tmp_path)
    await _set_hash(engine, doc, hashlib.sha256(path.read_bytes()).digest())
    service = PageLabelService(engine, PGPassageRepo(engine))

    trial = await service.repair([doc], dry_run=True, from_source=True)
    assert (trial.breaks_corrected, trial.pages_corrected) == (1, 1)
    assert len((await _metadata(engine, doc))["pages"]) == 2

    await service.repair([doc], from_source=True)

    metadata = await _metadata(engine, doc)
    assert metadata["author"] == "Nibley"
    assert metadata["pages"][1] == {"char_start": text.index("p2w0"), "page": 2}
    assert (await _locators(engine, [pid]))[0]["page"] == 2


async def test_a_pdf_changed_since_is_not_believed(engine, corpus, tmp_path):
    doc, _, _, _ = await _book_missing_page_two(engine, corpus, tmp_path)
    before = await _metadata(engine, doc)

    report = await PageLabelService(engine, PGPassageRepo(engine)).repair(
        [doc], from_source=True
    )

    assert (report.sources_unusable, report.sources_read) == (1, 0)
    assert await _metadata(engine, doc) == before


async def test_the_printed_numbers_are_added_to_a_stored_book(engine, corpus, tmp_path):
    doc, pid, path, _ = await _book_missing_page_two(
        engine, corpus, tmp_path, numbers=("64", "65", "66")
    )
    await _set_hash(engine, doc, hashlib.sha256(path.read_bytes()).digest())
    service = PageLabelService(engine, PGPassageRepo(engine))

    trial = await service.repair([doc], dry_run=True, from_source=True)
    assert (trial.documents_printed, trial.printed_added) == (1, 1)
    assert "label" not in (await _metadata(engine, doc))["pages"][0]

    await service.repair([doc], from_source=True)

    table = (await _metadata(engine, doc))["pages"]
    assert [(b["page"], b["label"]) for b in table] == [(1, "64"), (2, "65"), (3, "66")]
    locator = (await _locators(engine, [pid]))[0]
    assert (locator["page"], locator["page_label"]) == (2, "65")

    again = await service.repair([doc], from_source=True)
    assert (again.documents_printed, again.documents_corrected) == (0, 0)
