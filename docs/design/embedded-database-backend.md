# An embedded database for MarginaliaAI

**Status:** research, December 2026. No code changes proposed yet.
**Question:** can MarginaliaAI run without a PostgreSQL server, so that someone
can `pip install` it on a Mac or Windows laptop and have it work, while the
existing Postgres corpus keeps running unchanged?

## Summary

- **Postgres is doing real work here that nothing embedded replaces wholesale**:
  an HNSW index over just over a million 1024-dim vectors (8 GB on disk), per-language
  stemmed full-text search fused with it, trigram similarity, `ltree` subtrees,
  and a `FOR UPDATE SKIP LOCKED` job queue inside the academic-journal plugin.
  Replacing Postgres outright would cost all of that and force a migration of
  the existing corpus. Not recommended.
- **The install problem is Docker, not Postgres.** Two pip-installable wheels, both exercised in §8,
  now ship Postgres 18 with pgvector for macOS (Intel and Apple Silicon),
  Windows and Linux, started as a child process by the app and stopped when
  the last app process exits: `embedded-postgres` (full contrib, so `pg_trgm`
  and `ltree` come along; alpha, one maintainer) and `pg0-embedded` (MIT,
  company-backed, 21 releases in a year; contrib verified in the spike).
  Khoj, a comparable local-RAG project, shipped the same move in its 1.38.0
  release.
- **Recommendation: add an "embedded" database mode that starts a bundled
  Postgres on demand when `RE_DB_URL` is unset, and make it the default for new
  installs.** No SQL changes, no plugin changes, the existing server corpus is
  untouched, and `pg_dump` moves a corpus between the two. Idle cost drops from
  a 2–3 GB Docker Desktop VM to a Postgres process in the tens of megabytes
  plus whatever `shared_buffers` is set to. See §7 for the phased plan.
- **A SQLite backend is feasible but expensive**: a second dialect across
  5,869 lines of repository code, about 105 raw-SQL sites, 22 migrations and a
  second test matrix; brute-force vector search (the maintainer's own benchmark is about 0.6 s a
  query at one million 1024-dim rows, which is this corpus's size, with
  approximate indexes still alpha in `sqlite-vec`); no per-language stemming without pre-stemming in Python; and
  the Logos and academic-journal plugins would need rewrites. Keep it as the
  documented fallback for a hard "no child process" requirement, not as the
  first move.
- **Other engines were checked and rejected** for the relational core: DuckDB,
  LanceDB, libSQL/Turso, Chroma, Qdrant local, Kuzu/LadybugDB, SurrealDB.
  LanceDB is the one worth remembering, as a vector-plus-FTS sidecar if SQLite
  is ever pursued.

Research method: the codebase facts in §2–§3 are from reading `origin/main`.
The external facts in §4 were gathered on 2026-12-16 by three research
sub-agents that fetched PyPI metadata, project READMEs, release notes and issue
trackers; figures quoted are theirs and the sources are listed in §9. Anything
they could not confirm is marked unverified.

## 1. The problem

MarginaliaAI 0.6.3 requires PostgreSQL 15+ with three extensions (`vector`,
`pg_trgm`, `ltree`). The documented developer path is `make db`, which starts
`pgvector/pgvector:pg15` through Docker Compose on port 5435 with a 4 GB
`shm_size`. The installed-package path assumes an existing Postgres server.
[docs/pypi-readiness.md](../pypi-readiness.md) explicitly chose the
conservative position that "the Python package should not attempt to install
or own PostgreSQL". This document revisits that choice.

Costs of the current arrangement for a non-developer:

- Docker Desktop must be installed, running, and signed in before anything
  else works. On macOS and Windows it is a Linux VM with its own fixed memory
  reservation, on top of the Postgres process inside it.
- The database runs all the time, even when no MCP client is connected. On
  this Linux box the dev container sits at roughly 200 MiB resident while
  idle; on a laptop under Docker Desktop the VM reservation dominates.
- `make db`, `make migrate`, `.env`, `RE_DB_URL`, extensions, and port numbers
  are all concepts a researcher who wants "a searchable library for my agent"
  should never meet.

The existing corpus is not negotiable: it is 20 GB with just over a million
embedded passages, built once at real GPU cost, and lives in Postgres. Whatever is added must leave that corpus and its
backend alone.

## 2. What Postgres does for MarginaliaAI today

This is from reading the 0.6.3 source on `origin/main`, not from documentation.

### 2.1 The corpus as measured

Live figures from the development database on 2026-12-16 (PostgreSQL 15.17,
`vector` 0.8.2, `pg_trgm` 1.6, `ltree` 1.2):

| Measure | Value |
|---|---|
| Database size | 20 GB |
| Documents | 4,583 |
| Passages, embeddings, FTS rows | 1,038,233 each |
| `passage_embeddings` | 14 GB including its 8 GB HNSW index |
| `passages` / `passage_fts` / `document_texts` | 2.0 GB / 1.6 GB / 1.0 GB |
| Document nodes (`ltree` paths) | 697,063 |
| Words (Hebrew lexical rows) | 305,517 |
| Entities / edges / claims / works | 144 / 72 / 20 / 3 |
| FTS language configs in use | `english` 1,021,858 rows, `simple` 16,375 |
| Plugin tables | 17, all in the `public` schema (`logos_*`, `acad_*`) |

Two consequences run through the rest of this document. First, the corpus is
four times larger than the "quarter of a million passages" a comment in
`PGPassageRepo.relabel_version` still assumes, which moves brute-force vector
search from tolerable to unacceptable. Second, the HNSW index alone is 8 GB:
any machine that hosts *this* corpus needs that much page cache to keep vector
queries fast, whatever the backend. A new user's corpus starts empty, so the
sizing concern is about moving this corpus, not about a first install.

### 2.2 Schema shape

