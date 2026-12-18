"""Postgres document repository."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from uuid_utils import uuid7

from research_engine.adapters.storage.postgres.schema import documents
from research_engine.domain.documents import Document, DocumentDraft, DocumentFilter

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.ports.repositories import Transaction


#: Columns `update_fields` may set. Not content, source or identity.
UPDATABLE_FIELDS = frozenset(
    {
        "title",
        "document_type",
        "created_date_start",
        "created_date_end",
        "created_precision",
    }
)


class PGDocumentRepo:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def insert(self, tx: Transaction, draft: DocumentDraft) -> Document:
        doc_id = uuid7()
        values = {
            "id": doc_id,
            "title": draft.title,
            "document_type": draft.document_type,
            "language": draft.language,
            "source": draft.source,
            "content_hash": draft.content_hash,
            "parser": draft.parser,
            "parser_version": draft.parser_version,
            "created_date_start": draft.created_date_start,
            "created_date_end": draft.created_date_end,
            "created_precision": draft.created_precision,
            "edition_id": draft.edition_id,
            "metadata": draft.metadata,
        }
        await tx.conn.execute(documents.insert().values(**values))
        return await self._get_by_id(tx.conn, doc_id)

    async def get(self, doc_id: UUID) -> Document | None:
        async with self._engine.connect() as conn:
            return await self._get_by_id(conn, doc_id)

    async def _get_by_id(self, conn: Any, doc_id: UUID) -> Document | None:
        row = (await conn.execute(documents.select().where(documents.c.id == doc_id))).first()
        return self._to_domain(row) if row else None

    async def find_by_hash(self, content_hash: bytes, source: str) -> Document | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    documents.select().where(
                        sa.and_(
                            documents.c.content_hash == content_hash,
                            documents.c.source == source,
                        )
                    )
                )
            ).first()
            return self._to_domain(row) if row else None

    async def find_by_edition_id(
        self, tx: Transaction, edition_id: UUID
    ) -> Document | None:
        """Find an already-ingested artifact while its edition row is locked."""
        row = (
            await tx.conn.execute(
                documents.select().where(documents.c.edition_id == edition_id).limit(1)
            )
        ).first()
        return self._to_domain(row) if row else None

    async def find_by_metadata(self, key: str, value: str) -> list[Document]:
        """Documents whose metadata has *key* equal to *value*.

        Packs identify their own material by a key they wrote at ingest — the
        Logos pack uses ``resource_id``. Trusting a stored core_document_id
        instead goes stale the moment a resource is re-ingested, and points at a
        document that no longer has passages.
        """
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    documents.select().where(
                        sa.cast(documents.c.metadata, JSONB)[key].astext == value
                    )
                )
            ).all()
        return [self._to_domain(row) for row in rows]

    async def get_many(self, doc_ids: list[UUID]) -> list[Document]:
        """Several documents in one round trip.

        The read path for a page of search hits: one query for the whole page,
        never one per hit. Ids that no longer resolve are omitted.
        """
        if not doc_ids:
            return []
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(documents.select().where(documents.c.id.in_(doc_ids)))
            ).all()
        return [self._to_domain(row) for row in rows]

    async def update_metadata(self, doc_id: UUID, patch: dict[str, Any]) -> Document:
        async with self._engine.begin() as conn:
            # Merge metadata
            existing = (
                await conn.execute(
                    sa.select(documents.c.metadata).where(documents.c.id == doc_id)
                )
            ).scalar_one()
            merged = {**(existing or {}), **patch}
            await conn.execute(
                documents.update().where(documents.c.id == doc_id).values(metadata=merged)
            )
            return await self._get_by_id(conn, doc_id)  # type: ignore[return-value]

    async def update_fields(
        self,
        doc_id: UUID,
        values: dict[str, Any],
        metadata_patch: dict[str, Any] | None = None,
    ) -> Document | None:
        """Set some of a document's columns and merge a metadata patch, atomically.

        *values* may name only the columns listed in ``UPDATABLE_FIELDS``; a
        value of ``None`` clears that column. Content, source and identity are
        not updatable: a document whose text changes is a different document.
        Returns ``None`` when no such document exists.
        """
        if unknown := set(values) - UPDATABLE_FIELDS:
            raise ValueError(
                f"not updatable: {', '.join(sorted(unknown))}; "
                f"updatable: {', '.join(sorted(UPDATABLE_FIELDS))}"
            )
        async with self._engine.begin() as conn:
            existing = (
                await conn.execute(
                    sa.select(documents.c.metadata)
                    .where(documents.c.id == doc_id)
                    .with_for_update()
                )
            ).first()
            if existing is None:
                return None
            update = dict(values)
            if metadata_patch:
                update["metadata"] = {**(existing[0] or {}), **metadata_patch}
            if update:
                await conn.execute(
                    documents.update().where(documents.c.id == doc_id).values(**update)
                )
            return await self._get_by_id(conn, doc_id)

    async def iter_by_filter(self, filter: DocumentFilter) -> AsyncIterator[Document]:
        stmt = documents.select()
        stmt = self._apply_filter(stmt, filter)
        async with self._engine.connect() as conn:
            result = await conn.execute(stmt)
            for row in result:
                yield self._to_domain(row)

    async def list(
        self,
        filter: DocumentFilter | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
        order: str = "recent",
    ) -> list[Document]:
        """A page of documents, newest first or by title."""
        stmt = documents.select()
        if filter:
            stmt = self._apply_filter(stmt, filter)
        if order == "title":
            stmt = stmt.order_by(
                sa.func.lower(documents.c.title).asc().nulls_last(),
                documents.c.ingested_at.desc(),
            )
        else:
            stmt = stmt.order_by(documents.c.ingested_at.desc(), documents.c.id.desc())
        stmt = stmt.limit(limit).offset(offset)
        async with self._engine.connect() as conn:
            return [self._to_domain(row) for row in await conn.execute(stmt)]

    async def count(self, filter: DocumentFilter | None = None) -> int:
        stmt = sa.select(sa.func.count()).select_from(documents)
        if filter:
            stmt = self._apply_filter(stmt, filter)
        async with self._engine.connect() as conn:
            return (await conn.execute(stmt)).scalar_one()

    async def delete(self, doc_id: UUID) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(documents.delete().where(documents.c.id == doc_id))

    def _apply_filter(self, stmt: Any, f: DocumentFilter) -> Any:
        if f.document_types:
            stmt = stmt.where(documents.c.document_type.in_(f.document_types))
        if f.date_start:
            stmt = stmt.where(documents.c.created_date_start >= f.date_start)
        if f.date_end:
            stmt = stmt.where(documents.c.created_date_end <= f.date_end)
        if f.language:
            stmt = stmt.where(documents.c.language == f.language)
        if f.source_pattern:
            stmt = stmt.where(documents.c.source.ilike(f"%%{f.source_pattern}%%"))
        if f.metadata:
            # `metadata` is `json`; containment is a `jsonb` operator. The field
            # was declared on the filter and silently ignored here until now.
            stmt = stmt.where(
                sa.cast(documents.c.metadata, JSONB).contains(
                    sa.cast(sa.literal(f.metadata, sa.JSON), JSONB)
                )
            )
        if f.title_pattern:
            like = f"%{f.title_pattern}%"
            stmt = stmt.where(
                sa.or_(documents.c.title.ilike(like), documents.c.source.ilike(like))
            )
        return stmt

    @staticmethod
    def _to_domain(row: Any) -> Document:
        return Document(
            id=row.id,
            title=row.title,
            document_type=row.document_type,
            language=row.language,
            source=row.source,
            content_hash=bytes(row.content_hash),
            parser=row.parser,
            parser_version=row.parser_version,
            ingested_at=row.ingested_at,
            created_date_start=row.created_date_start,
            created_date_end=row.created_date_end,
            created_precision=row.created_precision,
            edition_id=row.edition_id,
            metadata=row.metadata or {},
        )
