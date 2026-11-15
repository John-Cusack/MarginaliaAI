"""Canonical document text — the substrate passage offsets address."""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from research_engine.adapters.storage.postgres.schema import document_texts
from research_engine.domain.documents import DocumentText
from research_engine.services.text.normalize import NORMALIZATION_VERSION, normalize

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.ports.repositories import Transaction


class PGDocumentTextRepo:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def put(
        self,
        tx: Transaction,
        document_id: UUID,
        text: str,
        parser: str,
        parser_version: str,
    ) -> None:
        """Store (or replace) a document's canonical text.

        Upsert rather than insert: re-parsing a document under a new parser
        version replaces the substrate, and that is a re-anchoring event the
        caller is expected to follow with a re-chunk.
        """
        values = {
            "document_id": document_id,
            "text": text,
            "normalized_text": normalize(text),
            "normalization_version": NORMALIZATION_VERSION,
            "parser": parser,
            "parser_version": parser_version,
        }
        stmt = pg_insert(document_texts).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[document_texts.c.document_id],
            set_={k: v for k, v in values.items() if k != "document_id"},
        )
        await tx.conn.execute(stmt)

    async def get(self, document_id: UUID) -> DocumentText | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    document_texts.select().where(
                        document_texts.c.document_id == document_id
                    )
                )
            ).first()
        if row is None:
            return None
        return DocumentText(
            document_id=row.document_id,
            text=row.text,
            normalized_text=row.normalized_text,
            normalization_version=row.normalization_version,
            parser=row.parser,
            parser_version=row.parser_version,
        )

    async def get_text(self, document_id: UUID) -> str | None:
        """Just the raw text, for callers that do not need the rest."""
        async with self._engine.connect() as conn:
            return (
                await conn.execute(
                    sa.select(document_texts.c.text).where(
                        document_texts.c.document_id == document_id
                    )
                )
            ).scalar_one_or_none()

    async def get_span(
        self, document_id: UUID, start: int, end: int
    ) -> str | None:
        """One slice of a document's canonical text, sliced by the database.

        `get_text` then `text[start:end]` reads the whole document to return a
        fragment of it. That was harmless while a document was a batch of a
        hundred articles; a merged reference work is twenty-five megabytes, and
        reading all of it to answer `read_node` on a single lexicon entry is the
        difference between a query and a stall. `substring` does the slice where
        the text already lives.

        Returns None when the document has no stored text — the same answer as
        `get_text`, so callers distinguish "no text" from "empty slice".
        """
        # Clamped rather than returned early: an empty span on a document that
        # has no text must still answer None, and Postgres rejects a negative
        # substring length outright.
        length = max(end - start, 0)
        async with self._engine.connect() as conn:
            return (
                await conn.execute(
                    sa.select(
                        # SQL substring is 1-indexed and takes a length, not an
                        # end offset; Python's slice is 0-indexed and half-open.
                        sa.func.substring(
                            document_texts.c.text, start + 1, length
                        )
                    ).where(document_texts.c.document_id == document_id)
                )
            ).scalar_one_or_none()

    # --- Quote verification -------------------------------------------------
    #
    # These all push the scan into Postgres. The largest document here is 23.2M
    # characters; a Python pass over it takes seconds, while `strpos` on the
    # same text is C over a single row, and the `document_texts_norm_trgm` GIN
    # index turns a corpus-wide LIKE into 200 ms.

    async def get_spans(
        self, requests: list[tuple[UUID, int, int]]
    ) -> list[str | None]:
        """Many slices, one round trip, answers in the order asked for.

        Search expands every hit, so the single-span form would be one query per
        result. Requests are not deduplicated: two hits in the same document want
        two different slices of it.

        The join is an OUTER join so a document with no stored text yields None
        in its position rather than dropping out and shifting every later answer
        onto the wrong request.
        """
        if not requests:
            return []
        rows = [
            # Clamp here, not in SQL. Postgres `substring(t, -2, 5)` is not an
            # error — negative positions are consumed by the length, so an
            # unclamped window near offset 0 silently returns a fraction of what
            # was asked for.
            (idx, document_id, max(start, 0), max(end - max(start, 0), 0))
            for idx, (document_id, start, end) in enumerate(requests)
        ]
        req = sa.values(
            sa.column("idx", sa.Integer),
            sa.column("document_id", sa.Uuid),
            sa.column("start_at", sa.Integer),
            sa.column("width", sa.Integer),
            name="req",
        ).data(rows)
        stmt = sa.select(
            req.c.idx,
            sa.func.substring(document_texts.c.text, req.c.start_at + 1, req.c.width),
        ).select_from(
            req.outerjoin(
                document_texts, document_texts.c.document_id == req.c.document_id
            )
        )
        async with self._engine.connect() as conn:
            found = {row[0]: row[1] for row in (await conn.execute(stmt)).all()}
        return [found.get(idx) for idx in range(len(requests))]

    async def find_documents_containing(
        self, needle: str, limit: int = 10
    ) -> list[UUID]:
        """Documents whose normalized text contains *needle* verbatim.

        Index-backed: `gin_trgm_ops` serves `LIKE '%...%'`, which is the whole
        reason that index exists. *needle* must already be normalized the same
        way the column was.

        Superseded documents are never candidates: this is corpus-wide quote
        discovery, and a quotation found only in the text a replacement
        superseded should read as absent from the corpus as it now stands.
        Checking one named document goes through `find_raw` and friends, which
        do not filter.
        """
        if not needle:
            return []
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    sa.text(
                        "SELECT dt.document_id FROM core.document_texts dt "
                        "JOIN core.documents d ON d.id = dt.document_id "
                        "WHERE dt.normalized_text LIKE :pattern ESCAPE '\\' "
                        "AND d.superseded_by IS NULL "
                        "LIMIT :limit"
                    ),
                    {"pattern": f"%{_like_escape(needle)}%", "limit": limit},
                )
            ).all()
        return [row[0] for row in rows]

    async def lengths(self, document_id: UUID) -> tuple[int, int] | None:
        """``(raw_length, normalized_length)``, or None if there is no text.

        Their ratio estimates where a normalized offset sits in the raw text,
        which is what keeps the offset mapping to a small window instead of a
        pass over the whole document.
        """
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    sa.select(
                        sa.func.length(document_texts.c.text),
                        sa.func.length(document_texts.c.normalized_text),
                    ).where(document_texts.c.document_id == document_id)
                )
            ).first()
        return (row[0] or 0, row[1] or 0) if row else None

    async def parser_versions(self, document_ids: list[UUID]) -> dict[UUID, str]:
        """Parser version per document, for the hits of one result page.

        One query for the whole page, never one per hit. Documents with no
        stored text are absent from the answer rather than yielding None, so
        absence itself says `has_canonical_text` is false.
        """
        if not document_ids:
            return {}
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    sa.select(
                        document_texts.c.document_id,
                        document_texts.c.parser_version,
                    ).where(document_texts.c.document_id.in_(document_ids))
                )
            ).all()
        return {row[0]: row[1] for row in rows}

    async def find_raw(self, document_id: UUID, needle: str) -> int | None:
        """Offset of *needle* in the raw canonical text, or None."""
        return await self._strpos(document_texts.c.text, document_id, needle)

    async def find_normalized(self, document_id: UUID, needle: str) -> int | None:
        """Offset of *needle* in the normalized text, or None."""
        return await self._strpos(
            document_texts.c.normalized_text, document_id, needle
        )

    async def _strpos(self, column, document_id: UUID, needle: str) -> int | None:
        if not needle:
            return None
        async with self._engine.connect() as conn:
            at = (
                await conn.execute(
                    sa.select(sa.func.strpos(column, needle)).where(
                        document_texts.c.document_id == document_id
                    )
                )
            ).scalar_one_or_none()
        # strpos is 1-indexed and returns 0 for "not found"; callers want a
        # 0-indexed offset and None.
        return at - 1 if at else None


    async def missing_document_ids(self, limit: int | None = None) -> list[UUID]:
        """Documents with no canonical text stored.

        These were ingested before `document_texts` existed; nothing can be
        re-anchored for them until the text is reconstructed.
        """
        from research_engine.adapters.storage.postgres.schema import documents

        stmt = (
            sa.select(documents.c.id)
            .outerjoin(
                document_texts, document_texts.c.document_id == documents.c.id
            )
            .where(document_texts.c.document_id.is_(None))
            .order_by(documents.c.ingested_at)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        async with self._engine.connect() as conn:
            return [row[0] for row in await conn.execute(stmt)]

    async def count(self) -> int:
        async with self._engine.connect() as conn:
            return (
                await conn.execute(
                    sa.select(sa.func.count()).select_from(document_texts)
                )
            ).scalar_one()


def _like_escape(value: str) -> str:
    """Escape LIKE metacharacters so a quote containing % or _ still matches."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
