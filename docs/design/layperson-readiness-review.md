# What still stands between a layperson and a working laptop install

*Review, 2026-12-16, on branch `John-Cusack/embedded-db-research`, after the
embedded-PostgreSQL mode landed. Read-only; nothing here is implemented.*

## Summary

The database was the first wall and it is down: a fresh install now comes up
with a migrated PostgreSQL in 11 seconds and no Docker
(`docs/design/embedded-database-backend.md` §7.5). Walking the rest of the
path as "Joe", a non-technical person with an 8 to 16 GB laptop, no GPU and
Claude Desktop, four more walls stand in the way. In the order he hits them:

1. **The documented install cannot start.** `pip install marginalia-ai` then
   `research-engine serve` dies before the MCP handshake with a traceback,
   because the default embedding provider needs the `local-inference` extra
   that the base package does not install. Claude Desktop shows "server
   disconnected" and nothing else.
2. **Once it starts, the inference path does not fit a laptop.** The first
   search silently downloads 4.6 GB of models, blocking the server while it
   does; embedding a 300-page book on a CPU takes 30 to 60 minutes; every
   default search reranks on the CPU for 20 to 50 seconds; the two models
   hold 4 GB of RAM. There is no hosted alternative in the code.
3. **The agent cannot do his job through MCP alone.** No tool adds a file from
   a path, no tool lists documents, errors arrive without a remedy, the server
   sends a fresh agent no orientation, and plugins can only be enabled from
   the terminal.
4. **Configuration and client setup assume a developer.** Settings come from
   a `.env` found by walking up from the working directory, which under
   Claude Desktop is never his; the only client-config example is a bare
   command name that a GUI-launched app cannot find on `PATH`; several docs
   still describe the Docker era.

None of these needs a design decision as large as the database one. The
blockers in §6 are each small to medium changes. Three things are trade-offs
for John to settle rather than defects to fix: whether to offer a hosted
embedding provider (text leaves the machine), whether to ship a smaller
reranker (quality), and whether an agent may ingest arbitrary local paths
(safety). They are set out in §7.

Method: three parallel code reviews (inference path; install, CLI and
packaging; MCP tool surface), each verified by hand where it mattered, plus
measurements on this machine: a first run and a steady-state run of the CLI
with nothing configured, a profile of command startup, a simulated bare
install starting the server, and CPU timings of the embedding and reranking
models. File references are to `packages/core/src/research_engine/` unless
another root is given.

## 1. Where the time goes before anything happens

Every command that builds the application container pays the same bill.
Measured on this machine, warm caches:

| Step | Cost |
|---|---|
| Import the CLI, `--help` | 0.46 s |
| Start the embedded server, or attach to a running one | 0.16 s |
| Check and, if needed, upgrade the schema | 0.27 s |
| Import `torch` and `sentence_transformers` | **7.3 s** |
| `research-engine status`, end to end | 9.0 s |

The inference stack is imported when the container is built
(`composition.py:303` → `adapters/inference/routing.py:268`), before the
command knows whether it needs a model. `status`, `config`, `plugin` and the
MCP handshake never do. Building the embedding adapter lazily, at first use,
would take every command and the server's start from nine seconds to under two.
The embedded database is not the cost.

The automatic schema upgrade also prints twenty Alembic `INFO` lines on first
run. They should go to the debug level, with one plain sentence in their place.

## 2. The install cannot start

`embedding_provider` and `reranker_provider` default to `local_bge`
(`config/settings.py:66,81`). `build_inference` constructs the local adapter
at once (`routing.py:268-269`), which imports `sentence_transformers` and
raises when it is absent. Simulated here by blocking the import:

```
ConfigurationError: Local embedding support is not installed. Install
marginalia-ai[local-inference] or set RE_EMBEDDING_PROVIDER=remote_api.
```

The message is right. Where it lands is not: `serve` is a bare
`asyncio.run` (`cli/serve.py:22`) with no handler, so the user sees a Rich
traceback panel and the process exits before the stdio transport opens. Every
command that builds the container fails the same way: `serve`, `status`,
`search`, `ingest`, `doctor`, `embeddings`, `reindex`, `verify-quote`, the
`work` commands. Only `--help`, `config show`, `db`, `backup` and `plugin`
survive a bare install. The README's "That is the whole install" (written
today) is therefore false until this is fixed, and the acceptance list in
`docs/pypi-readiness.md:219-221` never included `serve` or `status`, which is
how it slipped.

