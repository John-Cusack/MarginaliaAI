"""Explicit database schema management commands."""

from __future__ import annotations

import typer
from alembic import command

from research_engine.adapters.storage.postgres.migrations.runner import migration_config

database_app = typer.Typer(no_args_is_help=True)


def _target() -> str:
    """The URL to migrate, starting the embedded server first if that is the mode.

    ``migrate=False``: these commands choose the revision themselves, so the
    embedded server's automatic upgrade-to-head must not run first.
    """
    from research_engine.adapters.storage.postgres.server import resolve_database
    from research_engine.config import load_settings

    return resolve_database(load_settings(), migrate=False).url


@database_app.command("upgrade")
def upgrade(
    revision: str = typer.Argument("head", help="Alembic revision to apply."),
) -> None:
    """Upgrade the configured database schema."""
    command.upgrade(migration_config(_target()), revision)
    typer.echo(f"Database schema upgraded to {revision}.")


@database_app.command("current")
def current() -> None:
    """Show the configured database's current schema revision."""
    command.current(migration_config(_target()), verbose=True)


@database_app.command("stop")
def stop() -> None:
    """Stop the embedded PostgreSQL now.

    It stops by itself when the last engine process exits; this is for before
    an uninstall or a move of its folder, and for a server left running by a
    process that was killed. A PostgreSQL you run yourself (RE_DB_URL) is not
    touched.
    """
    from research_engine.adapters.storage.postgres.server import holder_pids, stop_embedded
    from research_engine.config import load_settings

    settings = load_settings()
    if not settings.database_is_embedded:
        typer.echo(
            "RE_DB_URL is set, so this installation uses a PostgreSQL you run. "
            "This command stops only the embedded server; stop yours the way you started it."
        )
        raise typer.Exit(code=1)

    data_dir = settings.resolved_db_dir
    holders = holder_pids(data_dir)
    if holders:
        pids = ", ".join(str(pid) for pid in holders)
        typer.echo(
            f"{len(holders)} engine process(es) still use it (pid {pids}) and will lose "
            "their connection; if one is Claude Desktop's server, quit and reopen Claude "
            "Desktop afterwards."
        )
    if stop_embedded(data_dir):
        typer.echo(f"Stopped the embedded PostgreSQL in {data_dir}.")
    else:
        typer.echo(f"No embedded PostgreSQL is running in {data_dir}.")
