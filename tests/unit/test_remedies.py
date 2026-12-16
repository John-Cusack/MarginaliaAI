"""Every error the agent sees can carry the one line that fixes it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from research_engine.domain.errors import (
    ConfigurationError,
    EmbeddingUnavailable,
    IngestRefused,
    RerankUnavailable,
    WorksNotConfigured,
)
from research_engine.mcp import remedies
from research_engine.mcp.errors import envelope, failed
from research_engine.plugins.activation import IdlePlugin
from research_engine_sdk import PermissionDenied

pytestmark = pytest.mark.unit


class TestRemedyFor:
    def test_a_missing_extra_becomes_the_install_line(self) -> None:
        exc = EmbeddingUnavailable(
            "Local embedding support is not installed. Install marginalia-ai[local-inference] "
            "or set RE_EMBEDDING_PROVIDER=remote_api."
        )
        assert remedies.remedy_for(exc) == (
            'python -m pip install "marginalia-ai[local-inference]", then restart the server'
        )

    def test_a_model_not_downloaded_becomes_models_pull(self) -> None:
        exc = EmbeddingUnavailable(
            "BAAI/bge-m3 has not been downloaded yet. Run `research-engine models pull` once."
        )
        assert remedies.remedy_for(exc) == "research-engine models pull"

    def test_a_sleeping_host_names_the_host_fix(self) -> None:
        assert "embed-server" in remedies.remedy_for(EmbeddingUnavailable("gpu-host is asleep"))

    def test_the_cpu_reranker_note_points_at_the_setting(self) -> None:
        exc = RerankUnavailable(
            "Reranking is skipped: no GPU or Apple accelerator was found. "
            "Set RE_RERANKER_PROVIDER=local_bge to run it anyway."
        )
        assert "RE_RERANKER_PROVIDER=none" in remedies.remedy_for(exc)

    def test_permission_denied_names_the_approval_commands(self) -> None:
        fix = remedies.remedy_for(PermissionDenied("history", "network"))
        assert "research-engine plugin enable history" in fix
        assert "plugin.yaml" not in fix
        assert "plugin.yaml" not in str(PermissionDenied("history", "network"))

    def test_other_configuration_errors_point_at_the_settings_file(self) -> None:
        assert "config show" in remedies.remedy_for(ConfigurationError("RE_FOO is unset"))
        assert "RE_WORKS_DIR" in remedies.remedy_for(WorksNotConfigured("no works dir"))
        assert "RE_INGEST_DIRS" in remedies.remedy_for(IngestRefused("under the vault"))

    def test_an_unknown_error_has_no_fix(self) -> None:
        assert remedies.remedy_for(RuntimeError("boom")) is None


class TestEnvelope:
    def test_fix_is_present_only_when_known(self) -> None:
        assert "fix" not in envelope("x", "y")["error"]
        assert envelope("x", "y", fix="do z")["error"]["fix"] == "do z"

    def test_failed_derives_the_code_and_adds_the_fix(self) -> None:
        result = failed("find_passages", EmbeddingUnavailable("Run `research-engine models pull`."))
        assert result["error"]["code"] == "find_passages_failed"
        assert result["error"]["fix"] == "research-engine models pull"

    def test_failed_never_has_an_empty_message(self) -> None:
        class Silent(Exception):
            pass

        assert failed("t", Silent())["error"]["message"] == "Silent"


class TestUnknownTool:
    @pytest.mark.asyncio
    async def test_idle_plugins_are_offered_as_the_explanation(self, monkeypatch) -> None:
        idle = [
            IdlePlugin(
                "history",
                "available",
                "installed, never enabled",
                "research-engine plugin enable history, then restart the server",
            )
        ]

        async def fake_idle(container):
            return idle

        monkeypatch.setattr("research_engine.plugins.activation.idle_plugins_for", fake_idle)
        container = SimpleNamespace(settings=SimpleNamespace(mcp_profile="assistant"))

        result = await remedies.unknown_tool_envelope(container, "history_timeline")

        error = result["error"]
        assert error["code"] == "unknown_tool"
        assert "`assistant` profile" in error["message"]
        assert error["details"]["installed_not_running"][0]["plugin_id"] == "history"
        assert "plugin enable history" in error["fix"]

    @pytest.mark.asyncio
    async def test_without_an_activation_store_there_is_no_hint(self) -> None:
        result = await remedies.unknown_tool_envelope(SimpleNamespace(), "nope")
        assert result["error"]["details"] is None
        assert "fix" not in result["error"]