- 39 tables declared in
  [schema.py](../../packages/core/src/research_engine/adapters/storage/postgres/schema.py),
  spread over five Postgres schemas: `core` (26 tables), `evidence`
  (`source_spans`), `argument` (`claims`, `claim_edges`, `anchors`),
  `bibliography` (`editions`), and `authored` (eight work/citation tables).
  Foreign keys cross schemas freely (`argument.anchors` → `evidence.source_spans`
  → `core.passages`).
- Column types are mostly portable SQLAlchemy types (`Uuid`, `Text`,
  `DateTime(timezone=True)`, `LargeBinary`, `JSON`, `Integer`,
  `server_default=now()`). Three are not: `Vector(1024)` from pgvector, an
  `ltree` user-defined type, and a `tsvector` column declared as `Text` and
  managed through raw SQL.
- 22 Alembic revisions under
  `adapters/storage/postgres/migrations/versions`. Several use raw
  `op.execute` for `CREATE SCHEMA`, `CREATE EXTENSION`, the HNSW index, the
  `ltree` retype, and JSONB data repairs. `build_engine` refuses to start if
  the database is not at the packaged head.

### 2.3 Postgres-only features, by weight

| Feature | Where it lives | How deep it goes |
|---|---|---|
| **pgvector**: `vector(1024)` column, HNSW index (`m=16, ef_construction=64`), `<=>` cosine, `SET LOCAL hnsw.ef_search` per query, pre-filter with `= ANY(:candidate_ids)` plus a `NOT IN (superseded)` subquery | `passage_embeddings`; `PGPassageRepo.vector_search/store_embeddings/get_embedding`; migrations 006 and 017; `settings.hnsw_ef_search` | The retrieval path. 1,038,233 embeddings in a 14 GB table including the 8 GB HNSW index (§2.1). |
| **Full-text search**: `tsvector` column with a per-row `regconfig`, `plainto_tsquery`, `ts_rank_cd`, `@@`, GIN index; one `UNION ALL` branch per language config so the index applies; `to_tsvector(CAST(:lang AS regconfig), :text)` at index time | `passage_fts`; `PGPassageRepo.keyword_search/index_fts/_distinct_lang_configs`; `services/search/langconfig.py` maps ISO codes to Postgres regconfigs (`english`, `german`, …, `simple`) | The other half of hybrid search. Languages are stemmed independently, though only `english` and `simple` are in use today; the fusion in `services/search/fusion.py` (RRF, k=60, and a weighted variant) is plain Python. |
| **pg_trgm** `similarity(name, query) > 0.1` | `PGEntityRepo.search_by_name` | One query, used by entity lookup and `find_mentions`. |
| **ltree** with GiST and `<@` containment | `document_nodes.path`; `PGDocumentNodeRepo.subtree`; `domain/nodes.py` defines the label scheme (alphanumerics and underscores only, so no UUIDs); migration 007 | Outline navigation ("everything under chapter 4" as one index scan). |
| **JSONB** casts and `@>` containment | `schema.py`, `documents.py`, `extractions.py`, `passages.py`, `services/search/filter_extensions.py`; migrations 010, 012, 013, 021 | Metadata filters. Most columns are declared `sa.JSON` and cast to JSONB at query time. |
| **`INSERT … ON CONFLICT`** through `sqlalchemy.dialects.postgresql.insert` | `spans`, `document_texts`, `extractions`, `edges`, `plugins`, `editions`, `claims` repositories; raw SQL in `index_fts`; migrations 012 and 020 | Eight repositories. SQLite has an equivalent dialect module; the import path is what is Postgres-specific. |
| **`pg_advisory_xact_lock(hashtextextended(...))`** | `services/ingestion/replace.py` | One lock serialising document replacement. |
| **`array_agg(... ORDER BY)`** | `services/diagnostics/corpus_check.py` (six uses), migration 018 | Diagnostics only. |
| **`split_part`, `::int` casts, `count(DISTINCT …)`** in raw SQL | `services/words/lookup.py` (18 schema-qualified references) | Hebrew/Greek word lookups over `core.words`, `core.verse_map`, `core.edition_books`. |
| **Schema-qualified raw SQL** (`core.passages`, `core.documents`, …) | about 105 occurrences across 13 non-migration files, concentrated in `corpus_check.py` (46), `words/lookup.py` (18), `passages.py` (9), `structure.py`, `diagnostics/repo.py`, `nodes.py`, `offsets.py`, `cli/extraction.py` | Pervasive but mechanical. SQLite has no schemas; see §4. |
| **`pg_dump` / `pg_restore`** | `cli/backup.py` | The whole backup story. |
| **Test provisioning**: admin connection, `CREATE DATABASE`, Alembic to head; `testcontainers[postgres]` in dev extras | `testing/database.py`, `tests/integration/conftest.py`; 29 integration test modules skip when no Postgres is reachable | The integration suite assumes Postgres. |

### 2.4 How well the storage layer is already abstracted

The architecture is a ports-and-adapters design and that is real, not
nominal: [ports/repositories.py](../../packages/core/src/research_engine/ports/repositories.py)
declares 21 `Protocol` classes (`DocumentRepo`, `PassageRepo`,
`ClaimRepo`, `WorkRepo`, …) and
[composition.py](../../packages/core/src/research_engine/composition.py) wires
24 `PG*Repo` instances against one `AsyncEngine`. The Postgres adapter is 20
modules and 5,869 lines under `adapters/storage/postgres/repositories`.

The abstraction leaks in two ways that a second backend would have to close:

1. **Services that import the Postgres adapter directly.** These bypass the
   ports and use `transaction()` from `adapters/storage/postgres/engine` plus
   the `schema.py` tables: `services/search/filter_extensions.py`,
   `services/works/cite.py`, `services/ingestion/{embedding_backfill,reindex,
   text_backfill,replace,orchestrator}.py`, `cli/plugin.py`, `cli/database.py`,
   `adapters/edge_client.py`. Most are using portable SQLAlchemy Core; the
   import path is the problem, not the SQL.
