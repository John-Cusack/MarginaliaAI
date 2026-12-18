"""A typed word finds the entry however the book prints its headword.

The headings here are the ones stored for these works. Asking for φιλία found
nothing in LSJ by keyword, because LSJ prints φῐλία, and the assistant went to
Logos for an entry that was on the laptop.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from research_engine.domain.nodes import DocumentNode, TitledNode
from research_engine.mcp.tools import lookup_entry
from research_engine.services.entries import EntryLookup, fold, match_heading, words

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("typed", "printed"),
    [
        ("φιλία", "φῐλία"),
        ("φιλια", "φιλία"),
        ("ΦΙΛΙΑ", "φιλία"),
        ("ἀντίτυπος", "✪ ἀντίτῠπος"),
        ("φίλημα", "φίλημα [ῐ]"),
        ("κόσμος", "κόσμος -ου"),
        ("φίλος", "† φίλος"),
        ("λόγος", "ΛΌΓΟΣ"),
        ("ἀδεισιδαιμονία", "ἀδεισιδαι-μονία"),
        ("משפט", "מִשְׁפָּט"),
        ("אָהַב", "אהב1"),
        ("covenant", "COVENANT (Heb. בְּרִית)"),
        ("ᾅδης", "ᾍδης"),
    ],
)
def test_the_printed_headword_answers_the_typed_word(typed: str, printed: str) -> None:
    assert match_heading(words(typed), printed) == "headword"


def test_a_word_in_a_family_heading_is_listed_not_headed() -> None:
    family = "φιλέω G5797 (phileō), to be fond of, love; φιλία G5802 (philia), friendship"
    assert match_heading(words("φιλέω"), family) == "headword"
    assert match_heading(words("φιλία"), family) == "listed"
    assert match_heading(words("philia"), family) == "listed"


def test_only_whole_words_match() -> None:
    assert match_heading(words("φιλία"), "φιλιάζω") is None
    assert match_heading(words("φιλ"), "φιλία") is None
    assert match_heading(words("love"), "Beloved") is None


def test_a_phrase_matches_as_a_phrase() -> None:
    assert match_heading(words("Son of Man"), "SON OF MAN") == "headword"
    assert match_heading(words("Son of Man"), "The Son of Man in Daniel") == "listed"
    assert match_heading(words("Son of Man"), "Man, Son of") is None


def test_folding_leaves_the_letters_alone() -> None:
    assert fold("ᾠδή") == "ωδη"
    assert words("12 — [ ]") == ()


# ── Ranking, duplicates, nesting ─────────────────────────────────────────────


def _node(
    title: str, *, document: UUID, path: str = "r.n0", article: str | None = None,
    work: str = "A Lexicon", source: str = "logos:LLS:A", age_days: int = 0,
) -> TitledNode:
    return TitledNode(
        node=DocumentNode(
            id=uuid4(), document_id=document, parent_id=None, path=path,
            depth=path.count("."), position=0, node_type="section", title=title,
            char_start=0, char_end=10, created_at=NOW,
            metadata={"article_id": article} if article else {},
        ),
        work=work, source=source, ingested_at=NOW - timedelta(days=age_days),
    )


class _Nodes:
    def __init__(self, *found: TitledNode) -> None:
        self.found = list(found)
        self.asked: list[tuple[str, str | None]] = []

    async def find_by_heading_letters(self, letters, *, work=None, limit=2_000):
        self.asked.append((letters, work))
        return self.found


class _Documents:
    def __init__(self, *titles: str) -> None:
        self.titles = list(titles)

    async def find_work_titles(self, work):
        return self.titles


async def _headings(*found: TitledNode, word: str = "φίλος") -> list[str | None]:
    result = await EntryLookup(_Nodes(*found), _Documents()).find(word)
    return [e.node.title for e in result.entries]


async def test_entries_headed_by_the_word_come_before_those_that_list_it() -> None:
    a, b = uuid4(), uuid4()
    assert await _headings(
        _node("φιλέω, φίλος", document=a),
        _node("φίλος -ου, ὁ", document=b),
    ) == ["φίλος -ου, ὁ", "φιλέω, φίλος"]


async def test_part_of_an_entry_is_not_a_second_entry() -> None:
    tdnt = uuid4()
    assert await _headings(
        _node("† φίλος", document=tdnt, path="r.n5.n2"),
        _node("C. φίλος", document=tdnt, path="r.n5.n2.n3"),
        _node("4. φίλος and φιλία in James.", document=tdnt, path="r.n5.n2.n3.n4"),
    ) == ["† φίλος"]


async def test_an_entry_inside_a_chapter_that_mentions_it_survives() -> None:
    book = uuid4()
    assert await _headings(
        _node("On φίλος", document=book, path="r.n1"),
        _node("φίλος", document=book, path="r.n1.n0"),
    ) == ["φίλος", "On φίλος"]


async def test_a_path_that_only_looks_nested_is_not() -> None:
    book = uuid4()
    assert len(await _headings(
        _node("φίλος", document=book, path="r.n1"),
        _node("φίλος", document=book, path="r.n12"),
    )) == 2


async def test_a_book_stored_in_parts_gives_each_article_once() -> None:
    old, new = uuid4(), uuid4()
    nodes = _Nodes(
        _node("φίλος", document=old, article="R.21.0100", age_days=2),
        _node("φίλος", document=new, article="R.21.0100"),
        _node("φίλος", document=new, article="R.21.0200", path="r.n9"),
    )
    result = await EntryLookup(nodes, _Documents()).find("φίλος")
    assert {e.node.document_id for e in result.entries} == {new}
    assert result.total == 2, "homographs are different articles"


async def test_a_limit_still_reports_how_many_there_were() -> None:
    nodes = _Nodes(*(_node("φίλος", document=uuid4()) for _ in range(5)))
    result = await EntryLookup(nodes, _Documents()).find("φίλος", limit=2)
    assert (len(result.entries), result.total) == (2, 5)


# ── The tool ─────────────────────────────────────────────────────────────────


def _container(nodes: _Nodes, *titles: str) -> SimpleNamespace:
    class Repo:
        async def get_ancestors_many(self, ids):
            return {}

        async def get_span(self, document_id, start, end):
            return "φίλος, ὁ, a friend"[start:end]

    return SimpleNamespace(
        entry_lookup=EntryLookup(nodes, _Documents(*titles)),
        document_nodes_repo=Repo(), document_texts_repo=Repo(),
    )


async def test_the_tool_returns_the_entry_text_and_marks_a_cut() -> None:
    container = _container(_Nodes(_node("φίλος", document=uuid4())))
    out = await lookup_entry.handler(container, headword="φίλος", max_chars=5)
    assert out["status"] == "found"
    [entry] = out["entries"]
    assert (entry["text"], entry["char_length"], entry["truncated"]) == ("φίλος", 10, True)
    assert entry["match"] == "headword"


async def test_a_work_that_is_not_stored_is_named_and_never_fetched() -> None:
    nodes = _Nodes()
    out = await lookup_entry.handler(_container(nodes), headword="φίλος", work="Souter")
    assert out["status"] == "work_not_stored"
    assert "Souter" in out["next_step"] and "ingest" in out["next_step"]
    assert nodes.asked == []


async def test_a_stored_work_without_the_word_says_that_instead() -> None:
    out = await lookup_entry.handler(
        _container(_Nodes(), "A Lexicon"), headword="φίλος", work="lexicon"
    )
    assert out["status"] == "no_entry"
    assert out["works_matched"] == ["A Lexicon"]


async def test_a_headword_without_letters_is_refused() -> None:
    out = await lookup_entry.handler(_container(_Nodes()), headword="5384")
    assert out["error"]["code"] == "invalid_input"
