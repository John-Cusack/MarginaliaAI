"""list_documents tool -- what is in the corpus, by title, before anything is searched."""

from __future__ import annotations

from typing import Any

import structlog

from research_engine.domain.documents import DocumentFilter
from research_engine.mcp.errors import envelope, failed

logger = structlog.get_logger()

TOOL_NAME = "list_documents"
TOOL_DESCRIPTION = (
    "List the documents in the corpus: title, type, language, source file, when "
    "it was added and how many passages it holds, newest first or by title, in "
    "pages. `query` matches a substring of the title or the file name. Use it to "
    "answer 'what do you have?', to find a document_id for get_document, and to "
    "check whether a file is already in before adding it. An empty corpus says so."
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "Substring of the title or source path, case-insensitive.",
        },
        "document_type": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Restrict to these document types (see corpus_stats).",
        },
        "language": {"type": "string", "description": "ISO 639-1 code, e.g. en."},
        "order": {
            "type": "string",
            "enum": ["recent", "title"],
            "default": "recent",
            "description": "Newest first, or alphabetical by title.",
        },
        "limit": {"type": "integer", "default": 25, "description": "Page size, at most 200."},
        "offset": {"type": "integer", "default": 0, "description": "Documents to skip."},
    },
}

MAX_LIMIT = 200


async def handler(
    container: Any,
    *,
    query: str | None = None,
    document_type: list[str] | None = None,
    language: str | None = None,
    order: str = "recent",
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """A page of documents with their sizes."""
    try:
        docs = container.document_repo
        passages = container.passage_repo
        limit = max(1, min(int(limit), MAX_LIMIT))
        offset = max(0, int(offset))
        if order not in ("recent", "title"):
            return envelope("invalid_input", f"order must be recent or title, not {order!r}")

        document_filter = DocumentFilter(
            document_types=document_type or None,
            language=language or None,
            title_pattern=query or None,
        )
        total = await docs.count(document_filter)
        page = await docs.list(document_filter, limit=limit, offset=offset, order=order)
        counts: dict[Any, int] = {}
        if page and hasattr(passages, "count_by_documents"):
            counts = await passages.count_by_documents([doc.id for doc in page])

        result: dict[str, Any] = {
            "documents": [
                {
                    "document_id": str(doc.id),
                    "title": doc.title,
                    "document_type": doc.document_type,
                    "language": doc.language,
                    "source": doc.source,
                    "author": (doc.metadata or {}).get("author"),
                    "ingested_at": doc.ingested_at.isoformat() if doc.ingested_at else None,
                    "passage_count": counts.get(doc.id, 0),
                }
                for doc in page
            ],
            "total": total,
            "offset": offset,
            "limit": limit,
            "next_offset": offset + limit if offset + limit < total else None,
        }
        if total == 0:
            result["note"] = (
                "No documents match."
                if query or document_type or language
                else "The corpus is empty. ingest_files adds files from the ingest "
                "folders named in the server instructions."
            )
        return result
    except Exception as e:
        logger.error("list_documents_error", error=str(e))
        return failed(TOOL_NAME, e)
