"""Runtime entrypoint for the research engine."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, TextIO

import anyio
import structlog

from research_engine.composition import build_container
from research_engine.config import Settings, load_settings

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = structlog.get_logger()


def configure_logging(settings: Settings) -> None:
    """Configure structured logging, writing to stderr.

    stderr, not structlog's default stdout: under ``serve`` stdout *is* the MCP
    stdio transport, so a log line lands in the middle of the JSON-RPC stream. A
    tolerant client reports a parse error per line and carries on; a strict one
    drops the connection.
    """
    structlog.configure(
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            # Colour only for a person at a terminal. Under Claude Desktop
            # stderr is a log file, and escape codes there are noise.
            structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
            if settings.log_format == "pretty"
            else structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, settings.log_level.upper(), logging.INFO)
        ),
    )


@contextmanager
def reserved_stdout() -> Iterator[TextIO | None]:
    """Keep the real stdout for the MCP protocol; everything else goes to stderr.

    Under ``serve`` stdout carries JSON-RPC, and any library may print. One
    did: pymupdf announces a deprecation with a bare ``print`` during the
    first PDF, in the middle of the stream, where a strict client drops the
    connection. Fixing that import fixes one line of one library; this takes
    the pipe away from all of them. The file descriptor itself is redirected,
    so native code and child processes are covered as well as ``print``.

    Yields the stream the transport must write to, or None where stdout is not
    a real file (under a test runner) and the transport's default will do.
    """
    try:
        sys.stdout.flush()
        protocol_fd = os.dup(sys.stdout.fileno())
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        yield None
        return
    protocol = os.fdopen(protocol_fd, "w", encoding="utf-8")
    try:
        yield protocol
    finally:
        # The client may already have closed its end; that is how a session ends.
        with contextlib.suppress(OSError):
            sys.stdout.flush()
            os.dup2(protocol_fd, sys.stdout.fileno())
        with contextlib.suppress(OSError):
            protocol.close()


async def run_mcp_server(settings: Settings | None = None) -> None:
    """Start the MCP server."""
    with reserved_stdout() as protocol:
        await _run_mcp_server(settings, protocol)


async def _run_mcp_server(settings: Settings | None, protocol: TextIO | None) -> None:
    settings = settings or load_settings()
    configure_logging(settings)

    from research_engine.mcp.instructions import server_instructions
    from research_engine.mcp.server import build_mcp_server

    container = await build_container(settings)
    try:
        await _warn_idle_plugins(container)
        server = build_mcp_server(
            container, instructions=await server_instructions(container)
        )
        # MCP stdio transport
        from mcp.server.stdio import stdio_server
        stdout = anyio.wrap_file(protocol) if protocol is not None else None
        async with stdio_server(stdout=stdout) as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await container.close()


async def _warn_idle_plugins(container: Any) -> None:
    """One warning per installed plugin that is not serving tools, with the command.

    The loader logs what it loads; what it leaves out was silent, and "the
    plugin's tools are missing" is the first thing a person notices.
    """
    from research_engine.plugins.activation import idle_plugins_for

    try:
        idle = await idle_plugins_for(container)
    except Exception as exc:  # noqa: BLE001 - a startup note must not stop the server
        logger.debug("plugin_inventory_failed", error=str(exc))
        return
    for plugin in idle:
        logger.warning(
            "plugin_installed_not_running",
            plugin=plugin.plugin_id,
            state=plugin.state,
            reason=plugin.reason,
            fix=plugin.fix,
        )


def main() -> None:
    """CLI-invokable entrypoint."""
    asyncio.run(run_mcp_server())


if __name__ == "__main__":
    main()
