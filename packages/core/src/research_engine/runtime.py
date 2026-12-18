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
def reserved_stdio() -> Iterator[tuple[TextIO | None, TextIO | None]]:
    """Keep the real stdin and stdout for the MCP protocol, and nothing else.

    Output: any library may print, and under ``serve`` stdout carries
    JSON-RPC. pymupdf announced a deprecation with a bare ``print`` during the
    first PDF, in the middle of the stream, where a strict client drops the
    connection. Everything but the protocol now goes to stderr.

    Input: a thread waits on stdin for the next message the whole time. On
    Windows every other operation on that pipe queues behind the waiting read,
    even asking what kind of handle it is, which native libraries do as they
    load. The first ``ingest_files`` loaded PyTorch and the server never
    answered again. Everything but the protocol now finds an empty stdin. A
    child process can no longer swallow the client's messages either.

    The descriptors themselves are redirected, so native code and child
    processes are covered as well as Python.

    Yields the streams the transport must use, or a pair of None where these
    are not real files (under a test runner) and its defaults will do.
    """
    try:
        sys.stdout.flush()
        stdin_fd, stdout_fd, stderr_fd = (
            stream.fileno() for stream in (sys.stdin, sys.stdout, sys.stderr)
        )
        protocol_in, protocol_out = os.dup(stdin_fd), os.dup(stdout_fd)
        nothing = os.open(os.devnull, os.O_RDONLY)
    except (OSError, ValueError, AttributeError):
        yield None, None
        return
    os.dup2(nothing, stdin_fd)
    os.close(nothing)
    os.dup2(stderr_fd, stdout_fd)
    incoming = os.fdopen(protocol_in, "r", encoding="utf-8", errors="replace")
    outgoing = os.fdopen(protocol_out, "w", encoding="utf-8")
    try:
        yield incoming, outgoing
    finally:
        # stdin stays as it is: a thread may still be waiting on the original,
        # and on Windows touching it here would hang the exit the same way.
        # The client may already have closed its end of stdout; that is how a
        # session ends.
        with contextlib.suppress(OSError):
            sys.stdout.flush()
            os.dup2(protocol_out, stdout_fd)
        with contextlib.suppress(OSError):
            outgoing.close()


async def run_mcp_server(settings: Settings | None = None) -> None:
    """Start the MCP server."""
    with reserved_stdio() as (incoming, outgoing):
        await _run_mcp_server(settings, incoming, outgoing)


async def _run_mcp_server(
    settings: Settings | None, incoming: TextIO | None, outgoing: TextIO | None
) -> None:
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
        async with stdio_server(
            stdin=anyio.wrap_file(incoming) if incoming else None,
            stdout=anyio.wrap_file(outgoing) if outgoing else None,
        ) as (read_stream, write_stream):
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
