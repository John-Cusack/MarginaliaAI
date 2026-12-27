"""Follow the README's Quick Start on this machine, as someone new to it would.

    uv build packages/core --wheel -o dist
    python tools/readme-smoke/smoke.py dist/*.whl --python 3.13 --work /tmp/smoke

Installs the wheel with `uv tool install`, writes the settings file and the
Claude Desktop entry, starts the server from that entry, adds a PDF, finds it,
verifies a quotation, stops the database from under the running server, and
adds a plugin with the command the engine prints. The unit suite runs against
the locked dependencies of a checkout; this runs against whatever PyPI serves
today, on the Python and platform given, which is what a new person gets.

A change here can need an SDK that is not on PyPI yet. ``--sdk`` names the SDK
wheel built from the same checkout, and it is used only while PyPI does not
serve that version. Once PyPI does, PyPI's copy is installed, so a change to
the SDK without a new version number fails here as it would for a new person.

Everything goes under ``--work``, the home directory included. The search
models are not downloaded, so searches here match keywords. ``--models``
downloads them, 4.3 GB, and searches by meaning with both.

Standard library only: it must run before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import queue
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

WINDOWS = os.name == "nt"
INTEL_MAC = sys.platform == "darwin" and platform.machine() == "x86_64"
QUOTE = "Fog signals were sounded by hand every ninety seconds"
OTHER = "The dough rested overnight beneath a damp linen cloth"
# Shares no word with QUOTE, so only its meaning can find it.
MEANING = "warning ships about the coast in bad weather"

# Python imports this by name at startup. A hung server then shows where every
# thread is, in the job's log, without anything installed to look inside it.
STACKS = "import faulthandler; faulthandler.dump_traceback_later(200, exit=False)\n"

MAKE_PDF = """
import sys, pymupdf
document = pymupdf.open()
document.new_page().insert_text((72, 72), sys.argv[2])
document.save(sys.argv[1])
"""


def say(text: str) -> None:
    print(f"\n=== {text}", flush=True)


def check(condition: object, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print(f"ok: {message}", flush=True)


def on_pypi(wheel: Path) -> bool:
    """Whether PyPI already serves the version this wheel was built as."""
    name, version = wheel.name.split("-")[:2]
    url = f"https://pypi.org/pypi/{name.replace('_', '-')}/json"
    with urllib.request.urlopen(url, timeout=60) as answer:
        return bool(json.load(answer)["releases"].get(version))


def output(*command: str) -> list[str]:
    done = subprocess.run(command, stdout=subprocess.PIPE, text=True, timeout=300)
    return [line.strip() for line in done.stdout.splitlines() if line.strip()]


def check_nothing_prompts(installed: Path) -> None:
    """What makes a firewall, Gatekeeper or SmartScreen ask, while the server runs.

    A firewall asks about a port open to other computers. The other two ask
    about files a browser marked as downloaded. The README says there is
    neither; this looks.
    """
    if WINDOWS:
        shell = ("powershell", "-NoProfile", "-Command")
        ports = output(
            *shell,
            "$ids = (Get-Process postgres).Id; Get-NetTCPConnection -State Listen | "
            "Where-Object { $ids -contains $_.OwningProcess } | ForEach-Object LocalAddress",
        )
        check(ports and set(ports) <= {"127.0.0.1", "::1"}, f"the database is local only: {ports}")
        marked = output(
            *shell,
            f"Get-ChildItem -Recurse -File -Include *.exe,*.dll,*.pyd '{installed}' | "
            "Get-Item -Stream Zone.Identifier -ErrorAction SilentlyContinue | "
            "ForEach-Object FileName",
        )
        check(not marked, "SmartScreen has nothing to ask about: no file is marked")
    elif sys.platform == "darwin":
        check(output("pgrep", "-x", "postgres"), "the database is running")
        ports = output("lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-a", "-c", "postgres", "-Fn")
        check(not ports, f"the database opens no network port: {ports}")
        marked = output("find", str(installed), "-xattrname", "com.apple.quarantine")
        check(not marked, "Gatekeeper has nothing to ask about: no file is quarantined")


class Server:
    """The MCP server over raw stdio. Any line on stdout that is not JSON is a failure."""

    def __init__(self, entry: dict, env: dict[str, str]) -> None:
        self.process = subprocess.Popen(
            [entry["command"], *entry["args"]],
            env={**env, **entry["env"]},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message: dict) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict, timeout: float = 240) -> dict:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        while True:
            try:
                line = self.lines.get(timeout=timeout)
            except queue.Empty:
                self.process.kill()
                raise SystemExit(
                    f"FAILED: no answer to {method} in {timeout:.0f} s; its threads are above"
                ) from None
            if line is None:
                raise SystemExit(f"FAILED: the server exited during {method}")
            try:
                message = json.loads(line)
            except ValueError:
                raise SystemExit(f"FAILED: not JSON-RPC on stdout: {line!r}") from None
            if message.get("id") == self.next_id:
                if "error" in message:
                    raise SystemExit(f"FAILED: {method}: {message['error']}")
                return message["result"]

    def call(self, tool: str, arguments: dict) -> dict:
        started = time.monotonic()
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        text = result["content"][0]["text"]
        print(f"{tool}, {time.monotonic() - started:.1f} s: {text[:400]}", flush=True)
        return json.loads(text)

    def close(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            raise SystemExit("FAILED: the server did not exit when its client left") from None


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser()
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--sdk", type=Path, help="the SDK wheel, used until PyPI has its version")
    parser.add_argument("--python", default="3.13")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--models", action="store_true", help="download and use the real models")
    args = parser.parse_args()

    work = args.work.resolve()
    home = work / "home"
    (home / "Documents").mkdir(parents=True)
    uv_env = {
        **os.environ,
        "UV_TOOL_DIR": str(work / "tools"),
        "UV_TOOL_BIN_DIR": str(work / "bin"),
    }
    if args.sdk and on_pypi(args.sdk):
        print(f"{args.sdk.name}: PyPI has this version, so PyPI's copy is used", flush=True)
    elif args.sdk:
        print(f"{args.sdk.name}: not on PyPI yet, so this build is used", flush=True)
        uv_env["UV_FIND_LINKS"] = str(args.sdk.resolve().parent)
    env = {k: v for k, v in uv_env.items() if not k.startswith("RE_")}
    env.update(HOME=str(home), USERPROFILE=str(home), HF_HOME=str(work / "hf"))
    env.update(APPDATA=str(home / "AppData" / "Roaming"))
    if not args.models:
        env["HF_HUB_OFFLINE"] = "1"
    environment = work / "tools" / "marginalia-ai"
    python = environment / ("Scripts/python.exe" if WINDOWS else "bin/python")
    engine = str(work / "bin" / ("research-engine.exe" if WINDOWS else "research-engine"))

    def run(*command: str) -> str:
        print("$", " ".join(command), flush=True)
        done = subprocess.run(
            command,
            env=env,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1500,
        )
        print(done.stdout, flush=True)
        check(done.returncode == 0, f"{Path(command[0]).stem} {' '.join(command[1:3])} exits 0")
        return done.stdout

    say(f"uv tool install, Python {args.python} on {sys.platform} {platform.machine()}")
    wheel = f"marginalia-ai[local-inference,documents] @ {args.wheel.resolve().as_uri()}"
    subprocess.run(
        ["uv", "tool", "install", "--python", args.python, wheel], env=uv_env, check=True
    )
    version = "import sys; print('%d.%d' % sys.version_info[:2])"
    check(run(str(python), "-c", version).strip() == args.python, "it runs on the Python asked for")
    has_torch = subprocess.run([str(python), "-c", "import sentence_transformers"], env=env)
    check((has_torch.returncode == 0) != INTEL_MAC, "PyTorch is there, except on an Intel Mac")

    say("the settings file and the Claude Desktop entry")
    run(engine, "config", "init")
    run(engine, "mcp-config", "--write")
    config = next(home.rglob("claude_desktop_config.json"))
    entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["research-engine"]
    if args.models:
        run(engine, "models", "pull")
        run(engine, "doctor", "--no-corpus", "--verbose")  # times an embedding
        # The default on a CPU is to skip this one; with a GPU it runs.
        env["RE_RERANKER_PROVIDER"] = "local_bge"
    else:
        run(engine, "doctor", "--quick", "--no-corpus")

    say("a book in the folder, added and found through the server")
    folder = home / "Documents" / "Marginalia"
    check(folder.is_dir(), "config init made the folder for books")
    for name, text in (("lighthouse.pdf", QUOTE), ("bread.pdf", OTHER)):
        subprocess.run([str(python), "-c", MAKE_PDF, str(folder / name), text], check=True)
    (work / "stacks").mkdir()
    (work / "stacks" / "sitecustomize.py").write_text(STACKS, encoding="utf-8")
    server = Server(entry, {**env, "PYTHONPATH": str(work / "stacks")})
    client = {"name": "readme-smoke", "version": "1"}
    server.request(
        "initialize",
        {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": client},
    )
    server.send({"method": "notifications/initialized"})
    tools = {tool["name"] for tool in server.request("tools/list", {})["tools"]}
    check(
        {"ingest_files", "find_passages", "verify_quote"} <= tools, "the assistant tools are listed"
    )

    added = server.call("ingest_files", {"paths": [str(folder)], "wait_seconds": 110})
    check(added["status"] == "ok" and added["totals"]["added"] == 2, "the PDFs are added")
    found = server.call("find_passages", {"query": "fog signals ninety seconds", "k": 1})
    check(QUOTE in " ".join(found["hits"][0]["text"].split()), "a search finds its text")
    check(server.call("verify_quote", {"text": QUOTE})["verified"], "a true quotation verifies")
    wrong = QUOTE.replace("by hand", "by steam")
    check(not server.call("verify_quote", {"text": wrong})["verified"], "an altered one does not")

    if args.models:
        check(added["totals"]["passages_without_vectors"] == 0, "every passage has its vector")
        for _ in range(2):  # the first loads the reranker, the second is what a search costs
            found = server.call("find_passages", {"query": MEANING, "k": 2})
        check(not found.get("degraded"), "both models answer the search")
        check(QUOTE in " ".join(found["hits"][0]["text"].split()), "meaning alone finds the text")

    say("what would make the system ask permission")
    check_nothing_prompts(environment)

    say("db stop, with the server still running")
    check("Stopped the embedded PostgreSQL" in run(engine, "db", "stop"), "the database stops")
    server.close()

    say("a plugin, installed with the command the engine prints")
    script = (
        "from research_engine.installation import plugin_command; print(plugin_command('history'))"
    )
    command = run(str(python), "-c", script).strip()
    subprocess.run(command, shell=True, env=uv_env, check=True)
    run(str(python), "-c", "import pymupdf")
    check(run(str(python), "-c", version).strip() == args.python, "it is still on that Python")
    check("history" in run(engine, "plugin", "list"), "the plugin is there, beside the extras")
    print("\nThe README's steps work here.")


if __name__ == "__main__":
    main()
