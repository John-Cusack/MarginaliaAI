"""What the server tells an agent about itself before the first tool call.

MCP lets a server send ``instructions`` with its initialization result, and
clients put them in the model's context. Without them an agent meets fifty
tool names and nothing else: not what the corpus is, not that it may be empty,
not that the error shape is a result rather than an exception. The text here is
short because every word of it is read on every conversation.
"""

from __future__ import annotations

from typing import Any

from research_engine.mcp.profiles import resolve_tool_allowlist


async def server_instructions(container: Any) -> str:
    """Render the instructions from what the container knows at startup."""
    documents = await container.docs.count()
    passages = await container.passages.count()
    loader = getattr(container, "plugin_loader", None)
    plugins = sorted(getattr(loader, "loaded_plugins", {}) or {})
    settings = getattr(container, "settings", None)
    profile = getattr(settings, "mcp_profile", None)
    ingest_dirs = [str(p) for p in getattr(settings, "resolved_ingest_dirs", None) or []]
    allowed = resolve_tool_allowlist(settings)
    return render_instructions(
        documents=documents,
        passages=passages,
        plugins=plugins,
        profile=profile,
        ingest_dirs=ingest_dirs,
        entry_lookup=allowed is None or "lookup_entry" in allowed,
    )


def _local_first(*, read_only: bool, entry_lookup: bool) -> str:
    """The rule no one tool can state: answer from what is stored here.

    `entry_lookup` is whether this server lists `lookup_entry`; a profile that
    leaves it out must not be told to call it.
    """
    lines = ["Answer from what is stored in this corpus."]
    if entry_lookup:
        lines.append("lookup_entry finds a word's entry in the stored lexicons and dictionaries.")
    if read_only:
        lines.append(
            "If a work the question needs is not stored, say which one and "
            "answer from what is stored."
        )
    else:
        lines.append(
            "Go to an outside source (Logos, Kindle, a journal index) for two "
            "things only: to see whether it has a title, and to ingest a work "
            "into the corpus. Do not read an outside source to answer a "
            "question. If a work the question needs is not stored, say which "
            "one, answer from what is stored, and offer to ingest it. Ingest "
            "only when asked."
        )
    lines.append(
        "Say which stored works an answer rests on, so a gap in the corpus is "
        "not mistaken for a gap in the evidence."
    )
    return " ".join(lines)


def render_instructions(
    *,
    documents: int,
    passages: int,
    plugins: list[str],
    profile: str | None = None,
    ingest_dirs: list[str] | tuple[str, ...] = (),
    entry_lookup: bool = True,
) -> str:
    read_only = profile == "reference"
    where = ", ".join(ingest_dirs) if ingest_dirs else "the configured ingest folder"
    how_to_add = (
        f"To add material, ask the user for files or folders under {where} and call "
        "ingest_files; a file elsewhere is refused with the folder to use. The "
        "terminal command `research-engine ingest <file-or-folder>` adds from anywhere."
    )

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
            "returns no hits. Say so rather than searching repeatedly. "
            + (
                "This server is read-only; adding material is done elsewhere."
                if read_only
                else how_to_add
            )
        )
    else:
        parts.append(
            f"At startup the corpus held {documents:,} document(s) and "
            f"{passages:,} passages. list_documents shows what is in it (titles, "
            "types, sizes) and corpus_stats its coverage (types, authors, dates, "
            "languages); start there before deciding what can be answered from it."
            + ("" if read_only else " " + how_to_add)
        )

    if not read_only:
        parts.append(
            "ingest_files returns within seconds for small files. A book is "
            "keyword-searchable as soon as it is stored and is then embedded for "
            "minutes (longer on a CPU); meanwhile the call returns `status: running` "
            "and ingest_status reports progress by run_id. Tell the user the "
            "estimate and what is already searchable rather than waiting silently."
        )

    parts.append(
        "Search with find_passages; widen a hit with get_passage_context, and "
        "navigate a document with get_document (metadata and outline), "
        "get_document_outline and read_node. A result's `degraded` list names what "
        "was skipped: `embedding_unavailable` means keyword matching only (the "
        "embedding model is not installed or its host is unreachable), "
        "`rerank_unavailable` means results are in fused order; `notes` says why "
        "and what restores it. Tell the user when results are degraded, and relay "
        "the note."
    )

    parts.append(_local_first(read_only=read_only, entry_lookup=entry_lookup))

    parts.append(
        'A tool never raises. It returns {"error": {"code", "message", "details", '
        '"fix"}} instead; `message` says what is wrong and `fix`, when present, is '
        "the command or setting that changes it. Relay both to the user: "
        "configuration fixes (installing an extra, setting an RE_ variable, "
        "enabling a plugin) happen in their terminal or settings file, not here."
    )

    if plugins:
        parts.append(
            f"Enabled plugins: {', '.join(plugins)}. Their tools are listed "
            "with the others, named <plugin>_<tool>, with their own descriptions. "
            "plugins_status lists every installed plugin, its state and the "
            "command that enables one."
        )
    else:
        parts.append(
            "No plugins are enabled. plugins_status lists what is installed; "
            "enabling one is `research-engine plugin enable <id>` in a terminal, "
            "then a restart of this server."
        )

    if read_only:
        parts.append(
            "This server runs the read-only `reference` profile: it searches "
            "and reads, and exposes nothing that writes or spends."
        )
    elif profile == "assistant":
        parts.append(
            "This server runs the `assistant` profile: search, read, cite and add "
            "material, plus any enabled plugin's tools. The research-workbench "
            "tools (claims, extraction, works) appear when RE_MCP_PROFILE is unset."
        )

    return "\n\n".join(parts)
