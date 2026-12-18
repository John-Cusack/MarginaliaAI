"""plugins_status tool -- which plugins are installed, running, or waiting on a command."""

from __future__ import annotations

from typing import Any

import structlog

from research_engine.installation import plugin_command
from research_engine.mcp.errors import envelope, failed

logger = structlog.get_logger()

TOOL_NAME = "plugins_status"
TOOL_DESCRIPTION = (
    "The plugins this installation knows: each one's id, version, state "
    "(enabled, available, disabled, pending_approval, error, missing) and whether "
    "its tools are loaded in this server. For a plugin that is installed but not "
    "running, `reason` says why and `fix` gives the terminal command that changes "
    "it; enabling is a one-time approval in the terminal, never done from here, "
    "and takes effect after a restart of this server."
)
TOOL_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


async def handler(container: Any) -> dict[str, Any]:
    """Inventory with the remedy for every plugin that is not serving tools."""
    try:
        from research_engine.plugins.activation import PluginActivationManager, idle_plugins

        repository = getattr(container, "plugin_activations", None)
        if repository is None:
            return envelope(
                "plugins_unavailable",
                "This server has no plugin activation store.",
            )
        loader = getattr(container, "plugin_loader", None)
        loaded = set(getattr(loader, "loaded_plugins", {}) or {})
        statuses = await PluginActivationManager(repository).inventory(
            discovered_plugins=getattr(loader, "discovered_plugins", None)
        )
        idle = {p.plugin_id: p for p in idle_plugins(statuses, loaded=loaded)}

        plugins = []
        for status in statuses:
            plugin = status.discovered
            activation = status.activation
            entry: dict[str, Any] = {
                "plugin_id": status.plugin_id,
                "state": str(getattr(status.state, "value", status.state)),
                "version": (
                    plugin.distribution_version
                    if plugin is not None
                    else getattr(activation, "distribution_version", None)
                ),
                "installed": plugin is not None,
                "loaded": status.plugin_id in loaded,
            }
            if status.plugin_id in idle:
                entry["reason"] = idle[status.plugin_id].reason
                entry["fix"] = idle[status.plugin_id].fix
            elif status.reason:
                entry["reason"] = status.reason
            plugins.append(entry)

        result: dict[str, Any] = {"plugins": plugins, "loaded": sorted(loaded)}
        if not plugins:
            result["note"] = (
                "No plugin is installed. Plugins are installed in a terminal with "
                f"`{plugin_command('<id>')}`, then enabled with "
                "`research-engine plugin enable <id>`."
            )
        return result
    except Exception as e:
        logger.error("plugins_status_error", error=str(e))
        return failed(TOOL_NAME, e)
