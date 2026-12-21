"""Transcription assessments and their marks, per document."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

import sqlalchemy as sa
from uuid_utils import uuid7

from research_engine.adapters.storage.postgres.schema import (
    document_texts,
    text_assessments,
    uncertain_spans,
)
from research_engine.domain.assessments import (
    MarkKind,
    TranscriptionAssessment,
    UncertainSpan,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.domain.assessments import TranscriptionAssessmentDraft
    from research_engine.ports.repositories import Transaction


#: Whether the stored digest still describes the stored text. Computed in the
#: database so a megabyte of text never crosses the wire to be hashed; only
#: documents that have an assessment pay for it.
_CURRENT = (
    sa.func.sha256(sa.func.convert_to(document_texts.c.text, "UTF8"))
    == text_assessments.c.text_digest
)


class PGTextAssessmentRepo:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def put(
        self,
        tx: Transaction,
        document_id: UUID,
        text_digest: bytes,
        draft: TranscriptionAssessmentDraft,
    ) -> TranscriptionAssessment:
        """Replace the document's assessment with *draft*.

        One current assessment per document, so a re-assessment deletes the
        old row (its marks cascade) and writes the new one. The caller has
        already checked the marks against the text.
        """
        await tx.conn.execute(
            text_assessments.delete().where(text_assessments.c.document_id == document_id)
        )
        assessment_id = UUID(str(uuid7()))
        await tx.conn.execute(
            text_assessments.insert().values(
                id=assessment_id,
                document_id=document_id,
                text_digest=text_digest,
                assessor=draft.assessor,
                version=draft.version,
                complete=draft.complete,
            )
        )
        if draft.spans:
            await tx.conn.execute(
                uncertain_spans.insert(),
                [
                    {
                        "assessment_id": assessment_id,
                        "char_start": span.char_start,
                        "char_end": span.char_end,
                        "kind": span.kind.value,
                        "candidates": span.candidates,
                        "reason": span.reason,
                    }
                    for span in draft.spans
                ],
            )
        found = await self._get(tx.conn, document_id)
        assert found is not None  # just written
        return found

    async def get(self, document_id: UUID) -> TranscriptionAssessment | None:
        async with self._engine.connect() as conn:
            return await self._get(conn, document_id)

    async def get_in(
        self, tx: Transaction, document_id: UUID
    ) -> TranscriptionAssessment | None:
        return await self._get(tx.conn, document_id)

    async def _get(self, conn: Any, document_id: UUID) -> TranscriptionAssessment | None:
        row = (
            await conn.execute(
                text_assessments.select().where(
                    text_assessments.c.document_id == document_id
                )
            )
        ).first()
        if row is None:
            return None
        marks = (
            await conn.execute(
                uncertain_spans.select()
                .where(uncertain_spans.c.assessment_id == row.id)
                .order_by(uncertain_spans.c.char_start, uncertain_spans.c.char_end)
            )
        ).all()
        return TranscriptionAssessment(
            id=row.id,
            document_id=row.document_id,
            text_digest=bytes(row.text_digest).hex(),
            assessor=row.assessor,
            version=row.version,
            complete=row.complete,
            created_at=row.created_at,
            spans=[_mark(mark) for mark in marks],
        )

    async def states(self, document_ids: list[UUID]) -> dict[UUID, tuple[bool, bool]]:
        """``document_id -> (complete, current)`` for documents with an assessment.

        `current` is false when the canonical text has changed since the
        assessment was written, or is gone. Documents with no assessment are
        absent from the answer.
        """
        if not document_ids:
            return {}
        stmt = (
            sa.select(
                text_assessments.c.document_id,
                text_assessments.c.complete,
                sa.func.coalesce(_CURRENT, sa.false()).label("current"),
            )
            .select_from(
                text_assessments.outerjoin(
                    document_texts,
                    document_texts.c.document_id == text_assessments.c.document_id,
                )
            )
            .where(text_assessments.c.document_id.in_(sorted(set(document_ids))))
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return {row[0]: (bool(row[1]), bool(row[2])) for row in rows}

    async def marks_touching(
        self, requests: list[tuple[UUID, int, int]]
    ) -> dict[int, list[UncertainSpan]]:
        """Marks bearing on each requested interval, keyed by request index.

        One round trip for a whole page of intervals. The geometry matches
        `domain.assessments.mark_touches`: overlap for a non-empty mark,
        start-to-end inclusive for a zero-width one.
        """
        if not requests:
            return {}
        req = sa.values(
            sa.column("idx", sa.Integer),
            sa.column("document_id", sa.Uuid),
            sa.column("start_at", sa.Integer),
            sa.column("end_at", sa.Integer),
            name="req",
        ).data(
            [
                (idx, document_id, start, end)
                for idx, (document_id, start, end) in enumerate(requests)
            ]
        )
        touches = sa.or_(
            sa.and_(
                uncertain_spans.c.char_start < uncertain_spans.c.char_end,
                uncertain_spans.c.char_start < req.c.end_at,
                uncertain_spans.c.char_end > req.c.start_at,
            ),
            sa.and_(
                uncertain_spans.c.char_start == uncertain_spans.c.char_end,
                uncertain_spans.c.char_start >= req.c.start_at,
                uncertain_spans.c.char_start <= req.c.end_at,
            ),
        )
        stmt = (
            sa.select(req.c.idx, uncertain_spans)
            .select_from(
                req.join(
                    text_assessments,
                    text_assessments.c.document_id == req.c.document_id,
                ).join(
                    uncertain_spans,
                    uncertain_spans.c.assessment_id == text_assessments.c.id,
                )
            )
            .where(touches)
            .order_by(req.c.idx, uncertain_spans.c.char_start, uncertain_spans.c.char_end)
        )
        found: dict[int, list[UncertainSpan]] = {}
        async with self._engine.connect() as conn:
            for row in (await conn.execute(stmt)).all():
                found.setdefault(row.idx, []).append(_mark(row))
        return found


def _mark(row: Any) -> UncertainSpan:
    return UncertainSpan(
        char_start=row.char_start,
        char_end=row.char_end,
        kind=MarkKind(row.kind),
        candidates=row.candidates,
        reason=row.reason,
    )
