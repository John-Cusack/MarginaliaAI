"""`research-engine config paths`: where everything is, before a move or an uninstall."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from research_engine.cli.main import app
from research_engine.cli.mcp_config import claude_desktop_log_path
from research_engine.config.settings import ENV_PREFIX

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

runner = CliRunner()


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No checkout `.env`, no inherited database, a data directory of its own."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    for key in ("DB_URL", "DB_DIR", "ENV_FILE", "INGEST_DIRS"):
        monkeypatch.delenv(f"{ENV_PREFIX}{key}", raising=False)
    monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def test_names_every_place_on_a_fresh_machine(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This machine's Hugging Face cache must not decide what a fresh one shows.
    monkeypatch.setattr(
        "research_engine.adapters.inference.models.cached_size_bytes", lambda name: None
    )

    result = runner.invoke(app, ["config", "paths"])

    assert result.exit_code == 0, result.output
    out = result.output
    assert str(isolated / "data" / ".env") in out
    assert "not written yet" in out
    assert str(isolated / "data" / "postgres") in out
    assert "created by the first command" in out
    assert "ingest folder" in out
    assert "not downloaded" in out
    assert "claude_desktop_config.json" in out
    assert "mcp-server-research-engine.log" in out


def test_reports_the_database_size_and_folder_state_once_they_exist(isolated: Path) -> None:
    db_dir = isolated / "data" / "postgres"
    db_dir.mkdir(parents=True)
    (db_dir / "base").mkdir()
    (db_dir / "base" / "blob").write_bytes(b"x" * 3_000_000)
    (isolated / "home" / "Documents" / "Marginalia").mkdir(parents=True)

    result = runner.invoke(app, ["config", "paths"])

    assert result.exit_code == 0, result.output
    assert "3 MB on disk" in result.output
    assert "Marginalia" in result.output
    assert "exists" in result.output


def test_never_prints_the_database_password(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(f"{ENV_PREFIX}DB_URL", "postgresql+asyncpg://re:hunter2@db.example/re")

    result = runner.invoke(app, ["config", "paths"])

    assert result.exit_code == 0, result.output
    assert "hunter2" not in result.output
    assert "a server you run" in result.output


class TestClaudeDesktopLogPath:
    def test_macos(self, tmp_path: Path) -> None:
        assert claude_desktop_log_path("darwin", {}, tmp_path) == (
            tmp_path / "Library" / "Logs" / "Claude" / "mcp-server-research-engine.log"
        )

    def test_windows_follows_appdata(self, tmp_path: Path) -> None:
        got = claude_desktop_log_path("win32", {"APPDATA": str(tmp_path / "Roaming")}, tmp_path)
        assert got == tmp_path / "Roaming" / "Claude" / "logs" / "mcp-server-research-engine.log"

    def test_linux(self, tmp_path: Path) -> None:
        assert claude_desktop_log_path("linux", {}, tmp_path) == (
            tmp_path / ".config" / "Claude" / "logs" / "mcp-server-research-engine.log"
        )
