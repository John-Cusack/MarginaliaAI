"""Writing transcription assessments and reporting them against intervals.

Every place core hands back an interval of canonical text — a verified quote, a
search hit, its expanded window, a passage read in context — asks this service
what the assessment says about that interval. The answer is structured
(`TranscriptionReport`), not a warning string, so a caller can act on it.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from research_engine.domain.assessments import (
    TranscriptionReport,
    mark_touches,
)
from research_engine.domain.errors import NotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from uuid import UUID

    from research_engine.domain.assessments import (
        TranscriptionAssessment,
        TranscriptionAssessmentDraft,
    )
    from research_engine.ports.repositories import Transaction


def text_digest(text: str) -> bytes:
    """SHA-256 of the UTF-8 canonical text — the identity an assessment binds to.

    The same bytes `ingest_drafts` hashes into ``documents.content_hash`` when
    it is given ``full_text``.
    """
    return hashlib.sha256(text.encode()).digest()


def check_assessment(text: str, draft: TranscriptionAssessmentDraft) -> bytes:
    """Refuse marks that do not address *text*; return the text's digest.

    A mark past the end of the text, or an assessment whose declared digest
    names some other text, would report confidently on characters it never
    saw. Both are refused rather than clipped.
    """
    digest = text_digest(text)
    if draft.text_digest is not None and draft.text_digest.lower() != digest.hex():
        raise ValueError(
            "The assessment declares a text digest that does not match the "
            "canonical text it is being written against."
        )
    for index, span in enumerate(draft.spans):
        if span.char_end > len(text):
            raise ValueError(
                f"Mark {index} [{span.char_start}, {span.char_end}) runs past the "
                f"end of the canonical text ({len(text)} characters)."
            )
    return digest


class TranscriptionService:
    def __init__(
        self,
        assessments: Any,
        document_texts: Any,
        transaction_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._assessments = assessments
        self._texts = document_texts
        self._transaction = transaction_factory

    async def write(
        self,
        tx: Transaction,
        document_id: UUID,
        text: str,
        draft: TranscriptionAssessmentDraft,
    ) -> TranscriptionAssessment:
        """Write *draft* inside the caller's transaction, against *text*."""
        digest = check_assessment(text, draft)
        return await self._assessments.put(tx, document_id, digest, draft)

    async def update(
        self, document_id: UUID, draft: TranscriptionAssessmentDraft
    ) -> TranscriptionAssessment:
        """Replace a document's assessment without touching its text.

        The quality-only path: a better assessment of text that has not
        changed. Re-ingesting would stop at the content-hash check and write
        nothing, so the assessment needs a door of its own.
        """
        if self._transaction is None:  # pragma: no cover - wiring error
            raise RuntimeError("TranscriptionService was built without transactions")
        text = await self._texts.get_text(document_id)
        if text is None:
            raise NotFoundError("document_text", document_id)
        async with self._transaction() as tx:
            return await self.write(tx, document_id, text, draft)

    async def get(self, document_id: UUID) -> TranscriptionAssessment | None:
        return await self._assessments.get(document_id)

    async def report(
        self, document_id: UUID, char_start: int, char_end: int
    ) -> TranscriptionReport:
        return (await self.reports([(document_id, char_start, char_end)]))[0]

    async def reports(
        self, requests: Sequence[tuple[UUID, int, int]]
    ) -> list[TranscriptionReport]:
        """One report per requested interval, in order; two queries in all."""
        requests = list(requests)
        if not requests:
            return []
        states = await self._assessments.states([doc for doc, _, _ in requests])
        live = [
            (idx, request)
            for idx, request in enumerate(requests)
            if request[0] in states and states[request[0]][1]
        ]
        marks = await self._assessments.marks_touching([request for _, request in live])
        by_request = {
            original: marks.get(position, []) for position, (original, _) in enumerate(live)
        }
        answers = []
        for idx, (document_id, start, end) in enumerate(requests):
            state = states.get(document_id)
            if state is None:
                answers.append(TranscriptionReport.not_assessed())
                continue
            complete, current = state
            if not current:
                answers.append(TranscriptionReport(assessed=False, status="stale"))
                continue
            overlaps = [
                mark
                for mark in by_request.get(idx, [])
                if mark_touches(mark.char_start, mark.char_end, start, end)
            ]
            answers.append(
                TranscriptionReport(
                    assessed=complete,
                    status="assessed" if complete else "incomplete",
                    overlaps=overlaps,
                )
            )
        return answers