2. **Services that hold raw SQL strings.** `words/lookup.py`,
   `diagnostics/corpus_check.py`, `diagnostics/repo.py`,
   `ingestion/structure.py`, `ingestion/offsets.py`, `cli/extraction.py`,
   `mcp/tools/corpus_stats.py`, `mcp/dispatch.py`. These carry `core.` prefixes
   and some Postgres functions, and have no port to hide behind.

The `FilterExtension` protocol in `domain/filter_extension.py` is a third,
subtler leak: a plugin returns a SQLAlchemy `SelectBase` that core wraps in
`passages.c.id.in_(...)`. Nothing stops a plugin from building that select out
of `sa.text("core.passages p")` and raw `->` operators, and both plugins that
ship filter extensions do exactly that.

## 3. Plugins

Seven plugin repositories exist locally. They split cleanly.

| Plugin | How it reaches the database | Postgres-specific SQL | Works against a second backend? |
|---|---|---|---|
| **logos** | Own `asyncpg` pool, DSN from `PluginContext.database_url`; own numbered `.sql` migrations with a `pg_advisory_lock` | `ON CONFLICT … RETURNING`, `NOW()`, `ANY($n::text[])`, `$n::jsonb`, `ILIKE`; filter extension built on `sa.text("core.passages p")` and jsonb `->` | No. Needs its own second backend or a core-provided abstraction. Its filter extension would also need a dialect-neutral rewrite. |
| **academic-journal** | Own `asyncpg` pool from `RE_DB_URL`; own migrations | Everything Logos uses, plus a job queue on `FOR UPDATE SKIP LOCKED`, `make_interval`, `INTERVAL '24 hours'`, `::numeric`; filter extension with `literal_column` against `core.passages` | No, and the job queue is the hard part: `SKIP LOCKED` has no SQLite equivalent, so the worker model itself would change. |
| **yourcloudlibrary** | `CorpusClient` only | none | Yes, unchanged. |
| **kindle** | `CorpusClient` only | none | Yes, unchanged. |
| **acsm** | `CorpusClient` only | none | Yes, unchanged. |
| **history** (in-workspace) | `CorpusClient` only (`get_passage_context`, `get_document_outline`) | none | Yes, unchanged. |
| **books** | `CorpusClient` only | none | Yes, unchanged. |

The dividing line is `PluginContext.database_url`. The SDK hands plugins a raw
connection URL and two of them took it. Everything that stayed behind
`CorpusClient` is already backend-neutral, because `CorpusClient` is implemented
by core's `CorpusServiceAdapter` over the ports. Any dual-backend design should
stop handing out the URL as the only option: either give plugins a
dialect-neutral handle, or at minimum tell them which backend is live so they
can refuse cleanly instead of failing on the first `::jsonb`.

## 4. Candidate backends

### 4.1 Option A: embedded Postgres, started by the app

A wheel bundles the Postgres binaries plus pgvector. The app runs `initdb` once
into a private data directory (for example `~/.research-engine/pgdata`), runs
`pg_ctl start` when it needs the database, and connects over a Unix socket on
macOS and Linux or localhost TCP with a random port on Windows. Processes share
one server through a PID refcount file; the last to exit stops it. This is the
`pgserver` design, inherited by both live forks.

| Wheel | Postgres | pgvector | `pg_trgm`, `ltree` | Platforms | State, Dec 2026 | License |
|---|---|---|---|---|---|---|
| `embedded-postgres` 18.6.3 | 18.6 | 0.8.6 | yes (verified §8.1; no `uuid-ossp`) | macOS arm64 and x86_64 (11+), Linux x86_64 and aarch64, Windows x64; 11–18 MB | first release Sept 2026, commits Dec 2026, self-described alpha, one maintainer | Apache-2.0 |
| `pg0-embedded` 0.18.1 | 18.7 | 0.8.7 | yes (verified §8.1) | macOS arm64 (14+) and x86_64 (15+), Linux x86_64 and aarch64, Windows x64; 33–52 MB | 21 releases in 12 months, backed by vectorize.io | MIT |
| `pgserver` 0.1.4 | 16.2 | shipped; one open issue reports `CREATE EXTENSION vector` failing | no | macOS, Linux x86_64, Windows; Python ≤3.12 | last commit June 2024, issues unanswered | Apache-2.0 |
| `pgembed`, `pgbox`, `pgserver-search`, `postgresql-wheel` | various | partial | partial or none | partial | dead, single-release, or missing a required extension | various |
| PGlite 0.6 with `py-pglite` | 19, WASM | yes | yes | anywhere Node.js 20+ is installed | single connection, test-oriented | Apache-2.0 |
| conda-forge `postgresql` + `pgvector` | 19 | 0.8.6 | yes | all, with Postgres pinned below 17 on Windows | current | PostgreSQL |

**What you keep:** everything in §2, unchanged. **What changes:** nothing in
the SQL, the repositories, the migrations, the plugins, or the tests. The new
code is a provider that owns the server lifecycle and produces the connection
URL that everything else already consumes.

**Costs and risks:**

1. **Bus factor.** `embedded-postgres` is three months old with one maintainer
   and one GitHub star. It is Apache-2.0 with a cibuildwheel pipeline, so
   vendoring or forking the build is realistic insurance. `pg0-embedded` is the
   better-maintained hedge, but its Python SDK has no refcounting (a second
   `start()` raises, and leaving a `with` block stops the server) and it
   extracts binaries into a machine-wide `~/.pg0`. Its build does include
   `pg_trgm` and `ltree` (§8.1).
2. **Unsigned binaries.** How macOS Gatekeeper and Windows Defender treat
   Postgres binaries extracted from a wheel is unverified. This is the one risk
   that could sink the option and must be tested on fresh machines first.