The second half of the problem: even with an embedding backend absent, the
quote verifier, the works tools, `corpus_stats`, `get_document` and keyword
search need no model. Dying at startup denies all of them.

## 3. The inference path on a laptop

With the `local-inference` extra installed, everything below holds.

**Download.** `BAAI/bge-m3` (2.27 GB) and `BAAI/bge-reranker-v2-m3`
(2.27 GB) are fetched from the Hugging Face Hub into
`~/.cache/huggingface/hub` on first use, not at start
(`adapters/embedding/local_bge.py:17-20`, `adapters/reranker/local_bge.py:39-42`).
Nothing says so: the only output is a progress bar on stderr, which under
Claude Desktop goes to a log file. `_ensure_model()` runs on the event-loop
thread before the executor call (`local_bge.py:36,46`), so for the minutes
the download and load take, the MCP server answers nothing at all. On Linux
the `torch` wheel adds 3.8 GB of CUDA libraries that a laptop never uses; the
macOS and Windows wheels are CPU-only and far smaller.

**Speed.** Measured here with four torch threads to mimic a laptop: 0.66 s per
350-token passage in a batch of 32, so a 300-page book of about 3,000
passages is 30 to 60 minutes. Reranking 30 candidates took 21 s; the code's
own comment records 48.8 s on a CPU host against 291 ms unreranked
(`adapters/reranker/local_bge.py:3-6`). Reranking is on by default with
`rerank_n=30`, and the local reranker has no timeout: the degrade-to-unranked
path exists (`services/search/hybrid.py:141-160`) but only the remote client
can trigger it. On a Windows laptop every default `find_passages` call will
take 20 to 50 seconds, long enough to trip MCP client timeouts, and nothing
marks the result as slow or degraded. Apple-silicon Macs pick the `mps`
device automatically and are several times faster.

**Memory.** Both models loaded: 4.1 GB RSS, on top of the client and the
database. Tight on 8 GB.

**Threads.** `encode` hard-codes `batch_size=32` so `embedding_batch_size`
does nothing (`local_bge.py:48`); nothing sets torch's thread count; and
`ingest_concurrency=4` lets four `encode` calls run at once
(`services/ingestion/orchestrator.py:128`), each with torch's full intra-op
pool, which thrashes a 4 to 8 core laptop. The embedding loop runs inside the
document's transaction (`orchestrator.py:327-370`), so an interrupted
40-minute ingest writes nothing.

**No hosted option.** `remote_api` and `auto` mean "my own
`research-engine embed-server` on a GPU host reached over ssh"
(`routing.py:381-385`, `adapters/inference/gpu_host.py:103-117`). No
OpenAI-, Cohere- or Voyage-style embedding provider exists; the `openai`
extra is LLM-only. A person without a GPU has one option as the code
stands: local CPU inference at the figures above.

**Model is fixed per corpus.** Vectors are keyed by model and stored as
`Vector(1024)` (`adapters/storage/postgres/schema.py:316-318`). Changing
`RE_EMBEDDING_MODEL` after ingest silently gives keyword-only results; a
384-dimension model fails at insert; nothing at startup compares
`embedding_dim` with the schema's. A smaller default model is therefore a
database change as well as a quality trade-off, and is not recommended here.

**Docling.** The `document-ai` extra routes every PDF through layout models
(confidence 0.95 over `pdf_text` at 0.9), downloads a further 600 MB, and
budgets 10 GB per worker (`modules/docling_converter.py:91,95`). Text PDFs
and EPUBs need only the `documents` extra. Without it, a PDF fails with
"Install marginalia-ai[documents]", which is the right message in the wrong
place (§4).

## 4. Install, CLI and configuration

