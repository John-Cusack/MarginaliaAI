"""get_passage_context tool -- expand around a passage."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog

from research_engine.mcp.errors import envelope, failed

logger = structlog.get_logger()

TOOL_NAME = "get_passage_context"
TOOL_DESCRIPTION = (
    "Expand around a passage with N passages before and after. "
    "Useful for reading surrounding context of a search hit. Each passage "
    "carries `transcription`: the document's OCR assessment over that "
    "passage — `assessed`, and every marked reading it `overlaps`."
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "passage_id": {
            "type": "string",
            "format": "uuid",
            "description": "UUID of the target passage.",
        },
        "before": {
            "type": "integer",
            "default": 2,
            "description": "Number of passages before the target to include.",
        },
        "after": {
            "type": "integer",
            "default": 2,
            "description": "Number of passages after the target to include.",
        },
    },
    "required": ["passage_id"],
}


async def _transcription_reports(container: Any, passages: list[Any]) -> dict[UUID, Any]:
    """The OCR assessment over each passage's interval, in one batch."""
    service = getattr(container, "transcriptions", None)
    located = [
        p for p in passages if p.char_start is not None and p.char_end is not None
    ]
    if service is None or not located:
        return {}
    reports = await service.reports(
        [(p.document_id, p.char_start, p.char_end) for p in located]
    )
    return {p.id: report for p, report in zip(located, reports, strict=True)}


async def handler(
    container: Any,
    *,
    passage_id: str,
    before: int = 2,
    after: int = 2,
) -> dict[str, Any]:
    """Expand context around a passage."""
    try:
        passage_repo = container.passage_repo

        pid = UUID(passage_id)
        before_passages, target, after_passages = await passage_repo.get_context(
            pid, before=before, after=after
        )
        every = [*before_passages, target, *after_passages]
        reports = await _transcription_reports(container, every)
        document = await container.document_repo.get(target.document_id)
        superseded_by = getattr(document, "superseded_by", None)

        def shown(p: Any) -> dict[str, Any]:
            report = reports.get(p.id)
            return {
                "passage_id": str(p.id),
                "text": p.text,
                "transcription": (
                    report.model_dump(mode="json") if report is not None else None
                ),
            }

        return {
            "target": shown(target),
            "before": [shown(p) for p in before_passages],
            "after": [shown(p) for p in after_passages],
            "document_id": str(target.document_id),
            # Explicit access to a superseded document still works; it says so.
            "superseded_by": str(superseded_by) if superseded_by else None,
            "warnings": ["SOURCE_SUPERSEDED"] if superseded_by else [],
        }
    except ValueError as e:
        return envelope("invalid_input", str(e), None)
    except Exception as e:
        logger.error("get_passage_context_error", error=str(e))
        return failed(TOOL_NAME, e)