3. **Windows specifics.** Trust authentication over localhost TCP, so any
   local user can connect; Postgres refuses to run as Administrator; data and
   binaries must stay out of temp directories (CPython 3.12.4+ creates
   ACL-restricted temp dirs that hide them).
4. **Memory sizing tension.** This corpus's HNSW index is 8 GB on disk and its
   embeddings table 14 GB. Postgres defaults `shared_buffers` to 128 MB (pg0
   sets 256 MB), so vector latency depends on the OS page cache; a 16 GB laptop
   is marginal for this corpus, while a fresh corpus is unaffected.
   Migration 006 sets `maintenance_work_mem = '2GB'` for the index build, which
   a laptop may not have; it should become adaptive.
5. **Crash leaves the server running.** The refcount file never prunes dead
   PIDs, so after a crash the postmaster stays up until reboot. Correctness is
   unaffected (the next start reuses it); a `pid_exists` prune on acquire fixes
   the leak.
6. **It is still a process.** If a future target cannot spawn one (a sandbox,
   a phone, a browser), this option does not apply. That is the only case in
   which §4.2 becomes the first choice.
7. `embedded-postgres` builds without ICU, so collations are libc-only. The
   tsvector regconfigs are Snowball-based and unaffected.

**Operating profile:** first run pays `initdb` (seconds); later starts are
about a second. Idle cost is the postmaster and its helpers in the tens of
megabytes plus `shared_buffers`, against a Docker Desktop VM measured at 2.9 GB
idle on an M4 in November 2026 and 1.5–3 GB for WSL2 on Windows. On this Linux
box the dev container sits at roughly 200 MiB with no Docker Desktop overhead,
which is the best case for the current setup.

### 4.2 Option B: SQLite with `sqlite-vec` and FTS5 as a second backend

Every Postgres feature in §2 has a SQLite answer. None is free.

| Postgres feature | SQLite answer | Caveat |
|---|---|---|
| HNSW cosine over `vector(1024)` | `sqlite-vec` 0.1.9 `vec0` virtual table; partition keys on `(model, model_version)` give a true pre-filter; `rowid IN (...)` for candidate lists | Brute force only in the stable release. The maintainer's benchmark is 590 ms a query at 1M rows × 1024 dims on an M4, which is this corpus's size; a pgvector HNSW probe is typically a few milliseconds. Approximate indexes (`rescore`, DiskANN) exist only in 0.1.10 alphas; the tracking issue has been open since 2024. `vec0` needs integer rowids, so UUID passages need a surrogate key. |
| `tsvector` with per-row regconfig, `ts_rank_cd`, GIN | FTS5 external-content table with `bm25()` and `unicode61`; per-language stemming by pre-stemming in Python with PyStemmer (english, german, french, spanish, greek; no Latin stemmer exists, which matches Postgres `simple`) | Stock FTS5 has no language stemmers (porter is English-only). Ranking is BM25, not cover density, so fused scores shift and `research-engine eval` must be re-run. This corpus uses only `english` and `simple`, and FTS5's built-in `porter` tokenizer covers English, so pre-stemming matters only for the other configs `langconfig.py` can produce. |
| `similarity() > 0.1` | FTS5 `trigram` tokenizer table for candidates, `rapidfuzz` scoring in Python | Tens of milliseconds at 10k–100k names. |
| `ltree` `<@` with GiST | Materialized-path TEXT column with a range scan (`path >= 'a.b.' AND path < 'a.b/'`), recursive CTEs for depth | Straightforward. |
| JSONB casts and `@>` | JSON1 `->>`, `json_each` with `EXISTS`, expression indexes | No containment operator or multi-key index. |
| `ON CONFLICT`, `RETURNING` | Native since 3.24 and 3.35; `sqlalchemy.dialects.sqlite.insert` | Not on FTS5 or `vec0` virtual tables. |
| `pg_advisory_xact_lock` | `BEGIN IMMEDIATE` plus `busy_timeout` | Changes `replace.py` semantics. |
| `array_agg(x ORDER BY y)` | `json_group_array(x ORDER BY y)` since SQLite 3.44 | Ubuntu 22.04 and Debian 12 ship older SQLite. |
| `timestamptz` | A `TypeDecorator` that normalises to UTC | SQLAlchemy's SQLite `DATETIME` silently drops tzinfo. |
| Five schemas | One file, table-name prefixes through `schema_translate_map` plus a regex rewrite of `sa.text()` SQL; avoid `ATTACH` (a WAL transaction across attached files is atomic per file only) | Touches about 105 raw-SQL sites. |
| `asyncpg` | `sqlite+aiosqlite://` in WAL mode with `foreign_keys=ON`; `BEGIN IMMEDIATE` for writes | One writer at a time; a long read transaction in `serve` stalls checkpoints. |
| Alembic | `render_as_batch=True` with dialect branches, or `metadata.create_all()` plus `alembic stamp head` for fresh SQLite installs | Every future migration is written and tested twice. |
| Python runtime | python.org macOS builds cannot load SQLite extensions at all; ship a uv-managed CPython 3.12+ (SQLite 3.55, extension loading on) and gate on SQLite ≥ 3.45 at startup | Also what a layperson install would use anyway. |

**Effort:** a second implementation of the 20 repository modules, a port of
the raw-SQL services in §2.4, a second migration lineage, a second CI matrix,
and the plugin work in §5. Several weeks, then a permanent dual-dialect tax.

### 4.3 Option C: SQLite for tables, LanceDB for vectors and text

