"""ingest_files tool -- add files to the corpus by path, from the folders allowed."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

import structlog

from research_engine.domain.errors import EmbeddingUnavailable, EmbeddingUnsupported
from research_engine.mcp.errors import envelope, failed
from research_engine.mcp.remedies import extra_remedy, remedy_for
from research_engine.modules.requirements import (
    access_fix,
    access_refused,
    files_under,
    missing_support,
)
from research_engine.services.ingestion.jobs import get_ingest_jobs, next_step, run_report

logger = structlog.get_logger()

TOOL_NAME = "ingest_files"
TOOL_DESCRIPTION = (
    "Add files to the corpus by path: PDF, EPUB, HTML, Markdown and plain text. "
    "Give files or folders (a folder is walked) under one of the ingest folders "
    "named in the server instructions; a path anywhere else is refused with the "
    "folder to use instead. A file already in the corpus is reported as such, "
    "not added twice. Small files finish within the call. A book is parsed, "
    "stored and keyword-searchable within seconds, then embedded for minutes "
    "(longer on a CPU): the call returns `status: running` with a run_id to "
    "follow with ingest_status, and `next` says what to tell the user. Every "
    "file gets a line: what happened, and for a failure, what fixes it."
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Full paths of files or folders on this computer.",
        },
        "wait_seconds": {
            "type": "integer",
            "default": 25,
            "description": (
                "How long to wait for the run before returning its progress "
                "instead of its result. 0 returns at once; at most 120."
            ),
        },
    },
    "required": ["paths"],
}

MAX_WAIT = 120


def allowed_roots(settings: Any) -> list[Path]:
    """The folders this server may read from, resolved."""
    from research_engine.config.settings import default_ingest_dir

    dirs = getattr(settings, "resolved_ingest_dirs", None) or [default_ingest_dir()]
    return [Path(d).expanduser().resolve() for d in dirs]


def under_a_root(path: Path, roots: list[Path]) -> bool:
    resolved = path.expanduser().resolve()
    return any(resolved == root or root in resolved.parents for root in roots)


async def handler(
    container: Any,
    *,
    paths: list[str],
    wait_seconds: int = 25,
) -> dict[str, Any]:
    """Start the run, wait a bounded time, report what is known."""
    try:
        if not paths:
            return envelope("invalid_input", "paths is empty; give at least one file or folder.")
        settings = getattr(container, "settings", None)
        roots = allowed_roots(settings)
        given = [Path(p).expanduser() for p in paths]

        outside = [str(p) for p in given if not under_a_root(p, roots)]
        if outside:
            return envelope(
                "path_not_allowed",
                f"{len(outside)} path(s) are outside the folders this server may add "
                f"files from: {', '.join(outside)}. Allowed: "
                f"{', '.join(str(r) for r in roots)}.",
                {"refused": outside, "allowed": [str(r) for r in roots]},
                fix=(
                    f"Ask the user to put the files under {roots[0]} (any file or "
                    "folder there can be added), or to add their folder to "
                    "RE_INGEST_DIRS in the settings file and restart the server."
                ),
            )
        refused = access_refused(given)
        if refused is not None:
            return envelope(
                "access_refused",
                f"This computer did not let the server open {refused}. Nothing was added.",
                {"path": str(refused)},
                fix=access_fix(),
            )
        absent = [str(p) for p in given if not p.exists()]
        if absent:
            return envelope(
                "not_found",
                f"No such file or folder: {', '.join(absent)}.",
                {"missing": absent},
                fix="Check the spelling; the path must be the full path on this computer.",
            )

        files = files_under(given)
        if not files:
            return {
                "status": "nothing_to_do",
                "files": [],
                "note": "The given folder(s) hold no files.",
            }

        unsupported_by_suffix = missing_support(files)
        unsupported = [
            {
                "source": str(f),
                "status": "unsupported",
                "error": f"{f.suffix} files need an extra this install lacks",
                "fix": extra_remedy(unsupported_by_suffix[f.suffix.lower()].extra),
            }
            for f in files
            if f.suffix.lower() in unsupported_by_suffix
        ]
        supported = [f for f in files if f.suffix.lower() not in unsupported_by_suffix]
        if not supported:
            return {
                "status": "nothing_to_do",
                "files": unsupported,
                "note": "None of these files can be parsed until the named extra is installed.",
            }

        notes: list[str] = []
        text_only = False
        inference = getattr(container, "inference", None)
        if inference is not None and hasattr(inference, "ensure_bulk_ready"):
            try:
                ready = inference.ensure_bulk_ready()
                if inspect.isawaitable(ready):
                    await ready
            except EmbeddingUnsupported as exc:
                text_only = True
                notes.append(f"Stored for keyword search only. {exc}")
            except EmbeddingUnavailable as exc:
                return envelope(
                    "embedding_unavailable",
                    f"Nothing was added: {exc}",
                    {"files": [str(f) for f in supported]},
                    fix=remedy_for(exc),
                )
        if not text_only:
            notes.extend(_download_notes(settings, inference))

        jobs = get_ingest_jobs(container)
        job = jobs.start(container.ingestion_service, supported)
        wait = max(0, min(int(wait_seconds), MAX_WAIT))
        # The run id arrives with the first progress report, before any file.
        if job.task is not None:
            await asyncio.wait({job.task}, timeout=wait)
            if job.run_id is None and not job.task.done():
                await asyncio.wait_for(job.started.wait(), timeout=30)

        if job.run_id is None:
            # The run could not even start: the error says why.
            return envelope(
                "ingest_files_failed",
                job.error or "The ingest could not start.",
                {"files": [str(f) for f in supported]},
                fix=job.error_fix,
            )

        report = await run_report(
            container.ingestion_runs, getattr(container, "document_repo", None), job.run_id, job=job
        )
        assert report is not None  # the job holds the id, so the report exists
        report["files"].extend(unsupported)
        if notes:
            report["notes"] = notes
        step = next_step(report)
        # Finished without vectors that can never come: the note says why, and
        # "run the backfill" would be advice that cannot work.
        if step and (report["status"] == "running" or not text_only):
            report["next"] = step
        return report
    except Exception as e:
        logger.error("ingest_files_error", error=str(e))
        return failed(TOOL_NAME, e)


def _download_notes(settings: Any, inference: Any) -> list[str]:
    """Say so when this run will fetch the embedding model first."""
    if getattr(settings, "embedding_provider", "local_bge") == "remote_api":
        return []
    bulk = getattr(inference, "bulk_embedding", None)
    model_name = getattr(bulk, "model_name", None)
    if not model_name or getattr(bulk, "loaded", False):
        return []
    try:
        from research_engine.adapters.inference import models

        if models.is_cached(model_name):
            return []
        size = models.download_size(model_name)
    except Exception:  # noqa: BLE001 - a note, never a failure
        return []
    return [
        f"The embedding model {model_name} ({size}) is not downloaded yet; this run "
        "fetches it first, one time. `research-engine models pull` in a terminal does "
        "that ahead of time."
    ]
