"""Ingestion as a job: started by one tool call, finished after it returned.

A book on a laptop CPU embeds for tens of minutes. A stdio tool call that
held for that long would look like a hung server and, in most clients, time
out. So `ingest_files` starts the run as a task in the server process and
waits a bounded time; whatever is still running is reported by run id, from
the live task while the server is up and from `ingestion_runs` after.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from research_engine.domain.errors import describe_exception
from research_engine.mcp.remedies import remedy_for, remedy_for_text

if TYPE_CHECKING:
    from pathlib import Path

#: What `ingestion_items.status` means to a reader.
ITEM_STATUS = {
    "ok": "added",
    "skipped": "already_in_corpus",
    "failed": "failed",
    "pending": "in_progress",
}


@dataclass
class IngestJob:
    paths: list[Path]
    run_id: UUID | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    error_fix: str | None = None
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None

    def progress(self, stats: dict[str, Any]) -> None:
        self.stats = dict(stats)
        if self.run_id is None and stats.get("run_id"):
            self.run_id = UUID(str(stats["run_id"]))
            self.started.set()

    @property
    def running(self) -> bool:
        return self.finished_at is None

    @property
    def status(self) -> str:
        if self.running:
            return "running"
        if self.error:
            return "error"
        failed = self.stats.get("failed", 0)
        ok = self.stats.get("ok", 0)
        return "ok" if failed == 0 else "partial" if ok > 0 else "failed"

    def totals(self) -> dict[str, Any]:
        done = sum(self.stats.get(k, 0) for k in ("ok", "skipped", "failed"))
        return {
            "files": self.stats.get("total", 0),
            "done": done,
            "added": self.stats.get("ok", 0),
            "already_in_corpus": self.stats.get("skipped", 0),
            "failed": self.stats.get("failed", 0),
            "passages_without_vectors": self.stats.get("embedding_gaps", 0),
            "elapsed_seconds": round((self.finished_at or time.monotonic()) - self.started_at),
        }


class IngestJobs:
    """The runs this server process started, live while it runs."""

    def __init__(self) -> None:
        self._jobs: list[IngestJob] = []

    def start(
        self, orchestrator: Any, paths: list[Path], *, plugin_hint: str | None = None
    ) -> IngestJob:
        job = IngestJob(paths=list(paths))

        async def run() -> None:
            try:
                stats = await orchestrator.ingest_paths(
                    list(paths), plugin_hint, on_progress=job.progress
                )
                job.stats = dict(stats)
            except Exception as exc:  # noqa: BLE001 - reported through the job
                job.error = describe_exception(exc)
                job.error_fix = remedy_for(exc)
            finally:
                job.finished_at = time.monotonic()
                job.started.set()

        job.task = asyncio.create_task(run())
        self._jobs.append(job)
        return job

    def get(self, run_id: UUID) -> IngestJob | None:
        for job in self._jobs:
            if job.run_id == run_id:
                return job
        return None

    def running(self) -> list[IngestJob]:
        return [job for job in self._jobs if job.running]


def get_ingest_jobs(container: Any) -> IngestJobs:
    """The container's job registry, creating and hanging it there if needed."""
    jobs = getattr(container, "ingest_jobs", None)
    if jobs is None:
        jobs = IngestJobs()
        container.ingest_jobs = jobs
    return jobs


# --- reports ------------------------------------------------------------------


def item_view(item: Any, titles: dict[UUID, str | None]) -> dict[str, Any]:
    """One file's line in a report: what happened, and for a failure, what fixes it."""
    view: dict[str, Any] = {
        "source": item.source_ref,
        "status": ITEM_STATUS.get(str(item.status), str(item.status)),
    }
    if item.document_id is not None:
        view["document_id"] = str(item.document_id)
        if item.document_id in titles:
            view["title"] = titles[item.document_id]
    if item.error:
        view["error"] = item.error
        fix = remedy_for_text(item.error)
        if fix:
            view["fix"] = fix
    return view


async def run_report(
    runs: Any, docs: Any, run_id: UUID, *, job: IngestJob | None = None
) -> dict[str, Any] | None:
    """A run as the agent should see it: status, totals, one line per file.

    Reads the live job when there is one (progress before the row is
    complete), else the stored run. None when neither knows the id.
    """
    items = await runs.list_items(run_id)
    document_ids = [item.document_id for item in items if item.document_id is not None]
    titles: dict[UUID, str | None] = {}
    if document_ids and docs is not None:
        titles = {doc.id: doc.title for doc in await docs.get_many(document_ids)}
    files = [item_view(item, titles) for item in items]

    if job is not None:
        report: dict[str, Any] = {
            "run_id": str(run_id),
            "status": job.status,
            "totals": job.totals(),
            "files": files,
        }
        if job.error:
            report["error"] = job.error
            if job.error_fix:
                report["fix"] = job.error_fix
        return report

    run = await runs.get_run(run_id)
    if run is None:
        return None
    stats = run.stats or {}
    return {
        "run_id": str(run_id),
        "status": str(run.status),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "totals": {
            "files": stats.get("total", len(files)),
            "added": stats.get("ok", 0),
            "already_in_corpus": stats.get("skipped", 0),
            "failed": stats.get("failed", 0),
            "passages_without_vectors": stats.get("embedding_gaps", 0),
        },
        "files": files,
    }


def next_step(report: dict[str, Any]) -> str | None:
    """What the agent should tell the user, or do next, given a report."""
    status = report.get("status")
    totals = report.get("totals", {})
    if status == "running":
        return (
            "Still running: files already parsed are keyword-searchable now; their "
            "vectors are being computed, which takes minutes for a book on a CPU. "
            f"Call ingest_status with run_id {report['run_id']} for progress."
        )
    if totals.get("passages_without_vectors"):
        return (
            f"{totals['passages_without_vectors']} passage(s) were stored without a "
            "vector and are found by keyword only until `research-engine embeddings "
            "backfill` runs in a terminal."
        )
    return None
