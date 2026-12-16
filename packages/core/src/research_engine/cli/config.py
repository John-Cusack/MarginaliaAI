"""`research-engine config` — write the user's config file, and show how it resolved."""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

import typer

config_app = typer.Typer(no_args_is_help=True)

_TEMPLATE = """\
# MarginaliaAI settings. Written by `research-engine config init` on {today}.
# Every setting is an RE_ variable; `research-engine config show --all` lists
# them with their current values. Lines starting with # are ignored.

# Anthropic API key, used by the extraction and claim tools, which call an LLM.
# Search, reading and quote verification need no key.
{api_key_line}

# PostgreSQL. Leave this unset and the engine runs its own PostgreSQL under
# the data directory. Set it to use a server you run: a Docker container, or a
# machine on your network.
{db_url_line}

# Where searches and reranking run. The defaults run on this computer and
# download two models (about 4.6 GB) the first time they are needed. Reranking
# on a CPU is slow; set RE_RERANKER_PROVIDER=none to skip it.
# RE_EMBEDDING_PROVIDER=local_bge
# RE_RERANKER_PROVIDER=local_bge

# The folder the assistant may add files from, through its ingest_files tool.
# Drop books there and ask for them to be added. Several folders are separated
# by ":" on macOS and Linux and by ";" on Windows. The terminal command
# `research-engine ingest` is not limited to it.
RE_INGEST_DIRS={ingest_dir}

# Which tools the assistant sees. `assistant` is search, read, cite and add
# files, 15 tools plus any enabled plugin's. Leave it unset for every tool,
# including the research workbench (claims, extraction, works).
RE_MCP_PROFILE=assistant

# Log detail: DEBUG, INFO or WARNING.
# RE_LOG_LEVEL=INFO
"""