**Packaging.** The base package installs the CLI, server, database stack,
`embedded-postgres`, `anthropic`, `mcp`. Prebuilt wheels cover Linux
x86_64 and aarch64, macOS arm64 and x86_64, Windows x64
(`.github/workflows/release.yml:150-158`); the Rust extension falls back to
Python automatically when missing. Python 3.11 or newer is required
(`packages/core/pyproject.toml:6`) and stated nowhere a user reads; macOS
ships 3.9 and Windows ships nothing. No doc recommends `uv tool install` or
`pipx install`, which is how a non-developer should get a CLI. `psutil` is
imported by the new `server.py` but reaches the install only through
`embedded-postgres`; it should be declared.

**No setup check.** There is no `init`, and `doctor` checks the corpus, not
the installation (`cli/doctor.py:28-35`). Nothing verifies the Python
version, the extras, the models, the API key or the client configuration.

**Errors.** Every `ConfigurationError` and `RuntimeError` reaches the user as
a traceback, except two in `ingest` (`cli/ingest.py:43-56`). Per-file ingest
failures are counted ("Failed: 3") and logged once as a raw structlog event
line, mixed into the progress bar; the summary never names the files or the
reasons (`cli/ingest.py:59-63`, `orchestrator.py:465-471`).

**Configuration.** A `.env` is found by `RE_ENV_FILE` or by walking up from
the working directory (`config/settings.py:257-295`). Claude Desktop launches
servers from `/` on macOS and from its own folder on Windows, so a file Joe
creates is never found. There is no user-level location such as
`~/.research-engine/.env`. The two routes that work, an `env` block in the
client JSON or `RE_ENV_FILE` inside it, appear only in
`docs/reference-instance.md` and `docs/pypi-readiness.md`. In practice
nothing is mandatory for search once the inference extra is present; the
Anthropic key gates extraction only (`adapters/llm/anthropic.py:33-34`), and
`RE_WORKS_DIR` gates four `work_*` tools.

**Client setup.** The only example is `"command": "research-engine"`
(`packages/core/README.md:151-166`). A GUI-launched Claude Desktop does not
have `~/.local/bin` or a venv on its `PATH`, so this yields `spawn
research-engine ENOENT`. No document names `claude_desktop_config.json`,
Claude Code, or `claude mcp add`; no command prints or writes the
configuration. The repository's `.mcp.json` is checkout-only. Stdout hygiene
is right: logs go to stderr throughout.

**Profiles.** `RE_MCP_PROFILE=reference` is the read-only tool set for a
deployed server and, since today, refuses to run on the embedded database
(`settings.py:403-408`). That is correct for its purpose and means a
layperson must not set it; the docs should say so.

**Logging.** Pretty ANSI output at `INFO` on stderr by default; only `serve`
configures logging at all. Claude Desktop writes stderr to its
`mcp-server-*.log` files, colour codes included. No file logging; no
documented `RE_LOG_LEVEL`.

**Upgrades, uninstall, surprises.** `pip install -U` then the embedded schema
upgrades itself: good. A plugin that is installed but unapproved, upgraded or
awaiting migration is silently dropped at serve time
(`plugins/loader.py:94-99`). There is no uninstall command or doc;
`pip uninstall` leaves `~/.research-engine` and the model cache. A `postgres`
process appears in Activity Monitor with no explanation. On Windows the
server listens on a loopback port; Gatekeeper, Defender and firewall
behaviour on the wheel's unsigned binaries remain untested (the database
doc's §9.1).

**Getting books in.** From the CLI only: `research-engine ingest <paths>`.
On a base install, `.txt` and `.md` work; `.html`, `.pdf`, `.epub`, `.xml`
need `documents`; `.docx`, `.pptx`, images need `document-ai`. The published
plugins that fetch books (YourCloudLibrary, Logos) need Playwright Chromium
and provider logins, which is well past a layperson; the `kindle` plugin is
unpublished by intent.

## 5. The MCP surface, as the agent sees it

Forty-six core tools register at startup (`mcp/dispatch.py:95-144`), about
9,500 tokens of descriptions and schemas; with the four packs in this venv
the client sees 95. Sixteen are `work_*` tools and several more are
`claim_*` and `upsert_*`, none of which a layperson's agent needs. The only
profile is `reference`, built for safety, not size, and barred from the
embedded database.

