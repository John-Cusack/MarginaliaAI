"""Adding files from the agent: bounded to folders, bounded in time, honest about progress."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from research_engine.domain.errors import EmbeddingUnavailable, EmbeddingUnsupported
from research_engine.mcp.tools import ingest_files, ingest_status
from research_engine.services.ingestion import jobs as jobs_module

pytestmark = pytest.mark.unit


class FakeRuns:
    """The ingestion_runs store: rows the orchestrator fake writes, the tools read."""

    def __init__(self) -> None:
        self.runs: dict[UUID, Any] = {}
        self.items: dict[UUID, list[Any]] = {}

    def add_run(self, run_id, status="ok", stats=None):
        self.runs[run_id] = SimpleNamespace(
            id=run_id,
            status=status,
            stats=stats or {},
            started_at=datetime(2026, 12, 16, tzinfo=UTC),
            completed_at=None,
        )

    def add_item(self, run_id, source, status, *, document_id=None, error=None):
        self.items.setdefault(run_id, []).append(
            SimpleNamespace(source_ref=source, status=status, document_id=document_id, error=error)
        )

    async def get_run(self, run_id):
        return self.runs.get(run_id)

    async def recent_runs(self, limit=10):
        return list(self.runs.values())[:limit]

    async def list_items(self, run_id):
        return list(self.items.get(run_id, []))


class FakeDocs:
    def __init__(self, titles: dict[UUID, str]):
        self.titles = titles

    async def get_many(self, ids):
        return [SimpleNamespace(id=i, title=self.titles[i]) for i in ids if i in self.titles]


class FakeOrchestrator:
    """Reports a run id, then finishes after `delay` with the items it was given."""

    def __init__(self, runs: FakeRuns, *, delay=0.0, outcome="ok", doc_title="Republic", fail=None):
        self.runs, self.delay, self.outcome, self.doc_title, self.fail = (
            runs,
            delay,
            outcome,
            doc_title,
            fail,
        )
        self.calls: list[list] = []

    async def ingest_paths(self, paths, plugin_hint=None, *, on_progress=None):
        self.calls.append(list(paths))
        if self.fail is not None:
            raise self.fail
        run_id = uuid4()
        stats = {
            "run_id": str(run_id),
            "total": 0,
            "ok": 0,
            "skipped": 0,
            "failed": 0,
            "embedding_gaps": 0,
            "failures": [],
        }
        on_progress(stats)
        await asyncio.sleep(self.delay)
        doc_id = uuid4()
        self.runs.add_item(run_id, str(paths[0]), self.outcome, document_id=doc_id)
        stats.update(
            total=len(paths),
            ok=1 if self.outcome == "ok" else 0,
            skipped=1 if self.outcome == "skipped" else 0,
        )
        on_progress(stats)
        self.runs.add_run(run_id, status="ok", stats=stats)
        self.titles = {doc_id: self.doc_title}
        return stats


def _container(tmp_path, orchestrator, runs, *, inference=None, titles=None):
    return SimpleNamespace(
        settings=SimpleNamespace(
            resolved_ingest_dirs=[tmp_path / "inbox"], embedding_provider="remote_api"
        ),
        ingestion_service=orchestrator,
        ingestion_runs=runs,
        document_repo=FakeDocs(titles or {}),
        inference=inference,
    )


@pytest.fixture
def inbox(tmp_path):
    folder = tmp_path / "inbox"
    folder.mkdir()
    (folder / "republic.txt").write_text("Justice is the first virtue.\n")
    return folder


class TestIngestFiles:
    @pytest.mark.asyncio
    async def test_a_path_outside_the_folders_is_refused_with_the_folder_to_use(
        self, tmp_path, inbox
    ) -> None:
        outside = tmp_path / "secrets.txt"
        outside.write_text("x")
        runs = FakeRuns()
        container = _container(tmp_path, FakeOrchestrator(runs), runs)

        result = await ingest_files.handler(container, paths=[str(outside)])

        error = result["error"]
        assert error["code"] == "path_not_allowed"
        assert str(inbox) in error["fix"]
        assert "RE_INGEST_DIRS" in error["fix"]
        assert container.ingestion_service.calls == []

    @pytest.mark.asyncio
    async def test_a_symlink_out_of_the_folder_is_refused(self, tmp_path, inbox) -> None:
        target = tmp_path / "elsewhere.txt"
        target.write_text("x")
        (inbox / "link.txt").symlink_to(target)
        runs = FakeRuns()

        result = await ingest_files.handler(
            _container(tmp_path, FakeOrchestrator(runs), runs), paths=[str(inbox / "link.txt")]
        )
        assert result["error"]["code"] == "path_not_allowed"

    @pytest.mark.asyncio
    async def test_a_missing_path_is_named(self, tmp_path, inbox) -> None:
        runs = FakeRuns()
        result = await ingest_files.handler(
            _container(tmp_path, FakeOrchestrator(runs), runs), paths=[str(inbox / "nope.pdf")]
        )
        assert result["error"]["code"] == "not_found"
        assert "nope.pdf" in result["error"]["message"]

    @pytest.mark.asyncio
    async def test_unsupported_files_are_reported_with_the_extra_and_the_rest_proceed(
        self, tmp_path, inbox, monkeypatch
    ) -> None:
        from research_engine.modules import requirements

        monkeypatch.setattr(
            requirements, "find_spec", lambda name: None if name == "docling" else object()
        )
        (inbox / "slides.pptx").write_bytes(b"x")
        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs)

        result = await ingest_files.handler(
            _container(tmp_path, orchestrator, runs), paths=[str(inbox)]
        )

        assert result["status"] == "ok"
        assert orchestrator.calls == [[inbox / "republic.txt"]]
        unsupported = [f for f in result["files"] if f["status"] == "unsupported"]
        assert unsupported[0]["source"].endswith("slides.pptx")
        assert 'pip install "marginalia-ai[document-ai]"' in unsupported[0]["fix"]

    @pytest.mark.asyncio
    async def test_only_unsupported_files_is_nothing_to_do(
        self, tmp_path, inbox, monkeypatch
    ) -> None:
        from research_engine.modules import requirements

        monkeypatch.setattr(requirements, "find_spec", lambda name: None)
        (inbox / "republic.txt").unlink()
        (inbox / "book.pdf").write_bytes(b"x")
        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs)

        result = await ingest_files.handler(
            _container(tmp_path, orchestrator, runs), paths=[str(inbox)]
        )

        assert result["status"] == "nothing_to_do"
        assert orchestrator.calls == []

    @pytest.mark.asyncio
    async def test_no_embedding_backend_means_nothing_is_added_and_the_fix_is_named(
        self, tmp_path, inbox
    ) -> None:
        class Inference:
            async def ensure_bulk_ready(self):
                raise EmbeddingUnavailable(
                    "Local embedding support is not installed. Install marginalia-ai[local-inference]."
                )

        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs)
        container = _container(tmp_path, orchestrator, runs, inference=Inference())

        result = await ingest_files.handler(container, paths=[str(inbox)])

        assert result["error"]["code"] == "embedding_unavailable"
        assert result["error"]["fix"].startswith(
            'python -m pip install "marginalia-ai[local-inference]"'
        )
        assert orchestrator.calls == []

    @pytest.mark.asyncio
    @pytest.mark.skipif(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="chmod refuses nobody here",
    )
    @pytest.mark.parametrize("given", ["folder", "file"])
    async def test_a_folder_the_system_will_not_open_is_not_called_empty(
        self, tmp_path, inbox, given, monkeypatch
    ) -> None:
        """What a Mac does after "Don't Allow" on the Documents folder."""
        from research_engine.modules import requirements

        monkeypatch.setattr(requirements.sys, "platform", "darwin")
        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs)
        container = _container(tmp_path, orchestrator, runs)
        path = inbox if given == "folder" else inbox / "republic.txt"

        inbox.chmod(0)
        try:
            result = await ingest_files.handler(container, paths=[str(path)])
        finally:
            inbox.chmod(0o755)

        assert result["error"]["code"] == "access_refused"
        assert "Files and Folders" in result["error"]["fix"]
        assert orchestrator.calls == []

    @pytest.mark.asyncio
    async def test_a_computer_that_can_never_embed_adds_the_text_and_says_so(
        self, tmp_path, inbox
    ) -> None:
        class Inference:
            def ensure_bulk_ready(self):
                raise EmbeddingUnsupported("PyTorch is not available for this Mac.")

        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs)
        container = _container(tmp_path, orchestrator, runs, inference=Inference())

        result = await ingest_files.handler(container, paths=[str(inbox)])

        assert result["status"] == "ok"
        assert len(orchestrator.calls) == 1
        assert result["notes"] == [
            "Stored for keyword search only. PyTorch is not available for this Mac."
        ]

    @pytest.mark.asyncio
    async def test_a_quick_run_returns_the_added_files_with_titles(self, tmp_path, inbox) -> None:
        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs, doc_title="Republic")
        container = _container(tmp_path, orchestrator, runs)

        result = await ingest_files.handler(container, paths=[str(inbox / "republic.txt")])

        container.document_repo = FakeDocs(orchestrator.titles)
        assert result["status"] == "ok"
        assert result["totals"]["added"] == 1
        assert result["files"][0]["status"] == "added"
        assert result["files"][0]["source"].endswith("republic.txt")
        assert "document_id" in result["files"][0]
        assert "next" not in result

    @pytest.mark.asyncio
    async def test_a_slow_run_returns_running_with_a_run_id_and_what_to_say(
        self, tmp_path, inbox
    ) -> None:
        runs = FakeRuns()
        orchestrator = FakeOrchestrator(runs, delay=0.3)
        container = _container(tmp_path, orchestrator, runs)

        result = await ingest_files.handler(container, paths=[str(inbox)], wait_seconds=0)

        assert result["status"] == "running"
        run_id = result["run_id"]
        assert "ingest_status" in result["next"]
        assert "keyword-searchable" in result["next"]

        # The same id answers while it runs, and after.
        live = await ingest_status.handler(container, run_id=run_id)
        assert live["status"] == "running"
        job = jobs_module.get_ingest_jobs(container).get(UUID(run_id))
        await job.task
        done = await ingest_status.handler(container, run_id=run_id)
        assert done["status"] == "ok"
        assert done["totals"]["added"] == 1
        assert done["files"][0]["status"] == "added"

    @pytest.mark.asyncio
    async def test_a_duplicate_is_already_in_corpus(self, tmp_path, inbox) -> None:
        runs = FakeRuns()
        container = _container(tmp_path, FakeOrchestrator(runs, outcome="skipped"), runs)

        result = await ingest_files.handler(container, paths=[str(inbox)])

        assert result["files"][0]["status"] == "already_in_corpus"
        assert result["totals"]["already_in_corpus"] == 1

    @pytest.mark.asyncio
    async def test_a_run_that_cannot_start_is_an_error_with_its_fix(self, tmp_path, inbox) -> None:
        from research_engine.domain.errors import IngestRefused

        runs = FakeRuns()
        container = _container(
            tmp_path, FakeOrchestrator(runs, fail=IngestRefused("Refusing: under the vault")), runs
        )

        result = await ingest_files.handler(container, paths=[str(inbox)])

        assert result["error"]["code"] == "ingest_files_failed"
        assert "vault" in result["error"]["message"]
        assert "RE_INGEST_DIRS" in result["error"]["fix"]

    @pytest.mark.asyncio
    async def test_an_uncached_model_is_announced(self, tmp_path, inbox, monkeypatch) -> None:
        from research_engine.adapters.inference import models

        monkeypatch.setattr(models, "is_cached", lambda name: False)

        class Inference:
            bulk_embedding = SimpleNamespace(model_name="BAAI/bge-m3", loaded=False)

            async def ensure_bulk_ready(self):
                return None

        runs = FakeRuns()
        container = _container(tmp_path, FakeOrchestrator(runs), runs, inference=Inference())
        container.settings.embedding_provider = "local_bge"

        result = await ingest_files.handler(container, paths=[str(inbox)])

        assert any("2.3 GB" in note and "models pull" in note for note in result["notes"])


class TestIngestStatus:
    @pytest.mark.asyncio
    async def test_a_stored_run_is_reported_with_its_files_and_fixes(self, tmp_path) -> None:
        runs = FakeRuns()
        run_id, doc_id = uuid4(), uuid4()
        runs.add_run(
            run_id, status="partial", stats={"total": 2, "ok": 1, "failed": 1, "embedding_gaps": 3}
        )
        runs.add_item(run_id, "/inbox/a.txt", "ok", document_id=doc_id)
        runs.add_item(
            run_id,
            "/inbox/b.pdf",
            "failed",
            error="stored without embeddings (gpu-host is asleep). Run `research-engine embeddings backfill`.",
        )
        container = _container(tmp_path, None, runs, titles={doc_id: "Republic"})

        result = await ingest_status.handler(container, run_id=str(run_id))

        assert result["status"] == "partial"
        assert result["files"][0] == {
            "source": "/inbox/a.txt",
            "status": "added",
            "document_id": str(doc_id),
            "title": "Republic",
        }
        assert result["files"][1]["status"] == "failed"
        assert result["files"][1]["fix"] == "research-engine embeddings backfill"
        assert "embeddings backfill" in result["next"]

    @pytest.mark.asyncio
    async def test_unknown_and_malformed_ids(self, tmp_path) -> None:
        container = _container(tmp_path, None, FakeRuns())
        assert (await ingest_status.handler(container, run_id=str(uuid4())))["error"][
            "code"
        ] == "not_found"
        assert (await ingest_status.handler(container, run_id="nope"))["error"][
            "code"
        ] == "invalid_input"

    @pytest.mark.asyncio
    async def test_without_an_id_recent_runs_are_listed(self, tmp_path) -> None:
        runs = FakeRuns()
        run_id = uuid4()
        runs.add_run(run_id, stats={"total": 3, "ok": 3, "failed": 0})
        container = _container(tmp_path, None, runs)

        result = await ingest_status.handler(container)

        assert result["running"] == []
        assert result["recent"][0]["run_id"] == str(run_id)
        assert result["recent"][0]["added"] == 3
