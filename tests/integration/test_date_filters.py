"""Date-range filters, run by Postgres rather than compiled and read.

The compiled-SQL tests passed while every date-filtered search failed: the
bounds went over as text and `timestamptz >= varchar` has no operator. Only a
real server says whether a filter runs, so this asks one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.repositories.nodes import (
    PGDocumentNodeRepo,
)
from research_engine.adapters.storage.postgres.repositories.passages import PGPassageRepo
from research_engine.adapters.storage.postgres.schema import documents, passages
from research_engine.services.ingestion.structure import node_tree_for

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.testing import Corpus

pytestmark = [pytest.mark.integration]

VOLUME = """# Letters

## To Mary Ellen McClellan

Camp near Sharpsburg, Sept. 20, 1862

My dear Nelly, we have had a great battle and I am well.

## To Henry W. Halleck

Head Quarters, Army of the Potomac, March 24 11 am 1862

Dispatch received and understood.

## Editorial note

This section states no date of its own.
"""


async def _letter_volume(engine: AsyncEngine, corpus: Corpus) -> dict[str, UUID]:
    """One undated volume, a passage in each section, each pointed at its node."""
    doc_id = await corpus.add_document(title="Letters")
    async with transaction(engine) as tx:
        nodes = await PGDocumentNodeRepo(engine).insert_many(
            tx, doc_id, node_tree_for(VOLUME, title="Letters")
        )
    by_title = {node.title: node for node in nodes}

    passage_ids = {}
    headings = ("To Mary Ellen McClellan", "To Henry W. Halleck", "Editorial note")
    for position, heading in enumerate(headings):
        node = by_title[heading]
        text = VOLUME[node.char_start : node.char_end]
        pid = await corpus.add_passage(
            doc_id, text, position=position, char_start=node.char_start
        )
        async with engine.begin() as conn:
            await conn.execute(
                sa.update(passages).where(passages.c.id == pid).values(node_id=node.id)
            )
        passage_ids[heading] = pid
    return passage_ids


async def _dated_document(corpus: Corpus, engine: AsyncEngine) -> UUID:
    """A document dated as a whole, September 1862, with no structure at all."""
    doc_id = await corpus.add_document(title="A September report")
    async with engine.begin() as conn:
        await conn.execute(
            sa.update(documents)
            .where(documents.c.id == doc_id)
            .values(
                created_date_start=datetime(1862, 9, 1, tzinfo=UTC),
                created_date_end=datetime(1862, 9, 30, 23, 59, 59, tzinfo=UTC),
            )
        )
    return await corpus.add_passage(doc_id, "The army is in good condition.")


async def test_a_letter_is_found_by_its_own_date(engine: AsyncEngine, corpus: Corpus) -> None:
    letters = await _letter_volume(engine, corpus)

    found = set(
        await PGPassageRepo(engine).filter_candidate_ids(
            {"date_range_start": "1862-09-01", "date_range_end": "1862-09-20"}
        )
    )

    assert letters["To Mary Ellen McClellan"] in found, "written on the 20th, the last day"
    assert letters["To Henry W. Halleck"] not in found, "written in March"
    assert letters["Editorial note"] not in found, "states no date, in an undated volume"


async def test_a_year_bound_covers_the_whole_year(engine: AsyncEngine, corpus: Corpus) -> None:
    letters = await _letter_volume(engine, corpus)

    found = set(
        await PGPassageRepo(engine).filter_candidate_ids(
            {"date_range_start": "1862", "date_range_end": "1862"}
        )
    )

    assert letters["To Mary Ellen McClellan"] in found
    assert letters["To Henry W. Halleck"] in found


async def test_an_undated_section_falls_back_to_its_document(
    engine: AsyncEngine, corpus: Corpus
) -> None:
    report = await _dated_document(corpus, engine)
    repo = PGPassageRepo(engine)

    month = set(await repo.filter_candidate_ids({"date_range_start": "1862-09", "date_range_end": "1862-09"}))
    part = set(await repo.filter_candidate_ids({"date_range_start": "1862-09-01", "date_range_end": "1862-09-20"}))

    assert report in month
    assert report not in part, "the report spans the whole month, past the 20th"