**Ingestion.** No core tool takes a path, URL or directory. `ingest_execute`
replays actions attached to `search_sources` results, which come from plugin
providers (`mcp/tools/ingest_execute.py:1-8,25-52`). "Add the PDF on my
Desktop" has no path through MCP. The `logos.ingest_pdf` pack tool is a stub
that points back at the core pipeline. Execution is synchronous inside one
tool call with no job id or progress; a book's CPU embedding would hold a
stdio call for an hour. A format that needs a missing extra is counted as one
failure and its message is not returned.

**Errors.** There is a central envelope, `{"error": {code, message, details}}`
(`mcp/errors.py:265-270`), and the configuration messages themselves are
plain English. But there is no remedy field, so the agent gets whatever the
exception said, and the worst failures (no embedding backend, outdated
schema) happen before the handshake and never reach it. A not-enabled plugin
is simply `unknown_tool`. `PermissionDenied` tells the agent to "approve it
in the permissions section of plugin.yaml", which is not how approval works
(`packages/sdk/src/research_engine_sdk/errors.py:28-31`).

**Discovery.** There is no `list_documents`; a `document_id` is learned only
from a search hit, and `get_document` then returns every passage of the
book in one call (`mcp/tools/get_document.py:52-66`). `corpus_stats` returns
counts with no "empty corpus, here is how to add books" hint. Nothing in the
descriptions says which four tools need `RE_WORKS_DIR`.

**Plugins.** Nothing over MCP lists, enables or disables them; enabling is a
terminal step with a confirmation prompt (`cli/plugin.py:186-243`) followed
by "Restart the MCP server". A one-time human approval in the terminal is
defensible, but today the agent cannot even tell Joe the command, because the
approval model is explained only in README prose. Pack tools are advertised
with dotted ids (`logos.ingest_pdf`); whether Claude Desktop passes those
back unchanged should be confirmed (`dispatch.py:367,506`).

**Orientation.** `Server("research-engine")` is created without an
`instructions` string (`mcp/server.py:50`), and no resources or prompts are
registered, though the installed `mcp` library supports all three. A fresh
agent is handed 46 tools and no idea what the corpus is or that it is empty.

**Checkout assumptions.** `works/` and its README; `docs/corpus-setup.md`
(`make db`, `uv run python scripts/...`); runtime messages that name
checkout scripts (`services/diagnostics/corpus_check.py:294,307`,
`services/words/lookup.py:244`).

## 6. What to change, in order

Sizes: small is an hour or two, medium a day, large several days.

**Blockers: Joe cannot get a first answer without these**

1. **Start without a model.** Build the embedding and reranking adapters
   lazily (`routing.py:268-269`, `composition.py:303`), have hybrid search
   catch `EmbeddingUnavailable` and return keyword-only results with
   `degraded=["embedding_unavailable"]` (`hybrid.py:107-124`), and catch
   `ConfigurationError` in `cli/main.py` and `cli/serve.py` so the message
   prints without a traceback. Every command then starts in under two
   seconds, and the server always reaches the handshake. Medium.
2. **One recommended install line, and say what it costs.**
   `pip install "marginalia-ai[local-inference,documents]"` (or a `laptop`
   extra), with the download size, the Python requirement, and `uv tool` /
   `pipx` as the way to install a CLI. README and core README. Small.
3. **A client configuration that works.** `research-engine mcp-config
   [--client claude-desktop|claude-code] [--write]` emitting JSON with the
   absolute path from `sys.executable` and an `env` block, plus a doc
   section naming where `claude_desktop_config.json` lives on macOS and
   Windows. New `cli/mcp_config.py`. Medium.
4. **A user-level config file.** Consult `~/.research-engine/.env` after the
   walk-up (`settings.py:257-295`), and add `config init` to write it,
   asking for the API key. Small to medium.
5. **Ingest from a path over MCP.** An `ingest_files` tool wrapping
   `ingestion.ingest_paths` with per-file results and the missing-extra hint
   per file (`orchestrator.py:127-146,461-470`). Whether to restrict it to an
   allowlisted directory is a trade-off (§7). Medium.
