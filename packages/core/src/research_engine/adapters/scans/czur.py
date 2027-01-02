"""Where the CZUR scanner app keeps its pictures."""

from __future__ import annotations

from pathlib import Path

#: The app makes one dated folder per session here ("2027_01_01_09_40_38").
SCAN_ROOT = Path.home() / "CZURScannerDoc"


def latest_scan_folder(root: Path | None = None) -> Path | None:
    """The newest session folder with pictures in it, or None."""
    root = root or SCAN_ROOT
    if not root.is_dir():
        return None
    # The dated names sort by time. Folders such as `sane_bak` are not sessions.
    sessions = [p for p in root.iterdir() if p.is_dir() and p.name[:4].isdigit()]
    for folder in sorted(sessions, key=lambda p: p.name, reverse=True):
        if any(folder.glob("*.jpg")):
            return folder
    return None
