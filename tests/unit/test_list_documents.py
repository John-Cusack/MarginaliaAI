"""What is in the corpus, as a list with sizes: the question before any search."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from research_engine.mcp.tools import get_document, list_documents

pytestmark = pytest.mark.unit


def _doc(title, *, source="/inbox/a.pdf", document_type="book", author=None):
    return SimpleNamespace(
        id=uuid4(),
        title=title,
        document_type=document_type,
        language="en",
        source=source,
        ingested_at=datetime(2026, 12, 16, tzinfo=UTC),
        metadata={"author": author} if author else {},
    )


class FakeDocs:
    def __init__(self, docs):
        self.docs = docs
        self.calls = []

    async def count(self, filter=None):
        return len(self._match(filter))

    async def list(self, filter=None, *, limit, offset, order):
        self.calls.append((filter, limit, offset, order))
        rows = self._match(filter)
        if order == "title":
            rows = sorted(rows, key=lambda d: (d.title or "").lower())
        return rows[offset : offset + limit]

    async def get(self, doc_id):
        return next((d for d in self.docs if d.id == doc_id), None)

    async def get_many(self, ids):
        return [d for d in self.docs if d.id in ids]

    def _match(self, f):
        rows = self.docs
        if f and f.title_pattern:
            rows = [d for d in rows if f.title_pattern.lower() in (d.title or "").lower()]
        if f and f.document_types:
            rows = [d for d in rows if d.document_type in f.document_types]
        return rows


class FakePassages:
    def __init__(self, counts):
        self.counts = counts

    async def count_by_documents(self, ids):
        return {i: self.counts.get(i, 0) for i in ids if i in self.counts}

    async def get_by_document(self, doc_id):
        return [
            SimpleNamespace(id=uuid4(), position=i, text=f"p{i}")
            for i in range(self.counts.get(doc_id, 0))
        ]


class TestListDocuments:
    @pytest.mark.asyncio
    async def test_lists_with_sizes_and_pages(self) -> None:
        docs = [
            _doc("Theory of Justice", author="Rawls"),
            _doc("Nicomachean Ethics"),
            _doc("Republic"),
        ]
        container = SimpleNamespace(
            document_repo=FakeDocs(docs),
            passage_repo=FakePassages({docs[0].id: 1500, docs[1].id: 900}),
        )

        page = await list_documents.handler(container, limit=2)

        assert page["total"] == 3
        assert page["next_offset"] == 2
        assert [d["title"] for d in page["documents"]] == [
            "Theory of Justice",
            "Nicomachean Ethics",
        ]
        assert page["documents"][0]["passage_count"] == 1500
        assert page["documents"][0]["author"] == "Rawls"
        assert page["documents"][0]["document_id"] == str(docs[0].id)

        last = await list_documents.handler(container, limit=2, offset=2)
        assert last["next_offset"] is None
        assert last["documents"][0]["passage_count"] == 0

    @pytest.mark.asyncio
    async def test_query_matches_titles_and_orders_by_title(self) -> None:
        docs = [_doc("Republic"), _doc("Rhetoric"), _doc("Ethics")]
        container = SimpleNamespace(document_repo=FakeDocs(docs), passage_repo=FakePassages({}))

        result = await list_documents.handler(container, query="r", order="title")

        assert [d["title"] for d in result["documents"]] == ["Republic", "Rhetoric"]
        assert container.document_repo.calls[0][3] == "title"

    @pytest.mark.asyncio
    async def test_an_empty_corpus_says_how_to_fill_it(self) -> None:
        container = SimpleNamespace(document_repo=FakeDocs([]), passage_repo=FakePassages({}))
        result = await list_documents.handler(container)
        assert result["documents"] == []
        assert "ingest_files" in result["note"]

    @pytest.mark.asyncio
    async def test_a_bad_order_is_an_input_error(self) -> None:
        container = SimpleNamespace(document_repo=FakeDocs([]), passage_repo=FakePassages({}))
        result = await list_documents.handler(container, order="size")
        assert result["error"]["code"] == "invalid_input"


class FakeNodes:
    def __init__(self, nodes):
        self.nodes = nodes

    async def get_outline(self, doc_id, *, max_depth):
        return self.nodes


class TestGetDocument:
    @pytest.mark.asyncio
    async def test_default_is_metadata_count_and_outline_without_passages(self) -> None:
        doc = _doc("Republic")
        node = SimpleNamespace(
            id=uuid4(), title="Book I", node_type="chapter", depth=1, char_start=0, char_end=5000
        )
        container = SimpleNamespace(
            document_repo=FakeDocs([doc]),
            passage_repo=FakePassages({doc.id: 700}),
            document_nodes_repo=FakeNodes([node]),
        )

        result = await get_document.handler(container, document_id=str(doc.id))

        assert result["title"] == "Republic"
        assert result["passage_count"] == 700
        assert result["outline"] == [
            {
                "node_id": str(node.id),
                "title": "Book I",
                "node_type": "chapter",
                "depth": 1,
                "char_length": 5000,
            }
        ]
        assert "passages" not in result
        assert "full_text" not in result

    @pytest.mark.asyncio
    async def test_passages_and_text_come_on_request(self) -> None:
        doc = _doc("Republic")
        container = SimpleNamespace(
            document_repo=FakeDocs([doc]),
            passage_repo=FakePassages({doc.id: 2}),
            document_nodes_repo=FakeNodes([]),
        )

        result = await get_document.handler(
            container, document_id=str(doc.id), include_passages=True, include_full_text=True
        )

        assert [p["position"] for p in result["passages"]] == [0, 1]
        assert result["full_text"] == "p0\n\np1"  # no canonical text store: joined passages
        assert "outline_note" in result

    @pytest.mark.asyncio
    async def test_not_found_points_at_list_documents(self) -> None:
        container = SimpleNamespace(document_repo=FakeDocs([]), passage_repo=FakePassages({}))
        result = await get_document.handler(container, document_id=str(uuid4()))
        assert result["error"]["code"] == "not_found"
        assert "list_documents" in result["error"]["fix"]