6. **Bound the reranker.** Wrap the local reranker in `asyncio.wait_for`
   with `reranker_timeout` raising `RerankUnavailable`, so the existing
   degrade path engages; when no accelerator is present, default
   `rerank_n` to 10 or the provider to `none` with a logged reason. Small.

**Confusing: Joe gets an answer, but not the next one**

7. **Orient the agent.** An `instructions` string on the server: what the
   corpus is, call `corpus_stats` first, how to add books, what the error
   envelope means. Small.
8. **Download with explanation.** Move `_ensure_model()` into the executor,
   check the Hugging Face cache first and log "Downloading BAAI/bge-m3
   (2.3 GB), one time", and add `research-engine models pull` with a
   progress bar so the first MCP call never does it. Small to medium.
9. **An installation doctor.** `doctor` gains an environment section before
   the corpus checks: Python version, each extra importable, embedded server
   starts, models cached with size and device, one timed embed with an
   estimated passages per minute, API key set, env-file resolution,
   plugins installed but not loaded and why. Medium.
10. **Ingest feedback.** Name failed files and reasons in the summary;
    pre-check extensions against installed extras before opening the
    database; after chunking, time the first batch and print "Embedding
    3,012 passages on CPU: about 35 min" with a determinate bar; commit
    passages before the embedding loop so an interrupted ingest is
    recoverable with `embeddings backfill`. Medium.
11. **Thread sanity.** `torch.set_num_threads(physical cores)` once,
    serialise `encode` across ingest workers, honour `embedding_batch_size`.
    Small.
12. **Error remedies.** A `fix` field in the MCP error envelope from a
    central map for the configuration errors; correct the `PermissionDenied`
    text. Small to medium.
13. **Discovery tools.** `list_documents` (title, author, type, paged);
    `get_document` returns metadata and outline by default; `plugins_status`
    (installed, enabled, pending, and the exact enable command) on
    `PluginActivationManager.inventory`. Small to medium.
14. **Quiet, plain logs.** Alembic at debug during the automatic upgrade;
    no ANSI when stderr is not a terminal; configure logging for every
    command, not only `serve`; document `RE_LOG_LEVEL`. Small.
15. **Docs sweep.** Remove "requires PostgreSQL 15 or newer" from both
    READMEs (fixed with this review); rewrite the Configuration section for
    installed use; add a `## 0.6.3` changelog header; mark
    `docs/pypi-readiness.md` historical and `docs/corpus-setup.md` as the
    maintainer's Bible-corpus guide; replace the two runtime messages that
    name checkout scripts; add Python requirement, log location, uninstall.
    Small each.

**Nice to have**

16. A `research-engine db stop` wrapping `stop_embedded`, and an uninstall
    section. Small.
17. Warn per installed-but-not-loaded plugin at serve time with its reason
    (`loader.py:94-99`); have an empty `plugin list` name the published
    plugins. Small.
18. An "assistant" profile (search, read, cite, ingest; about 15 tools)
    allowed on the embedded database, so small-context clients are not
    handed 95 tools. Small.
19. A progress or job model for long ingests over MCP, at minimum a tool
    that reads `ingestion_runs`. Medium.
20. The macOS Gatekeeper, Windows Defender and firewall checks of the
    database wheel, written into the README once known. Needs the hardware.

## 7. Trade-offs for John

- **A hosted embedding provider.** An `openai_compatible` embedding adapter
  (and a hosted reranker in the `RemoteReranker` shape) would make a GPU-less
  laptop fast and the download zero, at 1024 dimensions to fit the column:
  `text-embedding-3-large` with `dimensions=1024`, Cohere
  `embed-multilingual-v3.0`, Voyage `voyage-3`. The costs: money per token,
  the corpus text leaving the machine, and unmeasured Greek and Hebrew
  quality against `bge-m3`. Medium to build; the decision is about the
  second cost.
- **A smaller reranker.** The reranker is transient, so swapping
  `bge-reranker-v2-m3` (2.27 GB) for `bge-reranker-base` (1.1 GB) or a
  470 MB multilingual MiniLM has no corpus-compatibility cost, only a
  quality one that should be measured on the eval set before deciding.
