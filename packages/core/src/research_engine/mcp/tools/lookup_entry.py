"""lookup_entry tool -- a word's entry in every reference work stored here."""

from __future__ import annotations

from typing import Any

import structlog

from research_engine.mcp.errors import envelope, failed

logger = structlog.get_logger()

TOOL_NAME = "lookup_entry"
TOOL_DESCRIPTION = (
    "Look a word up in the lexicons, dictionaries and encyclopedias stored in "
    "the library, and read its entries. Use this rather than find_passages when "
    "you want the entry itself: it matches the headword, ignoring accents, "
    "breathings, vowel-length marks and Hebrew points, so φιλια finds LSJ's "
    "φῐλία. It reads only what is stored here and never contacts a source. "
    "`match` says whether the entry is headed by the word ('headword') or only "
    "names it ('listed'), as an article on a word family does."
)

DEFAULT_LIMIT = 12
MAX_LIMIT = 50
DEFAULT_CHARS = 4_000
MAX_CHARS = 40_000

TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headword": {
            "type": "string",
            "description": (
                "The word as a dictionary lists it, in its own script: 'φιλία', "
                "'מִשְׁפָּט', 'Covenant'. Accents and points are optional."
            ),
        },
        "work": {
            "type": "string",
            "description": (
                "Look in one work only: words from its title, its abbreviation, "
                "or its source id ('Theological Dictionary', 'LLS:46.30.25')."
            ),
        },
        "limit": {
            "type": "integer",
            "default": DEFAULT_LIMIT,
            "description": f"Most entries to return (at most {MAX_LIMIT}).",
        },
        "max_chars": {
            "type": "integer",
            "default": DEFAULT_CHARS,
            "description": (
                f"Most characters of each entry to return (at most {MAX_CHARS}). "
                "A longer entry is marked truncated; read the rest with read_node."
            ),
        },
    },
    "required": ["headword"],
}


async def handler(
    container: Any,
    *,
    headword: str,
    work: str | None = None,
    limit: int = DEFAULT_LIMIT,
    max_chars: int = DEFAULT_CHARS,
) -> dict[str, Any]:
    """Return the stored entries for a word, or say what is missing."""
    try:
        work = work.strip() or None if work else None
        limit = min(max(limit, 1), MAX_LIMIT)
        max_chars = min(max(max_chars, 1), MAX_CHARS)
        result = await container.entry_lookup.find(headword, work=work, limit=limit)

        if result.works == []:
            return {
                "headword": headword,
                "status": "work_not_stored",
                "work": work,
                "entries": [],
                "next_step": (
                    f"No stored work matches {work!r}. Say so. To see whether it "
                    f"can be had, check the title with search_sources or a source "
                    f"plugin's library search, then offer to ingest it."
                ),
            }
        if not result.entries:
            return {
                "headword": headword,
                "status": "no_entry",
                "works_matched": result.works,
                "entries": [],
                "next_step": (
                    "No stored heading has this word. The entry may be filed "
                    "under a related word, or the work may be only partly "
                    "ingested: try the head of its word family, then "
                    "find_passages."
                ),
            }

        chains = await container.document_nodes_repo.get_ancestors_many(
            [entry.node.id for entry in result.entries]
        )
        entries = []
        for entry in result.entries:
            node = entry.node
            length = node.char_end - node.char_start
            text = await container.document_texts_repo.get_span(
                node.document_id, node.char_start, node.char_start + min(length, max_chars)
            )
            entries.append(
                {
                    "work": entry.work,
                    "heading": node.title,
                    "match": entry.match,
                    "text": text,
                    "char_length": length,
                    "truncated": length > max_chars,
                    "node_id": str(node.id),
                    "document_id": str(node.document_id),
                    "source": entry.source,
                    "breadcrumb": [a.title for a in chains.get(node.id, []) if a.title],
                }
            )
        return {
            "headword": headword,
            "status": "found",
            "total": result.total,
            "total_is_minimum": result.capped,
            "works_matched": result.works,
            "entries": entries,
        }
    except ValueError as e:
        return envelope("invalid_input", str(e), None)
    except Exception as e:
        logger.error("lookup_entry_error", error=str(e))
        return failed(TOOL_NAME, e)
