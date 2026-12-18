"""lookup_entry against Postgres: the marks come off in the database too.

The unit suite covers which headings count as the word's entry. This covers the
query that has to find them first, among headings stored in whatever Unicode
form their book used.
"""

from __future__ import annotations

import unicodedata
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.repositories.document_texts import (
    PGDocumentTextRepo,
)
from research_engine.adapters.storage.postgres.repositories.documents import PGDocumentRepo
from research_engine.adapters.storage.postgres.repositories.nodes import PGDocumentNodeRepo
from research_engine.domain.nodes import build_node_tree
from research_engine.mcp.tools import lookup_entry, read_node
from research_engine.services.entries import EntryLookup

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.testing import Corpus

pytestmark = [pytest.mark.integration]


def _container(engine: AsyncEngine) -> SimpleNamespace:
    nodes = PGDocumentNodeRepo(engine)
    return SimpleNamespace(
        entry_lookup=EntryLookup(nodes, PGDocumentRepo(engine)),
        document_nodes_repo=nodes,
        document_texts_repo=PGDocumentTextRepo(engine),
    )


async def _store(
    engine: AsyncEngine, corpus: Corpus, title: str, entries: list[tuple[str, str]],
    abbreviated: str = "",
) -> str:
    """A reference work: one heading and body per entry. Returns its source."""
    source = f"test:{uuid4()}"
    doc_id = await corpus.add_document(
        title=title, source=source, metadata={"abbreviated_title": abbreviated}
    )
    text, sections = "", []
    for heading, body in entries:
        start = len(text)
        text += f"{heading}, {body}\n\n"
        sections.append({"char_start": start, "char_end": len(text) - 2,
                         "level": 1, "heading": heading})
    async with transaction(engine) as tx:
        await PGDocumentTextRepo(engine).put(tx, doc_id, text, "test", "1.0")
        await PGDocumentNodeRepo(engine).insert_many(
            tx, doc_id, build_node_tree(sections, text_length=len(text), title=title)
        )
    return source


@pytest.fixture
async def shelf(engine: AsyncEngine, corpus: Corpus):
    """Two lexicons under titles no real corpus has, so it can be a live one."""
    tag = f"Zqx{uuid4().hex[:8]}"
    await _store(engine, corpus, f"{tag} Greek Lexicon", [
        ("φῐλέω", "love"),
        ("φῐλία", "affectionate regard, friendship"),
        ("✪ φῐλος", "beloved, dear"),
        ("φιλιάζω", "to be a friend"),
        ("ᾅδης", "the nether world"),
    ], abbreviated=f"{tag}L")
    await _store(engine, corpus, f"{tag} Hebrew Lexicon", [
        (unicodedata.normalize("NFD", "מִשְׁפָּט"), "judgment"),
        ("אָהַב1", "to love"),
    ])
    return tag


@pytest.mark.parametrize(
    ("typed", "body"),
    [
        ("φιλία", "affectionate regard"),
        ("φιλια", "affectionate regard"),
        (unicodedata.normalize("NFD", "φιλία"), "affectionate regard"),
        ("ΦΙΛΙΑ", "affectionate regard"),
        ("φίλος", "beloved"),
        ("φίλοσ", "beloved"),
        ("Ἅιδης", None),  # iota written beside, not beneath: another spelling
        ("ἅδης", "the nether world"),
        ("משפט", "judgment"),
        ("אהב", "to love"),
    ],
)
async def test_one_entry_answers_each_spelling(
    engine: AsyncEngine, shelf: str, typed: str, body: str | None
) -> None:
    out = await lookup_entry.handler(_container(engine), headword=typed, work=shelf)
    if body is None:
        assert out["status"] == "no_entry"
        return
    [entry] = out["entries"]
    assert entry["match"] == "headword"
    assert body in entry["text"]
    assert entry["breadcrumb"] == [entry["work"], entry["heading"]]


async def test_a_cut_entry_can_be_read_on(engine: AsyncEngine, shelf: str) -> None:
    container = _container(engine)
    out = await lookup_entry.handler(container, headword="φιλία", work=shelf, max_chars=5)
    [entry] = out["entries"]
    assert entry["truncated"] and len(entry["text"]) == 5
    whole = await read_node.handler(container, node_id=entry["node_id"])
    assert len(whole["text"]) == entry["char_length"]


async def test_a_work_is_named_by_words_abbreviation_or_source(
    engine: AsyncEngine, shelf: str
) -> None:
    container = _container(engine)
    for work in (f"greek {shelf}", f"{shelf}L"):
        out = await lookup_entry.handler(container, headword="φιλία", work=work)
        assert out["works_matched"] == [f"{shelf} Greek Lexicon"], work
    [entry] = out["entries"]
    by_source = await lookup_entry.handler(container, headword="φιλία", work=entry["source"])
    assert by_source["total"] == 1


async def test_a_wildcard_in_the_work_is_just_a_character(
    engine: AsyncEngine, shelf: str
) -> None:
    out = await lookup_entry.handler(_container(engine), headword="φιλία", work=f"{shelf}%Greek")
    assert out["status"] == "work_not_stored"


async def test_the_books_own_title_is_not_an_entry(engine: AsyncEngine, shelf: str) -> None:
    out = await lookup_entry.handler(_container(engine), headword="Greek Lexicon", work=shelf)
    assert out["status"] == "no_entry"


async def test_a_crowd_of_near_misses_does_not_push_out_the_entry(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    """Short headings that happen to hold the letters used to fill the limit."""
    tag = f"Zqx{uuid4().hex[:8]}"
    await _store(engine, corpus, f"{tag} Dictionary", [
        ("Lo, five", "not it"),
        ("LOVE (NT and Early Jewish Literature)", "it"),
        ("φιλ. ιδία", "not it"),
        ("✪ φῐλία (Ep. and Ion. φιλίη)", "it"),
    ])
    nodes = PGDocumentNodeRepo(engine)
    for letters, heading in (("love", "LOVE (NT"), ("φιλια", "✪ φῐλία")):
        [first] = await nodes.find_by_heading_letters(letters, work=tag, limit=1)
        assert first.node.title.startswith(heading)
