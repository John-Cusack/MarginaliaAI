"""`research-engine documents` — operations on whole documents."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path  # noqa: TC003 - typer reads annotations at runtime
from typing import Any
from uuid import UUID

import typer

documents_app = typer.Typer(no_args_is_help=True)


def load_replacement(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a replacement payload into `replace_document` keyword arguments.

    The payload is the new document as a pack would hand it to the SDK:
    ``title``, ``document_type``, ``full_text``, ``passages`` (PassageDraft
    objects), and optionally ``source``, ``metadata``, ``language``, ``nodes``
    (NodeDraft objects) and ``assessment`` (a TranscriptionAssessmentDraft).
    """
    from research_engine_sdk import NodeDraft, PassageDraft, TranscriptionAssessmentDraft

    missing = [key for key in ("title", "document_type", "full_text", "passages") if key not in payload]
    if missing:
        raise ValueError(f"replacement payload is missing {', '.join(missing)}")
    assessment = payload.get("assessment")
    return {
        "title": payload["title"],
        "document_type": payload["document_type"],
        "full_text": payload["full_text"],
        "passage_drafts": [PassageDraft.model_validate(p) for p in payload["passages"]],
        "source": payload.get("source", ""),
        "metadata": payload.get("metadata"),
        "language": payload.get("language"),
        "node_drafts": [NodeDraft.model_validate(n) for n in payload.get("nodes") or []] or None,
        "assessment": (
            TranscriptionAssessmentDraft.model_validate(assessment) if assessment else None
        ),
    }


@documents_app.command("replace")
def replace(
    old_document_id: str = typer.Argument(..., help="The document to replace."),
    payload: Path = typer.Argument(
        ..., exists=True, dir_okay=False, help="JSON file describing the new document."
    ),
    bundle_digest: str | None = typer.Option(
        None,
        "--bundle-digest",
        help="Idempotency key for this replacement. Defaults to the SHA-256 of the payload file.",
    ),
) -> None:
    """Replace a document with a new transcription, moving its citations.

    One transaction: the new document is ingested, every cited span is moved
    onto it when it can be placed unambiguously, and the old document is then
    deleted — or kept as superseded when some span could not move or a frozen
    work revision cites it. Re-running with the same payload is a no-op that
    prints the first run's report.
    """
    raw = payload.read_bytes()
    digest = bundle_digest or hashlib.sha256(raw).hexdigest()
    kwargs = load_replacement(json.loads(raw))
    report = asyncio.run(_replace(UUID(old_document_id), digest, kwargs))
    typer.echo(json.dumps(report, indent=2))


async def _replace(old_id: UUID, digest: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    from research_engine.adapters.ingestion_client import check_passages_against_text
    from research_engine.composition import build_container
    from research_engine.config import load_settings

    container = await build_container(load_settings())
    try:
        container.plugin_registry.validate_document_type(kwargs["document_type"])
        check_passages_against_text(kwargs["passage_drafts"], kwargs["full_text"])
        result = await container.document_replacer.replace_document(
            old_id, bundle_digest=digest, **kwargs
        )
        return {
            **result.model_dump(mode="json"),
            "old_document_deleted": result.old_document_deleted,
        }
    finally:
        await container.close()


from research_engine.cli.reread import reread as _reread_command  # noqa: E402 - registers below

documents_app.command("reread")(_reread_command)