LanceDB 0.42.1 covers exactly the search-quality gaps of §4.2: IVF and HNSW
indexes with SQL pre-filters including `IN` lists, native full-text search with
stemming for all five languages, hybrid search with RRF, an NGRAM scalar index
for trigram matching, `merge_insert` upserts, and optimistic multi-process
commits. This is the split Continue.dev and AnythingLLM ship. But LanceDB has
no foreign keys, no uniqueness constraints and no cross-table transactions, so
it cannot hold the relational core; all of §4.2's relational work remains, plus
app-owned consistency between two stores. It has shipped no macOS x86_64 wheel
since mid-2025. Worth it only if §4.2 is pursued and brute-force vector latency
proves unacceptable.

### 4.4 Engines checked and rejected

- **DuckDB 2.0.1**: HNSW persistence is still gated behind an experimental flag
  the docs say not to use in production, the index must fit in RAM and is
  rewritten at every checkpoint; one read-write process at a time; SQLAlchemy
  dialects are sync-only. An OLAP engine, not an upsert-heavy store.
- **libSQL / Turso**: DiskANN exists but only as a post-filter `vector_top_k`
  join; the SQLAlchemy dialect is experimental and Linux/macOS only; the Rust
  rewrite is beta with no Windows wheel and Unix-only multi-process access.
- **Chroma, Qdrant local mode**: vector-only, single process on a shared path;
  Qdrant's local mode warns above 20k points.
- **Kuzu / LadybugDB**: Cypher, single writer process. **SurrealDB embedded**:
  BSL licence, not SQL, embedded mode lacks client-side transactions.

### 4.5 Option E: replace Postgres entirely

Rejected. It gives up the HNSW index, the stemmed full-text configs, trigram
similarity, the `SKIP LOCKED` queue, and `pg_dump`; it forces a migration of
the existing corpus; and it takes two plugins offline until rewritten. Nothing
in §4.2–4.4 is better than Postgres at anything the project does; the only
thing Postgres is worse at is being installed, which §4.1 solves.

## 5. Plugin impact by option

| Plugin | A: embedded Postgres | B or C: SQLite |
|---|---|---|
| **logos** | unchanged | Port its `.sql` migrations and replace the `pg_advisory_lock` with `BEGIN IMMEDIATE`; rewrite `ANY($n::text[])`, `$n::jsonb`, `NOW()`, `ILIKE`; rewrite its filter extension, which selects from `core.passages p` with jsonb `->` in raw SQL. |
| **academic-journal** | unchanged | All of the above, plus a new job-claim pattern because `FOR UPDATE SKIP LOCKED` has no SQLite form (`BEGIN IMMEDIATE` then `UPDATE … WHERE id IN (SELECT … LIMIT n) RETURNING`), and `make_interval` / `INTERVAL` become `datetime()` arithmetic. Its filter extension also addresses `core.passages` directly. |
| **yourcloudlibrary, kindle, acsm, history, books** | unchanged | unchanged; they only use `CorpusClient`. |

Two SDK changes are worth making under either option:

1. `PluginContext` gains a `database_dialect` field and `plugin.yaml` gains an
   optional `requires.database` (for example `postgresql`), so
   `research-engine plugin enable` refuses with a clear message when the live
   backend does not match. Under A this is a no-op today; it prevents silent
   breakage the day a second backend exists.
2. Under A on macOS and Linux the embedded server is reached over a Unix
   socket, so the URL looks like `postgresql://user@/dbname?host=/path/to/dir`.
   Both plugins normalise the URL only by stripping the `+asyncpg` driver
   prefix, which should pass this through to asyncpg correctly, but it must be
   tested in the spike.

## 6. Moving a corpus between backends

**Under A** the engine is the same, so `research-engine backup` (`pg_dump -Fc`)
and `restore` move a corpus from the Docker PG15 server into an embedded PG18
cluster; `pg_restore` is forward-compatible across major versions and pgvector
columns dump as text. The existing corpus can therefore stay where it is, or
move once and Docker can go. `cli/backup.py` must locate `pg_dump` and
`pg_restore` inside the embedded install when running in embedded mode; whether
the wheel ships them is a spike question. A dump of this database includes the
plugin tables in `public` by default and will run to several gigabytes,
dominated by the embeddings; the target machine needs about 20 GB free.

**Under B or C** a backend-neutral export is required: one JSONL or Parquet
file per table with embeddings as raw float32, plus an importer. The vectors
must travel with the export. Re-embedding this corpus's million passages with
bge-m3 is hours on a GPU and days to weeks on a laptop CPU.

## 7. Recommendation and plan

Adopt **Option A** behind a small provider seam, so the choice of wheel, or a
return to an external server, is configuration rather than code. Keep today's
`RE_DB_URL` path exactly as it is for the existing corpus and for anyone who
already runs Postgres.

**Phase 0, spike (one to two days, in this worktree).**
`uv add embedded-postgres`, and `pg0-embedded` in a second environment. Start
each into a scratch data directory and check:

- `SELECT name FROM pg_available_extensions WHERE name IN ('vector','pg_trgm','ltree')`;
- `research-engine db upgrade`, a small ingest, `find_passages`, and
  `research-engine plugin migrate logos` against the embedded cluster;
- cold start time, idle memory (PSS, not RSS), and the migration 006 HNSW build
  with a laptop-sized `maintenance_work_mem`;
- whether `pg_dump` and `pg_restore` are in the wheel;
- on this box, restore a `research-engine backup` of the real corpus into the
  embedded cluster and time `find_passages` cold and warm, to see what the 8 GB
  index costs without Docker's `shm_size` tuning;
- the same on a Mac (Gatekeeper) and on Windows (Defender, a non-admin
  account, trust authentication).

Pick the wheel on the results. If both pass, prefer `embedded-postgres` for the
verified contrib set and the refcounted lifecycle, and keep `pg0-embedded` as
the documented alternative.

**Phase 1, provider seam (small).**

- `adapters/storage/postgres/server.py`: a `DatabaseServer` protocol with
  `ExternalServer(url)` and `EmbeddedServer(pgdata)`. `load_settings()` picks
  external when `RE_DB_URL` is set and embedded otherwise, with the data
  directory under `platformdirs.user_data_dir("research-engine")`. The
  "refusing the built-in development URL" guard in `settings.py` applies only
  to the external path.
