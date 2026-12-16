"""Check the installation before the corpus: what is here, and what would stop a first run.

`CorpusChecker` asks whether the data is right. This asks the question that
comes before it on a fresh laptop: can this install start, find its settings,
reach a database, run a model, and parse the files it will be given? Each
answer names the command that changes it, like the corpus checks do.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from dataclasses import dataclass, field
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any, Literal

import structlog

from research_engine.adapters.inference import models
from research_engine.modules.requirements import (
    DOCUMENT_AI,
    DOCUMENTS_EPUB,
    DOCUMENTS_HTML,
    DOCUMENTS_PDF,
)

if TYPE_CHECKING:
    from research_engine.config.settings import EnvFileResolution, Settings

logger = structlog.get_logger()

Status = Literal["ok", "warn", "fail", "skip"]

#: Short text of about three hundred tokens, what a passage of prose is.
_SAMPLE_PASSAGE = (
    "Justice is the first virtue of social institutions, as truth is of systems "
    "of thought. A theory however elegant and economical must be rejected or "
    "revised if it is untrue; likewise laws and institutions no matter how "
    "efficient and well-arranged must be reformed or abolished if they are "
    "unjust. Each person possesses an inviolability founded on justice that "
    "even the welfare of society as a whole cannot override. For this reason "
    "justice denies that the loss of freedom for some is made right by a "
    "greater good shared by others. It does not allow that the sacrifices "
    "imposed on a few are outweighed by the larger sum of advantages enjoyed "
    "by many. Therefore in a just society the liberties of equal citizenship "
    "are taken as settled; the rights secured by justice are not subject to "
    "political bargaining or to the calculus of social interests."
)
#: Passages in a 300-page book, for the estimate people can picture.
_BOOK_PASSAGES = 1500
#: A timed sample this small still predicts a book's pace within a factor of two.
_SAMPLE_SIZE = 16


@dataclass
class InstallCheck:
    """One question about the installation, its answer, and the remedy."""

    name: str
    status: Status
    detail: str
    fix: str | None = None


@dataclass
class InstallReport:
    checks: list[InstallCheck] = field(default_factory=list)

    @property
    def failures(self) -> list[InstallCheck]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def warnings(self) -> list[InstallCheck]:
        return [c for c in self.checks if c.status == "warn"]

    def add(self, name: str, status: Status, detail: str, fix: str | None = None) -> None:
        self.checks.append(InstallCheck(name, status, detail, fix))


async def check_install(
    settings: Settings,
    resolution: EnvFileResolution,
    *,
    time_embed: bool = True,
    start_database: bool = True,
) -> InstallReport:
    """Run every installation check that needs no corpus."""
    report = InstallReport()
    _python(report)
    _extras(report, settings)
    _settings_file(report, resolution)
    _api_key(report, settings)
    if start_database:
        await _database(report, settings)
    await _inference(report, settings, time_embed=time_embed)
    return report


def plugin_checks(report: InstallReport, statuses: list[Any]) -> None:
    """Append one line per installed plugin that is not running, with why."""
    for status in statuses:
        state = str(getattr(status, "state", "") or "")
        if state == "enabled" or getattr(status, "discovered", None) is None:
            continue
        plugin_id = getattr(status, "plugin_id", "?")
        reason = getattr(status, "reason", None) or f"state is {state or 'unknown'}"
        report.add(
            f"plugin {plugin_id}",
            "warn",
            f"installed, not running: {reason}",
            f"research-engine plugin audit {plugin_id}, then "
            f"research-engine plugin enable {plugin_id}; restart the server",
        )


# --- the checks ---------------------------------------------------------------


def _python(report: InstallReport) -> None:
    # pip refuses the wheel below 3.11, so a running install is new enough;
    # the line is here for the version and the interpreter path.
    version = ".".join(str(v) for v in sys.version_info[:3])
    report.add("python", "ok", f"{version} at {sys.executable}")


def _extras(report: InstallReport, settings: Settings) -> None:
    local = find_spec("sentence_transformers") is not None
    needs_local = settings.embedding_provider != "remote_api" or settings.reranker_provider in (
        "local_bge",
        "auto",
    )
    if local:
        report.add("extra local-inference", "ok", "installed (sentence-transformers)")
    elif needs_local:
        report.add(
            "extra local-inference",
            "warn",
            "not installed: searches answer from keyword matching only, and ingest cannot embed",
            'pip install "marginalia-ai[local-inference]"',
        )
    else:
        report.add("extra local-inference", "ok", "not installed; inference is remote")

    documents = [DOCUMENTS_PDF, DOCUMENTS_EPUB, DOCUMENTS_HTML]
    missing = [r for r in documents if not r.installed()]
    if not missing:
        report.add("extra documents", "ok", "installed (PDF, EPUB, HTML)")
    else:
        report.add(
            "extra documents",
            "warn",
            "not installed: PDF, EPUB and HTML files cannot be ingested",
            DOCUMENTS_PDF.install_line,
        )
    report.add(
        "extra document-ai",
        "ok",
        "installed (Docling)"
        if DOCUMENT_AI.installed()
        else "not installed; Office files and scans need it",
    )


def _settings_file(report: InstallReport, resolution: EnvFileResolution) -> None:
    if resolution.path is not None:
        report.add("settings file", "ok", f"{resolution.path} ({resolution.reason})")
    elif resolution.explicit:
        report.add(
            "settings file",
            "fail",
            resolution.reason,
            "point RE_ENV_FILE at a file that exists, or unset it",
        )
    else:
        report.add(
            "settings file",
            "warn",
            "none; settings come from environment variables and defaults",
            "research-engine config init",
        )


def _api_key(report: InstallReport, settings: Settings) -> None:
    if settings.llm_provider == "anthropic":
        present = settings.anthropic_api_key is not None
        name = "RE_ANTHROPIC_API_KEY"
    else:
        present = settings.openai_compatible_api_key is not None
        name = "RE_OPENAI_COMPATIBLE_API_KEY"
    if present:
        report.add("llm api key", "ok", f"{name} is set ({settings.default_llm_model})")
    else:
        report.add(
            "llm api key",
            "warn",
            f"{name} is not set; search and reading work, extraction and claim tools do not",
            f"add {name}=... to the settings file",
        )


async def _database(report: InstallReport, settings: Settings) -> None:
    from research_engine.adapters.storage.postgres.engine import build_engine
    from research_engine.adapters.storage.postgres.migrations.runner import (
        current_heads,
        expected_heads,
    )
    from research_engine.adapters.storage.postgres.server import resolve_database

    try:
        handle = await asyncio.to_thread(
            resolve_database, settings, migrate=settings.database_is_embedded
        )
    except Exception as exc:  # noqa: BLE001 - every cause is reported, none raised
        fix = (
            "check RE_DB_URL and that the server accepts connections"
            if settings.db_url
            else "delete the data directory if it is corrupt; `research-engine status` retries"
        )
        report.add("database", "fail", str(exc).splitlines()[0][:200], fix)
        return
    try:
        engine = await build_engine(handle.url)
        try:
            current = frozenset(await current_heads(engine))
        finally:
            await engine.dispose()
    except Exception as exc:  # noqa: BLE001
        report.add("database", "fail", f"{handle.describe()}: {str(exc).splitlines()[0][:200]}")
        return
    expected = frozenset(expected_heads())
    if current == expected:
        report.add("database", "ok", f"{handle.describe()}; schema current")
    else:
        report.add(
            "database",
            "fail",
            f"{handle.describe()}; schema at {', '.join(sorted(current)) or 'uninitialized'}, "
            f"this install expects {', '.join(sorted(expected))}",
            "research-engine db upgrade",
        )


async def _inference(report: InstallReport, settings: Settings, *, time_embed: bool) -> None:
    base_url = settings.resolved_inference_base_url
    remote_wanted = settings.embedding_provider in ("remote_api", "auto") and base_url
    if remote_wanted:
        await _remote_host(report, settings, base_url)
    if settings.embedding_provider == "remote_api":
        return

    installed = find_spec("sentence_transformers") is not None
    device = models.accelerator() if installed else None
    if installed:
        report.add(
            "accelerator",
            "ok" if device else "warn",
            device or "none; models run on the CPU",
            None if device else "a GPU host (`research-engine embed-server`) or patience",
        )

    for name, kind in (
        (settings.embedding_model, "embedding"),
        (settings.reranker_model, "reranker"),
    ):
        if kind == "reranker" and settings.reranker_provider not in ("local_bge", "auto"):
            report.add("model reranker", "ok", f"provider is {settings.reranker_provider}")
            continue
        size = models.cached_size_bytes(name)
        if size is not None and models.is_cached(name):
            report.add(f"model {kind}", "ok", f"{name}, {models.format_bytes(size)} on disk")
        else:
            report.add(
                f"model {kind}",
                "warn",
                f"{name} ({models.download_size(name)}) is not downloaded; searches are "
                "keyword-only until it is"
                if kind == "embedding"
                else f"{name} ({models.download_size(name)}) is not downloaded; results stay in fused order",
                "research-engine models pull",
            )

    if (
        settings.reranker_provider == "local_bge"
        and "reranker_provider" not in settings.model_fields_set
        and installed
        and device is None
    ):
        report.add(
            "reranking",
            "warn",
            "skipped on this machine: no accelerator, and the cross-encoder costs "
            "about a minute per search on a CPU",
            "RE_RERANKER_PROVIDER=local_bge to run it anyway, or none to turn it off",
        )

    if time_embed and installed and models.is_cached(settings.embedding_model):
        await _timed_embed(report, settings, device)


async def _timed_embed(report: InstallReport, settings: Settings, device: str | None) -> None:
    from research_engine.adapters.embedding.local_bge import LocalBGEEmbedding

    embedder = LocalBGEEmbedding(
        settings.embedding_model, settings.embedding_dim, batch_size=settings.embedding_batch_size
    )
    try:
        load_started = time.perf_counter()
        await embedder.load()
        load_seconds = time.perf_counter() - load_started
        started = time.perf_counter()
        await embedder.embed_batch([_SAMPLE_PASSAGE] * _SAMPLE_SIZE)
        per_passage = (time.perf_counter() - started) / _SAMPLE_SIZE
    except Exception as exc:  # noqa: BLE001
        report.add("embedding speed", "fail", str(exc).splitlines()[0][:200])
        return
    per_minute = 60 / per_passage if per_passage else 0
    book_minutes = _BOOK_PASSAGES * per_passage / 60
    report.add(
        "embedding speed",
        "ok" if per_minute >= 60 else "warn",
        f"{per_minute:,.0f} passages/min on {embedder.device or device or 'cpu'} "
        f"(model loaded in {load_seconds:.0f}s); a 300-page book is about "
        f"{max(1, round(book_minutes))} min",
        None
        if per_minute >= 60
        else "a GPU host (`research-engine embed-server`) for large libraries",
    )


async def _remote_host(report: InstallReport, settings: Settings, base_url: str) -> None:
    from research_engine.adapters.embedding.remote_api import RemoteEmbeddingClient

    client = RemoteEmbeddingClient(
        base_url,
        settings.embedding_model,
        settings.embedding_dim,
        timeout=10.0,
        api_key=settings.embedding_api_key.get_secret_value()
        if settings.embedding_api_key
        else None,
    )
    try:
        health = await client.health()
    except Exception as exc:  # noqa: BLE001
        fail_or_warn: Status = "fail" if settings.embedding_provider == "remote_api" else "warn"
        report.add(
            "inference host",
            fail_or_warn,
            f"{base_url} did not answer /health: {str(exc).splitlines()[0][:160] or type(exc).__name__}",
            "start it (`research-engine embed-server` there), or set RE_EMBEDDING_PROVIDER=local_bge",
        )
    else:
        report.add(
            "inference host",
            "ok",
            f"{base_url}: {health.model_name} on {health.device}, "
            f"{'warm' if health.warm else 'loading'}",
        )
    finally:
        closer = getattr(client, "close", None)
        if closer is not None:
            with contextlib.suppress(Exception):
                await closer()
