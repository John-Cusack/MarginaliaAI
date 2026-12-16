"""Which file types need which optional extra, answered before anything is parsed.

A `.pdf` with no `pymupdf` fails inside the parser, after the database is
open and the run has started, as ``No module named 'fitz'``. The extra it
names is knowable from the suffix alone, so it is said up front, once per
suffix, with the install line.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.util import find_spec
from typing import TYPE_CHECKING

from research_engine.installation import extra_fix

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


@dataclass(frozen=True)
class Requirement:
    extra: str
    #: Import names any one of which proves the extra is installed.
    probes: tuple[str, ...]

    def installed(self) -> bool:
        return any(find_spec(name) is not None for name in self.probes)

    @property
    def install_line(self) -> str:
        """The command that installs it here, or why this computer has none."""
        return extra_fix(self.extra)


DOCUMENTS_PDF = Requirement("documents", ("pymupdf", "fitz"))
DOCUMENTS_EPUB = Requirement("documents", ("ebooklib",))
DOCUMENTS_HTML = Requirement("documents", ("bs4",))
DOCUMENT_AI = Requirement("document-ai", ("docling",))

SUFFIX_REQUIREMENTS: dict[str, Requirement] = {
    ".pdf": DOCUMENTS_PDF,
    ".epub": DOCUMENTS_EPUB,
    ".html": DOCUMENTS_HTML,
    ".htm": DOCUMENTS_HTML,
    ".docx": DOCUMENT_AI,
    ".pptx": DOCUMENT_AI,
    ".xlsx": DOCUMENT_AI,
    ".png": DOCUMENT_AI,
    ".jpg": DOCUMENT_AI,
    ".jpeg": DOCUMENT_AI,
    ".tiff": DOCUMENT_AI,
    ".tif": DOCUMENT_AI,
    ".bmp": DOCUMENT_AI,
}


def files_under(paths: Iterable[Path]) -> list[Path]:
    """Every file the ingest would see: files as given, directories walked."""
    found: list[Path] = []
    for path in paths:
        if path.is_file():
            found.append(path)
        elif path.is_dir():
            found.extend(p for p in sorted(path.rglob("*")) if p.is_file())
    return found


def missing_support(files: Iterable[Path]) -> dict[str, Requirement]:
    """Suffixes among *files* whose parser extra is not installed."""
    missing: dict[str, Requirement] = {}
    for file in files:
        suffix = file.suffix.lower()
        requirement = SUFFIX_REQUIREMENTS.get(suffix)
        if requirement is not None and suffix not in missing and not requirement.installed():
            missing[suffix] = requirement
    return missing


def describe_missing(missing: dict[str, Requirement]) -> list[str]:
    """One line per extra: the suffixes it unlocks and the install command."""
    by_extra: dict[str, list[str]] = {}
    for suffix, requirement in sorted(missing.items()):
        by_extra.setdefault(requirement.extra, []).append(suffix)
    lines = []
    for extra, suffixes in by_extra.items():
        requirement = next(r for r in missing.values() if r.extra == extra)
        lines.append(
            f"{', '.join(suffixes)} files need the {extra} extra: {requirement.install_line}"
        )
    return lines
