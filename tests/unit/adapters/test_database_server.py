"""Where the database comes from: a URL you set, or a server the engine runs.

Nothing here starts PostgreSQL. The embedded path is exercised against a real
cluster in `tests/integration/test_embedded_server.py`; these tests pin the
decisions around it: which mode settings select, what happens when the wheel is
missing, how a socket URI becomes an asyncpg URL, and how dead holders are
forgotten.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_engine.adapters.storage.postgres import server
from research_engine.adapters.storage.postgres.server import (
    DatabaseHandle,
    asyncpg_url,
    live_handles,
    prune_dead_handles,
    resolve_database,
)
from research_engine.config.settings import Settings
from research_engine.domain.errors import ConfigurationError

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_inherited_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell's `RE_DB_URL` must not decide which mode these tests see."""
    monkeypatch.delenv("RE_DB_URL", raising=False)
    monkeypatch.delenv("RE_DB_DIR", raising=False)


class TestModeSelection:
    def test_a_url_means_your_server_and_nothing_is_started(self) -> None:
        settings = Settings(db_url="postgresql+asyncpg://eng:pw@db.lan:5432/corpus", _env_file=None)

        handle = resolve_database(settings)

        assert handle == DatabaseHandle(
            url="postgresql+asyncpg://eng:pw@db.lan:5432/corpus", mode="external"
        )
        assert not handle.embedded
        assert settings.database_is_embedded is False

    def test_no_url_is_the_embedded_mode(self, tmp_path: Path) -> None:
        settings = Settings(data_dir=tmp_path, _env_file=None)

        assert settings.db_url is None
        assert settings.database_is_embedded
        assert settings.resolved_db_dir == tmp_path / "postgres"

    def test_a_blank_url_counts_as_unset(self) -> None:
        """`RE_DB_URL=` in an env file must not be taken for a server."""
        assert Settings(db_url="", _env_file=None).database_is_embedded

    def test_db_dir_overrides_the_data_dir_default(self, tmp_path: Path) -> None:
        settings = Settings(data_dir=tmp_path, db_dir=tmp_path / "pg", _env_file=None)
        assert settings.resolved_db_dir == tmp_path / "pg"

    def test_embedded_without_the_wheel_names_both_ways_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "embedded_postgres", None)
        settings = Settings(data_dir=tmp_path, _env_file=None)

        with pytest.raises(ConfigurationError) as excinfo:
            resolve_database(settings)

        message = str(excinfo.value)
        assert "embedded-postgres" in message
        assert "RE_DB_URL" in message
        assert not (tmp_path / "postgres").exists()

    def test_external_mode_does_not_need_the_wheel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "embedded_postgres", None)
        settings = Settings(db_url="postgresql+asyncpg://u@h/d", _env_file=None)
        assert resolve_database(settings).mode == "external"

    def test_embedded_mode_migrates_unless_told_not_to(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handle = DatabaseHandle(
            url="postgresql+asyncpg://postgres@/research_engine?host=/s",
            mode="embedded",
            data_dir=tmp_path,
            bin_dir=tmp_path / "bin",
        )
        upgraded: list[str] = []
        monkeypatch.setattr(server, "start_embedded", lambda data_dir: handle)
        monkeypatch.setattr(
            server, "upgrade_schema", lambda url, quiet=False: upgraded.append(url)
        )
        settings = Settings(data_dir=tmp_path, _env_file=None)

        assert resolve_database(settings) is handle
        assert upgraded == [handle.url]
        assert resolve_database(settings, migrate=False) is handle
        assert upgraded == [handle.url]


class TestDescribe:
    def test_an_external_handle_hides_its_password(self) -> None:
        handle = DatabaseHandle(
            url="postgresql+asyncpg://eng:do-not-print@db.lan/corpus", mode="external"
        )
        assert "do-not-print" not in handle.describe()
        assert handle.describe() == "postgresql+asyncpg://eng:***@db.lan/corpus"

    def test_an_embedded_handle_names_its_directory(self, tmp_path: Path) -> None:
        handle = DatabaseHandle(
            url="postgresql+asyncpg://postgres@/research_engine?host=/s",
            mode="embedded",
            data_dir=tmp_path,
            bin_dir=tmp_path / "bin",
        )
        assert handle.describe() == f"embedded PostgreSQL in {tmp_path}"


class TestAsyncpgUrl:
    def test_posix_socket_uri(self) -> None:
        from sqlalchemy.engine import make_url

        url = asyncpg_url("postgresql://postgres:@/research_engine?host=/home/a/.re/postgres")

        parsed = make_url(url)
        assert url.startswith("postgresql+asyncpg://postgres@/research_engine?host=")
        assert parsed.host is None
        assert parsed.query["host"] == "/home/a/.re/postgres"

    def test_windows_loopback_uri(self) -> None:
        url = asyncpg_url("postgresql://postgres:@127.0.0.1:54329/research_engine")
        assert url == "postgresql+asyncpg://postgres@127.0.0.1:54329/research_engine"

    def test_the_empty_password_is_dropped_not_kept_as_empty_string(self) -> None:
        """`postgres:@` would otherwise send an empty password to a trust-auth server."""
        from sqlalchemy.engine import make_url

        assert make_url(asyncpg_url("postgresql://postgres:@/d?host=/s")).password is None

    def test_a_directory_with_a_space_survives(self) -> None:
        from sqlalchemy.engine import make_url

        url = asyncpg_url("postgresql://postgres:@/d?host=/Users/J%20S/.re/pg")
        assert make_url(url).query["host"] == "/Users/J S/.re/pg"


class TestDeadHandles:
    def test_live_handles_keeps_order_and_drops_the_dead(self) -> None:
        alive = {11, 33}
        assert live_handles([11, 22, 33], alive.__contains__) == [11, 33]

    def test_pruning_rewrites_the_file_and_reports_what_went(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import psutil

        (tmp_path / ".handle_pids.json").write_text(json.dumps([11, 22, 33]))
        monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid != 22)

        assert prune_dead_handles(tmp_path) == [22]
        assert json.loads((tmp_path / ".handle_pids.json").read_text()) == [11, 33]

    def test_nothing_to_prune_leaves_the_file_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import psutil

        path = tmp_path / ".handle_pids.json"
        path.write_text("[11, 33]")
        monkeypatch.setattr(psutil, "pid_exists", lambda pid: True)

        assert prune_dead_handles(tmp_path) == []
        assert path.read_text() == "[11, 33]"

    def test_no_file_means_no_handles(self, tmp_path: Path) -> None:
        assert prune_dead_handles(tmp_path) == []

    def test_a_corrupt_file_is_left_for_the_wheel_to_complain_about(self, tmp_path: Path) -> None:
        (tmp_path / ".handle_pids.json").write_text("not json")
        assert prune_dead_handles(tmp_path) == []


class TestDeploymentGuard:
    def test_a_deployed_profile_may_not_run_on_an_embedded_database(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from research_engine.config.settings import load_settings

        env = tmp_path / "eng.env"
        env.write_text("RE_MCP_PROFILE=reference\n")
        monkeypatch.setenv("RE_ENV_FILE", str(env))
        monkeypatch.delenv("RE_DB_URL", raising=False)

        with pytest.raises(ConfigurationError, match="embedded database"):
            load_settings()


def test_status_prints_the_handle_not_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """In embedded mode settings hold no URL; the container's handle is the truth."""
    from research_engine.cli import main

    handle = DatabaseHandle(
        url="postgresql+asyncpg://postgres@/research_engine?host=/s",
        mode="embedded",
        data_dir=Path("/home/a/.research-engine/postgres"),
        bin_dir=Path("/bin"),
    )

    async def count() -> int:
        return 0

    async def close() -> None:
        return None

    container = SimpleNamespace(
        docs=SimpleNamespace(count=count),
        passages=SimpleNamespace(count=count),
        entities=SimpleNamespace(count=count),
        database=handle,
        plugin_loader=SimpleNamespace(loaded_plugins={}),
        close=close,
    )

    async def build_container(settings: object) -> SimpleNamespace:
        return container

    import research_engine.composition
    import research_engine.config

    monkeypatch.setattr(research_engine.composition, "build_container", build_container)
    monkeypatch.setattr(
        research_engine.config,
        "load_settings",
        lambda: SimpleNamespace(default_llm_model="m", embedding_model="e", db_url=None),
    )
    lines: list[str] = []
    monkeypatch.setattr(main.typer, "echo", lines.append)

    import asyncio

    asyncio.run(main._status())  # noqa: SLF001

    assert "Database:   embedded PostgreSQL in /home/a/.research-engine/postgres" in lines


class TestQuietMigrations:
    def test_the_automatic_upgrade_asks_for_quiet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Twenty Alembic INFO lines on every start are noise; `db upgrade` keeps them."""
        from alembic import command

        from research_engine.adapters.storage.postgres.migrations import runner

        seen: list[tuple[bool, str]] = []
        monkeypatch.setattr(
            command, "upgrade", lambda config, revision: seen.append((config.attributes["quiet"], revision))
        )

        server.upgrade_schema("postgresql+asyncpg://x@/y", quiet=True)
        server.upgrade_schema("postgresql+asyncpg://x@/y")

        assert seen == [(True, "head"), (False, "head")]
        assert runner.migration_config("postgresql+asyncpg://x@/y").attributes["quiet"] is False
