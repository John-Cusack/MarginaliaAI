"""How this copy of the engine was installed, and so how to add something to it.

"Install the missing piece" is a different command for each installer. The
README recommends `uv tool install`, whose environment holds no pip at all:
there, `pip install marginalia-ai-plugin-history` lands in some other Python,
reports success and changes nothing. `uv tool install` in turn replaces the
whole list of what the tool environment holds, so a command that names only
the new piece would remove the extras already there. Every message that tells
someone what to install asks this module for the words.
"""

from __future__ import annotations

import platform
import sys
import tomllib
from pathlib import Path
from typing import Any, Literal

DISTRIBUTION = "marginalia-ai"

Installer = Literal["uv-tool", "pipx", "pip"]

#: Extras that need PyTorch, which has no current build for Intel Macs.
_TORCH_EXTRAS = frozenset({"local-inference", "embed-server", "document-ai", "full"})

NO_PYTORCH = (
    "PyTorch is not available for Macs with an Intel processor, so it cannot be "
    "installed on this computer"
)
NO_LOCAL_INFERENCE = (
    f"{NO_PYTORCH}, and searches here match keywords only. To search by meaning, "
    "set RE_EMBEDDING_PROVIDER=remote_api and RE_INFERENCE_BASE_URL to another "
    "computer running `research-engine embed-server`"
)


def installer(prefix: Path | None = None) -> Installer:
    """Which tool owns this environment, read from the marker file it leaves."""
    prefix = prefix or Path(sys.prefix)
    if (prefix / "uv-receipt.toml").is_file():
        return "uv-tool"
    if (prefix / "pipx_metadata.json").is_file():
        return "pipx"
    return "pip"


def pytorch_available(system: str | None = None, machine: str | None = None) -> bool:
    """False on Intel Macs, where the last PyTorch is too old to load the models."""
    return (system or sys.platform, machine or platform.machine()) != ("darwin", "x86_64")


def extra_fix(extra: str, prefix: Path | None = None) -> str:
    """The command that adds ``marginalia-ai[extra]`` here, or why there is none."""
    if extra in _TORCH_EXTRAS and not pytorch_available():
        return NO_LOCAL_INFERENCE if extra == "local-inference" else NO_PYTORCH
    return _install_command(f"{DISTRIBUTION}[{extra}]", prefix)


def plugin_command(plugin_id: str, prefix: Path | None = None) -> str:
    """The command that installs a published plugin beside the engine."""
    return _install_command(f"{DISTRIBUTION}-plugin-{plugin_id}", prefix)


def _install_command(requirement: str, prefix: Path | None) -> str:
    prefix = prefix or Path(sys.prefix)
    kind = installer(prefix)
    is_extra = requirement.startswith(f"{DISTRIBUTION}[")
    if kind == "uv-tool":
        return _uv_tool_command(requirement, prefix, is_extra=is_extra)
    if kind == "pipx":
        # `inject` records a plugin for later upgrades. The engine itself is
        # already in the environment, so an extra goes through its pip.
        if is_extra:
            return f'pipx runpip {prefix.name} install "{requirement}"'
        return f"pipx inject {prefix.name} {requirement}"
    return f"python -m pip install {_quoted(requirement)}"


def _uv_tool_command(requirement: str, prefix: Path, *, is_extra: bool) -> str:
    """``uv tool install`` with everything the environment holds, plus one thing."""
    try:
        receipt = tomllib.loads((prefix / "uv-receipt.toml").read_text(encoding="utf-8"))["tool"]
        recorded: list[dict[str, Any]] = receipt["requirements"]
        engine = next(r for r in recorded if r["name"] == DISTRIBUTION)
        companions = {r["name"]: _requirement(r) for r in recorded if r is not engine}
        extras = set(engine.get("extras", ()))
        if is_extra:
            extras.add(requirement.removeprefix(f"{DISTRIBUTION}[").removesuffix("]"))
        else:
            companions.setdefault(requirement, requirement)
        engine_requirement = _requirement({**engine, "extras": sorted(extras)})
        with_commands = {e.get("from") for e in receipt.get("entrypoints", ())}
        python = receipt.get("python")
    except (OSError, KeyError, StopIteration, TypeError, ValueError):
        # A receipt this code cannot restate (a git install, a future format):
        # add to the environment directly, which changes nothing else in it.
        return f'uv pip install --python "{sys.executable}" {_quoted(requirement)}'

    parts = ["uv tool install"]
    if python:
        # Left out, uv rebuilds the environment on whichever Python it prefers.
        parts.append(f"--python {_quoted(python)}")
    parts.append(_quoted(engine_requirement))
    for name, companion in companions.items():
        option = "--with-executables-from" if name in with_commands else "--with"
        parts.append(f"{option} {_quoted(companion)}")
    return " ".join(parts)


def _requirement(entry: dict[str, Any]) -> str:
    """One receipt entry as the requirement string that produced it."""
    unknown = entry.keys() - {"name", "extras", "specifier", "path", "directory", "url"}
    if unknown:
        raise ValueError(f"receipt entry has {sorted(unknown)}")
    text = entry["name"]
    if entry.get("extras"):
        text += f"[{','.join(entry['extras'])}]"
    local = entry.get("path") or entry.get("directory")
    if local:
        return f"{text} @ {Path(local).as_uri()}"
    if entry.get("url"):
        return f"{text} @ {entry['url']}"
    return text + entry.get("specifier", "")


def _quoted(requirement: str) -> str:
    """Quoted when a shell would otherwise read part of it as syntax."""
    return f'"{requirement}"' if set(requirement) & set("[]<>=!~;,* @") else requirement
