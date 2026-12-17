"""`research-engine mcp-config`: a client entry that launches from a GUI app.

The documented entry was `"command": "research-engine"`. A GUI-launched client
has no shell PATH, so that spawn fails and the client says only "disconnected".
The command writes an absolute path and pins the env file the terminal
resolved, so the server the client starts reads the settings the person saw.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from research_engine.cli import mcp_config
from research_engine.cli.main import app
from research_engine.domain.errors import ConfigurationError

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if key.startswith("RE_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RE_DATA_DIR", str(tmp_path / "data"))


class TestLaunchCommand:
    def test_prefers_the_console_script_beside_the_interpreter(self, tmp_path: Path) -> None:
        """Every install kind (venv, pipx, uv tool) puts it there."""
        bindir = tmp_path / "venv" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "python").write_text("")
        name = "research-engine.exe" if os.name == "nt" else "research-engine"
        (bindir / name).write_text("")

        command, args = mcp_config.launch_command(str(bindir / "python"))

        assert command == str(bindir / name)
        assert args == []

    def test_falls_back_to_the_interpreter_with_dash_m(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Never a bare name: that is the spawn that fails under a GUI app."""
        monkeypatch.setattr(mcp_config.shutil, "which", lambda _name: None)
        interpreter = tmp_path / "python"
        interpreter.write_text("")

        command, args = mcp_config.launch_command(str(interpreter))

        assert command == str(interpreter)
        assert args == ["-m", "research_engine.cli.main"]

    def test_the_entry_is_absolute_and_ends_in_serve(self) -> None:
        entry = mcp_config.server_entry()

        assert os.path.isabs(entry["command"])
        assert entry["args"][-1] == "serve"


class TestLaunchEnv:
    def test_pins_the_env_file_the_terminal_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The client starts the server from its own directory, where the walk-up finds nothing."""
        env_file = tmp_path / "data" / ".env"
        env_file.parent.mkdir()
        env_file.write_text("RE_LOG_LEVEL=DEBUG\n")
        # Not from inside a checkout, whose own .env the walk-up would find.
        monkeypatch.chdir(tmp_path)

        env = mcp_config.launch_env()

        assert env["RE_ENV_FILE"] == str(env_file.resolve())
        assert env["RE_DATA_DIR"] == str(tmp_path / "data")

    def test_nothing_to_pin_means_no_env_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RE_DATA_DIR")
        monkeypatch.setattr(mcp_config, "find_env_file", lambda: type("R", (), {"path": None})())

        assert mcp_config.launch_env() == {}
        assert "env" not in mcp_config.server_entry()


class TestClaudeDesktopPath:
    def test_macos(self, tmp_path: Path) -> None:
        path = mcp_config.claude_desktop_config_path("darwin", {}, home=tmp_path)
        assert (
            path
            == tmp_path
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )

    def test_windows_uses_appdata(self, tmp_path: Path) -> None:
        path = mcp_config.claude_desktop_config_path(
            "win32", {"APPDATA": str(tmp_path / "Roaming")}, home=tmp_path
        )
        assert path == tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json"

    def test_linux(self, tmp_path: Path) -> None:
        path = mcp_config.claude_desktop_config_path("linux", {}, home=tmp_path)
        assert path == tmp_path / ".config" / "Claude" / "claude_desktop_config.json"


class TestWrite:
    def test_adds_the_entry_and_keeps_everything_else(self, tmp_path: Path) -> None:
        target = tmp_path / "claude_desktop_config.json"
        target.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))

        backup = mcp_config.write_client_config(target, {"command": "/abs/research-engine"})

        written = json.loads(target.read_text())
        assert written["mcpServers"]["other"] == {"command": "x"}
        assert written["mcpServers"]["research-engine"] == {"command": "/abs/research-engine"}
        assert written["theme"] == "dark"
        assert backup == tmp_path / "claude_desktop_config.json.bak"
        assert json.loads(backup.read_text())["mcpServers"] == {"other": {"command": "x"}}

    def test_creates_the_file_and_its_folders_when_absent(self, tmp_path: Path) -> None:
        target = tmp_path / "Claude" / "claude_desktop_config.json"

        backup = mcp_config.write_client_config(target, {"command": "x"})

        assert backup is None
        assert json.loads(target.read_text()) == {
            "mcpServers": {"research-engine": {"command": "x"}}
        }

    def test_a_file_that_is_not_json_is_left_alone(self, tmp_path: Path) -> None:
        target = tmp_path / "claude_desktop_config.json"
        target.write_text("{not json")

        with pytest.raises(ConfigurationError, match="not valid JSON"):
            mcp_config.write_client_config(target, {"command": "x"})

        assert target.read_text() == "{not json"
        assert not target.with_name(target.name + ".bak").exists()


class TestCommand:
    def test_prints_a_snippet_by_default(self) -> None:
        result = CliRunner().invoke(app, ["mcp-config"])

        assert result.exit_code == 0, result.output
        snippet = json.loads(result.stdout)
        assert set(snippet["mcpServers"]) == {"research-engine"}
        assert "--write" in result.output

    def test_write_lands_in_the_given_path(self, tmp_path: Path) -> None:
        target = tmp_path / "cfg.json"

        result = CliRunner().invoke(app, ["mcp-config", "--write", "--path", str(target)])

        assert result.exit_code == 0, result.output
        entry = json.loads(target.read_text())["mcpServers"]["research-engine"]
        assert entry["args"][-1] == "serve"
        assert "reopen Claude Desktop" in result.output

    def test_claude_code_gets_the_registration_command(self) -> None:
        result = CliRunner().invoke(app, ["mcp-config", "--client", "claude-code"])

        assert result.exit_code == 0, result.output
        assert "claude mcp add-json --scope user research-engine" in result.output
        payload = result.output.split("research-engine '", 1)[1].rsplit("'", 1)[0]
        assert json.loads(payload)["args"][-1] == "serve"

    def test_an_unknown_client_is_refused(self) -> None:
        result = CliRunner().invoke(app, ["mcp-config", "--client", "cursor"])

        assert result.exit_code == 2
        assert "claude-desktop" in result.output


def test_the_default_target_is_a_claude_desktop_config() -> None:
    assert mcp_config.claude_desktop_config_path().name == "claude_desktop_config.json"
