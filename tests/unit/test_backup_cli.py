"""A database backup must contain every schema needed by a fresh restore."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from research_engine.adapters.storage.postgres.server import DatabaseHandle
from research_engine.cli import backup

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _tools_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend `pg_dump`/`pg_restore` are installed, so argv stays the bare name.

    Without this the assertions below would depend on whether the machine
    running them has PostgreSQL client tools, which CI runners do not.
    """
    monkeypatch.setattr(backup.shutil, "which", lambda name: f"/usr/bin/{name}")


async def test_backup_does_not_filter_the_database_to_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import research_engine.config

    monkeypatch.setattr(
        research_engine.config,
        "load_settings",
        lambda: SimpleNamespace(
            db_url="postgresql+asyncpg://user:secret@localhost/research_engine"
        ),
    )
    calls: list[list[str]] = []

    def run(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(backup.subprocess, "run", run)

    await backup._backup(tmp_path / "corpus.dump")  # noqa: SLF001

    assert calls == [
        [
            "pg_dump",
            "postgresql://user@localhost/research_engine",
            "-Fc",
            f"--file={tmp_path / 'corpus.dump'}",
        ]
    ]
    assert not any(argument.startswith("--schema") for argument in calls[0])


def _settings_with(monkeypatch: pytest.MonkeyPatch, db_url: str) -> None:
    import research_engine.config

    monkeypatch.setattr(
        research_engine.config, "load_settings", lambda: SimpleNamespace(db_url=db_url)
    )


TOC = """;
; Archive created at 2026-12-16 10:08:00 UTC
;
3; 2615 16777 SCHEMA - core re_dev
2; 3079 16795 EXTENSION - vector 
4; 3079 16795 EXTENSION - uuid-ossp 
4552; 0 0 COMMENT - EXTENSION "uuid-ossp" 
216; 1259 16830 TABLE core documents re_dev
"""


def _recording_run(monkeypatch: pytest.MonkeyPatch, returncode: int = 0) -> list[dict[str, Any]]:
    """Record every subprocess call; answer `pg_restore -l` with a table of contents."""
    calls: list[dict[str, Any]] = []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append({"args": args, "env": kwargs.get("env")})
        if "-l" in args:
            return SimpleNamespace(returncode=0, stdout=TOC, stderr="")
        return SimpleNamespace(returncode=returncode, stdout="", stderr="boom")

    monkeypatch.setattr(backup.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("command", ["backup", "restore"])
async def test_password_travels_in_the_environment_not_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path, command: str
) -> None:
    """argv is world-readable in the process table; PGPASSWORD is not."""
    _settings_with(monkeypatch, "postgresql+asyncpg://eng:s3cr%40t@127.0.0.1:55440/eng")
    calls = _recording_run(monkeypatch)

    if command == "backup":
        await backup._backup(tmp_path / "x.dump")  # noqa: SLF001
    else:
        await backup._restore(tmp_path / "x.dump")  # noqa: SLF001

    call = calls[-1]
    assert not any("s3cr" in argument for argument in call["args"])
    assert "postgresql://eng@127.0.0.1:55440/eng" in call["args"]
    assert all(c["env"]["PGPASSWORD"] == "s3cr@t" for c in calls)


async def test_restore_drops_the_source_owner_so_a_corpus_can_change_servers(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _settings_with(monkeypatch, "postgresql+asyncpg://eng:pw@127.0.0.1:55440/eng")
    calls = _recording_run(monkeypatch)

    await backup._restore(tmp_path / "x.dump")  # noqa: SLF001

    assert {"--no-owner", "--no-privileges", "--clean", "--if-exists"} <= set(calls[-1]["args"])


async def test_restore_skips_the_uuid_ossp_entries_and_cleans_up_its_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A dump of the dev corpus asks for an extension the embedded server lacks."""
    _settings_with(monkeypatch, "postgresql+asyncpg://eng:pw@127.0.0.1:55440/eng")
    written: dict[str, str] = {}
    calls: list[dict[str, Any]] = []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append({"args": args})
        if "-l" in args:
            return SimpleNamespace(returncode=0, stdout=TOC, stderr="")
        [list_arg] = [a for a in args if a.startswith("--use-list=")]
        path = list_arg.removeprefix("--use-list=")
        written[path] = Path(path).read_text()  # exists only during the call
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(backup.subprocess, "run", run)

    await backup._restore(tmp_path / "x.dump")  # noqa: SLF001

    assert calls[0]["args"][1:] == ["-l", str(tmp_path / "x.dump")]
    [(path, body)] = written.items()
    assert "uuid-ossp" not in body
    assert "EXTENSION - vector" in body
    assert "TABLE core documents" in body
    assert not Path(path).exists()


def test_restore_list_keeps_everything_else_verbatim() -> None:
    kept = backup.restore_list(TOC)
    assert kept.count("\n") == TOC.count("\n") - 2
    assert "COMMENT - EXTENSION" not in kept
    assert backup.restore_list(TOC, skipped=()) == TOC


class TestWhichTools:
    external = DatabaseHandle(url="postgresql+asyncpg://eng@h/d", mode="external")

    def test_an_embedded_server_uses_the_tools_beside_it(self, tmp_path) -> None:
        handle = DatabaseHandle(
            url="postgresql+asyncpg://postgres@/research_engine?host=/s",
            mode="embedded",
            data_dir=tmp_path,
            bin_dir=tmp_path / "bin",
        )
        assert backup.pg_tool("pg_dump", handle) == str(tmp_path / "bin" / "pg_dump")

    def test_your_server_uses_the_tools_on_path_when_present(self) -> None:
        assert backup.pg_tool("pg_restore", self.external) == "pg_restore"

    def test_your_server_falls_back_to_the_bundled_tools(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        import sys
        from types import ModuleType

        monkeypatch.setattr(backup.shutil, "which", lambda name: None)
        fake = ModuleType("embedded_postgres._commands")
        fake.POSTGRES_BIN_PATH = tmp_path / "pginstall" / "bin"  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "embedded_postgres._commands", fake)

        assert backup.pg_tool("pg_dump", self.external) == str(
            tmp_path / "pginstall" / "bin" / "pg_dump"
        )

    def test_without_either_the_bare_name_is_left_to_fail_loudly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys

        monkeypatch.setattr(backup.shutil, "which", lambda name: None)
        monkeypatch.setitem(sys.modules, "embedded_postgres._commands", None)

        assert backup.pg_tool("pg_dump", self.external) == "pg_dump"


async def test_no_password_leaves_pgpass_to_libpq(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.delenv("PGPASSWORD", raising=False)
    _settings_with(monkeypatch, "postgresql+asyncpg://eng@127.0.0.1:55440/eng")
    calls = _recording_run(monkeypatch)

    await backup._backup(tmp_path / "x.dump")  # noqa: SLF001

    assert "PGPASSWORD" not in calls[0]["env"]


async def test_a_failed_restore_exits_non_zero(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import typer

    _settings_with(monkeypatch, "postgresql+asyncpg://eng:pw@127.0.0.1:55440/eng")
    _recording_run(monkeypatch, returncode=1)

    with pytest.raises(typer.Exit) as excinfo:
        await backup._restore(tmp_path / "x.dump")  # noqa: SLF001
    assert excinfo.value.exit_code == 1
