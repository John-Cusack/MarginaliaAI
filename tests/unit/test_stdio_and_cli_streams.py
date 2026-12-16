"""stdout belongs to the MCP transport, and plugin commands run on a base install.

Two regressions this pins, both found by installing base core plus a plugin wheel
in a clean venv:

1. ``research-engine plugin list`` built the whole container, so it died with
   "Local embedding support is not installed" — on the very command an operator
   uses to see whether a plugin is installed.
2. ``serve`` logged to stdout, which is the MCP stdio transport. The client
   reported a JSON-RPC parse error for every log line.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog

from research_engine.cli import plugin as plugin_cli
from research_engine.cli import serve as serve_cli
from research_engine.plugins.activation import PluginActivationManager
from research_engine.runtime import configure_logging


@pytest.fixture(autouse=True)
def _restore_structlog():
    yield
    structlog.reset_defaults()


async def test_plugin_commands_open_only_the_activation_store(monkeypatch) -> None:
    # A named server: the embedded one would be started for real.
    monkeypatch.setenv("RE_DB_URL", "postgresql+asyncpg://eng@db.example/corpus")
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(
        "research_engine.adapters.storage.postgres.engine.build_engine",
        AsyncMock(return_value=engine),
    )
    monkeypatch.setattr(
        "research_engine.composition.build_container",
        AsyncMock(side_effect=AssertionError("plugin commands must not build the container")),
    )

    settings, resources, manager = await plugin_cli._open()

    assert isinstance(manager, PluginActivationManager)
    assert settings.db_url
    await resources.close()
    engine.dispose.assert_awaited_once()


def test_logs_go_to_stderr(capsys) -> None:
    configure_logging(SimpleNamespace(log_format="pretty", log_level="INFO"))

    structlog.get_logger("test").info("settings_loaded")

    captured = capsys.readouterr()
    assert "settings_loaded" in captured.err
    assert captured.out == ""


def test_nothing_logs_to_stdout_before_logging_is_configured() -> None:
    """`settings_loaded` is emitted by load_settings(), before configure_logging()."""
    code = "import structlog, research_engine;structlog.get_logger('test').info('early_line')"
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True
    )

    assert "early_line" in proc.stderr
    assert proc.stdout == ""


def test_serve_prints_to_stderr(capsys) -> None:
    serve_cli.serve(mcp=False)

    captured = capsys.readouterr()
    assert "Only MCP mode" in captured.err
    assert captured.out == ""


def test_a_configuration_error_is_one_line_not_a_traceback(monkeypatch, capsys, tmp_path) -> None:
    """`main` is what the console script runs; Typer alone prints a Rich traceback."""
    from research_engine.cli import main as cli_main

    # The fixture above resets structlog to its library default, which prints
    # to stdout; a real process has the package's import-time stderr config.
    configure_logging(SimpleNamespace(log_format="pretty", log_level="INFO"))
    monkeypatch.setenv("RE_ENV_FILE", str(tmp_path / "moved.env"))
    monkeypatch.setenv("RE_MCP_PROFILE", "reference")
    monkeypatch.setattr(sys, "argv", ["research-engine", "status"])

    with pytest.raises(SystemExit) as exit_info:
        cli_main.main()

    captured = capsys.readouterr()
    assert exit_info.value.code == 2
    # The env-file warning precedes it; the error itself is the last line.
    assert captured.err.rstrip().splitlines()[-1].startswith("error: RE_ENV_FILE")
    assert "Traceback" not in captured.err
    assert captured.out == ""


def test_pretty_logs_carry_no_colour_codes_off_a_terminal(capsys) -> None:
    """Under Claude Desktop stderr is a log file; escape codes there are noise."""
    configure_logging(SimpleNamespace(log_format="pretty", log_level="INFO"))

    structlog.get_logger("test").info("plain_line", key="value")

    captured = capsys.readouterr()
    assert "plain_line" in captured.err
    assert "\x1b[" not in captured.err


def test_the_debug_line_from_loading_settings_is_not_printed_by_default() -> None:
    """Every command used to open with `[debug] settings_loaded`."""
    code = (
        "import structlog, research_engine;"
        "structlog.get_logger('test').debug('too_quiet_to_hear');"
        "structlog.get_logger('test').info('loud_enough')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True
    )

    assert "too_quiet_to_hear" not in proc.stderr
    assert "loud_enough" in proc.stderr


def test_while_serving_only_the_protocol_reaches_stdout() -> None:
    """Whatever a library prints, from Python, native code or a child, goes to stderr.

    pymupdf printed a deprecation notice from `import fitz` while the first PDF
    was being added, and it landed between two JSON-RPC messages.
    """
    code = """
import os, subprocess, sys
from research_engine.runtime import reserved_stdio
with reserved_stdio() as (_, protocol):
    print("from print")
    os.write(1, b"from native code\\n")
    subprocess.run([sys.executable, "-c", "print('from a child')"], check=True)
    protocol.write('{"jsonrpc": "2.0"}\\n')
    protocol.flush()
print("after")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True
    )

    assert proc.stdout.splitlines() == ['{"jsonrpc": "2.0"}', "after"]
    for line in ("from print", "from native code", "from a child"):
        assert line in proc.stderr


def test_while_serving_a_waiting_read_holds_nobody_else_up() -> None:
    """The client's pipe belongs to the protocol; everyone else finds an empty stdin.

    On Windows, `os.fstat(0)` waits for a read already pending on the same
    pipe. Native libraries ask the same question as they load, so the first
    tool call that loaded PyTorch hung the server for good. Elsewhere the
    child process shows it: sharing the pipe, it would wait for the client,
    and take the next message.
    """
    code = """
import os, subprocess, sys, threading, time
from research_engine.runtime import reserved_stdio
with reserved_stdio() as (incoming, outgoing):
    received = []
    reader = threading.Thread(target=lambda: received.append(incoming.readline()))
    reader.start()
    time.sleep(1)
    os.fstat(0)
    subprocess.run([sys.executable, "-c", "import sys; sys.stdin.read()"], check=True)
    outgoing.write("nobody waited\\n")
    outgoing.flush()
    reader.join()
    outgoing.write(received[0])
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    watchdog = threading.Timer(60, proc.kill)
    watchdog.start()
    try:
        assert proc.stdout.readline() == "nobody waited\n"
        proc.stdin.write("the client's message: עברית\n")
        proc.stdin.flush()
        assert proc.stdout.readline() == "the client's message: עברית\n"
        assert proc.wait(timeout=60) == 0
    finally:
        watchdog.cancel()
        proc.kill()
        proc.stdin.close()
        proc.stdout.close()


def test_reading_a_pdf_prints_nothing(tmp_path, capfd) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    from research_engine.modules.pdf_text import PDFTextModule

    path = tmp_path / "a.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "The lamp was trimmed at dusk.")
        document.save(path)
    capfd.readouterr()

    text, _title, _metadata = PDFTextModule._extract(path)  # noqa: SLF001

    assert "trimmed at dusk" in text
    assert capfd.readouterr().out == ""
