"""Application settings loaded from environment / .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from pydantic import SecretStr
from pydantic_settings import BaseSettings

from research_engine.domain.errors import ConfigurationError, WorksNotConfigured

logger = structlog.get_logger()

ENV_PREFIX = "RE_"

#: Fields whose values must never be printed or logged.
SECRET_FIELDS = frozenset(
    {"anthropic_api_key", "openai_compatible_api_key", "embedding_api_key"}
)
#: Fields holding a URL that may carry a password, shown with it masked.
URL_FIELDS = frozenset({"db_url"})


def _redact_url(value: str) -> str:
    """A connection URL with its password replaced, or the raw text if unparseable."""
    from sqlalchemy.engine import make_url

    try:
        return make_url(value).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - a malformed URL is still worth showing
        return value


class Settings(BaseSettings):
    # Database
    #: Connection URL of a PostgreSQL server you run yourself: the Docker
    #: container under `tools/dev-postgres`, a box on your LAN or Tailscale
    #: network, a managed instance. Unset, the engine runs its own PostgreSQL
    #: from the `embedded-postgres` wheel, with its data under `RE_DB_DIR`.
    #: Nothing else differs: same schema, migrations, extensions and plugins.
    #: See `adapters/storage/postgres/server.py`.
    db_url: str | None = None
    #: Data directory of the embedded server. Unset means `RE_DATA_DIR/postgres`.
    db_dir: Path | None = None

    # LLM
    llm_provider: Literal["anthropic", "openai_compatible"] = "anthropic"
    anthropic_api_key: SecretStr | None = None
    openai_compatible_base_url: str | None = None
    openai_compatible_api_key: SecretStr | None = None
    default_llm_model: str = "claude-sonnet-4-5-20250929"
    #: Refuse LLM calls once this much estimated spend has accumulated in the
    #: rolling window. Unset means no ceiling. A backstop against runaway
    #: corpus-wide extraction, not an accounting control — see BudgetGuard.
    llm_budget_usd: float | None = None
    llm_budget_window_days: int = 30

    # Inference (embedding + reranking, optionally offloaded to a GPU host)
    #: Base URL of a `research-engine embed-server`, e.g.
    #: "http://john-super-server:9882". One server serves both models, so this
    #: is one address rather than two that must agree.
    inference_base_url: str | None = None

    #: Where embedding runs.
    #:
    #: - ``local_bge``  — always this machine. A set base URL is ignored, which
    #:   is the point: it is the off switch that does not make you delete the
    #:   address to use it.
    #: - ``remote_api`` — always the GPU host; fail if it is unreachable. Right
    #:   for a headless box with no usable accelerator of its own.
    #: - ``auto``       — GPU host when it answers; queries fall back to local,
    #:   corpus-wide work still fails loudly. See `adapters/inference/routing.py`
    #:   for why those two differ.
    embedding_provider: Literal["local_bge", "remote_api", "auto"] = "local_bge"
    embedding_model: str = "BAAI/bge-m3"
    embedding_dim: int = 1024
    #: Deprecated alias for `inference_base_url`, kept so existing .env files
    #: keep working. Setting it no longer implies remote — the provider decides.
    embedding_base_url: str | None = None
    embedding_timeout: float = 120.0
    embedding_api_key: SecretStr | None = None

    # Reranker
    #: Same modes as `embedding_provider`, plus ``none`` to skip reranking
    #: entirely. Under ``auto`` an unreachable server means results come back
    #: unreranked and flagged, *not* reranked slowly on the CPU — measured, that
    #: costs 48.8 s of a 49.1 s search. Choose ``local_bge`` if this machine has
    #: a working accelerator and you want it used as a fallback.
    reranker_provider: Literal["local_bge", "remote_api", "auto", "none"] = "local_bge"
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    #: Reranking is interactive; a request slower than this has already failed
    #: the researcher whether or not it eventually returns.
    reranker_timeout: float = 30.0

    # GPU host lifecycle (the box serving `research-engine embed-server`)
    #: Start the host's `marginalia-embed` unit before bulk embedding.
    #:
    #: - ``auto``   — only when bulk embedding actually needs the host, i.e. a
    #:   base URL is set and `embedding_provider` is not `local_bge`.
    #: - ``always`` — whenever a base URL is set (for exercising the path).
    #: - ``never``  — never touch systemd; the operator manages the server.
    #:
    #: The bracket only ever starts. Shutdown is the server's
    #: `--idle-exit-after`, which needs no coordination; a client-side stop
    #: would need a lease on the host to survive overlapping ingests from two
    #: machines. See `adapters/inference/gpu_host.py`.
    embed_manage_gpu: Literal["auto", "always", "never"] = "auto"
    #: ssh target for the host's systemctl. Defaults to the inference URL's
    #: hostname — a Tailscale name works. Set this when the URL does not name
    #: the box itself.
    embed_ssh_target: str | None = None
    #: Seconds to wait for /health `warm=true` after starting the unit before
    #: failing the run. Model load is 30–60 s; this is the patience, not the
    #: expectation.
    embed_start_timeout: float = 300.0

    # Paths
    data_dir: Path = Path.home() / ".research-engine"
    plugins_dir: Path | None = None
    #: The folder holding works/*.md, outside this repo. Unset means the work
    #: tools answer `works_not_configured` rather than an empty result.
    works_dir: Path | None = None
    #: The Obsidian vault root (the folder holding `.obsidian/`); ingestion
    #: refuses any path under it, so authored material never enters the corpus.
    vault_dir: Path | None = None
    #: Per-work-type validation policy: work type to rule id to severity.
    #: Values are `error`, `warn`, or `allow`; anything else falls back to
    #: the core floor. Unset means the core floor holds for every work type.
    works_policy: dict[str, dict[str, str]] | None = None

    # Ingestion
    ingest_concurrency: int = 4
    embedding_batch_size: int = 32
    #: Folders the MCP tool `ingest_files` may read from, separated by the
    #: platform's path separator (`:` on macOS and Linux, `;` on Windows).
    #: Unset means one folder, ~/Documents/Marginalia. The terminal command
    #: `research-engine ingest` is not bound by this: the agent is, so that a
    #: prompt-injected "add ~/.ssh" reads nothing. The vault is refused either way.
    ingest_dirs: str | None = None
    #: Accelerator for the single-process Docling path (small documents). The
    #: parallel path always runs on CPU — forked workers cannot share VRAM
    #: usefully. This was declared and never read for as long as it existed; the
    #: converter looked at `RE_DOCLING_DEVICE` itself.
    docling_device: Literal["cpu", "auto", "cuda"] = "cpu"
    #: Cap on concurrent Docling worker processes. Unset means size it from the
    #: cores and free memory of whatever machine is running. Set it when the
    #: automatic answer is wrong — and if you have to, say so in an issue,
    #: because a wrong automatic answer here is what the OOM killer resolves.
    docling_max_workers: int | None = None
    #: Pages one Docling worker converts per task. Note this is *not* the memory
    #: knob it looks like — measured, peak memory per worker is flat from 25
    #: pages to 200, because cost follows content (plates, tables) rather than
    #: volume. Lower it to spread expensive pages across more workers and to cut
    #: what a dead worker costs to redo; lower `docling_max_workers` to use less
    #: memory. Changing it does not change the resulting text.
    docling_pages_per_task: int = 50

    # Extraction
    extraction_concurrency: int = 8
    extraction_retry_on_validation: bool = True

    # Search
    #: ISO 639-1 code assumed for documents whose language the parser does not
    #: report. Unset means index under Postgres' `simple` config (no stemming),
    #: which is safe for a mixed corpus but costs recall on a single-language
    #: one — set it to e.g. "en" if the corpus really is all English.
    default_language: str | None = None
    #: Token budget for the window search returns beside each hit. The chunk is
    #: what was embedded and ranked; the window is what gets read, so this buys
    #: context, not recall — raising it costs the caller's context window and
    #: nothing else. Converted to characters against the *hit's own* script mix,
    #: so the same budget is a much shorter window in HALOT than in a monograph.
    search_window_max_tokens: int = 1500

    #: Widen past the containing node when that node is smaller than this. The
    #: structural node is the right boundary until it is not: Louw-Nida's median
    #: entry is 68 characters — narrower than the chunk that matched it — so
    #: returning the node alone would give a reader less than search already
    #: showed them. Below this the window climbs to an ancestor that can hold it.
    search_window_min_tokens: int = 200
    #: HNSW search breadth. Higher trades latency for recall. Measured on a
    #: 271k-vector corpus: 40 -> ~2.1 ms, 100 -> ~2.7 ms, 400 -> ~3.5 ms, against
    #: a 416 ms exact scan. 100 is the default because the extra millisecond is
    #: irrelevant next to reranking and the recall is meaningfully better.
    hnsw_ef_search: int = 100

    # MCP surface
    #: A named tool set the MCP server exposes instead of every tool.
    #: ``reference`` is the read-only set for a corpus served to other agents:
    #: search, reading, locating and quote verification, and nothing that
    #: writes, ingests or spends LLM money. Unset means every tool. Setting a
    #: profile also turns on the deployment guard in `load_settings`. A
    #: deployed instance sets this in the launching command's own environment,
    #: not only in its env file: a profile that lives only in a missing or
    #: moved `RE_ENV_FILE` never loads, so the guard never sees it and the
    #: server would start with every tool on the development database.
    #: `assistant` is the layperson's server: search, read, cite and add files,
    #: plus any enabled plugin's tools, on the embedded database if that is what
    #: there is. It is a laptop's own server, not a deployed one, so the guard
    #: above does not apply to it.
    mcp_profile: Literal["reference", "assistant"] | None = None
    #: Comma-separated tool names the MCP server may expose. With a profile set
    #: it can only narrow that profile, never widen it. Unset means no list.
    mcp_tools: str | None = None
    #: Offer plugin tools that answer by reading a remote service (a Logos
    #: lexicon entry, a Bible passage) instead of the local library. Off by
    #: default: questions are answered from what is stored here, and a source
    #: is asked only what titles it has and for the text of a work being
    #: ingested. A plugin marks such a tool with ``_tool_live_lookup``.
    live_lookups: bool = False

    # Logging
    log_level: str = "INFO"
    log_format: Literal["pretty", "json"] = "pretty"

    model_config = {"env_prefix": ENV_PREFIX, "extra": "ignore"}

    @property
    def resolved_plugins_dir(self) -> Path:
        return self.plugins_dir or self.data_dir / "plugins"

    @property
    def resolved_db_dir(self) -> Path:
        """Where the embedded PostgreSQL keeps its data."""
        return self.db_dir or self.data_dir / "postgres"

    @property
    def database_is_embedded(self) -> bool:
        """Whether the engine runs PostgreSQL itself rather than connecting to yours."""
        return not self.db_url

    @property
    def resolved_works_dir(self) -> Path:
        """The configured works directory, or a loud refusal.

        Raises:
            WorksNotConfigured: `RE_WORKS_DIR` is unset.
        """
        if self.works_dir is None:
            raise WorksNotConfigured(
                "RE_WORKS_DIR is not set, so no work file can be read. "
                "Point it at the folder holding works/*.md."
            )
        return self.works_dir

    @property
    def resolved_mcp_tools(self) -> frozenset[str] | None:
        """The explicit tool allowlist, or None when `RE_MCP_TOOLS` is unset or blank."""
        if self.mcp_tools is None:
            return None
        names = frozenset(
            name.strip() for name in self.mcp_tools.split(",") if name.strip()
        )
        return names or None

    @property
    def restricts_mcp_surface(self) -> bool:
        """Whether this is a deployed service rather than a development shell.

        The `reference` profile and an explicit tool list are deployments:
        a corpus other agents trust. The `assistant` profile is one person's
        own server and runs wherever they installed it.
        """
        return self.mcp_profile == "reference" or self.resolved_mcp_tools is not None

    @property
    def resolved_ingest_dirs(self) -> list[Path]:
        """The folders `ingest_files` may read from; never empty."""
        if self.ingest_dirs is None or not self.ingest_dirs.strip():
            return [default_ingest_dir()]
        dirs = [
            Path(part.strip()).expanduser()
            for part in self.ingest_dirs.split(os.pathsep)
            if part.strip()
        ]
        return dirs or [default_ingest_dir()]

    @property
    def resolved_inference_base_url(self) -> str | None:
        """The GPU host address, honouring the deprecated embedding-only name."""
        return self.inference_base_url or self.embedding_base_url or None


def default_ingest_dir() -> Path:
    """Where a person drops books for the assistant to add: visible, not hidden."""
    return Path.home() / "Documents" / "Marginalia"


@dataclass(frozen=True)
class EnvFileResolution:
    """Which env file was used, and how it was chosen."""

    path: Path | None
    reason: str
    #: Chosen by `RE_ENV_FILE` rather than found by walking up from the cwd.
    explicit: bool = False

    @property
    def exists(self) -> bool:
        return self.path is not None and self.path.is_file()


def user_env_file() -> Path:
    """The per-user config file: ``.env`` in the data directory.

    ``~/.research-engine/.env`` unless ``RE_DATA_DIR`` in the process
    environment moves the data directory. Only the environment can move it,
    not the file itself, since the file has to be found before it is read.
    `research-engine config init` writes it.
    """
    base = os.environ.get(f"{ENV_PREFIX}DATA_DIR")
    root = Path(base).expanduser() if base else Path.home() / ".research-engine"
    return root / ".env"


def find_env_file(start: Path | None = None, *, warn: bool = True) -> EnvFileResolution:
    """Locate the .env file, independent of where the process was started.

    ``env_file: ".env"`` in pydantic-settings resolves against the *current
    working directory*. That makes configuration depend on where you happened to
    invoke the CLI from: run it from a subdirectory and a different file, or no
    file, is read — silently, because a missing env file is not an error. That is
    how an unset API key and an unset spend ceiling can look identical to
    correctly-configured ones.

    Resolution order:

    1. ``RE_ENV_FILE`` if set — explicit always wins, and a bad path is loud.
    2. The nearest ``.env`` walking up from *start*, stopping at the directory
       that holds ``pyproject.toml`` so the search cannot wander into ``$HOME``.
    3. The per-user file, `user_env_file`. An installed engine is started by
       an MCP client from a working directory that is never the user's, so
       the walk-up finds nothing; this is where its settings live.

    ``warn=False`` keeps the missing-file warning quiet, for a caller that
    only needs the path and knows the command about to run will say it.
    """
    override = os.environ.get(f"{ENV_PREFIX}ENV_FILE")
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            if warn:
                logger.warning(
                    "env_file_missing",
                    path=str(path),
                    detail=f"{ENV_PREFIX}ENV_FILE points at a file that does not exist; "
                    "settings fall back to environment variables and defaults.",
                )
            return EnvFileResolution(
                None, f"{ENV_PREFIX}ENV_FILE={override} (missing)", explicit=True
            )
        return EnvFileResolution(path.resolve(), f"{ENV_PREFIX}ENV_FILE", explicit=True)

    origin = (start or Path.cwd()).resolve()
    for directory in [origin, *origin.parents]:
        candidate = directory / ".env"
        if candidate.is_file():
            return EnvFileResolution(candidate, f"nearest .env above {origin}")
        if (directory / "pyproject.toml").is_file():
            break
    user_file = user_env_file()
    if user_file.is_file():
        return EnvFileResolution(user_file.resolve(), f"user config file {user_file}")
    return EnvFileResolution(
        None, f"no .env found above {origin}, and no user config file at {user_file}"
    )


def _env_file_keys(path: Path | None) -> set[str]:
    """Keys defined in an env file. Values are never read here."""
    if path is None or not path.is_file():
        return set()
    keys: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return keys
    for raw in lines:
        line = raw.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.add(line.split("=", 1)[0].strip().upper())
    return keys


@dataclass(frozen=True)
class SettingReport:
    """Where a single setting's value came from."""

    name: str
    env_var: str
    value: str
    source: str  # "override" | "environment" | "env file" | "default"
    is_secret: bool


