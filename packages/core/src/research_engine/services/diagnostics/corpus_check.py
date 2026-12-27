"""Check the corpus against the invariants the test suite asserts on fixtures.

A fixture proves the code is right today. It says nothing about data written by
code that was wrong yesterday — and this corpus has lived through a chunker that
emitted `byte_start: 0` for every passage, a pre-offsets era, and more than one
chunker version. Those rows are still there, and every one of them is a citation
that will not verify or a passage that cannot be re-anchored.

So the same properties are asked of the database. Every check is a single SQL
statement evaluated server-side: span fidelity compares `substring(text ...)`
against the stored passage inside Postgres rather than pulling a corpus over the
wire, which is what makes running this against a real library affordable.

Checks report, they never repair. Each names the command that fixes it, because
a diagnostic that leaves you guessing at the remedy is only half a tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
import structlog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

logger = structlog.get_logger()

#: Passages this far over their chunker's cap are the shape of the defect that
#: prompted this tool: a section emitted whole rather than windowed. The
#: contract suite uses 1.5x against a *declared* cap; here the cap is not known
#: per row, so this is measured against the corpus norm instead.
OVERSIZED_TOKENS = 1200

#: Token estimate, in SQL, matching `services.text.tokens` closely enough to be
#: worth the extra term. `length / 4` is calibrated on English and understates
#: Greek by ~2x and CJK by ~3x, which is precisely backwards for a check whose
#: job is to find passages that are *too big*.
#:
#: In UTF-8, ``octet_length - length`` counts the extra bytes non-ASCII
#: characters cost: exactly the character count for two-byte scripts (Greek,
#: Hebrew, Cyrillic) and twice it for three-byte CJK, which errs toward
#: over-counting — the safe direction here.
#:
#: Measured against bge-m3 on 500 corpus and synthetic texts: 6.5% median error,
#: against 22.5% for ``length / 4``.
TOKENS_SQL = (
    "(greatest(0, 2 * length(p.text) - octet_length(p.text)) / 4.0"
    " + (octet_length(p.text) - length(p.text)) / 1.5)"
)

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}

_MISSING_TABLE = re.compile(r'relation "([^"]+)" does not exist')


def _reason(exc: Exception) -> str:
    """A one-line cause. The full SQL and traceback help nobody reading a report."""
    text = str(exc)
    if match := _MISSING_TABLE.search(text):
        return f"{match.group(1)} does not exist"
    return text.splitlines()[0][:160]


@dataclass
class Check:
    """One invariant, its verdict, and what to do about a failure."""

    name: str
    severity: str
    description: str
    count: int = 0
    total: int | None = None
    samples: list[str] = field(default_factory=list)
    remedy: str | None = None

    #: True when the query could not run at all — a missing table, most often
    #: an unapplied migration. Distinct from passing: nothing was verified.
    skipped: bool = False

    @property
    def failed(self) -> bool:
        return self.count > 0


@dataclass
class CorpusReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def critical(self) -> list[Check]:
        return [c for c in self.checks if c.failed and c.severity == "critical"]

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.failed]

    @property
    def skipped(self) -> list[Check]:
        return [c for c in self.checks if c.skipped]

    def sorted_checks(self) -> list[Check]:
        return sorted(
            self.checks, key=lambda c: (not c.failed, SEVERITY_ORDER[c.severity], c.name)
        )


#: (name, severity, description, remedy, sql). Each statement returns one row
#: per offender, with the offending id first; counting and sampling is uniform.
_CHECKS: list[tuple[str, str, str, str | None, str]] = [
    (
        "passage_span_well_formed",
        "critical",
        "Passage span ends before it starts",
        "research-engine reindex chunks",
        "SELECT id::text FROM core.passages WHERE char_end < char_start",
    ),
    # Passages with no span are split by what can actually recover them. A
    # single check pointing everything at `reindex chunks` was worse than no
    # advice: that command needs canonical text, and every damaged passage in
    # this corpus is in a document that has none, so it would have skipped all
    # of them and reported success.
    (
        "passage_has_offsets",
        "warning",
        "Passage has no span, but its document has text to re-anchor against",
        "research-engine reindex chunks",
        """
        SELECT p.id::text
        FROM core.passages p
        JOIN core.document_texts dt ON dt.document_id = p.document_id
        WHERE p.char_start IS NULL OR p.char_end IS NULL
        """,
    ),
    (
        "passage_offsets_recoverable_by_reparse",
        "warning",
        "Passage has no span and no canonical text, but its source is still a file",
        "research-engine reindex text --include-slow, then reindex chunks",
        """
        SELECT p.id::text
        FROM core.passages p
        JOIN core.documents d ON d.id = p.document_id
        LEFT JOIN core.document_texts dt ON dt.document_id = p.document_id
        WHERE dt.document_id IS NULL
          AND (p.char_start IS NULL OR p.char_end IS NULL)
          AND NOT (d.source LIKE '%://%' OR (position(':' in d.source) > 0 AND d.source NOT LIKE '/%'))
        """,
    ),
    (
        "passage_offsets_need_a_pack_reingest",
        "warning",
        "Passage has no span and its source is a pack URI — no core command reaches it",
        "re-run that plugin's ingest for the affected resources",
        """
        SELECT p.id::text
        FROM core.passages p
        JOIN core.documents d ON d.id = p.document_id
        LEFT JOIN core.document_texts dt ON dt.document_id = p.document_id
        WHERE dt.document_id IS NULL
          AND (p.char_start IS NULL OR p.char_end IS NULL)
          AND (d.source LIKE '%://%' OR (position(':' in d.source) > 0 AND d.source NOT LIKE '/%'))
        """,
    ),
    (
        "document_has_canonical_text",
        "warning",
        "Document has passages but no stored text, and its source is still a file",
        "research-engine reindex text --include-slow",
        """
        SELECT DISTINCT p.document_id::text
        FROM core.passages p
        JOIN core.documents d ON d.id = p.document_id
        LEFT JOIN core.document_texts dt ON dt.document_id = p.document_id
        WHERE dt.document_id IS NULL AND NOT (d.source LIKE '%://%' OR (position(':' in d.source) > 0 AND d.source NOT LIKE '/%'))
        """,
    ),
    (
        "document_text_needs_a_pack_reingest",
        "warning",
        "Document has passages but no stored text, and its source is not a file",
        "re-run that plugin's ingest for the affected resources",
        """
        SELECT DISTINCT p.document_id::text
        FROM core.passages p
        JOIN core.documents d ON d.id = p.document_id
        LEFT JOIN core.document_texts dt ON dt.document_id = p.document_id
        WHERE dt.document_id IS NULL AND (d.source LIKE '%://%' OR (position(':' in d.source) > 0 AND d.source NOT LIKE '/%'))
        """,
    ),
    (
        "passage_is_not_empty",
        "warning",
        "Passage is empty or whitespace — an embedding and an index entry for nothing",
        "research-engine reindex chunks",
        "SELECT id::text FROM core.passages WHERE btrim(text) = ''",
    ),
    (
        "passage_is_not_oversized",
        "warning",
        f"Passage on a superseded chunker exceeds ~{OVERSIZED_TOKENS} tokens",
        "research-engine reindex chunks",
        None,  # filled in at runtime: needs the current chunker versions
    ),
    (
        "current_chunkers_are_not_emitting_oversized_passages",
        "critical",
        f"A chunker in use today emitted a passage over ~{OVERSIZED_TOKENS} tokens",
        "cap the chunker; re-chunk the affected documents",
        None,  # filled in at runtime
    ),
    (
        "passage_is_embedded",
        "warning",
        "Passage has no embedding, so it is invisible to semantic search",
        "research-engine embeddings backfill",
        """
        SELECT p.id::text
        FROM core.passages p
        LEFT JOIN core.passage_embeddings pe ON pe.passage_id = p.id
        WHERE pe.passage_id IS NULL
        """,
    ),
    (
        "passage_is_indexed_for_keywords",
        "warning",
        "Passage has no FTS row, so it is invisible to keyword search",
        "research-engine reindex chunks",
        """
        SELECT p.id::text
        FROM core.passages p
        LEFT JOIN core.passage_fts f ON f.passage_id = p.id
        WHERE f.passage_id IS NULL
        """,
    ),
    # A wrong page is a wrong citation, and nothing else here would notice: the
    # span is right, the words are right, and the quote verifies. The boundary
    # rows and the passages are sorted into one sequence and the last page
    # carried forward, because looking each passage up in the JSON separately
    # took longer than two minutes on a library of 453 paged books.
    (
        "passage_page_is_its_own",
        "critical",
        "Passage names a page it does not start on",
        "research-engine reindex pages",
        """
        WITH paged AS (
            SELECT id, metadata -> 'pages' AS pages
            FROM core.documents
            WHERE json_typeof(metadata -> 'pages') = 'array'
        ), marks AS (
            SELECT d.id AS doc, (b ->> 'char_start')::bigint AS pos, 0 AS kind,
                   b ->> 'page' AS page, NULL::uuid AS passage, NULL::text AS cited
            FROM paged d, json_array_elements(d.pages) b
            UNION ALL
            SELECT p.document_id, p.char_start, 1, NULL, p.id, p.locator ->> 'page'
            FROM core.passages p
            JOIN paged d ON d.id = p.document_id
            WHERE p.char_start IS NOT NULL
        ), runs AS (
            SELECT *, count(page) OVER (PARTITION BY doc ORDER BY pos, kind) AS run
            FROM marks
        ), placed AS (
            SELECT *, max(page) OVER (PARTITION BY doc, run) AS actual FROM runs
        )
        SELECT passage::text FROM placed
        WHERE kind = 1 AND actual IS NOT NULL AND cited IS DISTINCT FROM actual
        """,
    ),
    (
        "node_sits_inside_its_parent",
        "critical",
        "Structural node is not contained by its parent, breaking subtree queries",
        "re-ingest the document",
        """
        SELECT c.id::text
        FROM core.document_nodes c
        JOIN core.document_nodes p ON p.id = c.parent_id
        WHERE c.char_start < p.char_start OR c.char_end > p.char_end
        """,
    ),
    (
        "passage_node_is_in_the_same_document",
        "critical",
        "Passage points at a structural node belonging to a different document",
        "re-ingest the document",
        """
        SELECT p.id::text
        FROM core.passages p
        JOIN core.document_nodes n ON n.id = p.node_id
        WHERE n.document_id <> p.document_id
        """,
    ),
    # An extracted claim is only worth keeping if you can get back to the
    # sentence it came from. These two ask whether that is still true of what
    # is stored, which is the whole of the engine's first principle expressed
    # as a query.
    (
        "extraction_evidence_is_anchored",
        "critical",
        "Extracted record does not address real text in the passage it cites",
        "re-run that schema over the affected passages with force_refresh",
        """
        SELECT r.id::text
        FROM core.extraction_records r
        JOIN core.passages p ON p.id = r.passage_id
        WHERE r.evidence_start IS NULL
           OR r.evidence_end IS NULL
           OR r.evidence_start < 0
           OR r.evidence_end > length(p.text)
           OR r.evidence_end <= r.evidence_start
        """,
    ),
    # `core.words` addresses its document by character span, exactly as passages
    # and nodes do, and 305,517 of those offsets rest on one invariant: the span
    # quotes its own word. The loader proves it once, at write time, inside a
    # hand-run script — so a re-parse, a re-normalisation, or a text repair that
    # shifted a single document could invalidate every offset in it and nothing
    # would say so. This asks the same question of the stored rows, which is the
    # only version of it that keeps holding after the script has stopped running.
    (
        "word_span_quotes_its_word",
        "critical",
        "Indexed word's span does not quote that word in the document text",
        "repair the document's text, then redo the words step of the corpus setup "
        "(docs/corpus-setup.md in the source repository)",
        """
        SELECT w.id::text
        FROM core.words w
        JOIN core.document_texts dt ON dt.document_id = w.document_id
        WHERE substring(dt.text FROM w.char_start + 1 FOR w.char_end - w.char_start)
              IS DISTINCT FROM w.surface
        """,
    ),
    (
        "word_span_is_inside_its_document",
        "critical",
        "Indexed word's span runs past the end of the document text",
        "repair the document's text, then redo the words step of the corpus setup "
        "(docs/corpus-setup.md in the source repository)",
        """
        SELECT w.id::text
        FROM core.words w
        JOIN core.document_texts dt ON dt.document_id = w.document_id
        WHERE w.char_start < 0 OR w.char_end > length(dt.text)
        """,
    ),
    (
        "word_has_document_text_to_address",
        "warning",
        "Indexed word's document has no stored text, so its span addresses nothing",
        "research-engine reindex text --include-slow, then re-run backfill_words.py",
        """
        SELECT DISTINCT w.document_id::text
        FROM core.words w
        LEFT JOIN core.document_texts dt ON dt.document_id = w.document_id
        WHERE dt.document_id IS NULL
        """,
    ),
    (
        "extraction_records_are_materialized",
        "warning",
        "Extraction reported records but none are queryable",
        "re-run that schema over the affected passages with force_refresh",
        """
        SELECT e.id::text
        FROM core.extractions e
        LEFT JOIN core.extraction_records r ON r.extraction_id = e.id
        WHERE e.status = 'ok'
          AND json_array_length(e.records) > 0
          AND r.id IS NULL
        """,
    ),
]


def _oversized_sql() -> dict[str, str]:
    """Oversized-passage checks, split by whether the chunker is still in use.

    The distinction is the whole point. An oversized passage from a superseded
    chunker is debt, cleared by re-chunking. One from a chunker running today is
    a defect still being written into the corpus with every ingest, and it is
    critical for that reason — the remedy is to cap the chunker, not to tidy up
    after it.
    """
    from research_engine.services.ingestion.pipeline import current_chunker_versions

    current = current_chunker_versions()
    if current:
        pairs = ", ".join(
            f"('{chunker}', '{version}')" for chunker, version in sorted(current.items())
        )
        is_current = f"(p.chunker, p.chunker_version) IN ({pairs})"
    else:  # pragma: no cover - a registry with no chunkers at all
        is_current = "false"

    oversized = f"{TOKENS_SQL} > {OVERSIZED_TOKENS}"
    return {
        "passage_is_not_oversized": (
            f"SELECT p.id::text FROM core.passages p "
            f"WHERE {oversized} AND NOT {is_current}"
        ),
        "current_chunkers_are_not_emitting_oversized_passages": (
            f"SELECT p.chunker || ' ' || p.chunker_version || ': ' || "
            f"length(p.text) || ' chars' FROM core.passages p "
            f"WHERE {oversized} AND {is_current} "
            f"ORDER BY length(p.text) DESC"
        ),
    }


class CorpusChecker:
    """Runs the invariant checks. Reports; never writes."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def run(self, *, sample_size: int = 5) -> CorpusReport:
        report = CorpusReport()
        async with self._engine.connect() as conn:
            passage_total = (
                await conn.execute(sa.text("SELECT count(*) FROM core.passages"))
            ).scalar_one()

            runtime_sql = _oversized_sql()

            for name, severity, description, remedy, sql in _CHECKS:
                check = Check(
                    name=name,
                    severity=severity,
                    description=description,
                    remedy=remedy,
                    total=passage_total,
                )
                sql = sql if sql is not None else runtime_sql[name]
                try:
                    rows = (await conn.execute(sa.text(sql))).all()
                except Exception as exc:  # noqa: BLE001
                    # A check that cannot run is not a check that passed. Most
                    # often this is a table a migration has not created yet.
                    check.severity = "info"
                    check.skipped = True
                    check.description = f"{description} — could not run: {_reason(exc)}"
                    check.count = 0
                    report.checks.append(check)
                    logger.debug("corpus_check_skipped", check=name, reason=_reason(exc))
                    # Postgres aborts the whole transaction on a failed
                    # statement and refuses every one after it. Without this,
                    # a single missing table — an unapplied migration, say —
                    # takes down every check that follows and the report comes
                    # back mostly empty rather than mostly passing.
                    await conn.rollback()
                    continue

                check.count = len(rows)
                check.samples = [row[0] for row in rows[:sample_size]]
                report.checks.append(check)

            report.checks.extend(
                await self._span_integrity(conn, passage_total, sample_size)
            )
            report.checks.append(await self._version_drift(conn))
        return report

    async def _span_integrity(
        self, conn: Any, passage_total: int, sample_size: int
    ) -> list[Check]:
        """The two span invariants, with each document's text read once.

        Both were a join whose filter called `substring(dt.text ...)` per
        passage. The scans took 80ms; the filter took 64 seconds, because a
        TOASTed text is fetched again for every row that references it — 1.5
        million buffer hits to check 77,533 passages.

        That was merely slow while a document was one batch of a reference work.
        It stops being survivable once a document *is* the reference work: at
        twenty-five megabytes and twenty-three thousand passages, the same query
        detoasts half a terabyte. Grouping by document reads each text once and
        compares in memory, which is the same arithmetic without the re-reading.
        """
        # Every aggregate below orders by id, never by offset. The columns are
        # collected by separate subqueries, and on a shared `char_start` those
        # are free to order differently — which lines one passage's id up
        # against another's text and reports a mismatch that is not there.
        mismatched: list[str] = []
        overrun: list[str] = []
        stray_nodes: list[str] = []

        # `yield_per` on the statement, not the connection: setting it on the
        # connection leaves every later query on a server-side cursor, and the
        # drift check that follows this one then refuses to run at all.
        result = await conn.stream(
            sa.text(
                """
                SELECT dt.text,
                       (SELECT array_agg(p.id::text ORDER BY p.id)
                          FROM core.passages p WHERE p.document_id = dt.document_id
                           AND p.char_start IS NOT NULL AND p.char_end IS NOT NULL)
                           AS ids,
                       (SELECT array_agg(p.char_start ORDER BY p.id)
                          FROM core.passages p WHERE p.document_id = dt.document_id
                           AND p.char_start IS NOT NULL AND p.char_end IS NOT NULL)
                           AS starts,
                       (SELECT array_agg(p.char_end ORDER BY p.id)
                          FROM core.passages p WHERE p.document_id = dt.document_id
                           AND p.char_start IS NOT NULL AND p.char_end IS NOT NULL)
                           AS ends,
                       (SELECT array_agg(p.text ORDER BY p.id)
                          FROM core.passages p WHERE p.document_id = dt.document_id
                           AND p.char_start IS NOT NULL AND p.char_end IS NOT NULL)
                           AS texts,
                       (SELECT array_agg(n.id::text ORDER BY n.id)
                          FROM core.document_nodes n
                         WHERE n.document_id = dt.document_id) AS node_ids,
                       (SELECT array_agg(n.char_end ORDER BY n.id)
                          FROM core.document_nodes n
                         WHERE n.document_id = dt.document_id) AS node_ends
                FROM core.document_texts dt
                """
            ).execution_options(yield_per=200)
        )
        async for row in result:
            length = len(row.text)
            for pid, start, end, text in zip(
                row.ids or (), row.starts or (), row.ends or (), row.texts or (),
                strict=True,
            ):
                if start < 0 or end > length:
                    # Out of range first: slicing past the end is silently
                    # truncated in Python, so an overrun would otherwise be
                    # reported as a text mismatch and sent to the wrong remedy.
                    overrun.append(pid)
                elif row.text[start:end] != text:
                    mismatched.append(pid)
            for nid, node_end in zip(
                row.node_ids or (), row.node_ends or (), strict=True
            ):
                if node_end > length:
                    stray_nodes.append(nid)

        def built(
            name: str,
            description: str,
            offenders: list[str],
            remedy: str = "research-engine reindex chunks",
            total: int | None = passage_total,
        ) -> Check:
            return Check(
                name=name,
                severity="critical",
                description=description,
                remedy=remedy,
                total=total,
                count=len(offenders),
                samples=offenders[:sample_size],
            )

        return [
            built(
                "passage_text_matches_its_span",
                "Passage text differs from the canonical text at its own offsets",
                mismatched,
            ),
            built(
                "passage_span_within_the_text",
                "Passage span runs past the end of its document's canonical text",
                overrun,
            ),
            built(
                "node_span_within_the_text",
                "Structural node runs past the end of its document's canonical text",
                stray_nodes,
                remedy="re-ingest the document",
                total=None,
            ),
        ]

    async def _version_drift(self, conn: Any) -> Check:
        """Passages written by a chunker version no longer emitted.

        Not a defect on its own — old passages are valid until re-chunked — but
        it is what `reindex chunks` exists to resolve, and it is invisible
        without asking.
        """
        from research_engine.services.ingestion.pipeline import current_chunker_versions

        current = current_chunker_versions()
        check = Check(
            name="passages_on_current_chunker_versions",
            severity="info",
            description="Passages written by a superseded chunker version",
            remedy="research-engine reindex chunks",
        )
        rows = (
            await conn.execute(
                sa.text(
                    "SELECT chunker, chunker_version, count(*) "
                    "FROM core.passages GROUP BY chunker, chunker_version"
                )
            )
        ).all()
        stale = 0
        for chunker, version, count in rows:
            expected = current.get(chunker)
            if expected is not None and version != expected:
                stale += count
                check.samples.append(f"{chunker} {version} -> {expected}: {count} passages")
        check.count = stale
        return check
