"""ingest_status tool -- follow a run started by ingest_files, or list recent runs."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog

from research_engine.mcp.errors import envelope, failed
from research_engine.services.ingestion.jobs import get_ingest_jobs, next_step, run_report

logger = structlog.get_logger()

TOOL_NAME = "ingest_status"
TOOL_DESCRIPTION = (
    "Progress of an ingest run: how many files are done, what each became, and "
    "whether vectors are still being computed. Pass the run_id that ingest_files "
    "returned; without one, the runs still in progress and the most recent "
    "finished ones are listed. A file is keyword-searchable as soon as its line "
    "says `added`; `passages_without_vectors` counts what semantic search cannot "
    "reach yet."
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_id": {
            "type": "string",
            "format": "uuid",
            "description": "The run to report. Omit to list running and recent runs.",
        },
    },
}


async def handler(container: Any, *, run_id: str | None = None) -> dict[str, Any]:
    """One run in full, or the recent runs in brief."""
    try:
        jobs = get_ingest_jobs(container)
        runs = container.ingestion_runs
        docs = getattr(container, "document_repo", None)

        if run_id is not None:
            try:
                wanted = UUID(run_id)
            except ValueError:
                return envelope("invalid_input", f"run_id is not a UUID: {run_id}")
            report = await run_report(runs, docs, wanted, job=jobs.get(wanted))
            if report is None:
                return envelope(
                    "not_found",
                    f"No ingest run {run_id}.",
                    fix="Call ingest_status without a run_id to list the recent runs.",
                )
            step = next_step(report)
            if step:
                report["next"] = step
            return report

        running = [
            {"run_id": str(job.run_id), "status": "running", "totals": job.totals()}
            for job in jobs.running()
            if job.run_id is not None
        ]
        recent = []
        for run in await runs.recent_runs(limit=10):
            stats = run.stats or {}
            recent.append(
                {
                    "run_id": str(run.id),
                    "status": str(run.status),
                    "started_at": run.started_at.isoformat() if run.started_at else None,
                    "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                    "files": stats.get("total"),
                    "added": stats.get("ok"),
                    "failed": stats.get("failed"),
                }
            )
        return {"running": running, "recent": recent}
    except Exception as e:
        logger.error("ingest_status_error", error=str(e))
        return failed(TOOL_NAME, e)
