"""Which tools an MCP server exposes, when it should not expose all of them.

A corpus served to other agents is a reference, not a workbench. Every core
tool used to be listed and callable on every server, including the ones that
write (`work_publish`, `upsert_*`, `claim_upsert`), spend LLM money
(`extract`), or call any other tool without validating its input
(`ingest_execute`). A profile names the set a deployment means to offer; the
catalogue filters both `list_tools` and `call_tool` through it, and
`dispatch_tool` refuses anything outside it, so a trampoline cannot reach past
the list either.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from research_engine.config.settings import Settings

logger = structlog.get_logger()

#: Read-only search, reading, locating and quote verification. Nothing here
#: writes to the corpus, ingests, or calls an LLM.
REFERENCE_TOOLS: frozenset[str] = frozenset({
    "find_passages",
    "get_document",
    "get_passage_context",
    "similar_to",
    "get_document_outline",
    "read_node",
    "locate_passage",
    "list_available_filters",
    "corpus_stats",
    "verify_quote",
    "citations",
})

#: One person's assistant: everything in `reference`, plus seeing what is in
#: the corpus, adding files to it, and knowing which plugins are installed.
#: Nothing that spends LLM money or edits the research workbench (claims,
#: extraction, works). Pack tools pass through: the user enabled each plugin
#: in a terminal, deliberately.
ASSISTANT_TOOLS: frozenset[str] = REFERENCE_TOOLS | frozenset({
    "list_documents",
    "ingest_files",
    "ingest_status",
    "plugins_status",
})

PROFILES: dict[str, frozenset[str]] = {
    "reference": REFERENCE_TOOLS,
    "assistant": ASSISTANT_TOOLS,
}

#: Profiles whose allowlist names core tools only, and lets every pack tool
#: through. `reference` is not one: a read-only corpus must not grow tools
#: because a pack was installed beside it.
PACKS_OPEN: frozenset[str] = frozenset({"assistant"})


def packs_pass_through(settings: Settings | Any) -> bool:
    """Whether pack tools are exposed regardless of the profile's allowlist.

    An explicit `RE_MCP_TOOLS` closes that door again: a list is a list.
    """
    profile = getattr(settings, "mcp_profile", None)
    explicit = getattr(settings, "resolved_mcp_tools", None)
    return profile in PACKS_OPEN and explicit is None


def resolve_tool_allowlist(settings: Settings | Any) -> frozenset[str] | None:
    """The tool names this server may expose, or None for every tool.

    `RE_MCP_TOOLS` alone is the allowlist. With a profile it can only narrow
    the profile: an allowlist that silently widened a read-only profile would
    make the profile name a lie.
    """
    profile = getattr(settings, "mcp_profile", None)
    explicit = getattr(settings, "resolved_mcp_tools", None)
    if profile is None and explicit is None:
        return None
    allowed = PROFILES[profile] if profile is not None else None
    if explicit is not None:
        if allowed is not None:
            widened = explicit - allowed
            if widened:
                logger.warning(
                    "mcp_tools_outside_profile_ignored",
                    profile=profile,
                    tools=sorted(widened),
                )
            allowed = allowed & explicit
        else:
            allowed = explicit
    return allowed
