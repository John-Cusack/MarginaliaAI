"""Rebuilding a structure tree, and dating the sections in it.

The dating is the part that matters for correspondence. A bound volume of
letters is one document with one date or none; the letters inside it have
hundreds, and a relative date — "yours of the 3d ult." — is relative to the
letter it appears in, not to the volume.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from research_engine.domain.nodes import build_node_tree
from research_engine.services.ingestion.reindex import ReindexReport, ReindexService
from research_engine.services.ingestion.structure import (
    DATELINE_WINDOW,
    dated_sections,
    node_tree_for,
)

VOLUME = """# The Civil War Papers

## To Mary Ellen McClellan

Camp near Sharpsburg, Sept. 20, 1862

My dear Nelly, we have had a great battle and I am well.

## To Henry W. Halleck

Head Quarters, Army of the Potomac, March 24 11 am 1862

Dispatch received and understood.

## Editorial note

This section states no date of its own.
"""


def sections_by_heading(text: str) -> dict:
    return {s["heading"]: s for s in dated_sections(text)}


class TestDatingSections:
    def test_each_letter_carries_its_own_date(self):
        sections = sections_by_heading(VOLUME)

        assert sections["To Mary Ellen McClellan"]["date_start"].startswith("1862-09-20")
        assert sections["To Henry W. Halleck"]["date_start"].startswith("1862-03-24")

    def test_a_section_without_a_date_gets_none(self):
        """Absent, not guessed — a section inherits nothing from its neighbours."""
        assert "date_start" not in sections_by_heading(VOLUME)["Editorial note"]

    def test_a_telegram_time_does_not_become_the_year(self):
        assert sections_by_heading(VOLUME)["To Henry W. Halleck"]["date_start"][:4] == "1862"

    def test_precision_is_recorded(self):
        assert sections_by_heading(VOLUME)["To Mary Ellen McClellan"]["date_precision"] == "day"

    def test_a_date_deep_in_the_body_is_not_the_section_s_date(self):
        """Read far enough into a letter and you find dates it merely mentions."""
        text = (
            "# Papers\n\n## To Someone\n\n"
            + "This letter states no date of its own. " * 12
            + "\n\nBut it mentions May 3, 1863 in passing.\n"
        )
        section = sections_by_heading(text)["To Someone"]
        assert "date_start" not in section
        assert text.index("May 3, 1863") - section["char_start"] > DATELINE_WINDOW

    def test_text_with_no_headings_yields_no_sections(self):
        assert dated_sections("Just prose, no headings at all.") == []


class TestIntoTheTree:
    def test_dates_reach_the_node_metadata(self):
        """`build_node_tree` folds unrecognised section keys into metadata."""
        drafts = build_node_tree(
            dated_sections(VOLUME), text_length=len(VOLUME), title="Papers"
        )
        dated = {
            d.title: d.metadata["date_start"]
            for d in drafts
            if d.metadata.get("date_start")
        }

        assert dated["To Mary Ellen McClellan"].startswith("1862-09-20")
        assert dated["To Henry W. Halleck"].startswith("1862-03-24")

    def test_the_tree_still_has_a_root_covering_everything(self):
        drafts = build_node_tree(
            dated_sections(VOLUME), text_length=len(VOLUME), title="Papers"
        )
        root = drafts[0]

        assert root.node_type == "document"
        assert (root.char_start, root.char_end) == (0, len(VOLUME))

    def test_every_node_span_addresses_the_text(self):
        drafts = build_node_tree(
            dated_sections(VOLUME), text_length=len(VOLUME), title="Papers"
        )

        for draft in drafts:
            assert 0 <= draft.char_start <= draft.char_end <= len(VOLUME)


class TestOneEntryPointForBothCommands:
    """`reindex chunks` and `reindex structure` must build the same tree.

    They did not. `reindex structure` dated its sections and `reindex chunks`
    did not, and `reindex chunks` deletes the document's nodes before writing
    its own — so re-chunking a volume of correspondence put the tree back with
    every date stripped. On this corpus that was 681 dates on one volume, and
    nothing failed: the node count is identical either way, which is exactly
    why it needed a test rather than a look at the output.
    """

    def test_the_shared_builder_dates_the_sections(self):
        nodes = node_tree_for(VOLUME, title="Papers")
        dated = {n.title: n.metadata.get("date_start") for n in nodes if n.title}
        assert dated["To Mary Ellen McClellan"].startswith("1862-09-20")
        assert dated["To Henry W. Halleck"].startswith("1862-03-24")
        assert dated["Editorial note"] is None

    def test_the_shared_builder_keeps_the_title_on_the_root(self):
        root = node_tree_for(VOLUME, title="Papers")[0]
        assert root.depth == 0
        assert root.title == "Papers"

    async def test_re_chunking_writes_dated_nodes(self):
        """Drive the reindex path itself, not just the function it should call."""
        written: list = []

        nodes_repo = AsyncMock()
        nodes_repo.insert_many = AsyncMock(
            side_effect=lambda tx, doc_id, drafts: written.extend(drafts) or []
        )
        service = ReindexService(
            engine=MagicMock(),
            passage_repo=AsyncMock(),
            document_text_repo=AsyncMock(),
            embedding=AsyncMock(),
            document_node_repo=nodes_repo,
        )

        tx = MagicMock()
        tx.conn.execute = AsyncMock(
            return_value=MagicMock(scalar_one_or_none=lambda: "Papers")
        )
        await service._rebuild_nodes(tx, uuid4(), VOLUME, [], ReindexReport())

        dated = [n for n in written if n.metadata.get("date_start")]
        assert len(dated) == 2, "the two letters must keep their datelines"
        assert written[0].title == "Papers", "the root must keep the document title"


class TestIngestDatesItsSections:
    """Ingest must build the tree `reindex structure` would, dates included.

    It did not: both ingest paths built the tree from the parser's sections
    without dating them, so a volume of correspondence arrived with every
    letter a node and not one of them dated. On the Correspondance générale
    that was 40,616 letters in sixteen volumes, and nothing failed — the node
    count is the same either way — until a reindex put the 40,532 datelines
    back.
    """

    def test_a_parser_s_own_sections_are_dated_not_replaced(self):
        # A parser that reports one section for the whole first letter, with
        # its own heading text: the tree must follow the parser, not re-derive
        # sections from the text, and still read the dateline.
        start = VOLUME.index("## To Mary Ellen")
        end = VOLUME.index("## To Henry")
        sections = [{"char_start": start, "char_end": end, "heading": "Letter 1", "level": 2}]

        nodes = node_tree_for(VOLUME, title="Papers", sections=sections)

        assert [n.title for n in nodes] == ["Papers", "Letter 1"]
        assert nodes[1].metadata["date_start"].startswith("1862-09-20")
        assert "date_start" not in sections[0], "the caller's metadata is not written to"

    def test_a_parser_section_without_a_span_is_skipped_not_fatal(self):
        sections = [
            {"char_start": None, "char_end": None, "heading": "Unplaced", "level": 2},
            {"char_start": 0, "char_end": len(VOLUME), "heading": "All", "level": 1},
        ]
        assert [n.title for n in node_tree_for(VOLUME, title="Papers", sections=sections)] == [
            "Papers",
            "All",
        ]

    def test_without_parser_sections_the_text_decides(self):
        assert node_tree_for(VOLUME, sections=None) == node_tree_for(VOLUME)
        assert node_tree_for(VOLUME, sections=[]) == node_tree_for(VOLUME)

    async def test_file_ingest_writes_dated_nodes(self, monkeypatch):
        """Drive the file-ingest write itself, with what the markdown parser reports."""
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        from research_engine.domain.documents import DocumentDraft
        from research_engine.domain.passages import PassageDraft
        from research_engine.services.ingestion import orchestrator as module
        from research_engine.services.text.sections import sections_from_markdown

        @asynccontextmanager
        async def fake_transaction(_engine):
            yield SimpleNamespace(conn=object())

        monkeypatch.setattr(module, "transaction", fake_transaction)
        written: list = []

        async def insert_nodes(_tx, _doc_id, drafts):
            written.extend(drafts)
            return [SimpleNamespace(id=uuid4(), **d.model_dump(include={"char_start", "char_end", "depth"})) for d in drafts]

        docs = AsyncMock()
        docs.insert = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
        passages = AsyncMock()
        passages.insert_many = AsyncMock(return_value=[])
        orchestrator = module.IngestionOrchestrator(
            docs=docs,
            passages=passages,
            embedding=AsyncMock(),
            ingestion_runs=object(),
            dispatcher=object(),
            engine=object(),
            document_nodes=SimpleNamespace(insert_many=insert_nodes),
        )
        monkeypatch.setattr(orchestrator, "_embed_stored_passages", AsyncMock(return_value=0))

        await orchestrator._store_file_document(  # noqa: SLF001 - the write is the contract
            draft=DocumentDraft(
                title="Papers", source="papers.md", content_hash=b"x", parser="markdown", parser_version="1"
            ),
            metadata={"sections": sections_from_markdown(VOLUME)},
            full_text=VOLUME,
            module=SimpleNamespace(id="markdown", version="1"),
            passage_drafts=[
                PassageDraft(position=0, char_start=0, char_end=len(VOLUME), text=VOLUME, chunker="t", chunker_version="1")
            ],
            title="Papers",
            language="en",
        )

        dated = {n.title: n.metadata["date_start"][:10] for n in written if n.metadata.get("date_start")}
        assert dated == {"To Mary Ellen McClellan": "1862-09-20", "To Henry W. Halleck": "1862-03-24"}

    async def test_plugin_ingest_dates_the_sections_it_is_given(self):
        from research_engine.adapters.ingestion_client import IngestionServiceAdapter
        from research_engine.plugins.registry import PluginRegistry

        registry = PluginRegistry()
        registry.register_document_type("letter", {"default_chunker": "whole_or_paragraph"}, "history")
        orchestrator = AsyncMock()
        orchestrator.ingest_drafts.return_value = {"document_id": "d", "passage_count": 1, "node_count": 2}
        start = VOLUME.index("## To Henry")
        end = VOLUME.index("## Editorial")

        await IngestionServiceAdapter(orchestrator, registry).ingest_document(
            title="Papers",
            document_type="letter",
            text=VOLUME,
            sections=[{"char_start": start, "char_end": end, "heading": "To Halleck", "level": 2}],
        )

        nodes = orchestrator.ingest_drafts.await_args.kwargs["node_drafts"]
        assert nodes[1].title == "To Halleck"
        assert nodes[1].metadata["date_start"].startswith("1862-03-24")
