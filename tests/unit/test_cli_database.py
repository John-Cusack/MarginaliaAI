"""`research-engine db stop`: the explicit way down for the embedded server.

Nothing here starts PostgreSQL. The command's decisions are pinned: it refuses
to pretend about a server it did not start, says who still holds the embedded
one, and reports stop versus not-running in words.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from research_engine.adapters.storage.postgres import server
from research_engine.cli.main import app
from research_engine.config.settings import Settings

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

runner = CliRunner()


@pytest.fixture
def embedded_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "postgres"
    settings = Settings(db_url=None, data_dir=tmp_path, db_dir=data_dir, _env_file=None)
    monkeypatch.setattr("research_engine.config.load_settings", lambda: settings)
    return data_dir


def test_stops_a_running_embedded_server(
    embedded_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped: list[Path] = []
    monkeypatch.setattr(server, "stop_embedded", lambda d: stopped.append(d) or True)

    result = runner.invoke(app, ["db", "stop"])

    assert result.exit_code == 0, result.output
    assert stopped == [embedded_settings]
    assert "Stopped the embedded PostgreSQL" in result.output
    assert "still use it" not in result.output


def test_says_when_nothing_was_running(
    embedded_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "stop_embedded", lambda d: False)

    result = runner.invoke(app, ["db", "stop"])

    assert result.exit_code == 0, result.output
    assert "No embedded PostgreSQL is running" in result.output


def test_names_the_processes_that_still_hold_it(
    embedded_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    embedded_settings.mkdir()
    (embedded_settings / ".handle_pids.json").write_text("[4242, 4343]")
    monkeypatch.setattr("psutil.pid_exists", lambda pid: pid == 4242)
    monkeypatch.setattr(server, "stop_embedded", lambda d: True)

    result = runner.invoke(app, ["db", "stop"])

    assert result.exit_code == 0, result.output
    assert "1 engine process(es) still use it (pid 4242)" in result.output
    assert "Claude Desktop" in result.output


def test_refuses_to_touch_a_server_you_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        db_url="postgresql+asyncpg://u:secret@db.example/re", data_dir=tmp_path, _env_file=None
    )
    monkeypatch.setattr("research_engine.config.load_settings", lambda: settings)
    monkeypatch.setattr(server, "stop_embedded", lambda d: pytest.fail("must not stop anything"))

    result = runner.invoke(app, ["db", "stop"])

    assert result.exit_code == 1
    assert "RE_DB_URL is set" in result.output
    assert "secret" not in result.output


class TestHolderPids:
    def test_lists_live_holders_and_forgets_dead_ones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".handle_pids.json").write_text("[1, 2, 3]")
        monkeypatch.setattr("psutil.pid_exists", lambda pid: pid != 2)

        assert server.holder_pids(tmp_path) == [1, 3]
        assert (tmp_path / ".handle_pids.json").read_text() == "[1, 3]"

    def test_no_file_means_no_holders(self, tmp_path: Path) -> None:
        assert server.holder_pids(tmp_path / "never") == []
