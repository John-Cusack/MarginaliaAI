"""The one error shape the agent ever sees."""

from __future__ import annotations

from typing import Any

from research_engine.mcp.remedies import remedy_for


def envelope(
    code: str, message: str, details: Any = None, *, fix: str | None = None
) -> dict[str, Any]:
    """``{"error": {code, message, details[, fix]}}``.

    ``fix`` is the one line to act on, a command or a setting, present only
    when one is known: an agent that sees it relays it; one that does not
    relays the message.
    """
    error: dict[str, Any] = {"code": code, "message": message, "details": details}
    if fix:
        error["fix"] = fix
    return {"error": error}


def failed(tool_name: str, exc: Exception, details: Any = None) -> dict[str, Any]:
    """A tool's catch-all. The code is derived, so it cannot drift from the name."""
    return envelope(
        f"{tool_name}_failed", str(exc) or type(exc).__name__, details, fix=remedy_for(exc)
    )
