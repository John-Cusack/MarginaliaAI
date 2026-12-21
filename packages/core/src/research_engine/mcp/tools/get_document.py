"""get_document tool -- a document's identity, size and shape; its text on request."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog

from research_engine.mcp.errors import envelope, failed

logger = structlog.get_logger()

TOOL_NAME = "get_document"
TOOL_DESCRIPTION = (
    "Fetch a document by id: its metadata, how many passages it holds, and its "
    "outline (parts, chapters, sections to `outline_depth`). That is enough to "
    "describe the document and to choose where to read with read_node or what to "
    "search with find_passages. The passages themselves are returned only with "
    "`include_passages` (a book is thousands), and the whole canonical text only "
    "with `include_full_text`."
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "document_id": {
            "type": "string",
            "format": "uuid",
            "description": "UUID of the document to retrieve.",
        },
        "outline_depth": {
            "type": "integer",
            "default": 2,
            "description": "How far down the structure goes: 1 is chapters, 2 adds sections.",
        },
        "include_passages": {
            "type": "boolean",
            "default": False,
            "description": "Also return every passage, in order. Large for a book.",
        },
        "include_full_text": {
            "type": "boolean",
            "default": False,
            "description": "Also return the whole document text.",
        },
    },
    "required": ["document_id"],
}


async def handler(
    container: Any,
    *,
    document_id: str,
    outline_depth: int = 2,
    include_passages: bool = False,
    include_full_text: bool = False,
) -> dict[str, Any]:
    """Describe the document; add its passages or text when asked."""
    try:
        doc_repo = container.document_repo
        passage_repo = container.passage_repo

        doc_uuid = UUID(document_id)
        doc = await doc_repo.get(doc_uuid)
        if not doc:
            return envelope(
                "not_found",
                f"Document not found: {document_id}",
                None,
                fix="list_documents gives the ids of the documents in the corpus.",
            )

        result: dict[str, Any] = {
            "id": str(doc.id),
            "title": doc.title,
            "document_type": doc.document_type,
            "language": doc.language,
            "source": doc.source,
            "ingested_at": doc.ingested_at.isoformat() if doc.ingested_at else None,
            "metadata": doc.metadata,
            # Explicit access to a superseded document still works; it says so.
            "superseded_by": (
                str(superseded) if (superseded := getattr(doc, "superseded_by", None)) else None
            ),
            "warnings": ["SOURCE_SUPERSEDED"] if superseded else [],
        }

        passages = None
        if include_passages or include_full_text or not hasattr(passage_repo, "count_by_documents"):
            passages = sorted(
                await passage_repo.get_by_document(doc_uuid), key=lambda p: p.position
            )
            result["passage_count"] = len(passages)
        else:
            counts = await passage_repo.count_by_documents([doc_uuid])
            result["passage_count"] = counts.get(doc_uuid, 0)

        nodes_repo = getattr(container, "document_nodes_repo", None)
        if nodes_repo is not None:
            nodes = await nodes_repo.get_outline(doc_uuid, max_depth=outline_depth)
            if nodes:
                result["outline"] = [
                    {
                        "node_id": str(node.id),
                        "title": node.title,
                        "node_type": node.node_type,
                        "depth": node.depth,
                        "char_length": node.char_end - node.char_start,
                    }
                    for node in nodes
                ]
            else:
                result["outline"] = []
                result["outline_note"] = (
                    "No structure recorded: ingested before structure was captured, "
                    "or its parser reports none. find_passages works regardless."
                )

        if include_passages and passages is not None:
            result["passages"] = [
                {"id": str(p.id), "position": p.position, "text": p.text} for p in passages
            ]
        if include_full_text:
            texts_repo = getattr(container, "document_texts_repo", None)
            text = await texts_repo.get_text(doc_uuid) if texts_repo is not None else None
            result["full_text"] = (
                text if text is not None else "\n\n".join(p.text for p in passages or [])
            )

        return result
    except ValueError as e:
        return envelope("invalid_input", str(e), None)
    except Exception as e:
        logger.error("get_document_error", error=str(e))
        return failed(TOOL_NAME, e)
