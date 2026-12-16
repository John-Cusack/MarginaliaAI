"""Which installed plugins are idle, and the one command that changes that."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from research_engine.mcp.tools import plugins_status
from research_engine.plugins import activation
from research_engine.plugins.activation import idle_plugins

pytestmark = pytest.mark.unit


def _status(plugin_id, state, *, installed=True, reason=None, version="1.0"):
    return SimpleNamespace(
        plugin_id=plugin_id,
        state=state,
        discovered=SimpleNamespace(distribution_version=version) if installed else None,
        activation=None,
        reason=reason,
    )


class TestIdlePlugins:
    def test_each_state_gets_its_command(self) -> None:
        idle = idle_plugins(
            [
                _status("history", "available"),
                _status("logos", "enabled"),
                _status("acad", "pending_approval", reason="version differs from approval"),
                _status("kindle", "error", reason="migration required: revision 1 < 2"),
                _status("gone", "missing", installed=False, reason="not installed"),
                _status("off", "disabled"),
            ]
        )

        by_id = {p.plugin_id: p for p in idle}
        assert set(by_id) == {"history", "acad", "kindle", "off"}
        assert by_id["history"].fix.startswith("research-engine plugin enable history")
        assert by_id["history"].reason == "installed, never enabled"
        assert by_id["acad"].fix.startswith("research-engine plugin approve-upgrade acad")
        assert by_id["kindle"].fix.startswith("research-engine plugin migrate kindle")
        assert by_id["off"].reason == "disabled"

    def test_an_enabled_plugin_the_server_did_not_load_is_idle(self) -> None:
        idle = idle_plugins([_status("logos", "enabled")], loaded=set())
        assert idle[0].reason.startswith("enabled but not loaded")
        assert idle[0].fix == "research-engine plugin audit logos"
        assert idle_plugins([_status("logos", "enabled")], loaded={"logos"}) == []


class TestTool:
    @pytest.mark.asyncio
    async def test_reports_state_loaded_and_fix(self, monkeypatch) -> None:
        statuses = [_status("history", "available"), _status("logos", "enabled", version="2.1")]

        async def fake_inventory(self, **kwargs):
            return statuses

        monkeypatch.setattr(activation.PluginActivationManager, "inventory", fake_inventory)
        container = SimpleNamespace(
            plugin_activations=object(),
            plugin_loader=SimpleNamespace(
                loaded_plugins={"logos": object()}, discovered_plugins=None
            ),
        )

        result = await plugins_status.handler(container)

        by_id = {p["plugin_id"]: p for p in result["plugins"]}
        assert by_id["logos"] == {
            "plugin_id": "logos",
            "state": "enabled",
            "version": "2.1",
            "installed": True,
            "loaded": True,
        }
        assert by_id["history"]["loaded"] is False
        assert by_id["history"]["fix"].startswith("research-engine plugin enable history")
        assert result["loaded"] == ["logos"]

    @pytest.mark.asyncio
    async def test_no_plugins_says_how_to_get_one(self, monkeypatch) -> None:
        async def fake_inventory(self, **kwargs):
            return []

        monkeypatch.setattr(activation.PluginActivationManager, "inventory", fake_inventory)
        result = await plugins_status.handler(SimpleNamespace(plugin_activations=object()))
        assert result["plugins"] == []
        assert 'pip install "marginalia-ai-plugin-<id>"' in result["note"]

    @pytest.mark.asyncio
    async def test_without_a_store_it_is_an_error_envelope(self) -> None:
        result = await plugins_status.handler(SimpleNamespace())
        assert result["error"]["code"] == "plugins_unavailable"