- `composition.build_app` and every CLI entry acquire the server before
  `build_engine` and release it on exit. The first embedded start runs the
  packaged migrations automatically, which is safe because the cluster belongs
  to this install alone.
- A startup guard that queries `pg_available_extensions` and fails with a
  one-line fix message.
- Prune dead PIDs from the refcount file on acquire.
- `cli/backup.py` resolves its binaries from the embedded install.

**Phase 2, make it the default install story.**

- README Quick Start becomes `uv tool install marginalia-ai` then
  `research-engine serve`. `make db` stays for developers who want a server.
  Update `docs/pypi-readiness.md`, which currently says the package should not
  own Postgres, to record this reversal and why.
- `testing/database.py`: when no server is reachable, start an embedded one.
  `make test-integration` and CI then no longer need Docker either.
- The two SDK changes from §5.

**Phase 3, optional idle stop.** `serve` stops the embedded server after a
configurable idle period and restarts it on the next tool call, mirroring the
GPU host's idle-exit. The first query after a restart is cold.

**Effort:** Phases 0–2 are roughly a week including cross-platform testing.
Option B is several weeks plus the ongoing dual-dialect tax; Option C adds
cross-store consistency on top of B.

### 7.5 Status, 2026-12-16

Phase 0 is done (§8). Phases 1 and 2 are implemented on this branch:

- `adapters/storage/postgres/server.py`: `resolve_database(settings)` returns
  a `DatabaseHandle` for the server named by `RE_DB_URL`, or starts the
  embedded one under `RE_DB_DIR` (default `~/.research-engine/postgres`),
  creates the `research_engine` database on first use, applies
  `maintenance_work_mem = 256MB` and `work_mem = 16MB` to a new cluster, and
  prunes dead PIDs from the wheel's handle list before attaching, which closes
  the crash leak of §8.5. Embedded clusters are migrated to the packaged head
  on every open; servers named by URL are never migrated implicitly.
- `Settings.db_url` is `None` by default; `db_dir` is new. The deployment guard
  refuses a profile without `RE_DB_URL` as it refused the development default.
- `build_container`, the plugin commands, `db upgrade`/`db current`, the
  Alembic environment and `backup` all go through the handle. `backup` uses the
  bundled `pg_dump`/`pg_restore` for the embedded server and for yours when
  none is on `PATH`; `restore` passes `--no-owner --no-privileges` and drops
  `uuid-ossp` entries from the restore list.
- `status` and `config show` name the mode and the data directory.
- Unit tests for the mode decision, URL conversion, handle pruning and the
  backup tooling; an integration test that starts a scratch cluster, checks
  encoding, extensions, tuning and schema head, and reuses the running server.

Not done: Phase 3 (idle stop), the macOS and Windows checks (§9), and a test
pack that starts an embedded cluster so integration suites can run without
Docker.

## 8. Phase 0 spike results (2026-12-16, Linux x86_64)

Run in this worktree on the development box (Python 3.13.11, 62 GB RAM). The
macOS and Windows checks in §7 were not run here and remain open.

### 8.1 Install and contents

| | `embedded-postgres` 18.6.3 | `pg0-embedded` 0.18.1 |
|---|---|---|
| Install | `uv pip install embedded-postgres`: three packages (plus `fasteners`, `platformdirs`) | one wheel carrying a single Rust `pg0` binary |
| What lands on disk | 37 binaries including `initdb`, `pg_ctl`, `postgres`, `psql`, `pg_dump`, `pg_dumpall`, `pg_restore`; 99 libraries including `vector.so`, `pg_trgm.so`, `ltree.so`; 241 extension files | first start extracts Postgres 18.7 with the full client tool set (`pg_dump`, `pg_restore`, `psql`, `pg_upgrade`, …) into `~/.pg0/installation`; 132 MB including the test instance |
| Extensions available | `vector` 0.8.6, `pg_trgm` 1.6, `ltree` 1.3, `btree_gist` 1.8; 43 in total. **No `uuid-ossp`** | `vector` 0.8.7, `pg_trgm` 1.6, `ltree` 1.3, `uuid-ossp` 1.1, `btree_gist` 1.8 (contrib confirmed, which the desk research could not) |
| `CREATE EXTENSION vector, pg_trgm, ltree` | all succeed | all succeed |

`uuid-ossp` matters only because `tools/dev-postgres/init.sql` creates it; no
code or plugin calls a `uuid_generate_*` function (the schema uses `uuid7` from
Python). A dump of the dev database carries the `CREATE EXTENSION "uuid-ossp"`
statement. `pg_restore` cannot run it on `embedded-postgres`, continues, and
then exits 1 for the two ignored errors (§8.6), which `backup restore` would
report as a failed restore. `backup restore` now drops the archive's
`uuid-ossp` entries from its restore list, and `init.sql` no longer creates the
extension.

### 8.2 Start, attach, and idle cost

| | `embedded-postgres` | `pg0-embedded` |
|---|---|---|
| Cold start (first run: `initdb` + start) | 0.46 s | 0.74 s (including binary extraction) |
| Second process attaching to the running server | 0.00 s, same postmaster PID | `Pg0.start()` raises `Pg0AlreadyRunningError`; `info()` returns the URI in 0.03 s |
| Connection | Unix socket in the data directory: `postgresql://postgres:@/postgres?host=<pgdata>`; `listen_addresses` empty | TCP `127.0.0.1:<auto port>`, user `postgres`, password `postgres` |
| Data directory after `initdb` | 41 MB, data checksums on | under `~/.pg0/instances/<name>/data` by default; `--data-dir` and `-c key=value` are accepted |
| Server defaults | `shared_buffers` 128 MB, `maintenance_work_mem` 64 MB, `work_mem` 4 MB, `max_connections` 100 | `shared_buffers` 256 MB, `maintenance_work_mem` 512 MB, `work_mem` 64 MB, `max_connections` 100 |
| Idle memory, PSS summed over postmaster and helpers | 28.5 MB (postmaster 12 MB; io workers, checkpointer, bgwriter, walwriter, autovacuum and logical-replication launchers make up the rest) | 37 MB |

