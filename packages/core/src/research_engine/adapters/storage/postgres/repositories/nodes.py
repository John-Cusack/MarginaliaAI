"""Document structure tree — reads and writes over `core.document_nodes`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import sqlalchemy as sa

from research_engine.adapters.storage.postgres.repositories.documents import names_work
from research_engine.adapters.storage.postgres.schema import document_nodes, documents
from research_engine.domain.nodes import DocumentNode, TitledNode

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.domain.nodes import DocumentNodeDraft
    from research_engine.ports.repositories import Transaction

#: What may stand between two letters of one printed word once a heading is
#: decomposed: Latin and Greek accents, Hebrew points, Arabic and Syriac
#: vowels, and the hyphens some lexicons print inside compounds.
_WITHIN_WORD = r"[\u0300-\u036f\u0591-\u05c7\u064b-\u0670\u0730-\u074a\u00ad\u2010\u2011-]*"


def _to_domain(row: Any) -> DocumentNode:
    return DocumentNode(
        id=row.id,
        document_id=row.document_id,
        parent_id=row.parent_id,
        path=str(row.path),
        depth=row.depth,
        position=row.position,
        node_type=row.node_type,
        title=row.title,
        char_start=row.char_start,
        char_end=row.char_end,
        metadata=row.metadata or {},
        created_at=row.created_at,
    )


class PGDocumentNodeRepo:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def insert_many(
        self, tx: Transaction, document_id: UUID, drafts: list[DocumentNodeDraft]
    ) -> list[DocumentNode]:
        """Insert a whole tree, resolving `parent_path` to `parent_id`.

        Drafts must arrive with every parent ahead of its children — which is
        what `build_node_tree` returns — so each row's parent id is already
        known by the time it is written.
        """
        if not drafts:
            return []

        ids_by_path: dict[str, UUID] = {}
        rows: list[dict[str, Any]] = []
        for draft in drafts:
            node_id = uuid4()
            ids_by_path[draft.path] = node_id
            parent_id = (
                ids_by_path.get(draft.parent_path)
                if draft.parent_path is not None
                else None
            )
            if draft.parent_path is not None and parent_id is None:
                raise ValueError(
                    f"Node {draft.path!r} names parent {draft.parent_path!r}, which "
                    f"has not been inserted. Drafts must be in tree order."
                )
            rows.append(
                {
                    "id": node_id,
                    "document_id": document_id,
                    "parent_id": parent_id,
                    "path": draft.path,
                    "depth": draft.depth,
                    "position": draft.position,
                    "node_type": draft.node_type,
                    "title": draft.title,
                    "char_start": draft.char_start,
                    "char_end": draft.char_end,
                    "metadata": draft.metadata,
                }
            )

        result = await tx.conn.execute(
            document_nodes.insert().returning(document_nodes), rows
        )
        return [_to_domain(row) for row in result]

    async def get(self, node_id: UUID) -> DocumentNode | None:
        """One node, by id."""
        stmt = document_nodes.select().where(document_nodes.c.id == node_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return _to_domain(row) if row else None

    async def get_tree(self, document_id: UUID) -> list[DocumentNode]:
        """Every node of one document, parents before children."""
        stmt = (
            document_nodes.select()
            .where(document_nodes.c.document_id == document_id)
            .order_by(document_nodes.c.path)
        )
        async with self._engine.connect() as conn:
            return [_to_domain(row) for row in await conn.execute(stmt)]

    async def get_outline(
        self, document_id: UUID, *, max_depth: int | None = None
    ) -> list[DocumentNode]:
        """The tree down to *max_depth* — the cheap map an agent reads first.

        Depth-limiting is the whole point: a 900-page book's full node list is
        thousands of rows, while its parts and chapters are a few dozen.
        """
        stmt = document_nodes.select().where(document_nodes.c.document_id == document_id)
        if max_depth is not None:
            stmt = stmt.where(document_nodes.c.depth <= max_depth)
        stmt = stmt.order_by(document_nodes.c.path)
        async with self._engine.connect() as conn:
            return [_to_domain(row) for row in await conn.execute(stmt)]

    async def get_subtree(self, node_id: UUID) -> list[DocumentNode]:
        """A node and everything beneath it, via the ltree containment operator.

        `<@` is why `path` is an ltree with a GiST index: this is one index scan
        whatever the depth, where a parent_id walk would be one query per level.
        """
        stmt = sa.text(
            "SELECT c.* FROM core.document_nodes c "
            "JOIN core.document_nodes n ON n.id = :node_id "
            "WHERE c.document_id = n.document_id AND c.path <@ n.path "
            "ORDER BY c.path"
        )
        async with self._engine.connect() as conn:
            rows = await conn.execute(stmt, {"node_id": node_id})
            return [_to_domain(row) for row in rows]

    async def get_ancestors(self, node_id: UUID) -> list[DocumentNode]:
        """The chain from root down to *node_id*, inclusive.

        This is what turns a search hit into a citation a person can check:
        the titles along this chain are "Vol. II, Pt. 3, ch. 14".
        """
        stmt = sa.text(
            "SELECT a.* FROM core.document_nodes a "
            "JOIN core.document_nodes n ON n.id = :node_id "
            "WHERE a.document_id = n.document_id AND n.path <@ a.path "
            "ORDER BY a.path"
        )
        async with self._engine.connect() as conn:
            rows = await conn.execute(stmt, {"node_id": node_id})
            return [_to_domain(row) for row in rows]

    async def get_ancestors_many(
        self, node_ids: list[UUID]
    ) -> dict[UUID, list[DocumentNode]]:
        """`get_ancestors` for many nodes in one round trip.

        Search expands every hit, so the per-node form would be one query per
        result. Same self-join, keyed by the node asked about.

        Ordered by ancestor depth rather than by path: the chain is strictly
        nested, so the two agree, and depth is the cheaper and more obviously
        correct key.
        """
        if not node_ids:
            return {}
        n = document_nodes.alias("n")
        a = document_nodes.alias("a")
        stmt = (
            sa.select(n.c.id.label("anchor_id"), a)
            .select_from(
                n.join(
                    a,
                    sa.and_(
                        a.c.document_id == n.c.document_id,
                        n.c.path.op("<@")(a.c.path),
                    ),
                )
            )
            .where(n.c.id.in_(node_ids))
            .order_by(n.c.id, a.c.depth)
        )
        chains: dict[UUID, list[DocumentNode]] = {}
        async with self._engine.connect() as conn:
            for row in await conn.execute(stmt):
                chains.setdefault(row.anchor_id, []).append(_to_domain(row))
        return chains

    async def find_by_span(
        self, document_id: UUID, char_start: int, char_end: int
    ) -> DocumentNode | None:
        """The deepest node whose span encloses ``[char_start, char_end)``.

        Deepest, not first: every span is enclosed by the root, and the useful
        answer is the most specific one — the section a passage sits in, not the
        document it belongs to.
        """
        stmt = (
            document_nodes.select()
            .where(
                document_nodes.c.document_id == document_id,
                document_nodes.c.char_start <= char_start,
                document_nodes.c.char_end >= char_end,
            )
            .order_by(document_nodes.c.depth.desc())
            .limit(1)
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return _to_domain(row) if row is not None else None

    async def find_by_heading_letters(
        self, letters: str, *, work: str | None = None, limit: int = 2_000
    ) -> list[TitledNode]:
        """Nodes whose heading has *letters* in order, marks and all between.

        A superset, for the caller to narrow. Decomposing a heading puts each
        accent after its letter, so allowing anything between the letters
        ignores the marks without listing them. It also admits headings that
        merely contain the letters somewhere, which is why this is not the
        answer. Those come last, so the limit falls on them: first the headings
        where the letters run together, and among those the shortest, which are
        headwords rather than sentences.

        *letters* are already folded: lower case, no marks, sigma in one form,
        and nothing that means something in a pattern.
        """
        # Either sigma, since folding the column too would cost another pass.
        pattern = "%" + "%".join("_" if ch == "σ" else ch for ch in letters) + "%"
        unbroken = _WITHIN_WORD.join("[σς]" if ch == "σ" else ch for ch in letters)
        heading = sa.literal_column("lower(normalize(core.document_nodes.title, NFD))")
        stmt = (
            sa.select(
                document_nodes,
                documents.c.title.label("work_title"),
                documents.c.source.label("work_source"),
                documents.c.ingested_at,
            )
            .join(documents, documents.c.id == document_nodes.c.document_id)
            # The root is titled with the book, which is not an entry in it.
            .where(document_nodes.c.depth > 0, heading.like(pattern))
            .order_by(
                heading.regexp_match(unbroken).desc(),
                sa.func.char_length(document_nodes.c.title),
                document_nodes.c.document_id,
                document_nodes.c.path,
            )
            .limit(limit)
        )
        if work is not None:
            stmt = stmt.where(names_work(work))
        async with self._engine.connect() as conn:
            return [
                TitledNode(
                    node=_to_domain(row),
                    work=row.work_title,
                    source=row.work_source,
                    ingested_at=row.ingested_at,
                )
                for row in await conn.execute(stmt)
            ]

    async def delete_for_document(self, tx: Transaction, document_id: UUID) -> int:
        """Drop a document's whole tree. Re-parsing replaces it wholesale."""
        result = await tx.conn.execute(
            document_nodes.delete().where(document_nodes.c.document_id == document_id)
        )
        return result.rowcount or 0

    async def count(self) -> int:
        async with self._engine.connect() as conn:
            return (
                await conn.execute(
                    sa.select(sa.func.count()).select_from(document_nodes)
                )
            ).scalar_one()
