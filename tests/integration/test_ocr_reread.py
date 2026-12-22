"""`research-engine documents reread`, end to end against real Postgres.

The Internet Archive is a cache folder written by the test, and the readers are
two "other scans" whose text the test writes too, so nothing leaves the
machine and no OCR engine is needed. The re-read builds a payload; the payload
goes through `replace_document`; the corrected word is then reported as marked
wherever the text is read.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
import sqlalchemy as sa
from typer.testing import CliRunner

from research_engine.adapters.storage.postgres.engine import transaction
from research_engine.adapters.storage.postgres.repositories import (
    PGDocumentNodeRepo,
    PGDocumentRepo,
    PGDocumentTextRepo,
    PGEditionRepo,
    PGIngestionRunRepo,
    PGPassageRepo,
    PGTextAssessmentRepo,
)
from research_engine.adapters.storage.postgres.schema import documents
from research_engine.cli.documents import load_replacement
from research_engine.cli.main import app
from research_engine.domain.passages import PassageDraft
from research_engine.services.ingestion.dispatch import ModuleDispatcher
from research_engine.services.ingestion.orchestrator import IngestionOrchestrator
from research_engine.services.ingestion.replace import DocumentReplacer
from research_engine.services.verification.transcription import TranscriptionService
from research_engine.testing import new_id

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from research_engine.testing import Corpus

pytestmark = [pytest.mark.integration]

PAGES = [
    "MÉMOIRES  37\nLe premier consul arriva le soir avec le général en chef de l'armée,\n"
    "et tout le monde se pressa pour le voir passer devant la porte.",
    "38  MÉMOIRES\nIl avait alors cinq pieds deux pouces, et sa taille paraissait plus\n"
    "petite encore à côté des grenadiers de la garde qui l'entouraient.",
    "MÉMOIRES  39\nOn le trouva maigre et pâle, mais son regard frappait tous ceux\n"
    "qui l'approchaient pour la première fois dans les salons de Paris.",
]


class FakeEmbedding:
    model_name = "fake-embedding"
    model_version = "1.0"
    dim = 1024

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(t) % 7)] * self.dim for t in texts]


def _transcriptions(engine: AsyncEngine) -> TranscriptionService:
    return TranscriptionService(
        PGTextAssessmentRepo(engine),
        PGDocumentTextRepo(engine),
        transaction_factory=lambda: transaction(engine),
    )


def _orchestrator(engine: AsyncEngine) -> IngestionOrchestrator:
    return IngestionOrchestrator(
        docs=PGDocumentRepo(engine),
        passages=PGPassageRepo(engine),
        embedding=FakeEmbedding(),
        ingestion_runs=PGIngestionRunRepo(engine),
        dispatcher=ModuleDispatcher(),
        engine=engine,
        document_texts=PGDocumentTextRepo(engine),
        document_nodes=PGDocumentNodeRepo(engine),
        editions=PGEditionRepo(engine),
        transcriptions=_transcriptions(engine),
    )


def _write_item(
    cache: Path, ident: str, *, pages: list[str] | None = None, text: str | None = None
):
    files = cache / ident / "files"
    files.mkdir(parents=True)
    meta: dict = {"metadata": {"ocr": "ABBYY FineReader 11.0"}, "files": []}
    if pages is not None:
        search = ""
        index = []
        for page in pages:
            index.append([len(search), len(search) + len(page) + 1, 0, 0])
            search += page + "\n"
        (files / f"{ident}_hocr_searchtext.txt.gz").write_bytes(gzip.compress(search.encode()))
        (files / f"{ident}_hocr_pageindex.json.gz").write_bytes(
            gzip.compress(json.dumps(index).encode())
        )
        meta["files"] += [
            {"name": f"{ident}_hocr_searchtext.txt.gz", "format": "OCR Search Text"},
            {"name": f"{ident}_hocr_pageindex.json.gz", "format": "OCR Page Index"},
        ]
    if text is not None:
        (files / f"{ident}_djvu.txt").write_text(text, encoding="utf-8")
        meta["files"].append({"name": f"{ident}_djvu.txt", "format": "DjVuTXT"})
    (cache / ident / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")


async def test_reread_corrects_a_height_and_marks_it(
    engine: AsyncEngine, corpus: Corpus, tmp_path: Path
) -> None:
    ident = f"testbook{new_id().hex[:10]}"
    damaged = [PAGES[0], PAGES[1].replace("deux pouces", "dcux ponces"), PAGES[2]]
    header = f"Mémoires (test)\nSource: Internet Archive, https://archive.org/details/{ident} (uncorrected OCR)\n\n"
    old_text = header + "\n\n".join(damaged) + "\n"
    drafts = [
        PassageDraft(
            position=0,
            char_start=0,
            char_end=len(old_text),
            text=old_text,
            chunker="test",
            chunker_version="1.0",
        )
    ]
    result = await _orchestrator(engine).ingest_drafts(
        "Mémoires (test)", "generic", drafts, source=f"test://{ident}", full_text=old_text
    )
    old_id = corpus.adopt(UUID(result["document_id"]))
    async with engine.begin() as conn:
        await conn.execute(
            documents.update().where(documents.c.id == old_id).values(parser="plain_text")
        )

    cache = tmp_path / "ia"
    _write_item(cache, ident, pages=damaged)
    # Two other scans of the edition: one agrees with the print everywhere,
    # the other misreads "grenadiers" on the same page.
    _write_item(cache, f"{ident}b", text="\n".join(PAGES))
    _write_item(cache, f"{ident}c", text="\n".join(PAGES).replace("grenadiers", "grenadicrs"))
    out = tmp_path / "out"

    # The command runs its own event loop, as it does from a shell.
    run = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        [
            "documents",
            "reread",
            str(old_id),
            "--quote",
            "cinq pieds",
            "--no-tesseract",
            "--other-scan",
            f"{ident}b",
            "--other-scan",
            f"{ident}c",
            "--cache-dir",
            str(cache),
            "--out",
            str(out),
        ],
    )
    assert run.exit_code == 0, run.output
    payload = json.loads((out / "payload.json").read_text(encoding="utf-8"))
    new_text = payload["full_text"]
    assert "cinq pieds deux pouces, et sa taille" in new_text
    assert new_text.replace("deux pouces", "dcux ponces") == old_text
    assessment = payload["assessment"]
    assert assessment["complete"] is False
    height, guard = assessment["spans"]
    # The library alone read "dcux ponces": two readers against one is the
    # plurality, stored but not confirmed (the majority rule needs three).
    assert new_text[height["char_start"] : height["char_end"]] == "deux pouces"
    assert height["kind"] == "uncertain"
    assert {c["text"]: c["readers"] for c in height["candidates"]} == {
        "dcux ponces": ["library"],
        "deux pouces": [f"ia-other:{ident}b", f"ia-other:{ident}c"],
    }
    # One scan alone misread "grenadiers": the library's reading stays, marked.
    assert new_text[guard["char_start"] : guard["char_end"]] == "grenadiers"
    assert guard["kind"] == "uncertain"
    reread = payload["metadata"]["ocr_reread"]
    assert reread["identifier"] == ident
    assert [p["page_index"] for p in reread["pages"]] == [1]
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["summary"]["pages"] == 1
    assert report["summary"]["downloaded"]["files"] == 0

    replacer = DocumentReplacer(engine=engine, orchestrator=_orchestrator(engine))
    replaced = await replacer.replace_document(
        old_id, bundle_digest=new_id().hex, **load_replacement(payload)
    )
    new_id_ = corpus.adopt(replaced.new_document_id)
    assert replaced.old_document_deleted
    at = new_text.index("deux pouces")
    marks = await _transcriptions(engine).report(new_id_, at, at + len("deux pouces"))
    assert marks.status == "incomplete"
    assert [m.kind for m in marks.overlaps] == ["uncertain"]
    async with engine.connect() as conn:
        meta = (
            await conn.execute(sa.select(documents.c.metadata).where(documents.c.id == new_id_))
        ).scalar_one()
    assert meta["ocr_reread"]["identifier"] == ident

    # The page now holds the consensus: reading it again is refused.
    again = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["documents", "reread", str(new_id_), "--quote", "cinq pieds", "--no-tesseract"]
        + ["--other-scan", f"{ident}b", "--cache-dir", str(cache), "--out", str(out / "again")],
    )
    assert again.exit_code != 0
    assert "re-read before" in again.output and "n1" in again.output


async def _ingest_windows(engine: AsyncEngine, corpus: Corpus, chunker: str) -> tuple[UUID, str]:
    ident = f"testbook{new_id().hex[:10]}"
    header = f"Mémoires (test)\nSource: Internet Archive, https://archive.org/details/{ident} (uncorrected OCR)\n\n"
    text = header + "\n\n".join(PAGES) + "\n"
    drafts = [
        PassageDraft(
            position=0,
            char_start=0,
            char_end=len(text),
            text=text,
            chunker=chunker,
            chunker_version="1.0",
        )
    ]
    result = await _orchestrator(engine).ingest_drafts(
        "Mémoires (test)", "generic", drafts, source=f"test://{ident}", full_text=text
    )
    return corpus.adopt(UUID(result["document_id"])), ident


@pytest.mark.parametrize(("chunker", "accepted"), [("prose_window", True), ("letter", False)])
async def test_reread_goes_by_the_passages_not_the_parser(
    engine: AsyncEngine, corpus: Corpus, tmp_path: Path, chunker: str, accepted: bool
) -> None:
    # Ingested by a module (as `documents replace` records it), not plain_text.
    doc_id, ident = await _ingest_windows(engine, corpus, chunker)
    cache = tmp_path / "ia"
    _write_item(cache, ident, pages=PAGES)
    _write_item(cache, f"{ident}b", text="\n".join(PAGES))
    run = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["documents", "reread", str(doc_id), "--quote", "cinq pieds", "--no-tesseract"]
        + ["--other-scan", f"{ident}b", "--cache-dir", str(cache), "--out", str(tmp_path / "o")],
    )
    if accepted:
        assert run.exit_code == 0, run.output
    else:
        assert run.exit_code != 0 and "prose windows" in run.output
