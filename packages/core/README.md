# MarginaliaAI

**Give AI agents access to the books and papers you trust—not just what they
remember.**

Much of the information researchers rely on lives outside the open web: in
books, journals, archives, scans, research collections, and licensed databases.
MarginaliaAI turns sources you are authorized to use into a searchable, citable
corpus exposed through the Model Context Protocol (MCP). Agents can search the
actual sources, inspect relevant passages, and cite exact locations in the
canonical document.

The `marginalia-ai` distribution includes the CLI, PostgreSQL schema and
migrations, MCP server, remote inference clients, lightweight text ingestion,
extraction, entity and event services, and plugin host.

> **Developer preview:** MarginaliaAI runs its own PostgreSQL unless `RE_DB_URL`
> names one of yours. Plugins are installed separately and must be explicitly
> audited and enabled.
> Integrations use accounts you are authorized to access; MarginaliaAI does not
> redistribute licensed source content.

The base distribution does not install local ML models, Docling, GPU drivers,
or third-party plugins.

## Install

Python 3.11 to 3.14. The recommended install runs search on your own computer
and reads the common document formats. [uv](https://docs.astral.sh/uv/getting-started/installation/)
fetches Python itself if it is missing:

```bash
uv tool install --python 3.13 "marginalia-ai[local-inference,documents]"
# or: pipx install "marginalia-ai[local-inference,documents]"
# or, into an environment you manage:
python -m pip install "marginalia-ai[local-inference,documents]"
# Everything, including document AI and the GPU embed server:
python -m pip install "marginalia-ai[full]"
```

Then write the settings file and connect a client:

```bash
research-engine config init             # writes ~/.research-engine/.env
research-engine mcp-config --write      # Claude Desktop; then quit and reopen it
research-engine mcp-config --client claude-code
```

The base distribution alone starts, serves the read and verification tools,
and answers keyword searches; a tool that needs more names the extra to
install. `local-inference` brings PyTorch; the two models (about 4.6 GB) are
fetched once by `config init` (with your consent), `research-engine models
pull`, or the first ingest. A search never downloads them: it answers from
keyword matching, with a note saying why, until they are there.

```bash
research-engine models status           # what is on disk, and the accelerator
research-engine doctor                  # installation, then the corpus; each finding names its fix
```

Without a GPU or Apple accelerator the default skips reranking (about a
minute per search on a CPU) and says so in each result's `notes`;
`RE_RERANKER_PROVIDER=local_bge` forces it, `none` turns it off. A reranker
slower than `RE_RERANKER_TIMEOUT` (30 s) is skipped for that search.

Wheels are prebuilt for Linux (x86_64 and aarch64, glibc 2.17+), macOS (Apple
silicon and Intel) and Windows x64, and include a Rust extension that speeds
up quote normalization, prose and structural chunking, and markdown parsing.
On Python 3.13 those paths run in Rust; other Python versions use the
byte-identical pure-Python code, because the extension's Unicode tables match
3.13's. Other platforms build from the source distribution, which needs a
Rust toolchain. `RE_RUST_BACKEND=python` forces the pure-Python path.

Optional features are independently installable:

- `marginalia-ai[openai]` — OpenAI-compatible LLM adapter;
- `marginalia-ai[local-inference]` — sentence-transformers embedding and reranking
  (adds nothing on Macs with an Intel processor, which PyTorch no longer supports;
  those search by keyword, or through `RE_EMBEDDING_PROVIDER=remote_api`);
- `marginalia-ai[documents]` — PDF text, EPUB, HTML, and TEI parsers;
- `marginalia-ai[document-ai]` — Docling layout/OCR and office/image conversion;
- `marginalia-ai[embed-server]` — FastAPI/Uvicorn plus its local inference runtime.

Local inference and Docling may download multi-gigabyte models and can require substantial disk,
RAM, and GPU capacity. A standard PyPI install does not select PyTorch's alternate CPU wheel
index; follow PyTorch's CPU installation instructions first when required.

## Published plugins

Plugins are separate distributions installed into the same environment as
`marginalia-ai`. The currently published `0.6.x` plugin family is:

| Distribution | Plugin ID | Purpose |
|--------------|-----------|---------|
| [`marginalia-ai-plugin-history`](https://pypi.org/project/marginalia-ai-plugin-history/) `0.2.0` | `history` | Correspondence schemas and analysis tools |
| [`marginalia-ai-plugin-logos`](https://pypi.org/project/marginalia-ai-plugin-logos/) `0.2.1` | `logos` | Logos search, reference tools, and licensed-book ingestion |
| [`marginalia-ai-plugin-academic-journal`](https://pypi.org/project/marginalia-ai-plugin-academic-journal/) `0.2.1` | `academic-journal` | Scholarly discovery, acquisition, search, and citation graphs |
| [`marginalia-ai-plugin-yourcloudlibrary`](https://pypi.org/project/marginalia-ai-plugin-yourcloudlibrary/) `0.3.0` | `yourcloudlibrary` | Library catalog search and borrowed-book ingestion |

Kindle is not published on PyPI. Install any subset, or all published plugins.
`research-engine plugin audit history` prints the command for your installation; after
`uv tool install` it is another `uv tool install` with `--with`, since that
environment has no pip. In an environment you manage with pip:

```bash
python -m pip install \
  marginalia-ai-plugin-history \
  "marginalia-ai-plugin-logos[auth]" \
  marginalia-ai-plugin-academic-journal \
  marginalia-ai-plugin-yourcloudlibrary
# Needed only for Logos sign-in and YourCloudLibrary:
python -m playwright install chromium
```

Provider authentication is a separate, explicit step:

```bash
logos-login
research-engine-ycl-login
```

Installation makes static manifests discoverable but imports no plugin code.
Audit and enable the exact installed artifacts, migrate the two plugins that
own database tables, then restart the MCP server:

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

Enabled tools are advertised to MCP clients from each static manifest. Agents
should follow those tool descriptions instead of guessing parameters. See the
[complete plugin lifecycle and pipx instructions](https://github.com/John-Cusack/MarginaliaAI#published-plugins).

## Database

By default the engine runs PostgreSQL itself. The `embedded-postgres`
dependency carries PostgreSQL 18 with `vector`, `pg_trgm` and `ltree`. The
first command that needs the database initialises a cluster under
`~/.research-engine/postgres` (`RE_DB_DIR` moves it), brings its schema to the
packaged head and starts the server. Every engine process on the machine shares
that server, and it stops when the last one exits. Idle, it holds about 30 MB.
`research-engine db stop` stops it now, for an uninstall or a move of its
folder, and names any engine process that still holds it; `research-engine
config paths` lists where the database, settings, models and logs are.

```bash
research-engine serve      # nothing to set up first
research-engine status     # reports "embedded PostgreSQL in …"
research-engine db stop    # before deleting or moving ~/.research-engine/postgres
```

To use a PostgreSQL you run yourself, set the async URL. Any PostgreSQL 15 or
newer with `vector`, `pg_trgm` and `ltree` available will do (creating
extensions may require an elevated database role): the Docker container under
`tools/dev-postgres`, or a server on another machine.

```bash
export RE_DB_URL='postgresql+asyncpg://user:password@db.example:5432/research_engine'
research-engine db upgrade
research-engine doctor
```

Against your own server, runtime commands refuse an outdated schema and report
the exact upgrade command; they never migrate it implicitly, because other
clients may share it. The embedded server is this installation's alone, so its
schema is brought to the packaged head on every open.

Backups include every database schema and work the same in both modes. The
embedded server is dumped and restored with the `pg_dump` and `pg_restore` that
ship beside it; your own server uses the tools on `PATH` when they are there,
and the bundled ones otherwise.

```bash
research-engine backup create corpus.dump
research-engine backup restore corpus.dump
```

A corpus moves between the two modes the same way: `backup create` with the old
`RE_DB_URL`, then `backup restore` with it unset. `restore` drops the archive's
ownership so a dump taken as one role restores as another.

## Run over MCP

`research-engine mcp-config` prints the client entry for this installation;
`--write` adds it to Claude Desktop's `claude_desktop_config.json` (macOS:
`~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`, Linux:
`~/.config/Claude/`), keeping the previous file as `.bak`. The entry names
the console script by absolute path, because a client launched from the Dock
or the Start menu has no shell `PATH`, and pins the settings file that was
resolved when the command ran:

```json
{
  "mcpServers": {
    "research-engine": {
      "command": "/Users/you/.local/share/uv/tools/marginalia-ai/bin/research-engine",
      "args": ["serve"],
      "env": {"RE_ENV_FILE": "/Users/you/.research-engine/.env"}
    }
  }
}
```

For Claude Code, `research-engine mcp-config --client claude-code` prints the
`claude mcp add-json` command to run. On connection the server sends the agent
instructions: what the corpus is, that it may be empty, how errors are
reported and how material is added.

With `RE_MCP_PROFILE=assistant` (what `config init` writes) the agent sees
fifteen core tools and every enabled plugin's: `find_passages`,
`get_passage_context`, `similar_to`, `list_documents`, `get_document` (metadata
and outline; passages on request), `get_document_outline`, `read_node`,
`locate_passage`, `list_available_filters`, `corpus_stats`, `verify_quote`,
`citations`, `ingest_files`, `ingest_status` and `plugins_status`.
`ingest_files` takes paths under `RE_INGEST_DIRS` only, refuses others with the
folder to use, and for a long run returns `status: running` with a run id that
`ingest_status` follows; a parsed book is keyword-searchable before its vectors
exist. Every error envelope is `{"error": {code, message, details, fix}}`,
`fix` being the one command or setting that changes it. Unset the profile for
the full surface, or set `reference` for a read-only served corpus.

No checkout or repository working directory is required. `research-engine --help` and
`research-engine config --help` describe the installed command surface.

## Data and trust

Remote LLM providers receive prompts and selected corpus text and may charge per token. Review
provider settings and budgets before ingestion or extraction.

Plugins are ordinary Python distributions. Installation makes their static manifests available;
`research-engine plugin enable ID` displays and records the exact version, hash, contributions,
and permissions before code is imported. Enabled plugins execute in-process. Scoped clients are
the supported API boundary, not a security sandbox; enable only trusted artifacts.

See the [documentation](https://github.com/John-Cusack/MarginaliaAI/tree/main/docs),
[changelog](https://github.com/John-Cusack/MarginaliaAI/blob/main/CHANGELOG.md),
[issues](https://github.com/John-Cusack/MarginaliaAI/issues), and
[Apache-2.0 license](https://github.com/John-Cusack/MarginaliaAI/blob/main/LICENSE).