def describe_settings(
    settings: Settings,
    resolution: EnvFileResolution,
    overrides: set[str] | None = None,
) -> list[SettingReport]:
    """Report each setting's resolved value and where it came from.

    Precedence mirrors pydantic-settings: explicit override, then environment
    variable, then env file, then the field default.
    """
    file_keys = _env_file_keys(resolution.path)
    overrides = overrides or set()
    reports: list[SettingReport] = []

    for name in type(settings).model_fields:
        env_var = f"{ENV_PREFIX}{name.upper()}"
        if name in overrides:
            source = "override"
        elif env_var in os.environ:
            source = "environment"
        elif env_var in file_keys:
            source = "env file"
        else:
            source = "default"

        raw = getattr(settings, name)
        is_secret = name in SECRET_FIELDS
        if is_secret:
            value = "SET" if raw is not None else "unset"
        elif raw is None:
            value = "unset"
        elif name in URL_FIELDS and raw:
            value = _redact_url(str(raw))
        else:
            value = str(raw)

        reports.append(SettingReport(name, env_var, value, source, is_secret))
    return reports


def load_settings(**overrides: object) -> Settings:
    """Build Settings from an env file resolved independently of the cwd."""
    resolution = find_env_file()
    settings = Settings(_env_file=resolution.path, **overrides)  # type: ignore[arg-type]
    check_deployment_config(settings, resolution)
    logger.debug(
        "settings_loaded",
        env_file=str(resolution.path) if resolution.path else None,
        reason=resolution.reason,
    )
    return settings