For comparison the Docker dev container on this box sits at about 200 MiB RSS
idle, with no Docker Desktop VM on Linux.

### 8.3 The project's own migrations and both database-owning plugins

- `RE_DB_URL` set in the environment overrides the worktree `.env`;
  `research-engine config show` reports the source as `environment`.
- `research-engine db upgrade` applied all packaged revisions (001 through 020
  on `origin/main`) in **1.55 s** on `embedded-postgres` and **1.60 s** on
  `pg0`. All five schemas, 36 tables, and the `passage_embeddings_hnsw`,
  `passage_fts_ts_idx` and `document_nodes_path_gist` indexes exist afterwards.
- `python -m logos.db.migrate upgrade --dsn …` (revision 1) and
  `acad.db.migrate.upgrade(database_url=…)` (revisions 1 and 2) succeeded on
  both servers, creating 8 and 9 tables. Both plugins accepted the Unix-socket
  DSN after their usual `postgresql+asyncpg://` prefix strip, which answers the
  question raised in §5.

### 8.4 Integration suite against `embedded-postgres`

`pytest tests/integration -m "not slow"` with `RE_DB_URL` pointing at the
embedded cluster: **185 passed, 29 failed, 5 deselected in 12.6 s.** Every
failure is in `test_find_lemma.py` or `test_versification.py`, whose docstrings
say they run "against the corpus it was built for" and assert, for example,
that a Hebrew lemma occurs 422 times in 31 books. They fail on any empty
database and say nothing about the server. Against the restored corpus (§8.6)
all 39 pass.

### 8.5 Lifecycle behaviour

`embedded-postgres` with `cleanup_mode='stop'`:

- Two processes hold handles; the first exits and the server stays up; the
  last exits and the server stops. The MCP-server-plus-CLI case works as
  designed.
- A holder killed with `SIGKILL` leaves its PID in `.handle_pids.json`. A later
  process that attaches and exits cleanly leaves the server running, and even
  `cleanup_mode='delete'` is blocked by the stale entry. The leak predicted in
  §4.1 is real; the provider must prune dead PIDs before counting handles.

`pg0` has no handle count: a second `start()` is an error, `__exit__` stops the
server, so the provider would own the "is it already running" check itself via
`info()`.

### 8.6 The real corpus on the embedded server

`research-engine backup create` against the Docker server wrote a 6.8 GB
custom-format archive of the 20 GB database in 778 s. The restore used the
bundled `pg_restore` 18.6 with `-j 4`, `--no-owner --no-privileges`, and the
server set to `maintenance_work_mem = 2GB`,
`max_parallel_maintenance_workers = 4` (what migration 006 asks for when it
builds the HNSW index itself).

| | |
|---|---|
| Restore wall time | 1,025 s (17 min), index builds included |
| Peak memory during restore, PSS over all server processes | 2.5 GB (the HNSW build with 2 GB of maintenance memory); 457 MB once it finished |
| Database afterwards | 19 GB; `passage_embeddings_hnsw` 8,035 MB; 1,038,233 passages, embeddings and FTS rows, as at the source |
| Errors | two, both `uuid-ossp` (§8.1); nothing else |
| Idle after a restart, with the 19 GB corpus | 15 MB PSS |

Query latency, measured with `psql` on the server's own socket, the query
shaped exactly as `PGPassageRepo.find_passages` issues it (`SET hnsw.ef_search
= 100`, `WHERE model = …`, `ORDER BY embedding <=> $vector LIMIT 10`,
`EXPLAIN` confirming an index scan on `passage_embeddings_hnsw`), with
`shared_buffers` at the 128 MB default:

| | first query after a server restart | repeated |
|---|---|---|
| Vector search, two different query vectors | 19 ms, 14 ms | 3.5 to 4.8 ms |
| Keyword search, `plainto_tsquery('english', …)` with `ts_rank_cd`, top 20 | 5.1 ms | 3.5 to 4.3 ms |

"After a restart" empties PostgreSQL's own buffers but not the operating
system's page cache, which on this 62 GB machine still held the index. The
first query touched 2,834 index pages (23 MB); from a laptop SSD with nothing
cached that is on the order of 100 ms, not seconds. The 8 GB index is never
read whole: an HNSW search visits a few thousand of its million entries.

A deliberately wrong version of the query, with the vector supplied through a
CTE join instead of a literal, ran 7.6 to 8.1 s: the planner cannot use the
index then and compares all 1,038,233 vectors. The production query does not
have this shape, but it is the failure mode to recognise if a future query
ever does.

With `RE_DB_URL` pointed at the restored `corpus` database,
`tests/integration/test_find_lemma.py` and `test_versification.py` pass, 39 of
39, in 4.8 s.


## 9. Open questions

1. Gatekeeper and Defender behaviour on unsigned binaries from a wheel. The
   only finding that could reverse the recommendation.
2. Which wheel, and whether to vendor its cibuildwheel configuration as
   insurance against the maintainer disappearing.
3. `shared_buffers` and `maintenance_work_mem` defaults for a laptop holding
   this corpus's 8 GB HNSW index.
4. A layperson install also needs embeddings without a GPU. CPU bge-m3 works
   but is slow; an API provider may be the practical default. Separate
   decision, same audience.
5. Whether the read-only `reference` MCP profile should ever point at an
   embedded cluster, or stays server-only.

## 10. Sources

Fetched and checked on 2026-12-16 by the research sub-agents.

**Embedded Postgres**

