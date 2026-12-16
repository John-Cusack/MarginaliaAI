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
