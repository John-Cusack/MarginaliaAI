"""Typer CLI app root."""

from __future__ import annotations

import sys

import typer
from sqlalchemy.engine import make_url

from research_engine.domain.errors import ConfigurationError

app = typer.Typer(
    name="research-engine",
    help="Corpus Engine — turn a personal library into a research superpower.",
    no_args_is_help=True,
)


@app.callback()
def _root() -> None:
    """Configure logging for every command, not only `serve`.

    `RE_LOG_LEVEL` and `RE_LOG_FORMAT` otherwise applied to the MCP server
    alone, and every other command logged at structlog's defaults. Settings
    that fail to load are not an error here: the command about to run will
    raise the same error, with the handling `main` gives it.
    """
    from research_engine.config.settings import Settings, find_env_file
    from research_engine.runtime import configure_logging

    try:
        # Quietly: the command's own `load_settings` warns about a missing
        # file and runs the deployment guard; doing both here would say
        # everything twice.
        settings = Settings(_env_file=find_env_file(warn=False).path)  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001 - the command itself reports it
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
    configure_logging(settings)


# Import and register subcommands
from research_engine.cli.backup import backup_app
from research_engine.cli.config import config_app
from research_engine.cli.database import database_app
from research_engine.cli.dilemma import dilemma_app
from research_engine.cli.doctor import doctor_app
from research_engine.cli.embed_server import embed_server_app
from research_engine.cli.embeddings import embeddings_app
from research_engine.cli.eval import eval_app
from research_engine.cli.extraction import extraction_app
from research_engine.cli.ingest import ingest_app
from research_engine.cli.mcp_config import mcp_config_command
from research_engine.cli.models import models_app
from research_engine.cli.plugin import plugin_app
from research_engine.cli.reindex import reindex_app
from research_engine.cli.search import search_command
from research_engine.cli.serve import serve_app
from research_engine.cli.tool import tool_app
from research_engine.cli.usage import usage_app
from research_engine.cli.verify import verify_quote_command
from research_engine.cli.work import work_app

app.add_typer(ingest_app, name="ingest", help="Ingest documents into the corpus.")
app.add_typer(work_app, name="work", help="Verify, cite, and render created works.")
app.command("search", help="Search the corpus.")(search_command)
app.command("verify-quote", help="Check a quotation against its source.")(verify_quote_command)
app.add_typer(plugin_app, name="plugin", help="Manage plugins.")
app.add_typer(serve_app, name="serve", help="Start the MCP server.")
app.command("mcp-config", help="Print or write the MCP client configuration.")(mcp_config_command)
app.add_typer(backup_app, name="backup", help="Backup and restore.")
app.add_typer(config_app, name="config", help="Inspect configuration.")
app.add_typer(database_app, name="db", help="Manage the database schema.")
app.add_typer(doctor_app, name="doctor", help="Check the corpus against its invariants.")
app.add_typer(embeddings_app, name="embeddings", help="Embedding coverage and repair.")
app.add_typer(models_app, name="models", help="Download and inspect the local models.")
app.add_typer(embed_server_app, name="embed-server", help="Serve embedding and reranking from this machine's GPU.")
app.add_typer(eval_app, name="eval", help="Measure retrieval quality.")
app.add_typer(usage_app, name="usage", help="Report LLM spend.")
app.add_typer(reindex_app, name="reindex", help="Re-chunk and re-anchor the corpus.")
app.add_typer(extraction_app, name="extraction", help="Register extraction schemas.")
app.add_typer(tool_app, name="tool", help="Run a core or plugin tool from the shell.")
app.add_typer(dilemma_app, name="dilemma", help="Find contradictions and dilemmas in a tradition's texts.")



def _display_db_url(value: str) -> str:
    """Render connection identity without exposing its credential."""
    return make_url(value).render_as_string(hide_password=True)

@app.command()
def status():
    """Show engine status and statistics."""
    import asyncio
    asyncio.run(_status())


async def _status():
    from research_engine.composition import build_container
    from research_engine.config import load_settings

    settings = load_settings()
    container = await build_container(settings)
    try:
        doc_count = await container.docs.count()
        passage_count = await container.passages.count()
        entity_count = await container.entities.count()

        typer.echo(f"Documents:  {doc_count}")
        typer.echo(f"Passages:   {passage_count}")
        typer.echo(f"Entities:   {entity_count}")
        typer.echo(f"LLM model:  {settings.default_llm_model}")
        typer.echo(f"Embedding:  {settings.embedding_model}")
        typer.echo(f"Database:   {container.database.describe()}")

        plugins = container.plugin_loader.loaded_plugins
        if plugins:
            typer.echo(f"Plugins:    {', '.join(plugins.keys())}")
        else:
            typer.echo("Plugins:    (none)")
    finally:
        await container.close()


def main() -> None:
    """The console script: a configuration error is one line, not a traceback.

    `ConfigurationError` is the engine telling the person what to change: an
    extra to install, a variable to set, a database to upgrade. Typer would
    otherwise print it under a forty-line Rich traceback, which is where a
    first-time user stops reading.
    """
    try:
        app()
    except ConfigurationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
