"""Fixtures for tests that need a real Postgres.

These skip rather than fail when no database is reachable, so `make test` on a
machine without Docker stays green.

The `Corpus` helper lives in `research_engine.testing` rather than here, because
packs need the same isolation contract and a copied conftest is how it gets
subtly wrong — see the YourCloudLibrary suite, which ingested real books into
the live corpus.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from research_engine.config import load_settings
from research_engine.testing import Corpus, CorpusFootprint

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncEngine

__all__ = ["Corpus", "CorpusFootprint"]


#: Set where a skip means the step tested nothing, as in CI's embedded-database
#: job: four tests skipped there on every runner and the job stayed green.
MUST_RUN = "MARGINALIA_TESTS_MUST_RUN"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """With `MARGINALIA_TESTS_MUST_RUN` set, a skipped test fails the run."""
    if not os.environ.get(MUST_RUN) or exitstatus != pytest.ExitCode.OK:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = len(reporter.stats.get("skipped", [])) if reporter is not None else 0
    if skipped:
        reporter.write_line(
            f"{skipped} test(s) skipped, and {MUST_RUN} is set: failing the run.", red=True
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(scope="session")
def db_url() -> str:
    """The server under test, which is always one named by `RE_DB_URL`.

    With it unset the engine would start an empty embedded database of its
    own, and a suite that asserts facts about a corpus has nothing to say
    about one. Skipping says so; starting one would only move the failure.
    """
    url = load_settings().db_url
    if not url:
        pytest.skip("Integration tests need RE_DB_URL to name a PostgreSQL server.")
    return url


@pytest.fixture
async def engine(db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with eng.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - any connection failure means "no DB"
        await eng.dispose()
        pytest.skip(f"No Postgres at {db_url}: {exc}")
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture
async def corpus(engine: AsyncEngine) -> AsyncIterator[Corpus]:
    """A scratch corpus that removes exactly what it created."""
    helper = Corpus(engine)
    try:
        yield helper
    finally:
        await helper.cleanup()


@pytest.fixture(scope="session")
async def _session_engine() -> AsyncIterator[AsyncEngine | None]:
    # Not the `db_url` fixture: it skips without `RE_DB_URL`, and this one is
    # behind an autouse fixture, so every test in the directory skipped with
    # it, the ones that start a server of their own included.
    url = load_settings().db_url
    if not url:
        yield None
        return
    eng = create_async_engine(url, pool_pre_ping=True)
    try:
        async with eng.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
    except Exception:  # noqa: BLE001 - no database means nothing to guard
        await eng.dispose()
        yield None
        return
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture(scope="session", autouse=True)
async def corpus_is_unchanged(_session_engine: AsyncEngine | None) -> AsyncIterator[None]:
    """Fail the run if the suite as a whole left anything behind.

    Per-test cleanup is where isolation is supposed to happen, but it only
    covers what a test author remembered to track. This measures every table in
    `core` around the entire session, so a leak shows up as a failure here even
    when no individual test knows it is leaking — which is how 165 events and
    165 edges reached the live corpus while every isolation test passed.
    """
    if _session_engine is None:
        yield
        return
    before = await CorpusFootprint.measure(_session_engine)
    yield
    before.assert_unchanged(await CorpusFootprint.measure(_session_engine))
