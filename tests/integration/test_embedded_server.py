"""The embedded PostgreSQL, end to end, on a scratch data directory.

Needs the `embedded-postgres` wheel and nothing else: no Docker, no
`RE_DB_URL`. The rest of this directory is about a corpus and skips without
one; this file is about the server that would hold it.
"""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from research_engine.adapters.storage.postgres.migrations.runner import (
    current_heads,
    expected_heads,
)
from research_engine.adapters.storage.postgres.server import (
    resolve_database,
    stop_embedded,
)
from research_engine.config.settings import Settings

if TYPE_CHECKING:
    from collections.abc import Iterator

    from research_engine.adapters.storage.postgres.server import DatabaseHandle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        importlib.util.find_spec("embedded_postgres") is None,
        reason="embedded-postgres is not installed",
    ),
]


@pytest.fixture(scope="module")
def embedded() -> Iterator[DatabaseHandle]:
    # Not pytest's tmp_path, which is created owner-only. On Windows that is
    # an access list naming the owner, and an administrator's folders belong
    # to the Administrators group, which initdb gives up before it starts. It
    # then cannot see into the folder and fails with "could not create
    # directory ...: File exists". An ordinary folder is what an install has.
    root = Path(tempfile.gettempdir()) / f"marginalia-embedded-{uuid.uuid4().hex[:8]}"
    root.mkdir()
    data_dir = root / "postgres"
    settings = Settings(db_url=None, data_dir=root, db_dir=data_dir, _env_file=None)
    try:
        yield resolve_database(settings)
    finally:
        stop_embedded(data_dir)
        shutil.rmtree(root, ignore_errors=True)


async def test_a_fresh_install_comes_up_migrated_with_every_extension(
    embedded: DatabaseHandle,
) -> None:
    assert embedded.embedded
    assert embedded.data_dir is not None
    assert (embedded.data_dir / "PG_VERSION").exists()

    engine = create_async_engine(embedded.url)
    try:
        assert frozenset(await current_heads(engine)) == frozenset(expected_heads())
        async with engine.connect() as conn:
            extensions = {
                row[0] for row in await conn.execute(sa.text("SELECT extname FROM pg_extension"))
            }
            encoding = (await conn.execute(sa.text("SHOW server_encoding"))).scalar()
            tuned = (await conn.execute(sa.text("SHOW maintenance_work_mem"))).scalar()
    finally:
        await engine.dispose()

    assert {"vector", "pg_trgm", "ltree"} <= extensions
    assert encoding == "UTF8"
    assert tuned == "256MB"


def test_a_second_open_reuses_the_running_server(embedded: DatabaseHandle) -> None:
    import embedded_postgres

    assert embedded.data_dir is not None
    settings = Settings(
        db_url=None, data_dir=embedded.data_dir.parent, db_dir=embedded.data_dir, _env_file=None
    )
    before = embedded_postgres.PostgresServer._instances[embedded.data_dir].get_pid()  # noqa: SLF001

    again = resolve_database(settings)

    assert again.url == embedded.url
    assert embedded_postgres.PostgresServer._instances[embedded.data_dir].get_pid() == before  # noqa: SLF001


def test_the_bundled_tools_are_where_backup_will_look(embedded: DatabaseHandle) -> None:
    assert embedded.bin_dir is not None
    names = {path.name.removesuffix(".exe") for path in embedded.bin_dir.iterdir()}
    assert {"pg_dump", "pg_restore", "psql", "pg_ctl"} <= names


def test_stopping_a_server_that_is_not_running_is_a_no_op(tmp_path: Path) -> None:
    assert stop_embedded(tmp_path / "never-started") is False
