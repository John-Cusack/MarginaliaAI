"""What to do about an error, said as a command: the `fix` of the error envelope.

The messages the engine raises already explain themselves. What an agent
relaying one to a layperson still lacks is the one line to act on: the
install command, the setting to change, the tool to call. This module is the
central map from an exception, or a message, to that line, so the tools do
not each carry a copy.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from research_engine.installation import NO_PYTORCH, extra_fix

if TYPE_CHECKING:
    from research_engine.plugins.activation import IdlePlugin

_EXTRA = re.compile(r"marginalia-ai\[([a-z-]+)\]")

RESTART = "then restart the server"

PERMISSION_FIX = (
    "`research-engine plugin audit {plugin}` shows what the plugin's manifest "
    "declares; `research-engine plugin enable {plugin}` (or `approve-upgrade` "
    "after a change) approves the installed manifest, " + RESTART + ". A "
    "permission the manifest does not declare cannot be granted."
)
INGEST_PATH_FIX = (
    "Put the files under one of the ingest folders the server instructions "
    "name, or add their folder to RE_INGEST_DIRS in the settings file, " + RESTART + "."
)
INFERENCE_HOST_FIX = (
    "Start the inference host (`research-engine embed-server` on that machine), "
    "or set RE_EMBEDDING_PROVIDER=local_bge to run on this computer, " + RESTART + "."
)
CONFIGURATION_FIX = (
    "Set the named RE_ variable in the settings file (`research-engine config "
    "show --all` lists them with their values), " + RESTART + "."
)


def extra_remedy(extra: str) -> str:
    """How to add an optional extra to this installation, or why that cannot work."""
    fix = extra_fix(extra)
    return fix if fix == NO_PYTORCH else f"{fix}, {RESTART}"


def remedy_for_text(text: str) -> str | None:
    """The fix a message implies, when it names one."""
    if "models pull" in text:
        return "research-engine models pull"
    match = _EXTRA.search(text)
    if match:
        return extra_remedy(match.group(1))
    if "embeddings backfill" in text:
        return "research-engine embeddings backfill"
    if "RE_RERANKER_PROVIDER" in text and "accelerator" in text:
        return (
            "RE_RERANKER_PROVIDER=none in the settings file turns reranking off and "
            "silences this; local_bge runs it on the CPU anyway."
        )
    if "RE_INGEST_DIRS" in text or "vault" in text:
        return INGEST_PATH_FIX
    if "asleep" in text or "unreachable" in text or "did not answer" in text:
        return INFERENCE_HOST_FIX
    return None


def remedy_for(exc: BaseException) -> str | None:
    """The fix for an exception: by type where the type says enough, else by message."""
    from research_engine.domain.errors import (
        ConfigurationError,
        EmbeddingUnavailable,
        IngestRefused,
        RerankUnavailable,
        WorksNotConfigured,
    )
    from research_engine_sdk import PermissionDenied

    if isinstance(exc, PermissionDenied):
        return PERMISSION_FIX.format(plugin=exc.plugin)
    if isinstance(exc, WorksNotConfigured):
        return (
            "Set RE_WORKS_DIR in the settings file to the folder holding works/*.md, "
            + RESTART
            + "."
        )
    if isinstance(exc, IngestRefused):
        return INGEST_PATH_FIX
    from_text = remedy_for_text(str(exc))
    if from_text:
        return from_text
    if isinstance(exc, (EmbeddingUnavailable, RerankUnavailable)):
        return "research-engine doctor --quick reports the inference setup and names the fix."
    if isinstance(exc, ConfigurationError):
        return CONFIGURATION_FIX
    return None


def idle_plugin_hint(idle: list[IdlePlugin]) -> tuple[Any, str | None]:
    """Details and fix for an unknown tool that may belong to an idle plugin."""
    if not idle:
        return None, None
    details = {
        "installed_not_running": [
            {"plugin_id": p.plugin_id, "state": p.state, "reason": p.reason, "fix": p.fix}
            for p in idle
        ]
    }
    fix = (
        "If this tool belongs to one of the installed plugins that are not running, "
        f"enable it: {idle[0].fix}. plugins_status lists them."
    )
    return details, fix


async def unknown_tool_envelope(container: Any, name: str) -> dict[str, Any]:
    """The `unknown_tool` error, with the profile and idle plugins that may explain it."""
    from research_engine.mcp.errors import envelope
    from research_engine.plugins.activation import idle_plugins_for

    message = f"Unknown tool: {name}."
    settings = getattr(container, "settings", None)
    profile = getattr(settings, "mcp_profile", None)
    if profile:
        message += (
            f" This server runs the `{profile}` profile, which exposes a subset of the "
            "tools; the full set is listed when RE_MCP_PROFILE is unset."
        )
    try:
        idle = await idle_plugins_for(container)
    except Exception:  # noqa: BLE001 - a hint, never a second failure
        idle = []
    details, fix = idle_plugin_hint(idle)
    return envelope("unknown_tool", message, details, fix=fix)
