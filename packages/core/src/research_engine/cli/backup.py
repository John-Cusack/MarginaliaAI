"""CLI backup and restore commands."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess

# Typer resolves these annotations at runtime to build the CLI options, so
# Path must exist at runtime and cannot move into a TYPE_CHECKING block.
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING

import typer
from rich.console import Console

if TYPE_CHECKING:
    from research_engine.adapters.storage.postgres.server import DatabaseHandle

backup_app = typer.Typer()
console = Console()

#: Extensions an archive may carry that no code of ours uses. The dev
#: container's `init.sql` once created `uuid-ossp`, so every dump of a corpus
#: built there asks for it; the embedded distribution does not ship it, and
#: `pg_restore` counts the refusal as an error. Their entries are dropped from
#: the restore list instead. Nothing reads them: ids are uuid7 made in Python.
SKIPPED_EXTENSIONS = ("uuid-ossp",)


def pg_tool(name: str, database: DatabaseHandle) -> str:
    """The `pg_dump`/`pg_restore` to run against ``database``.

    An embedded server is dumped and restored with the tools that ship beside
    it, so a plain install has no external requirement. Your own server uses
    the tools on ``PATH`` when they are there, since those match it; when they
    are not, the bundled ones stand in (newer `pg_dump` reads older servers).
    """
    if database.bin_dir is not None:
        return str(database.bin_dir / name)
    if shutil.which(name):
        return name
    from research_engine.adapters.storage.postgres.server import bundled_bin_dir
    from research_engine.domain.errors import ConfigurationError

    try:
        return str(bundled_bin_dir() / name)
    except ConfigurationError:
        return name


async def _target() -> DatabaseHandle:
    """The server to back up or restore, started first if it is the embedded one."""
    from research_engine.adapters.storage.postgres.server import resolve_database
    from research_engine.config import load_settings

    settings = load_settings()
    return await asyncio.to_thread(resolve_database, settings, migrate=False)


def libpq_target(db_url: str) -> tuple[str, dict[str, str]]:
    """The URL to hand `pg_dump`/`pg_restore`, and the environment to run them in.

    The password travels in ``PGPASSWORD``, never in argv, where every user on
    the host can read it from the process table. A URL without one leaves
    libpq to find it in ``~/.pgpass`` as usual.
    """
    from sqlalchemy.engine import URL, make_url

    url = make_url(db_url)
    env = dict(os.environ)
    if url.password is not None:
        env["PGPASSWORD"] = str(url.password)
    # Rebuilt rather than `.set(password=None)`, which leaves the password in.
    target = URL.create(
        "postgresql",
        username=url.username,
        host=url.host,
        port=url.port,
        database=url.database,
        query=url.query,
    )
    return target.render_as_string(hide_password=False), env


@backup_app.command("create")
def create(
    output: Path = typer.Argument(..., help="Output file path for the backup."),
):
    """Create a database backup."""
    asyncio.run(_backup(output))


async def _backup(output: Path):
    database = await _target()
    # A corpus spans core, bibliography, evidence, argument, authored, and
    # plugin-owned schemas. A core-only archive restores only when the omitted
    # schemas happen to survive in the target database; it is not a backup.
    db_url, env = libpq_target(database.url)
    console.print(f"Backing up to {output}...")

    proc = subprocess.run(
        [pg_tool("pg_dump", database), db_url, "-Fc", f"--file={output}"],
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode == 0:
        console.print(f"[green]Backup saved to {output}[/green]")
    else:
        console.print(f"[red]Backup failed: {proc.stderr}[/red]")
        raise typer.Exit(1)


@backup_app.command("restore")
def restore(
    input_file: Path = typer.Argument(..., help="Backup file to restore."),
):
    """Restore from a database backup."""
    asyncio.run(_restore(input_file))


def restore_list(toc: str, skipped: tuple[str, ...] = SKIPPED_EXTENSIONS) -> str:
    """A `pg_restore -L` list: the archive's table of contents minus `skipped`.

    Entries look like ``4; 3079 16795 EXTENSION - uuid-ossp`` and
    ``4552; 0 0 COMMENT - EXTENSION "uuid-ossp"``; both go for a skipped name.
    """
    kept = []
    for line in toc.splitlines():
        head = line.split(";", 1)[-1]
        if any(f"EXTENSION - {name}" in head or f'EXTENSION "{name}"' in head for name in skipped):
            continue
        kept.append(line)
    return "\n".join(kept) + "\n"


async def _restore(input_file: Path):
    database = await _target()
    db_url, env = libpq_target(database.url)
    tool = pg_tool("pg_restore", database)
    console.print(f"Restoring from {input_file}...")

    listing = subprocess.run([tool, "-l", str(input_file)], capture_output=True, text=True, env=env)
    if listing.returncode != 0:
        console.print(f"[red]Cannot read the archive: {listing.stderr}[/red]")
        raise typer.Exit(1)
    list_file = input_file.with_name(input_file.name + ".restore-list")
    list_file.write_text(restore_list(listing.stdout))

    # `--no-owner --no-privileges`: the archive records the role that owned
    # the source, and the target has only its own. A corpus moving from the
    # Docker server (`re_dev`) into the embedded one (`postgres`) would
    # otherwise fail on every object; a same-server restore is unchanged.
    try:
        proc = subprocess.run(
            [
                tool,
                "-d",
                db_url,
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                f"--use-list={list_file}",
                str(input_file),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        list_file.unlink(missing_ok=True)
    if proc.returncode == 0:
        console.print("[green]Restore complete[/green]")
    else:
        # pg_restore exits non-zero when it ignored errors, and the database
        # may then be partly restored. That is a failure to script against,
        # not a warning to scroll past.
        console.print(f"[red]Restore failed: {proc.stderr}[/red]")
        raise typer.Exit(1)
