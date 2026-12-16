"""What the server tells an agent about itself before the first tool call.

MCP lets a server send ``instructions`` with its initialization result, and
clients put them in the model's context. Without them an agent meets forty-six
tool names and nothing else: not what the corpus is, not that it may be empty,
not that the error shape is a result rather than an exception. The text here is
short because every word of it is read on every conversation.
"""

from __future__ import annotations

from typing import Any


async def server_instructions(container: Any) -> str:
    """Render the instructions from what the container knows at startup."""
    documents = await container.docs.count()
    passages = await container.passages.count()
    loader = getattr(container, "plugin_loader", None)
    plugins = sorted(getattr(loader, "loaded_plugins", {}) or {})
    settings = getattr(container, "settings", None)
    read_only = getattr(settings, "mcp_profile", None) == "reference"
    return render_instructions(
        documents=documents, passages=passages, plugins=plugins, read_only=read_only
    )


def render_instructions(
    *, documents: int, passages: int, plugins: list[str], read_only: bool
) -> str:
    parts = [
        "MarginaliaAI serves a research corpus: books, papers and documents the "
        "user chose, stored as canonical text and indexed for hybrid search. "
        "Every search hit carries a document_id and character offsets, so an "
        "answer can cite the exact place, and verify_quote checks a quotation "
        "against the text.",
    ]

    if documents == 0:
        parts.append(
            "The corpus is EMPTY: nothing has been ingested, so every search "
            "returns no hits. Say so rather than searching repeatedly. Adding "
            "material is done in a terminal, not through these tools: "
            "`research-engine ingest <file-or-folder>` takes PDF, EPUB, HTML, "
            "Markdown and plain text."
        )
    else:
        parts.append(
            f"At startup the corpus held {documents:,} document(s) and "
            f"{passages:,} passages. Call corpus_stats first to see what it "
            "covers (types, authors, dates, languages) before deciding what can "
            "be answered from it. Adding material is done in a terminal: "
            "`research-engine ingest <file-or-folder>`."
        )

    parts.append(
        "Search with find_passages; widen a hit with get_passage_context, and "
        "navigate a document with get_document_outline and read_node. A "
        "result's `degraded` list names what was skipped: `embedding_unavailable` "
        "means keyword matching only (the embedding model is not installed or "
        "its host is unreachable), `rerank_unavailable` means results are in "
        "fused order; `notes` says why and what restores it. Tell the user "
        "when results are degraded, and relay the note."
    )

    parts.append(
        'A tool never raises. It returns {"error": {"code", "message", '
        '"details"}} instead; the message says what to change. Relay it to '
        "the user: configuration fixes (installing an extra, setting an RE_ "
        "variable) happen in their terminal, not here."
    )

    if plugins:
        parts.append(
            f"Enabled plugins: {', '.join(plugins)}. Their tools are listed "
            "with the others, named <plugin>_<tool>, with their own descriptions."
        )
    else:
        parts.append(
            "No plugins are enabled. Enabling one is `research-engine plugin "
            "enable <id>` in a terminal, then a restart of this server."
        )

    if read_only:
        parts.append(
            "This server runs the read-only `reference` profile: it searches "
            "and reads, and exposes nothing that writes or spends."
        )

    return "\n\n".join(parts)
