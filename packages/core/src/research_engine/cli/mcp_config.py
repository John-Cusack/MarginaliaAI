"""`research-engine mcp-config` — a client configuration that actually launches.

The documented snippet was ``"command": "research-engine"``. A terminal
resolves that on ``PATH``; Claude Desktop, launched from the Dock or the Start
menu, has a minimal environment and does not, so the server fails with
``spawn research-engine ENOENT`` and the client reports only "disconnected".
This command writes the absolute path of the console script beside the
interpreter that is running it, which exists in every kind of install (venv,
pipx, `uv tool`), and pins the env file the terminal resolved, so the server
reads the same settings the person just checked with `config show`.
"""

from __future__ import annotations

import json
import os
import shutil
import sys

# Typer resolves annotations at runtime to build the options; Path must be
# importable then, not only under TYPE_CHECKING.
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Any

import typer

from research_engine.config.settings import ENV_PREFIX, find_env_file
from research_engine.domain.errors import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Mapping

SERVER_NAME = "research-engine"
CLIENTS = ("claude-desktop", "claude-code")


def launch_command(executable: str | None = None) -> tuple[str, list[str]]:
    """The program and leading arguments that start this installation's CLI.

    The console script beside the interpreter, when there is one; failing that
    the one on ``PATH``; failing that the interpreter itself with ``-m``, which
    always works and never depends on ``PATH``.
    """
    interpreter = Path(executable or sys.executable)
    script_name = f"{SERVER_NAME}.exe" if os.name == "nt" else SERVER_NAME
    script = interpreter.with_name(script_name)
    if script.is_file():
        return str(script), []
    found = shutil.which(SERVER_NAME)
    if found:
        return found, []
    return str(interpreter), ["-m", "research_engine.cli.main"]


def launch_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Settings the client must hand the server because it inherits none of ours.

    The env file this process resolved is pinned by path: the client starts the
    server from its own working directory, where the walk-up finds nothing, and
    an explicit path is read wherever the server starts. A moved data directory
    is carried the same way.
    """
    environ = os.environ if environ is None else environ
    env: dict[str, str] = {}
    resolution = find_env_file()
    if resolution.path is not None:
        env[f"{ENV_PREFIX}ENV_FILE"] = str(resolution.path)
    data_dir = environ.get(f"{ENV_PREFIX}DATA_DIR")
    if data_dir:
        env[f"{ENV_PREFIX}DATA_DIR"] = data_dir
    return env


def server_entry(
    *, executable: str | None = None, environ: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """One ``mcpServers`` entry, as both Claude clients read it."""
    command, args = launch_command(executable)
    entry: dict[str, Any] = {"command": command, "args": [*args, "serve"]}
    env = launch_env(environ)
    if env:
        entry["env"] = env
    return entry


def claude_desktop_config_path(
    platform: str = sys.platform,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Where Claude Desktop reads ``claude_desktop_config.json`` on this platform."""
    environ = os.environ if environ is None else environ
    home = home or Path.home()
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if platform.startswith("win"):
        appdata = environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def claude_desktop_log_path(
    platform: str = sys.platform,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Where Claude Desktop writes this server's stderr: ``mcp-server-<name>.log``.

    The engine itself logs to stderr and keeps no file; under Claude Desktop
    stderr is this file, named after the ``mcpServers`` key `mcp-config`
    writes. The place to look when the server misbehaves and no terminal was
    involved.
    """
    environ = os.environ if environ is None else environ
    home = home or Path.home()
    name = f"mcp-server-{SERVER_NAME}.log"
    if platform == "darwin":
        return home / "Library" / "Logs" / "Claude" / name
    if platform.startswith("win"):
        appdata = environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Claude" / "logs" / name
    return home / ".config" / "Claude" / "logs" / name


def write_client_config(path: Path, entry: dict[str, Any]) -> Path | None:
    """Add or replace the server entry in a client config file; keep a backup.

    Returns the backup's path when a file was there to back up. Other servers
    in the file are untouched.

    Raises:
        ConfigurationError: the file exists and is not JSON; it is left alone.
    """
    data: dict[str, Any] = {}
    backup: Path | None = None
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise ConfigurationError(
                f"{path} is not valid JSON (line {exc.lineno}: {exc.msg}); fix or "
                f"move it, or add the printed entry by hand."
            ) from exc
        if not isinstance(data, dict):
            raise ConfigurationError(f"{path} does not hold a JSON object.")
        backup = path.with_name(path.name + ".bak")
        shutil.copyfile(path, backup)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ConfigurationError(f'{path}: "mcpServers" is not a JSON object.')
    servers[SERVER_NAME] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return backup


def mcp_config_command(
    client: str = typer.Option("claude-desktop", "--client", help="claude-desktop or claude-code."),
    write: bool = typer.Option(
        False, "--write", help="Write the entry into Claude Desktop's config file."
    ),
    path: Path | None = typer.Option(
        None, "--path", help="Config file to write, instead of the client's default."
    ),
) -> None:
    """Print, or write, the MCP client configuration for this installation.

    The entry names this installation's own `research-engine` by absolute path,
    so a client that starts it without your shell's PATH still finds it, and
    pins the settings file this command resolved.
    """
    if client not in CLIENTS:
        typer.echo(f"--client must be one of: {', '.join(CLIENTS)}", err=True)
        raise typer.Exit(code=2)

    entry = server_entry()

    if client == "claude-code":
        if write:
            typer.echo("Claude Code registers servers itself; run the command below.", err=True)
        payload = json.dumps(entry)
        typer.echo("Run this once, then start a new Claude Code session:\n")
        typer.echo(f"  claude mcp add-json --scope user {SERVER_NAME} '{payload}'")
        return

    target = path or claude_desktop_config_path()
    snippet = json.dumps({"mcpServers": {SERVER_NAME: entry}}, indent=2)
    if not write:
        typer.echo(snippet)
        typer.echo(f"\nAdd this to {target}", err=True)
        typer.echo("or run again with --write to have it added.", err=True)
        return

    backup = write_client_config(target, entry)
    typer.echo(f"Wrote the {SERVER_NAME} entry to {target}")
    if backup is not None:
        typer.echo(f"The previous file is kept at {backup}")
    typer.echo("Quit and reopen Claude Desktop; the server appears under its tools.")
