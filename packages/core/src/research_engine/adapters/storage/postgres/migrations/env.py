"""Alembic environment configuration."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from research_engine.adapters.storage.postgres.schema import metadata

config = context.config

# `alembic.ini` configures the alembic logger at INFO, so every `db upgrade`
# names each revision it applies: right for a person who asked for one, noise
# at every start of the embedded server, where `migration_config(quiet=True)`
# leaves the ini's logging alone and only warnings reach stderr.
if config.config_file_name is not None and not config.attributes.get("quiet"):
    fileConfig(config.config_file_name)

target_metadata = metadata


def database_url() -> str:
    """The database to migrate.

    `migration_config(db_url)` hands one over in ``config.attributes``; the
    bare ``alembic`` command does not, and then settings decide, which in
    embedded mode starts the server. Resolved outside any event loop because
    starting the server may run synchronous subprocesses.
    """
    url = config.attributes.get("db_url")
    if url:
        return url
    from research_engine.adapters.storage.postgres.server import resolve_database
    from research_engine.config import load_settings

    return resolve_database(load_settings(), migrate=False).url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    context.configure(
        url=database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations(url: str) -> None:
    connectable = create_async_engine(url, poolclass=pool.NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations(database_url()))


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
