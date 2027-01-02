"""`replace_document`'s pure parts: placing a span, re-verifying a citer, the gate."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from research_engine.adapters.ingestion_client import IngestionServiceAdapter
from research_engine.cli.documents import load_replacement
from research_engine.plugins.permissions import (
    DeniedIngestionClient,
    GatedIngestionClient,
)
from research_engine.plugins.registry import PluginRegistry
from research_engine.services.ingestion.replace import (
    FoldedText,
    PageNames,
    ReplacementReport,
    place_span,
    reverify_quote,
)
from research_engine_sdk import IngestionClient, PermissionDenied

pytestmark = pytest.mark.unit

FILLER_1 = (
    "In the spring of that year the parish clerk kept a careful ledger of every "
    "traveller who crossed the bridge, noting the hour, the weather and the toll. "
)
FILLER_2 = (
    "Far to the south the miners struck a seam of copper so rich that the "
    "village emptied within a month and the chapel bell was sold for its metal. "
)
REFRAIN = "Sing the old song again."


def _place(old: str, quote: str, new: str, occurrence: int = 0, **kw):
    at = -1
    for _ in range(occurrence + 1):
        at = old.index(quote, at + 1)
    return place_span(old, at, at + len(quote), quote, FoldedText(new), **kw)


def test_an_exact_quote_in_the_same_context_is_placed() -> None:
    old = FILLER_1 + "The toll was a penny. " + FILLER_2
    new = FILLER_1.replace("careful", "carefull") + "The toll was a penny. " + FILLER_2

    placed = _place(old, "The toll was a penny.", new)

    assert placed.placed and placed.tier == "exact"
    assert new[placed.start : placed.end] == "The toll was a penny."


def test_a_normalized_match_is_mapped_back_to_raw_offsets() -> None:
    old = FILLER_1 + 'He said "enough" - and left. ' + FILLER_2
    new = FILLER_1 + "He said “enough” — and\nleft. " + FILLER_2

    placed = _place(old, 'He said "enough" - and left.', new)

    assert placed.placed and placed.tier == "normalized"
    assert new[placed.start : placed.end] == "He said “enough” — and\nleft."


def test_a_match_in_another_context_is_refused() -> None:
    old = FILLER_1 + "He came form the city. " + FILLER_2 + "A new form arrived. "
    new = FILLER_1 + "He came from the city. " + FILLER_2 + "A new form arrived. "

    placed = _place(old, "form", new)

    assert not placed.placed
    assert placed.reason == "context_mismatch"
    assert placed.candidates == 1


def test_two_equally_consistent_places_are_ambiguous() -> None:
    old = FILLER_1 + REFRAIN + " " + REFRAIN + " " + FILLER_2
    new = FILLER_1 + REFRAIN + " " + REFRAIN + " " + REFRAIN + " " + FILLER_2

    placed = _place(old, REFRAIN, new, occurrence=1)

    assert not placed.placed
    assert placed.reason == "ambiguous"


def test_a_quote_the_new_text_lacks_is_not_found() -> None:
    placed = _place(FILLER_1 + "lost words", "lost words", FILLER_1)
    assert not placed.placed and placed.reason == "not_found"


def test_a_page_disagreement_rules_a_candidate_out() -> None:
    old = FILLER_1 + "The toll was a penny. " + FILLER_2

    placed = _place(
        old, "The toll was a penny.", old, old_page=PageNames("12"), page_at=lambda _: PageNames("13")
    )

    assert not placed.placed and placed.reason == "context_mismatch"
    assert _place(
        old, "The toll was a penny.", old, old_page=PageNames("12"), page_at=lambda _: PageNames("12")
    ).placed


@pytest.mark.parametrize(
    ("old", "new", "same"),
    [
        # Half a book on its own, then the whole one: p. 75 is further on in the file.
        (PageNames("75", "75"), PageNames("101", "75"), True),
        (PageNames("75", "75"), PageNames("75", "49"), False),
        # Only one of the copies knows its printed numbers.
        (PageNames("75"), PageNames("75", "49"), True),
        (PageNames("75"), PageNames("101", "75"), False),
        (PageNames(None, "xii"), PageNames("12"), True),
    ],
)
def test_printed_numbers_decide_where_both_copies_have_them(old, new, same) -> None:
    assert old.may_be(new) is same


def test_citers_reverify_with_their_own_quote() -> None:
    assert reverify_quote("the toll", "the toll", "exact") == "exact"
    assert reverify_quote('"the toll"', "“the toll”", "exact") == "normalized"
    assert reverify_quote("the tall", "the toll", "exact") is None
    assert reverify_quote("the toll was two", "the toll", "near") == "near"
    assert reverify_quote("the toll was two", "the toll", "exact") is None


class _Docs:
    def __init__(self, document_type: str) -> None:
        self._type = document_type

    async def get(self, _doc_id):
        return SimpleNamespace(document_type=self._type)


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    registry.register_document_type("kindle_book", {}, "kindle")
    registry.register_document_type("logos_resource", {}, "logos")
    return registry


async def test_a_plugin_replaces_only_its_own_document_types() -> None:
    inner = AsyncMock()
    inner.replace_document.return_value = {"state": "old_deleted"}
    own = GatedIngestionClient(inner, _Docs("kindle_book"), _registry(), "kindle")
    foreign = GatedIngestionClient(inner, _Docs("logos_resource"), _registry(), "kindle")

    assert await own.replace_document(uuid4(), document_type="kindle_book") == {
        "state": "old_deleted"
    }
    with pytest.raises(PermissionDenied):
        await foreign.replace_document(uuid4(), document_type="kindle_book")
    with pytest.raises(PermissionDenied):
        await own.replace_document(uuid4(), document_type="logos_resource")
    assert inner.replace_document.await_count == 1
    with pytest.raises(PermissionDenied):
        await DeniedIngestionClient("kindle").replace_document(uuid4())
    assert isinstance(own, IngestionClient)


async def test_the_sdk_adapter_returns_the_report_as_a_dict() -> None:
    old_id, new_id = uuid4(), uuid4()
    replacer = AsyncMock()
    replacer.replace_document.return_value = ReplacementReport(
        old_document_id=old_id,
        new_document_id=new_id,
        bundle_digest="b",
        state="old_deleted",
    )
    adapter = IngestionServiceAdapter(AsyncMock(), _registry(), replacer=replacer)

    result = await adapter.replace_document(
        old_id,
        title="t",
        document_type="kindle_book",
        passage_drafts=[],
        full_text="",
        bundle_digest="b",
    )

    assert result["new_document_id"] == str(new_id)
    assert result["old_document_deleted"] is True
    assert isinstance(adapter, IngestionClient)


def test_the_cli_payload_validates_into_sdk_dtos() -> None:
    text = "One page."
    kwargs = load_replacement(
        {
            "title": "Book",
            "document_type": "kindle_book",
            "full_text": text,
            "passages": [
                {
                    "position": 0,
                    "char_start": 0,
                    "char_end": len(text),
                    "text": text,
                    "chunker": "kindle",
                    "chunker_version": "1",
                }
            ],
            "assessment": {
                "assessor": "kindle-reocr",
                "version": "1",
                "spans": [
                    {"char_start": 4, "char_end": 8, "kind": "table_cell", "reason": "table, unverified"}
                ],
            },
        }
    )

    assert kwargs["passage_drafts"][0].text == text
    assert kwargs["assessment"].spans[0].reason == "table, unverified"
    assert kwargs["node_drafts"] is None
    with pytest.raises(ValueError, match="missing"):
        load_replacement({"title": "Book"})
