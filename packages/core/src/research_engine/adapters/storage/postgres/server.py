"""Where the PostgreSQL server comes from: yours, or one the engine runs itself.

Every other module in this package talks to "the database" through a URL. This
one decides what that URL is:

- **external** — `RE_DB_URL` is set. The server is yours: the Docker container
  under `tools/dev-postgres`, a box on your LAN or Tailscale network, a managed
  instance. Nothing is started or stopped here.
- **embedded** — `RE_DB_URL` is unset. The engine starts the PostgreSQL that
  ships in the `embedded-postgres` wheel, with its data under `RE_DB_DIR`
  (default `~/.research-engine/postgres`), and talks to it over a Unix socket
  (a loopback port on Windows). The server is shared by every engine process on
  the machine and stops when the last one exits.

The two differ in nothing else. Same schema, same migrations, same `vector`,
`pg_trgm` and `ltree`, same plugins; a corpus moves between them with
`backup create` and `backup restore`.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import structlog
from sqlalchemy.engine import URL, make_url

from research_engine.domain.errors import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from research_engine.config.settings import Settings

logger = structlog.get_logger()

#: The one database inside an embedded cluster. The cluster is this
#: installation's own, so there is nothing to tell apart by name.
EMBEDDED_DATABASE = "research_engine"

#: Server settings applied once, when an embedded cluster is first created.
#: `initdb` defaults suit a 2005 server: 64 MB for index builds makes pgvector
#: build HNSW graphs in several passes, and 4 MB of sort memory spills every
#: ranked search of a real corpus to disk. Both are session-level settings, so
#: a reload applies them without a restart.
EMBEDDED_TUNING = {
    "maintenance_work_mem": "256MB",
    "work_mem": "16MB",
}

INSTALL_HINT = (
    "No RE_DB_URL is set, so the engine would run its own PostgreSQL, but the "
    "`embedded-postgres` package is not installed. Install it "
    "(`pip install embedded-postgres`) or set RE_DB_URL to a server you run."
)


@dataclass(frozen=True)
class DatabaseHandle:
    """A reachable PostgreSQL server and how the engine got it."""

    #: Async SQLAlchemy URL (`postgresql+asyncpg://…`) for `build_engine` and
    #: for plugins, which strip the driver prefix themselves.
    url: str
    mode: Literal["external", "embedded"]
    #: The embedded cluster's data directory; None for an external server.
    data_dir: Path | None = None
    #: The embedded distribution's `bin/`, holding `pg_dump`, `pg_restore`,
    #: `psql` and the rest; None for an external server.
    bin_dir: Path | None = None

    @property
    def embedded(self) -> bool:
        return self.mode == "embedded"

    def describe(self) -> str:
        """Identity without credential, for status lines and logs."""
        if self.embedded:
            return f"embedded PostgreSQL in {self.data_dir}"
        return make_url(self.url).render_as_string(hide_password=True)


def resolve_database(settings: Settings, *, migrate: bool = True) -> DatabaseHandle:
    """Make sure a server is reachable and return how to reach it.

    Synchronous, and it must stay so: in embedded mode it may run Alembic,
    whose environment calls ``asyncio.run``. Callers inside an event loop wrap
    it in ``asyncio.to_thread``.

    ``migrate`` applies only to the embedded server, whose schema is brought
    to the packaged head on every open. The rule that runtime commands never
    migrate implicitly protects a *shared* server from whichever client
    connects first after an upgrade; an embedded cluster belongs to this
    installation alone, and the person running it has no ``db upgrade`` step
    to know about. Pass ``migrate=False`` from the migration commands
    themselves, which choose the revision.
    """
    if settings.db_url:
        return DatabaseHandle(url=settings.db_url, mode="external")

    handle = start_embedded(settings.resolved_db_dir)
    if migrate:
        upgrade_schema(handle.url, quiet=True)
        logger.debug("embedded_db_schema_current", data_dir=str(handle.data_dir))
    return handle


def start_embedded(data_dir: Path, *, database: str = EMBEDDED_DATABASE) -> DatabaseHandle:
    """Start (or attach to) the embedded server and ensure its database exists.

    Idempotent across processes: a server already running on ``data_dir`` is
    reused, and this process is added to its handle count so the server lives
    until the last engine process exits.
    """
    try:
        import embedded_postgres
    except ImportError as exc:
        raise ConfigurationError(INSTALL_HINT) from exc

    data_dir = data_dir.expanduser().resolve()
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    fresh = not (data_dir / "PG_VERSION").exists()

    pruned = prune_dead_handles(data_dir)
    if pruned:
        logger.info("embedded_db_stale_handles_pruned", pids=pruned, data_dir=str(data_dir))

    server = embedded_postgres.get_server(data_dir, cleanup_mode="stop")
    bin_dir = bundled_bin_dir()
    admin_uri = server.get_uri()

    if fresh:
        _tune(bin_dir, admin_uri)
    created = _ensure_database(bin_dir, admin_uri, database)

    handle = DatabaseHandle(
        url=asyncpg_url(server.get_uri(database)),
        mode="embedded",
        data_dir=data_dir,
        bin_dir=bin_dir,
    )
    logger.info(
        "embedded_db_ready",
        data_dir=str(data_dir),
        pid=server.get_pid(),
        fresh_cluster=fresh,
        created_database=created,
    )
    return handle


def bundled_bin_dir() -> Path:
    """The embedded distribution's `bin/`: `pg_dump`, `pg_restore`, `psql`, `pg_ctl`.

    Raises:
        ConfigurationError: the wheel is not installed.
    """
    try:
        from embedded_postgres._commands import POSTGRES_BIN_PATH
    except ImportError as exc:
        raise ConfigurationError(INSTALL_HINT) from exc
    return Path(POSTGRES_BIN_PATH)


def stop_embedded(data_dir: Path) -> bool:
    """Stop the embedded server on ``data_dir`` now, whatever else holds it.

    For tests and for an explicit shutdown; the normal path is the handle
    count releasing the server when the last process exits. Returns False
    when no server was running there.
    """
    try:
        import embedded_postgres
    except ImportError as exc:
        raise ConfigurationError(INSTALL_HINT) from exc

    data_dir = data_dir.expanduser().resolve()
    if not (data_dir / "postmaster.pid").exists():
        return False
    try:
        embedded_postgres.pg_ctl(["-w", "-m", "fast", "stop"], pgdata=data_dir)
    except subprocess.CalledProcessError:
        return False
    return True


def upgrade_schema(url: str, revision: str = "head", *, quiet: bool = False) -> None:
    """Bring the database at ``url`` to ``revision`` with the packaged migrations.

    ``quiet`` suppresses Alembic's per-revision log lines; see
    `migrations.runner.migration_config`.
    """
    from alembic import command

    from research_engine.adapters.storage.postgres.migrations.runner import (
        migration_config,
    )

    command.upgrade(migration_config(url, quiet=quiet), revision)


def asyncpg_url(libpq_uri: str) -> str:
    """The async SQLAlchemy form of a libpq URI, socket directory and all.

    `embedded-postgres` reports ``postgresql://postgres:@/db?host=/dir`` on
    POSIX and ``postgresql://postgres:@127.0.0.1:PORT/db`` on Windows. Both
    survive the trip: SQLAlchemy hands the ``host`` query parameter to asyncpg,
    which treats a path as a socket directory.
    """
    parsed = make_url(libpq_uri)
    return URL.create(
        "postgresql+asyncpg",
        username=parsed.username,
        password=parsed.password or None,
        host=parsed.host,
        port=parsed.port,
        database=parsed.database,
        query=parsed.query,
    ).render_as_string(hide_password=False)


def prune_dead_handles(data_dir: Path) -> list[int]:
    """Forget engine processes that died without releasing the server.

    `embedded-postgres` counts holders in ``.handle_pids.json`` and stops the
    server when the count reaches zero. A process killed outright never
    decrements it, so the server would outlive every client and even an
    explicit delete would be refused. This drops PIDs that no longer exist
    before the count is read. A dead PID reused by an unrelated process slips
    through; that costs one idle server until the next clean exit, nothing
    more. Returns the PIDs dropped.
    """
    path = data_dir / ".handle_pids.json"
    if not path.exists():
        return []
    import psutil

    try:
        recorded = [int(pid) for pid in json.loads(path.read_text() or "[]")]
    except (ValueError, OSError):
        return []
    live = live_handles(recorded, psutil.pid_exists)
    if live != recorded:
        path.write_text(json.dumps(live))
    return [pid for pid in recorded if pid not in live]


def live_handles(recorded: list[int], pid_exists: Callable[[int], bool]) -> list[int]:
    """The subset of ``recorded`` whose process still exists, order kept."""
    return [pid for pid in recorded if pid_exists(pid)]


def holder_pids(data_dir: Path) -> list[int]:
    """The engine processes holding the server on ``data_dir``, dead ones forgotten.

    What `db stop` reports before it stops a server from under them: a running
    `serve` (Claude Desktop's) loses its connection and must be restarted.
    """
    data_dir = data_dir.expanduser().resolve()
    prune_dead_handles(data_dir)
    path = data_dir / ".handle_pids.json"
    if not path.exists():
        return []
    try:
        return [int(pid) for pid in json.loads(path.read_text() or "[]")]
    except (ValueError, OSError):
        return []


def _psql(bin_dir: Path, uri: str, sql: str) -> str:
    """Run one statement with the bundled `psql`; raise on any error."""
    proc = subprocess.run(
        [str(bin_dir / "psql"), uri, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ConfigurationError(
            f"The embedded PostgreSQL refused a setup statement: {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _ensure_database(bin_dir: Path, admin_uri: str, database: str) -> bool:
    """Create ``database`` in the cluster if absent. Returns True if created."""
    if database.replace("_", "").isalnum() is False:
        raise ConfigurationError(f"Not a usable database name: {database!r}")
    exists = _psql(bin_dir, admin_uri, f"SELECT 1 FROM pg_database WHERE datname = '{database}'")
    if exists == "1":
        return False
    _psql(bin_dir, admin_uri, f'CREATE DATABASE "{database}"')
    return True


def _tune(bin_dir: Path, admin_uri: str) -> None:
    """Apply `EMBEDDED_TUNING` to a freshly created cluster and reload."""
    for name, value in EMBEDDED_TUNING.items():
        _psql(bin_dir, admin_uri, f"ALTER SYSTEM SET {name} = '{value}'")
    _psql(bin_dir, admin_uri, "SELECT pg_reload_conf()")