- https://pypi.org/project/embedded-postgres/ and https://github.com/kainpl/embedded-postgres
- https://pypi.org/project/pg0-embedded/ and https://github.com/vectorize-io/pg0
- https://github.com/orm011/pgserver and https://github.com/orm011/pgserver/issues/12
- https://pypi.org/project/pgembed/ , https://pypi.org/project/pgbox/ , https://pypi.org/project/pgserver-search/ , https://github.com/michelp/postgresql-wheel
- https://pglite.dev/docs/ , https://pglite.dev/extensions/ , https://pypi.org/project/py-pglite/
- https://github.com/zonkyio/embedded-postgres-binaries , https://github.com/theseus-rs/postgresql-embedded , https://www.enterprisedb.com/download-postgresql-binaries
- https://anaconda.org/conda-forge/postgresql , https://anaconda.org/conda-forge/pgvector , https://formulae.brew.sh/formula/pgvector , https://docs.brew.sh/Support-Tiers
- Khoj's embedded-Postgres move: https://github.com/khoj-ai/khoj/pull/1141 , https://github.com/khoj-ai/khoj/releases/tag/1.38.0
- Memory and Docker overhead: https://www.postgresql.org/docs/18/runtime-config-resource.html , https://aws.amazon.com/blogs/database/resources-consumed-by-idle-postgresql-connections , https://neon.com/faqs/pgvector-hnsw-index-too-large-for-memory , https://docs.docker.com/desktop/features/vmm/ , https://docs.docker.com/desktop/use-desktop/resource-saver , https://forums.docker.com/t/docker-desktop-idle-memory-usage/138540 , https://github.com/docker/for-win/issues/8742 , https://computingforgeeks.com/?p=181884 , https://pkg.go.dev/github.com/stapelberg/postgrestest

**SQLite stack**

- sqlite-vec: https://github.com/asg017/sqlite-vec/releases , https://alexgarcia.xyz/sqlite-vec/features/vec0.html , https://alexgarcia.xyz/sqlite-vec/features/knn.html , https://alexgarcia.xyz/sqlite-vec/python.html , https://github.com/asg017/sqlite-vec/issues/25 , https://alexgarcia.xyz/blog/2024/sqlite-vec-stable-release/index.html , https://raw.githubusercontent.com/asg017/sqlite-vec/main/ARCHITECTURE.md
- Alternatives: https://sqlite.org/vec1/doc/trunk/doc/vec1.md , https://docs.turso.tech/features/ai-and-embeddings , https://pypi.org/project/libsql/ , https://github.com/sqliteai/sqlite-vector , https://github.com/1yefuwang1/vectorlite , https://unum-cloud.github.io/USearch/sqlite
- FTS and fuzzy: https://sqlite.org/fts5.html , https://github.com/abiliojr/fts5-snowball , https://pypi.org/project/PyStemmer/ , https://snowballstem.org/algorithms/ , https://pypi.org/project/rapidfuzz/ , https://github.com/nalgeon/sqlean/blob/main/docs/fuzzy.md , https://sqlite.org/spellfix1.html , https://rogerbinns.github.io/apsw/textsearch.html
- SQLite core: https://sqlite.org/changes.html , https://sqlite.org/optoverview.html , https://sqlite.org/lang_upsert.html , https://sqlite.org/lang_returning.html , https://sqlite.org/lang_aggfunc.html , https://sqlite.org/json1.html , https://sqlite.org/lang_attach.html , https://sqlite.org/wal.html , https://sqlite.org/lang_transaction.html
- SQLAlchemy, Alembic, aiosqlite: https://docs.sqlalchemy.org/en/20/dialects/sqlite.html , https://alembic.sqlalchemy.org/en/latest/batch.html , https://alembic.sqlalchemy.org/en/latest/cookbook.html , https://pypi.org/project/aiosqlite/
- Python builds and extension loading: https://docs.python.org/3/library/sqlite3.html , https://discuss.python.org/t/support-for-sqlite-extensions-e-g-spatialite-on-macos-whats-the-issue/109474 , https://github.com/python/cpython/pull/95662 , https://raw.githubusercontent.com/astral-sh/python-build-standalone/main/cpython-unix/build-cpython.sh , https://pypi.org/project/pysqlite3-binary/ , https://pypi.org/project/apsw/

**Other engines and sidecar precedents**

- DuckDB: https://duckdb.org/docs/2.0/core_extensions/vss.html , https://duckdb.org/docs/2.0/core_extensions/full_text_search.html , https://duckdb.org/docs/2.0/connect/concurrency.html , https://pypi.org/project/duckdb-engine/ , https://pypi.org/project/duckdb-sqlalchemy/
- LanceDB: https://pypi.org/project/lancedb/ , https://docs.lancedb.com/indexing/fts-index.md , https://docs.lancedb.com/indexing/vector-index.md , https://docs.lancedb.com/indexing/scalar-index.md , https://docs.lancedb.com/search/hybrid-search.md , https://docs.lancedb.com/tables/consistency.md
- libSQL and Turso: https://github.com/tursodatabase/sqlalchemy-libsql , https://pypi.org/project/pyturso/ , https://docs.turso.tech/sql-reference/multiprocess-access
- Chroma, Qdrant, Kuzu/LadybugDB, SurrealDB: https://cookbook.chromadb.dev/core/system_constraints/ , https://raw.githubusercontent.com/qdrant/qdrant-client/master/qdrant_client/local/qdrant_local.py , https://docs.ladybugdb.com/concurrency/ , https://surrealdb.com/docs/reference/python/concepts/embedded-databases
- Precedents: https://docs.anythingllm.com/setup/vector-database-configuration/local/lancedb , https://raw.githubusercontent.com/continuedev/continue/main/core/indexing/README.md , https://docs.privategpt.dev/storage/vectordb.md , https://docs.openwebui.com/reference/env-configuration.md
