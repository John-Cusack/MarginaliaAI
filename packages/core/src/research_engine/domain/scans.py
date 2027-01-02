"""What is known about one book's folder of scans.

`BookManifest` is the file shared between the scan steps, and the one an
operator may edit. `ScanReport` is what a check found.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

#: Where a printed page number came from: read off the page, worked out from the
#: pages around it, or stated by a person. The last is never overwritten.
LabelSource = Literal["read", "inferred", "operator"]

#: What the operator should do. `rescan`: text is lost. `look`: something is
#: odd, but nothing is known to be lost. `ignored`: handled, said for the record.
Severity = Literal["rescan", "look", "ignored"]


class ScannedPicture(BaseModel):
    """One picture of the scan folder, in the order it was taken."""

    image: str
    sha256: str
    #: The number printed on the page, as the book prints it ("xii", "66").
    label: str | None = None
    label_from: LabelSource | None = None
    #: The later picture used for this page instead.
    replaced_by: str | None = None
    #: Why this picture is not part of the book.
    dropped: str | None = None


class BookManifest(BaseModel):
    version: int = 1
    title: str | None = None
    author: str | None = None
    source_dir: str
    pages: list[ScannedPicture] = Field(default_factory=list)


class ScanFinding(BaseModel):
    severity: Severity
    #: missing, cut, unreadable, tilted, blurred, covered, unnumbered,
    #: duplicate, replaced, extra, blank, two_pages
    kind: str
    #: The pages as printed ("66–67"), or None when their number is unknown.
    pages: str | None = None
    pictures: list[str] = Field(default_factory=list)
    message: str


class ScanReport(BaseModel):
    source_dir: str
    manifest: str
    pictures: int
    #: The printed pages found, as ranges: ["i–xxvi", "1–179"].
    pages: list[str] = Field(default_factory=list)
    labels_read: int = 0
    labels_inferred: int = 0
    findings: list[ScanFinding] = Field(default_factory=list)

    def of(self, severity: Severity) -> list[ScanFinding]:
        return [finding for finding in self.findings if finding.severity == severity]
