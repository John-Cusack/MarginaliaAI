"""The server tells the agent what it is before the first tool call.

Without `instructions` a client hands the model fifty tool names and nothing
else; the common first failure is an agent searching an empty corpus again and
again, the second is telling the user to open a terminal for what a tool does.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from research_engine import __version__
from research_engine.mcp import server as mcp_server
from research_engine.mcp.instructions import render_instructions, server_instructions

pytestmark = pytest.mark.unit

DIRS = ["/Users/joe/Documents/Marginalia"]


class TestRender:
    def test_an_empty_corpus_says_so_and_names_the_ingest_folder(self) -> None:
        text = render_instructions(documents=0, passages=0, plugins=[], ingest_dirs=DIRS)

        assert "EMPTY" in text
        assert "ingest_files" in text
        assert "/Users/joe/Documents/Marginalia" in text
        assert "research-engine ingest" in text
        assert "No plugins are enabled" in text
        assert "plugins_status" in text

    def test_a_populated_corpus_gives_its_size_and_sends_to_the_discovery_tools(self) -> None:
        text = render_instructions(
            documents=1234, passages=1_038_233, plugins=["history"], ingest_dirs=DIRS
        )

        assert "1,234 document" in text
        assert "1,038,233 passages" in text
        assert "list_documents" in text
        assert "corpus_stats" in text
        assert "Enabled plugins: history" in text
        assert "EMPTY" not in text

    def test_long_ingests_are_explained(self) -> None:
        text = render_instructions(documents=1, passages=1, plugins=[])
        assert "status: running" in text
        assert "ingest_status" in text

    def test_the_degraded_markers_and_error_shape_are_explained(self) -> None:
        text = render_instructions(documents=1, passages=1, plugins=[])

        assert "embedding_unavailable" in text
        assert "rerank_unavailable" in text
        assert '"error"' in text
        assert '"fix"' in text

    def test_the_reference_profile_is_declared_read_only_and_does_not_offer_ingest(self) -> None:
        text = render_instructions(documents=0, passages=0, plugins=[], profile="reference")
        assert "read-only" in text
        assert "ingest_files" not in text

    def test_the_assistant_profile_says_what_it_leaves_out(self) -> None:
        text = render_instructions(documents=1, passages=1, plugins=[], profile="assistant")
        assert "`assistant` profile" in text
        assert "RE_MCP_PROFILE is unset" in text


@pytest.mark.asyncio
async def test_instructions_come_from_the_container() -> None:
    container = SimpleNamespace(
        docs=SimpleNamespace(count=AsyncMock(return_value=0)),
        passages=SimpleNamespace(count=AsyncMock(return_value=0)),
        plugin_loader=SimpleNamespace(loaded_plugins={"logos": object()}),
        settings=SimpleNamespace(mcp_profile="assistant", resolved_ingest_dirs=["/inbox"]),
    )

    text = await server_instructions(container)

    assert "EMPTY" in text
    assert "/inbox" in text
    assert "Enabled plugins: logos" in text
    assert "`assistant` profile" in text


def test_the_server_carries_the_instructions_and_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "register_core_tools", lambda server, container: None)

    server = mcp_server.build_mcp_server(SimpleNamespace(), instructions="hello agent")
    options = server.create_initialization_options()

    assert server.instructions == "hello agent"
    assert options.instructions == "hello agent"
    assert options.server_version == __version__