- **A smaller embedding model** is not recommended: 384-dimension models
  need a schema change and lose the multilingual coverage the corpus needs.
  The dimension-preserving alternative is an int8 ONNX build of `bge-m3`
  (about 600 MB, two to three times faster on CPU); whether its vectors are
  close enough to share a corpus with fp32 ones needs measuring first.
- **Arbitrary paths over MCP.** `ingest_files` lets an agent read any file
  the user can. An allowlisted directory (`RE_INGEST_DIR`, default
  `~/Documents/Marginalia` or similar) is safer and matches how Joe will use
  it: drop books in a folder, ask the assistant to add them.

## 8. Suggested order of work

**Status, 2026-12-16.** Phase A is implemented on this branch: items 1
(lazy models, keyword-only degrade, one-line errors), 2 (install line and
requirements in both READMEs), 3 (`mcp-config`), 4 (`~/.research-engine/.env`
and `config init`), 7 (server `instructions`) and 14 (logging for every
command, no ANSI off a terminal, quiet automatic migrations, debug floor).
Item 5 (`ingest_files` over MCP) is left for Phase C as planned; the agent
is told, in its instructions, that ingestion happens in a terminal.

Phase B is implemented on the same branch: items 6 (reranker timeout; the
default provider skips reranking without an accelerator and says so), 8 (a
search never downloads; `models pull` and `models status`; `config init`
offers the download; bulk work logs the size before fetching), 9 (`doctor`
installation section with a timed embed), 10 (per-file failures with reasons
in the summary, extras pre-check before the database opens, determinate
progress, an estimate after the first batch, passages committed before
vectors so `embeddings backfill` recovers an interrupted ingest) and 11 (one
encode queue, `embedding_batch_size` honoured, torch threads capped at
physical cores). Search results gained `notes` explaining each `degraded`
marker. The smaller-reranker trade-off (§7) is untouched: the CPU default is
"skip and say so", not a different model.

Phase C is implemented on the same branch: items 5 (`ingest_files`, bounded
to `RE_INGEST_DIRS`, default `~/Documents/Marginalia`, with per-file results
and the missing-extra line per file), 12 (`fix` in the error envelope from
`mcp/remedies.py`; the `PermissionDenied` text corrected), 13
(`list_documents`, `get_document` metadata-and-outline by default,
`plugins_status`), 17 (one serve-time warning per idle plugin; an empty
`plugin list` names the published plugins), 18 (the `assistant` profile,
fifteen core tools plus packs, allowed on the embedded database) and 19 (the
run as a job: `ingest_files` returns `status: running` with a run id after
`wait_seconds`, `ingest_status` reads the live job or `ingestion_runs`). The
path trade-off (§7) was taken as the review suggested: an allowlisted folder,
not arbitrary paths; `config init` creates it and the instructions name it.

Phase D, as far as it can go without the hardware: item 15 is done (the two
runtime messages that named checkout scripts point at the corpus setup; the
changelog's unreleased section is headed `0.6.3`; `docs/pypi-readiness.md`
and `docs/corpus-setup.md` carry their banners; the README has the Python
requirement, where the log is, and an uninstall section), item 16 is done
(`db stop`, plus `config paths` so the uninstall section can say "delete
these" in the user's own paths), and item 20 is half done: the README states
the platforms the wheel ships for and how the server binds on each, and a CI
job starts a fresh embedded cluster on Linux, macOS and Windows runners on
every change. What CI cannot show is a first run on a person's own Mac or
Windows PC, with its firewall and its security prompts; the README says so.
The hosted embedding provider was not built, pending the decision in §7.

Phase A, the install (items 1 to 4, 7, 14): after it, `pip install`,
`research-engine mcp-config --write`, restart Claude Desktop, and the agent
says hello and explains the corpus is empty. About three days.

Phase B, the model (items 6, 8 to 11, and the reranker trade-off): after it,
the first search explains its one-time download, finishes in a few seconds,
and a book ingests with an honest time estimate. About three days.

Phase C, the agent (items 5, 12, 13, 17 to 19, and the path trade-off):
after it, Joe never opens a terminal after the install. About three days.

Phase D, the hosted provider if chosen, the docs sweep (15), and the
platform checks (20).