def check_deployment_config(settings: Settings, resolution: EnvFileResolution) -> None:
    """Refuse to run a restricted MCP service on configuration it did not choose.

    A deployed instance (one with `RE_MCP_PROFILE` or `RE_MCP_TOOLS` set) is
    one whose corpus other agents trust. Two silent fallbacks would attach it
    to the wrong database without a word: an empty embedded database of its
    own when `RE_DB_URL` failed to load, and a `.env` that happened to sit
    above the working directory. Each is a refusal here rather than a surprise
    later.

    Raises:
        ConfigurationError: the service would run on a fallback.
    """
    if not settings.restricts_mcp_surface:
        return
    if resolution.explicit and resolution.path is None:
        raise ConfigurationError(
            f"{ENV_PREFIX}ENV_FILE does not name an existing file ({resolution.reason}). "
            f"A deployed MCP profile will not start without its env file."
        )
    if resolution.path is not None and not resolution.explicit:
        raise ConfigurationError(
            f"A deployed MCP profile found its env file by walking up from the "
            f"working directory ({resolution.path}). Set {ENV_PREFIX}ENV_FILE to "
            f"the instance's env file so a development .env is never picked up."
        )
    if settings.database_is_embedded:
        raise ConfigurationError(
            f"A deployed MCP profile has no {ENV_PREFIX}DB_URL and would start an "
            f"empty embedded database of its own. Set {ENV_PREFIX}DB_URL in the "
            f"instance's env file."
        )
