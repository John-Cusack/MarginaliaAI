"""What can be measured on one picture of a page.

OpenCV is imported when a picture is measured, not when this module is: it comes
with the optional `scan` extra.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from research_engine.domain.errors import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from research_engine.adapters.ocr.tesseract import Word

#: Longest side of the picture given to the reader. At this size a whole book is
#: read in under a minute and page numbers are still clear.
READ_SIZE = 2000
#: How near the picture's side a word must be to have been cut by it, as a share
#: of the width.
_EDGE = 0.006


@dataclass
class Signals:
    """Measurements of one picture. All but `tilt` are 0 on a blank page."""

    width: int
    height: int
    #: Degrees the text lines are turned by; None with too little text to tell.
    tilt: float | None = None
    #: Letter-sized marks running off the left and the right side.
    ink_at_edge: tuple[int, int] = (0, 0)
    #: Share of the picture that is ink.
    ink: float = 0.0
    sharpness: float = 0.0
    #: Share of the text area covered by skin.
    covered: float = 0.0


@dataclass
class PageReading:
    """What the reader made of one picture."""

    words: int = 0
    #: Lines of text, and how many run off the left and the right side.
    lines: int = 0
    lines_cut: tuple[int, int] = (0, 0)
    #: Tokens that could be the page number.
    numbers: list[str] = field(default_factory=list)
    #: The words, lower-cased, for telling two shots of one page from two pages.
    text: list[str] = field(default_factory=list)


def _cv() -> tuple[Any, Any]:
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ConfigurationError(
            "Checking scans needs the scan extra. Install it with: "
            'pip install "marginalia-ai[scan]"'
        ) from exc
    # Whole pictures are worked on side by side. OpenCV splitting each one over
    # every core as well made a book take twice as long.
    cv2.setNumThreads(1)
    return cv2, np


def load(path: Path) -> Any:
    """The picture in colour. Raises ValueError when it is not one."""
    cv2, np = _cv()
    # Not cv2.imread: on Windows it cannot open a path with an accent in it.
    image = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"{path.name} is not a picture that can be read")
    return image


def for_reader(image: Any) -> tuple[bytes, Any]:
    """The picture as the reader gets it: PNG bytes, and the same as an array."""
    cv2, _ = _cv()
    grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    scale = min(1.0, READ_SIZE / max(grey.shape))
    if scale < 1:
        grey = cv2.resize(grey, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, png = cv2.imencode(".png", grey, [cv2.IMWRITE_PNG_COMPRESSION, 1])
    if not ok:  # pragma: no cover - an encoder failure, not a picture's
        raise ValueError("the picture could not be prepared for reading")
    return png.tobytes(), grey


def _ink(grey: Any, size: int) -> Any:
    """Dark marks on bright paper. The mat and the hand are dark on dark."""
    cv2, np = _cv()
    paper = cv2.blur(cv2.dilate(grey, np.ones((size, size), np.uint8)), (2 * size + 1,) * 2)
    return ((grey < paper * 0.62) & (paper > 110)).astype(np.uint8)


def _tilt(grey: Any) -> float | None:
    """The turn that makes text lines level: where the row sums differ most."""
    cv2, np = _cv()
    small = cv2.resize(grey, None, fx=0.35, fy=0.35, interpolation=cv2.INTER_AREA)
    ink = _ink(small, 7).astype(np.float32)
    if ink.sum() < 2500:
        return None
    height, width = ink.shape

    def contrast(angle: float) -> float:
        turn = cv2.getRotationMatrix2D((width / 2, height / 2), float(angle), 1)
        rows = cv2.warpAffine(ink, turn, (width, height)).sum(1)
        return float(((rows[1:] - rows[:-1]) ** 2).sum())

    rough = max(np.arange(-20, 20.1, 1), key=contrast)
    return float(max(np.arange(rough - 1, rough + 1.1, 0.25), key=contrast))


def _covered(image: Any, words: Sequence[Word], shape: tuple[int, int]) -> float:
    """Share of the text area where there is skin."""
    cv2, np = _cv()
    sure = [w for w in words if w.confidence > 60 and len(w.text) > 2]
    if len(sure) < 60:
        return 0.0
    scale = 500 / max(image.shape[:2])
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    luma, red, blue = cv2.split(cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb))
    skin = ((red > 143) & (blue < 122) & (luma > 45)).astype(np.uint8)
    skin = cv2.morphologyEx(skin, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    _, parts, stats, _ = cv2.connectedComponentsWithStats(skin)
    skin = np.isin(parts, [i for i in range(1, len(stats)) if stats[i, 4] > 250])
    ratio = 500 / max(shape)
    left = np.percentile([w.left for w in sure], 3) * ratio
    right = np.percentile([w.left + w.width for w in sure], 97) * ratio
    top = min(w.top for w in sure) * ratio
    bottom = max(w.top + w.height for w in sure) * ratio
    area = skin[int(top) : int(bottom), int(left) : int(right)]
    return float(area.mean()) if area.size else 0.0


def measure(image: Any, grey: Any, words: Sequence[Word]) -> Signals:
    cv2, np = _cv()
    ink = _ink(grey, 15)
    sides = []
    for strip in (ink[:, :60], ink[:, ::-1][:, :60]):
        _, _, stats, _ = cv2.connectedComponentsWithStats(strip.copy())
        sides.append(
            sum(1 for s in stats[1:] if s[0] <= 1 and 4 < s[3] < 32 and s[4] > 12)
        )
    edges = cv2.Laplacian(grey, cv2.CV_64F)[ink > 0]
    return Signals(
        width=image.shape[1],
        height=image.shape[0],
        tilt=_tilt(grey),
        ink_at_edge=(sides[0], sides[1]),
        ink=round(float(ink.mean()), 5),
        sharpness=round(float(edges.var()), 1) if edges.size > 3000 else 0.0,
        covered=round(_covered(image, words, grey.shape), 4),
    )


def digest(words: Sequence[Word], width: int) -> PageReading:
    """Keep what the check needs from the reader's words."""
    by_line: dict[tuple[int, int, int], list[Word]] = {}
    for word in words:
        by_line.setdefault(word.line, []).append(word)
    lines = [sorted(line, key=lambda w: w.left) for line in by_line.values()]
    # Shorter lines at the side are slivers of the facing page.
    full = [line for line in lines if len(line) >= 4]
    margin = _EDGE * width
    sure = [w for w in words if w.confidence > 50 and sum(c.isalpha() for c in w.text) >= 2]

    def sides(line: list[Word]) -> tuple[int, int]:
        return line[0].left, line[-1].left + line[-1].width

    numbers: list[str] = []
    down = sorted(lines, key=lambda line: min(w.top for w in line))
    for line in down[:2] + down[-2:]:
        for word in (line[0], line[-1]):
            token = word.text.strip("\"'“”‘’|[](){}_=~*—–-")
            if token and token not in numbers:
                numbers.append(token)
    return PageReading(
        words=len(sure),
        lines=len(full),
        lines_cut=(
            sum(1 for line in full if sides(line)[0] <= margin),
            sum(1 for line in full if sides(line)[1] >= width - margin),
        ),
        numbers=numbers,
        text=[w.text.lower() for w in sure],
    )