@config_app.command("init")
def init(
    db_url: str | None = typer.Option(
        None,
        "--db-url",
        help="A PostgreSQL you run yourself. Leave out to use the embedded one.",
    ),
    force: bool = typer.Option(False, "--force", help="Replace an existing file."),
) -> None:
    """Write the per-user config file, ~/.research-engine/.env.

    An installed engine is started by an MCP client from a working directory
    that is not yours, so a `.env` beside your files is never found. This file
    is read from wherever the engine starts. Asks for the Anthropic API key at
    a terminal; nothing is written to the command line or shell history.
    """
    from research_engine.config.settings import user_env_file

    target = user_env_file()
    if target.exists() and not force:
        typer.echo(f"{target} already exists. Use --force to replace it.", err=True)
        typer.echo("To see what it sets: research-engine config show", err=True)
        raise typer.Exit(code=1)

    api_key = ""
    if sys.stdin.isatty() and sys.stdout.isatty():
        api_key = typer.prompt(
            "Anthropic API key (Enter to leave unset)",
            default="",
            hide_input=True,
            show_default=False,
        ).strip()

    from research_engine.config.settings import default_ingest_dir

    ingest_dir = default_ingest_dir()
    body = _TEMPLATE.format(
        today=date.today().isoformat(),
        ingest_dir=ingest_dir,
        api_key_line=f"RE_ANTHROPIC_API_KEY={api_key}" if api_key else "# RE_ANTHROPIC_API_KEY=",
        db_url_line=f"RE_DB_URL={db_url}"
        if db_url
        else "# RE_DB_URL=postgresql+asyncpg://user:password@host:5432/research_engine",
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    if os.name != "nt":
        # It may hold a key: readable by its owner alone.
        os.chmod(target, 0o600)

    typer.echo(f"Wrote {target}")
    if not api_key:
        typer.echo("No API key set; search and reading work without one.")
    try:
        ingest_dir.mkdir(parents=True, exist_ok=True)
        typer.echo(f"Files for the assistant to add go in {ingest_dir}")
    except OSError as exc:
        typer.echo(
            f"Could not create {ingest_dir} ({exc}); set RE_INGEST_DIRS to a folder that exists."
        )

    _offer_models(interactive=sys.stdin.isatty() and sys.stdout.isatty())

    typer.echo(
        "\nNext: connect an MCP client.\n"
        "  research-engine mcp-config --write    # Claude Desktop\n"
        "  research-engine mcp-config --client claude-code"
    )


def _offer_models(*, interactive: bool) -> None:
    """Fetch the search models now, with consent, rather than during the first ingest."""
    from research_engine.adapters.inference import models
    from research_engine.cli.models import local_inference_installed, local_targets, pull_models
    from research_engine.config import load_settings
    from research_engine.installation import NO_LOCAL_INFERENCE, extra_fix, pytorch_available

    settings = load_settings()
    missing = [(name, kind) for name, kind in local_targets(settings) if not models.is_cached(name)]
    if not missing:
        return
    sizes = ", ".join(f"{name} ({models.download_size(name)})" for name, _ in missing)
    if not pytorch_available():
        typer.echo(f"\n{NO_LOCAL_INFERENCE}.")
        return
    if not local_inference_installed():
        typer.echo(
            f"\nSearch models not downloaded: {sizes}. They need the local-inference "
            f"extra: {extra_fix('local-inference')}, then "
            "`research-engine models pull`."
        )
        return
    if not interactive:
        typer.echo(f"\nSearch models not downloaded: {sizes}. Run `research-engine models pull`.")
        return
    if typer.confirm(f"\nDownload the search models now? {sizes}", default=True):
        pull_models(settings)
    else:
        typer.echo(
            "Skipped. `research-engine models pull` fetches them later; the first ingest would too."
        )


_SOURCE_ORDER = {"override": 0, "environment": 1, "env file": 2, "default": 3}


@config_app.command("paths")
def paths() -> None:
    """Print where this installation keeps things, and how large they are.

    Settings, database, models, the ingest folders, and the two Claude Desktop
    files that refer to this server. Read it before moving or removing
    anything: after `research-engine db stop`, these are all there is to
    delete, and `backup create` first keeps the corpus.
    """
    from sqlalchemy.engine import make_url

    from research_engine.adapters.inference.models import cached_size_bytes, format_bytes
    from research_engine.cli.mcp_config import claude_desktop_config_path, claude_desktop_log_path
    from research_engine.config.settings import Settings, find_env_file, user_env_file

    resolution = find_env_file(warn=False)
    settings = Settings(_env_file=resolution.path)  # type: ignore[arg-type]
    rows: list[tuple[str, str, str]] = []

    if resolution.path is not None:
        rows.append(("settings", str(resolution.path), resolution.reason))
    else:
        rows.append(
            ("settings", str(user_env_file()), "not written yet: research-engine config init")
        )

    if settings.database_is_embedded:
        db_dir = settings.resolved_db_dir
        if db_dir.exists():
            note = f"embedded PostgreSQL, {format_bytes(_dir_size(db_dir))} on disk"
        else:
            note = "embedded PostgreSQL, created by the first command that needs it"
        rows.append(("database", str(db_dir), note))
    else:
        shown = make_url(settings.db_url).render_as_string(hide_password=True)
        rows.append(
            ("database", shown, "a server you run (RE_DB_URL); none of it is on this computer")
        )

    rows.append(
        (
            "data directory",
            str(settings.data_dir),
            "settings, the embedded database and plugin state live under it",
        )
    )
    for folder in settings.resolved_ingest_dirs:
        state = (
            "exists" if folder.is_dir() else "does not exist yet (config init creates the default)"
        )
        rows.append(("ingest folder", str(folder), state))

    notes = []
    for name in (settings.embedding_model, settings.reranker_model):
        size = cached_size_bytes(name)
        notes.append(f"{name} {format_bytes(size)}" if size else f"{name} not downloaded")
    rows.append(("models", _models_cache_dir(), "; ".join(notes)))

    rows.append(
        (
            "Claude Desktop",
            str(claude_desktop_config_path()),
            "its settings; `research-engine mcp-config --write` adds this server there",
        )
    )
    rows.append(
        (
            "server log",
            str(claude_desktop_log_path()),
            "this server's output when Claude Desktop runs it (a terminal shows it directly)",
        )
    )

    width = max(len(label) for label, _, _ in rows)
    for label, where, note in rows:
        typer.echo(f"{label.ljust(width)}  {where}")
        typer.echo(f"{' ' * width}  {note}")


def _dir_size(path: Path) -> int:
    """Bytes under ``path``; unreadable entries count as nothing."""
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total += _dir_size(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _models_cache_dir() -> str:
    """The Hugging Face cache the models download into, or why there is none."""
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
    except ImportError:
        return "(no models can be downloaded: the local-inference extra is not installed)"
    return str(HF_HUB_CACHE)


@config_app.command("show")
def show(
    all_settings: bool = typer.Option(
        False, "--all", "-a", help="Include settings still on their default value."
    ),
) -> None:
    """Print every setting, its value, and where that value came from.

    Configuration that silently fails to load is worse than configuration that is
    absent: an unset spend ceiling reads as protection. This says which file was
    read, whether it existed, and which values actually came from it.
    """
    from research_engine.config.settings import (
        Settings,
        describe_settings,
        find_env_file,
    )

    resolution = find_env_file()
    settings = Settings(_env_file=resolution.path)  # type: ignore[arg-type]
    reports = describe_settings(settings, resolution)

    if resolution.path is None:
        typer.echo(f"env file: (none) — {resolution.reason}")
        typer.echo(
            "         Settings come from environment variables and defaults only.\n"
            "         Set RE_ENV_FILE=/path/to/.env to point at one explicitly."
        )
    else:
        typer.echo(f"env file: {resolution.path}  ({resolution.reason})")
    if settings.database_is_embedded:
        typer.echo(
            f"database: embedded PostgreSQL in {settings.resolved_db_dir}\n"
            "          Set RE_DB_URL to use a server you run instead."
        )
    else:
        from sqlalchemy.engine import make_url

        typer.echo(f"database: {make_url(settings.db_url).render_as_string(hide_password=True)}")
    typer.echo("")

    shown = [r for r in reports if all_settings or r.source != "default"]
    if not shown:
        typer.echo("Every setting is on its default value. Use --all to list them.")
        return

    shown.sort(key=lambda r: (_SOURCE_ORDER.get(r.source, 9), r.name))

    name_w = max(len(r.name) for r in shown)
    value_w = min(max(len(r.value) for r in shown), 60)

    typer.echo(f"{'SETTING'.ljust(name_w)}  {'VALUE'.ljust(value_w)}  SOURCE")
    typer.echo(f"{'-' * name_w}  {'-' * value_w}  {'-' * 11}")
    for r in shown:
        value = r.value if len(r.value) <= value_w else r.value[: value_w - 1] + "…"
        typer.echo(f"{r.name.ljust(name_w)}  {value.ljust(value_w)}  {r.source}")

    if not all_settings:
        hidden = len(reports) - len(shown)
        if hidden:
            typer.echo(f"\n{hidden} setting(s) on defaults — use --all to show them.")
