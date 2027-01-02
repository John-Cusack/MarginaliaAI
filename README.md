# MarginaliaAI

**Give AI agents access to the books and papers you trust—not just what they
remember.**

Much of the information researchers rely on is not available on the open web.
It lives in personal and institutional libraries: books, journals, archives,
scanned documents, research collections, and licensed databases.

Most AI systems cannot reliably search those sources, retrieve the relevant
passages, and show exactly where an answer came from. MarginaliaAI turns sources
you are authorized to use into a searchable, citable corpus that AI agents can
access through the Model Context Protocol (MCP).

Instead of asking an agent what it remembers about a subject, you can let it
search the sources you trust, inspect the relevant text, and cite exact
locations in the canonical document.

> [!IMPORTANT]
> **MarginaliaAI 0.6 is a developer preview.** It runs its own PostgreSQL
> unless you point it at one of yours. Plugins are installed separately and
> must be explicitly audited and enabled. Integrations such as Logos and YourCloudLibrary use accounts you are
> authorized to access. MarginaliaAI does not redistribute licensed source
> content.

This README orients. Where it names something the code declares—commands,
tools, installed plugins—the code is authoritative: `research-engine --help`,
each plugin's `plugin.yaml`, and the migrations themselves.

## Quick Start

You need about 10 GB of free disk space and the
[Claude desktop app](https://claude.ai/download). Everything below is typed
into a terminal: Terminal on macOS and Linux, PowerShell on Windows.

**1. Install uv**, a small program that installs Python tools. It fetches
Python too, so you do not need Python first. On macOS and Linux:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

On Windows:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Close the terminal and open a new one, so that it finds `uv`.

**2. Install the engine**, write its settings file, and connect Claude Desktop.
These are the same on every system:

```bash
uv tool install --python 3.13 "marginalia-ai[local-inference,documents]"
research-engine config init
research-engine mcp-config --write
```

If `research-engine` is not found, run `uv tool update-shell` and open a new
terminal. `config init` offers to download the two search models; say yes, or
run `research-engine models pull` later.

**3. Quit and reopen Claude Desktop.** The `research-engine` server appears in
its tools, and the agent is told what the corpus holds, which at this point is
nothing. To add books, drop them in `~/Documents/Marginalia` (the folder
`config init` creates and names in `RE_INGEST_DIRS`) and ask the assistant to
add them. On a Mac, macOS may ask then whether Claude can open your Documents
folder; allow it. Its `ingest_files` tool reads from that folder and nowhere else,
reports each file, and for a book returns within seconds while the vectors
are computed, with `ingest_status` for progress. `research-engine ingest
<file-or-folder>` does the same from a terminal, from anywhere. Run
`research-engine doctor` whenever something seems off: it checks the
installation (extras, settings file, database, models, speed) and names the
command that fixes each finding.

The settings file `config init` writes sets `RE_MCP_PROFILE=assistant`: the
agent sees fifteen tools (search, read, cite, list and add documents, plugin
status) plus any enabled plugin's, and every error it meets carries a `fix`
line naming the command or setting that changes it. Unset the profile to
expose the research workbench as well: claims, extraction and works.

What the install line buys: `local-inference` runs search embedding and
reranking on your own computer (it brings PyTorch, a large download, and a
larger one on Linux, where it includes GPU support);
`documents` parses PDF, EPUB and HTML. The two models, about 4.6 GB together,
are downloaded once: `config init` offers to fetch them, `research-engine
models pull` does it later, and the first ingest does it unasked, with a log
line. A search never downloads; until the models are there it answers from
keyword matching and says so. Without the extras the server still starts,
verifies quotes and answers keyword searches, and says what to install when a
tool needs more. `config init` writes `~/.research-engine/.env`, read from
wherever the engine starts; `mcp-config` writes an entry with this
installation's absolute path into `claude_desktop_config.json` (`--client
claude-code` prints the equivalent `claude mcp add-json` command).

On a computer without a GPU or Apple accelerator, reranking is skipped and
results come back in fused order, because the cross-encoder costs about a
minute per search on a CPU; `RE_RERANKER_PROVIDER=local_bge` runs it anyway,
`none` turns it off. Embedding a 300-page book on a laptop CPU takes tens of
minutes; `doctor` measures this machine's pace, and `ingest` prints an
estimate after its first batch. A document is searchable by keyword as soon
as its text is stored, and `research-engine embeddings backfill` finishes the
vectors of an ingest that was interrupted.

The engine runs its own PostgreSQL, with `vector`, `pg_trgm` and `ltree`,
from a wheel it depends on; the first command that needs the database creates
one under `~/.research-engine/postgres`, and the server stops when the last
engine process exits. No Docker, nothing to set up first. To use a PostgreSQL
you run yourself instead, whether a Docker container or a server on your LAN
or Tailscale network, set `RE_DB_URL`; the
[installed-package database notes](packages/core/README.md) cover both modes.

**Platforms.** Everything runs on Macs with Apple silicon, Windows 10 and 11 on
x64, and Linux on x86_64 and aarch64 with glibc 2.28 or newer, with Python 3.11
to 3.14. Macs with an Intel processor install with the same commands but search
by keyword only, because PyTorch is no longer built for them; point
`RE_INFERENCE_BASE_URL` at another computer running `research-engine
embed-server`, with `RE_EMBEDDING_PROVIDER=remote_api`, for search by meaning.

On macOS and Linux the database listens on a Unix
socket and on no network port at all; on Windows it listens on 127.0.0.1
only, so nothing is reachable from another computer. pip downloads the
binaries, not a browser, so macOS does not quarantine them and Gatekeeper
has nothing to ask; Windows SmartScreen likewise applies only to files a
browser marked. The CI follows the install steps above on all of these systems
on every change, up to searching a PDF, but a first run on someone's own Mac
or Windows PC has not been watched yet: if the first command stalls or a security prompt appears,
`research-engine doctor` says what it sees, and `research-engine config
paths` names the log to send.

From a source checkout (needs a Rust toolchain: `uv sync` compiles the
`research_engine._native` extension, and rebuilds it when crates change):

```bash
uv sync
make db          # starts the Docker Postgres and waits until it accepts connections
make migrate
uv run research-engine serve
```

`make db` is the development server; the checkout's `.env` must point
`RE_DB_URL` at it, or the checkout too uses an embedded database of its own.

The source workspace locks the three external public plugins in its default
`plugins` dependency group; History remains an in-workspace package. `uv sync`
therefore installs the same four-plugin family documented below. Installation
still does not enable or trust any plugin.

The source workflow creates an empty schema. The repository's
[corpus setup guide](docs/corpus-setup.md) documents one example corpus build.

## What it does

Two halves, joined by the corpus.

**Retrieval** — get material in, and find it again.

- **Ingestion pipeline** — pluggable document parsing with automatic chunking, embedding, and full-text indexing
- **Hybrid search** — fused keyword + vector retrieval with cross-encoder reranking
- **Structured extraction** — LLM-powered extraction of claims, references, and relationships from prose using declarative schemas
- **Entity resolution** — fuzzy name matching, alias tracking, and entity linking across documents
- **Event store** — temporal events with actors, locations, and typed payloads
- **Knowledge graph** — directed edges between documents, passages, entities, and events

**Authorship** — write from it, and keep what you wrote provable.

- **Span citations** — a citation is a `document_id` plus character offsets, not a remembered string
- **Verification** — `verify_quote` resolves a quotation against canonical text and reports how exactly it matches
- **Claim ledger** — claims, the evidence for each, and the edges between them
- **Freeze** — a work becomes rows when it is published, and stays checkable afterwards

## Works

The authorship half has a contract worth reading before you use it: **every
citation in a work is a structured span citation** — a `document_id` plus
character offsets into canonical text — so a citation is machine-checkable and
machine-derivable, never a string you have to remember the meaning of.

`verify_quote` resolves a citation against the text and answers `exact`,
`normalized`, `near`, or `not_found`. A work is review-ready only when every
citation verifies `exact` or `normalized`. `near` means the quote was edited
and needs re-anchoring; `not_found` means the citation is decoration rather
than evidence, and does not ship.

Claims use the same substrate. `claim_upsert` verifies and writes a claim, its
edges, and its anchors atomically; an unfindable quote refuses the whole call,
and an `asserts` anchor must name the person whose position it records.
`anchor_context` and `work_citations(context=true)` return the surrounding
canonical text, because matching characters alone does not prove a source bears
the interpretation placed on them.

Works are files under `works/` until their first freeze, then rows in
`authored.*`. The `work_*` MCP tools and `research-engine work` cover the
lifecycle; `research-engine work --help` lists it.

| Document | Purpose |
|----------|---------|
| [works/README.md](works/README.md) | The file contract — authoritative until a work's first freeze |
| [docs/design/works-architecture-master.md](docs/design/works-architecture-master.md) | Controlling architecture |

## Configuration

Settings are `RE_` environment variables, read from the first of: the file
`RE_ENV_FILE` names; the nearest `.env` above the working directory, up to a
`pyproject.toml`; the per-user file `~/.research-engine/.env`. An installed
engine uses the last one, which `research-engine config init` writes:

```env
RE_ANTHROPIC_API_KEY=sk-ant-...
RE_INGEST_DIRS=/Users/you/Documents/Marginalia
RE_MCP_PROFILE=assistant
```

`RE_INGEST_DIRS` lists the folders the agent's `ingest_files` tool may read
from, separated by `:` on macOS and Linux and `;` on Windows; the terminal
`ingest` command is not limited by it. `RE_MCP_PROFILE=assistant` is the
layperson's tool set; `reference` is the read-only set for a served corpus and
arms the deployment guard; unset exposes every tool.

A source checkout keeps a `.env` in the project root instead, pointing at the
development database:

```env
RE_DB_URL=postgresql+asyncpg://re_dev:re_dev_pass@localhost:5435/research_engine
RE_ANTHROPIC_API_KEY=sk-ant-...
```

Leave `RE_DB_URL` out to run on the embedded PostgreSQL (`RE_DB_DIR` moves its
data directory; the default is `~/.research-engine/postgres`). Set it to reach
any PostgreSQL 15 or newer that has `vector`, `pg_trgm` and `ltree`: the Docker
container above, or a server elsewhere on your network.

`research-engine config show` prints which file was read and where each value
came from. `RE_LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`) applies to every
command. See `packages/core/src/research_engine/config/settings.py` for the
full list.

### Where things live

`research-engine config paths` prints the list for this computer, with sizes.
The defaults:

| What | Where |
|------|-------|
| Settings | `~/.research-engine/.env` |
| Database | `~/.research-engine/postgres` (`RE_DB_DIR` moves it) |
| Models | the Hugging Face cache, `~/.cache/huggingface/hub` (`HF_HOME` moves it); about 4.6 GB for both |
| Files for the assistant to add | `~/Documents/Marginalia` (`RE_INGEST_DIRS`) |
| Claude Desktop's entry for the server | `claude_desktop_config.json`, under `~/Library/Application Support/Claude` on macOS and `%APPDATA%\Claude` on Windows |

The engine writes its log to standard error and keeps no log file: a terminal
shows it, and Claude Desktop writes it to `mcp-server-research-engine.log`,
under `~/Library/Logs/Claude` on macOS and `%APPDATA%\Claude\logs` on
Windows. That file is what to read, or send, when the server misbehaves and
no terminal was involved; `RE_LOG_LEVEL=DEBUG` in the settings file makes it
say more.

### Uninstall

```bash
research-engine backup create corpus.dump   # only if the corpus is worth keeping
research-engine db stop
uv tool uninstall marginalia-ai              # or: pipx uninstall marginalia-ai
```

Then delete `~/.research-engine` (settings, database, plugin state), the two
`models--BAAI--*` folders in the Hugging Face cache unless something else uses
them, and the `research-engine` entry in Claude Desktop's config. The ingest
folder is yours: the engine reads it and never changes it. `db stop` first
matters because a running server holds files open; quit Claude Desktop before
it, since its copy of the server is one of the processes that would lose the
database.

Offloading embedding and reranking to a GPU host — and keeping its card free
unless bulk work is running — is covered in [docs/gpu-embed-host.md](docs/gpu-embed-host.md).

## Plugin System

Corpus Engine discovers standard Python distributions through the
`research_engine.plugins` entry-point group. Installing a wheel makes a plugin
**available**; it does not import or enable the plugin. Core never runs pip,
clones Git repositories, copies plugin code, or executes manifest setup
commands.

### Published Plugins

These are the public plugins supported by the `0.6.x` SDK and core. Install
plugins into the same Python environment as `marginalia-ai`. The distribution
name used by pip is not necessarily the GitHub repository name.

| Distribution | Current release | Plugin ID | What it adds | Setup |
|--------------|-----------------|-----------|--------------|-------|
| [`marginalia-ai-plugin-history`](https://pypi.org/project/marginalia-ai-plugin-history/) | `0.2.0` | `history` | Correspondence schemas plus `history.find_missing_letters` and `history.correspondence_cadence` | None |
| [`marginalia-ai-plugin-logos`](https://pypi.org/project/marginalia-ai-plugin-logos/) | `0.2.1` | `logos` | Logos library search, passage and lexicon access, and licensed-book ingestion | [`auth` extra, Chromium, and Logos sign-in](https://github.com/John-Cusack/marginalia-plugin-logos#install) |
| [`marginalia-ai-plugin-academic-journal`](https://pypi.org/project/marginalia-ai-plugin-academic-journal/) | `0.2.1` | `academic-journal` | Scholarly discovery, open-access acquisition, paper search, and citation graphs | [Provider configuration and database migration](https://github.com/John-Cusack/marginalia-plugin-academic-journal#install) |
| [`marginalia-ai-plugin-yourcloudlibrary`](https://pypi.org/project/marginalia-ai-plugin-yourcloudlibrary/) | `0.3.0` | `yourcloudlibrary` | Library catalog search and borrowed-book acquisition and ingestion | [Chromium and library sign-in](https://github.com/John-Cusack/marginalia-plugin-yourcloudlibrary#install) |

Kindle is intentionally not published on PyPI. Do not infer that
`marginalia-ai-plugin-kindle` exists from architecture documents or old local
installations.

Install any subset, or all four, the way you installed the engine. For a
plugin you do not have yet, `research-engine plugin audit history` (or another
plugin ID) prints the exact command for your installation.

With `uv`, as in the Quick Start, install the engine again with the plugins
beside it. Name everything you want to keep, because the command replaces the
whole set. `--with-executables-from` is `--with` for a plugin that has login
commands of its own. On Windows, quit Claude Desktop first, since a running
server cannot be replaced:

```bash
uv tool install --python 3.13 "marginalia-ai[local-inference,documents]" --with marginalia-ai-plugin-history --with marginalia-ai-plugin-academic-journal --with-executables-from "marginalia-ai-plugin-logos[auth]" --with-executables-from marginalia-ai-plugin-yourcloudlibrary
```

Logos sign-in and YourCloudLibrary use Playwright, and wheels never download a
browser. Fetch one with `"$(uv tool dir)/marginalia-ai/bin/python" -m playwright
install chromium`, or on Windows in PowerShell
`& "$(uv tool dir)\marginalia-ai\Scripts\python.exe" -m playwright install chromium`.

In an environment you manage with pip:

```bash
python -m pip install \
  marginalia-ai-plugin-history \
  "marginalia-ai-plugin-logos[auth]" \
  marginalia-ai-plugin-academic-journal \
  marginalia-ai-plugin-yourcloudlibrary
python -m playwright install chromium
```

For a pipx-managed core, inject plugins into that existing environment.
`--include-apps` exposes the plugins' login and diagnostic commands:

```bash
pipx inject marginalia-ai marginalia-ai-plugin-history
pipx inject --include-apps marginalia-ai "marginalia-ai-plugin-logos[auth]"
pipx inject marginalia-ai marginalia-ai-plugin-academic-journal
pipx inject --include-apps marginalia-ai marginalia-ai-plugin-yourcloudlibrary

# POSIX pipx environments:
"$(pipx environment --value PIPX_LOCAL_VENVS)/marginalia-ai/bin/python" \
  -m playwright install chromium
```

Authentication is provider-owned. It never happens during wheel installation
or plugin approval:

```bash
logos-login
research-engine-ycl-login
```

Review static manifests before importing plugin code, then enable the exact
artifacts. Only Logos and academic-journal currently own database migrations:

```bash
research-engine plugin list
research-engine plugin audit history
research-engine plugin audit logos
research-engine plugin audit academic-journal
research-engine plugin audit yourcloudlibrary

research-engine plugin enable history
research-engine plugin enable logos
research-engine plugin enable academic-journal
research-engine plugin enable yourcloudlibrary
research-engine plugin migrate logos
research-engine plugin migrate academic-journal
research-engine plugin doctor
```

Restart the MCP server after enabling or upgrading plugins. Enabled plugin
tools then appear in the MCP tool catalogue with their manifest descriptions.
Agents should use those descriptions rather than guess parameters. Common
entry points include `logos.search`, `logos.get_entry`,
`logos.ingest_book`, `academic-journal.discover_papers`,
`academic-journal.search_papers`, `yourcloudlibrary.search_catalog`, and
`yourcloudlibrary.acquire_and_ingest`.

Upgrades require approval of the new version and manifest hash:

```bash
uv tool upgrade marginalia-ai      # the engine and its plugins; or: python -m pip install --upgrade marginalia-ai-plugin-history
research-engine plugin approve-upgrade history
```

Disable before uninstalling. The approval audit row and plugin data remain
until explicitly forgotten or deleted:

```bash
research-engine plugin disable history
python -m pip uninstall marginalia-ai-plugin-history   # with uv: the `uv tool install` line again, without it
research-engine plugin list        # reports the retained audit row as missing
research-engine plugin forget history
```

Editable installs replace the old link mode:

```bash
python -m pip install -e packages/plugins/history
research-engine plugin enable history
```

Plugin code executes in the Research Engine process after approval. Scoped
clients enforce the supported API and approved capabilities; they are not a
sandbox against malicious Python. Install and enable only trusted plugins.
Mutable plugin state is passed through `PluginContext.data_dir` under
`~/.research-engine/plugin-data/`, never stored in site-packages.

### Writing a Plugin

A plugin keeps its schema-v2 manifest inside its top-level import package and
publishes distribution identity, dependencies, authorship, license, and URLs
through `pyproject.toml`.

```toml
[project]
name = "marginalia-ai-plugin-mypack"
dependencies = ["marginalia-ai-sdk>=0.6,<0.7"]

[project.entry-points."research_engine.plugins"]
mypack = "mypack"
```

```yaml
# mypack/plugin.yaml
schema_version: 2
plugin_id: mypack
requires:
  core_api: ">=0.6,<0.7"
  python: ">=3.11"
permissions:
  network: none
  filesystem: plugin_data
provides:
  mcp_tools:
    - id: mypack.my_tool
      entry: mypack.tools.my_tool:handler
      description: What the tool does.
      input_schema:
        type: object
        properties:
          query: {type: string}
        required: [query]
```

Tool handlers import only the standalone SDK:

```python
from research_engine_sdk import CorpusClient, tool

@tool(
    id="mypack.my_tool",
    description="What the tool does",
    input_schema={
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
)
async def handler(query: str, corpus: CorpusClient):
    return await corpus.find_passages(query, k=10)
```

See [packages/plugins/](packages/plugins/README.md) and the
[distribution architecture](docs/design/pypi-plugin-distribution-architecture.md).

## Project Structure

```text
packages/core/src/research_engine/
  config/           # Settings (pydantic-settings, .env loading)
  adapters/         # Postgres repos, embedding, reranker, LLM, HTTP
  services/         # Search, extraction, ingestion, entities, events
  plugins/          # Entry-point discovery, approval, loading, permissions
  mcp/              # MCP server + tool handlers
  cli/              # Command-line surface (`research-engine --help`)
  domain/           # Core domain models and error types
  ports/            # Repository protocols
packages/sdk/       # Plugin SDK distribution
packages/plugins/   # First-party plugin distributions in this workspace
```

## Documentation

| Document | Purpose |
|----------|---------|
| [03-architecture.md](corpus-engine-docs/docs/03-architecture.md) | System architecture and data flow |
| [05-mcp-spec.md](corpus-engine-docs/docs/05-mcp-spec.md) | MCP tool surface contract |
| [07-pack-system.md](corpus-engine-docs/docs/07-pack-system.md) | Pack manifest, SDK contract |
| [11-implementation-architecture.md](corpus-engine-docs/docs/11-implementation-architecture.md) | Implementation guide |
| [docs/corpus-setup.md](docs/corpus-setup.md) | Ordered sequence for populating the Bible corpus |
| [docs/gpu-embed-host.md](docs/gpu-embed-host.md) | GPU embed server lifecycle: on-demand start, idle shutdown, queries while down |
| [docs/ocr-reread.md](docs/ocr-reread.md) | Re-reading scanned pages with several OCR readers and storing their consensus |
| [docs/design/scanned-book-pipeline.md](docs/design/scanned-book-pipeline.md) | Plan: home-scanned books, from scan check (built) to citable printed page numbers |
| [docs/scan-check.md](docs/scan-check.md) | Checking a home-scanned book for missing and spoilt pages before it is put away |
| [docs/reference-instance.md](docs/reference-instance.md) | Running a read-only `RE_MCP_PROFILE=reference` instance over ssh-stdio |
| [docs/pypi-readiness.md](docs/pypi-readiness.md) | PyPI readiness assessment, blockers, and release checklist |
| [docs/design/pypi-plugin-distribution-architecture.md](docs/design/pypi-plugin-distribution-architecture.md) | Proposed PyPI distribution, SDK, and plugin architecture |
| [docs/implementation/pypi-plugin-migration/index.md](docs/implementation/pypi-plugin-migration/index.md) | Executable cross-repository PyPI/plugin migration runbooks |

Vision, PRD, data model, roadmap and open questions are in
[corpus-engine-docs/](corpus-engine-docs/); decision records and
implementation notes in [docs/design/](docs/design/).

## License

Apache 2.0 — see [LICENSE](LICENSE).

## Support

If this project saved you some time, you can buy me a coffee. It helps cover compute and API costs and keeps these tools free and maintained.

<a href="https://buymeacoffee.com/johncusack" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="41" width="174"></a>
