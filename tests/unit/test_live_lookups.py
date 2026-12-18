"""Questions are answered from the local library unless the owner says otherwise.

A pack marks the tools that answer by reading a remote service. They stay off
the surface, and say what to do instead when called by name, until
`RE_LIVE_LOOKUPS` is on.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from research_engine.config.settings import Settings
from research_engine.mcp.dispatch import dispatch_tool, refresh_pack_tools
from research_engine.mcp.instructions import render_instructions, server_instructions
from research_engine.mcp.profiles import resolve_tool_allowlist
from research_engine.mcp.server import build_mcp_server
from tests.unit.test_mcp_profiles import _listed, _pack_tool, _wire

pytestmark = pytest.mark.unit


async def _read_remote(**_kwargs: Any) -> dict[str, Any]:
    return {"text": "from the source"}


_read_remote._tool_live_lookup = True  # type: ignore[attr-defined]

TOOLS = {"logos.get_entry": _read_remote, "logos.library": _pack_tool}


async def test_live_tools_are_off_by_default_and_the_rest_are_not() -> None:
    server, _ = _wire(Settings(), TOOLS)
    listed = await _listed(server)
    assert "logos.get_entry" not in listed
    assert {"logos.library", "find_passages", "lookup_entry"} <= listed


async def test_a_call_by_name_is_told_what_to_do_instead() -> None:
    server, _ = _wire(Settings(), TOOLS)
    [msg] = await server.call_fn("logos.get_entry", {})
    error = json.loads(msg["text"])["error"]
    assert error["code"] == "live_lookups_off"
    for advice in ("lookup_entry", "ingest", "RE_LIVE_LOOKUPS=true"):
        assert advice in error["message"]


async def test_one_switch_brings_them_back(monkeypatch) -> None:
    monkeypatch.setenv("RE_LIVE_LOOKUPS", "true")
    server, container = _wire(Settings(), TOOLS)
    assert "logos.get_entry" in await _listed(server)
    [msg] = await server.call_fn("logos.get_entry", {})
    assert json.loads(msg["text"]) == {"text": "from the source"}
    assert await dispatch_tool(container, "logos.get_entry") == {"text": "from the source"}


@pytest.mark.parametrize("name", ["logos.get_entry", "logos_get_entry"])
async def test_another_tool_cannot_reach_a_live_one(name: str) -> None:
    _, container = _wire(Settings(), TOOLS)
    with pytest.raises(PermissionError, match="live lookups are off"):
        await dispatch_tool(container, name)


async def test_a_pack_installed_later_is_held_to_the_same_rule() -> None:
    server, container = _wire(Settings())
    container.registry.register_mcp_tool("logos.get_entry", _read_remote, "logos")
    container.registry.register_mcp_tool("logos.library", _pack_tool, "logos")
    refresh_pack_tools(container)
    listed = await _listed(server)
    assert "logos.library" in listed
    assert "logos.get_entry" not in listed


async def test_the_switch_does_not_widen_a_profile() -> None:
    server, _ = _wire(Settings(mcp_profile="reference", live_lookups=True), TOOLS)
    assert "logos.get_entry" not in await _listed(server)


async def test_the_assistant_profile_lets_plugins_through_but_not_their_live_tools() -> None:
    server, _ = _wire(Settings(mcp_profile="assistant"), TOOLS)
    listed = await _listed(server)
    assert "logos.library" in listed
    assert "logos.get_entry" not in listed
    [msg] = await server.call_fn("logos.get_entry", {})
    assert json.loads(msg["text"])["error"]["code"] == "live_lookups_off"


async def test_every_client_is_told_the_rule() -> None:
    _, container = _wire(Settings())
    container.docs = SimpleNamespace(count=AsyncMock(return_value=1))
    container.passages = SimpleNamespace(count=AsyncMock(return_value=1))
    sent = await server_instructions(container)
    server = build_mcp_server(container, instructions=sent)
    assert server.create_initialization_options().instructions == sent
    for rule in ("is stored", "lookup_entry", "Do not read an outside source", "ingest"):
        assert rule in sent


@pytest.mark.parametrize("profile", ["reference", "assistant"])
def test_a_profile_without_the_lookup_is_not_told_to_call_it(profile: str) -> None:
    allowed = resolve_tool_allowlist(Settings(mcp_profile=profile))
    assert allowed is not None and "lookup_entry" not in allowed
    sent = render_instructions(
        documents=1, passages=1, plugins=[], profile=profile, entry_lookup=False
    )
    assert "lookup_entry" not in sent
    assert "is stored" in sent


def test_a_read_only_server_is_not_told_to_ingest() -> None:
    sent = render_instructions(documents=1, passages=1, plugins=[], profile="reference")
    assert "ingest" not in sent.replace("ingested", "")


def test_the_instructions_name_only_tools_that_exist() -> None:
    from research_engine.mcp.dispatch import _CORE_TOOL_MAP

    sent = render_instructions(documents=1, passages=1, plugins=[])
    for name in ("find_passages", "lookup_entry", "read_node", "verify_quote"):
        assert name in sent
        assert name in _CORE_TOOL_MAP
