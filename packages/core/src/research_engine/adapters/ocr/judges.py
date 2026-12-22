"""Judges that look at the page and pick one of the readers' candidates.

A judge is shown a crop of the page around the disputed words, with the place
outlined, and the candidates as numbered options. It answers with one option
or says it cannot tell. It never writes text of its own: an answer that is
not one of the options is no answer (`ChooserRule` enforces the same).

* `OllamaJudge` — a local vision model served by Ollama, so no page leaves
  the computer.
* `ClaudeJudge` — Claude, through the engine's configured Anthropic client,
  for short spans of public-domain books only: the caller decides which
  documents may use it.
* `FileJudge` — choices written down beforehand, by a person or an agent,
  against disputes this command exported (`export_dispute`).
"""

from __future__ import annotations

import base64
import io
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from research_engine.services.ocr.consensus import LEAVE_UNCERTAIN, dispute_id

if TYPE_CHECKING:
    from research_engine.services.ocr.align import Box
    from research_engine.services.ocr.consensus import DisputeContext

LETTERS = "ABCDEFGH"


def crop(image: Path, box: Box, *, margin: int = 260) -> bytes:
    """A JPEG of the lines around *box*, with *box* outlined in red."""
    from PIL import Image, ImageDraw

    with Image.open(image) as page:
        page = page.convert("RGB")
        left, top, right, bottom = box
        height = max(20, bottom - top)
        area = (
            max(0, left - margin),
            max(0, top - 2 * height),
            min(page.width, right + margin),
            min(page.height, bottom + 2 * height),
        )
        piece = page.crop(area)
        draw = ImageDraw.Draw(piece)
        draw.rectangle(
            (left - area[0] - 4, top - area[1] - 4, right - area[0] + 4, bottom - area[1] + 4),
            outline=(220, 0, 0),
            width=3,
        )
        out = io.BytesIO()
        piece.save(out, format="JPEG", quality=90)
        return out.getvalue()


def question(ctx: DisputeContext) -> str:
    options = "\n".join(
        f"{LETTERS[i]}: «{c.text}»" if c.text else f"{LETTERS[i]}: (nothing: no words here)"
        for i, c in enumerate(ctx.candidates)
    )
    return (
        "The image is a crop of a printed page from a nineteenth-century book. "
        "The red box marks a short stretch of text that OCR engines read differently. "
        f"The words just before it read «…{ctx.left}» and just after it «{ctx.right}…».\n\n"
        f"Which reading is exactly what is printed inside the red box "
        f"(letters, accents, digits and punctuation)?\n{options}\n\n"
        "Answer with the letter alone. If none of them is exactly what is printed, "
        "or you cannot read it, answer NONE."
    )


def answer_index(answer: str, count: int) -> int | None:
    """The option a judge's reply names, or None for anything else."""
    text = answer.strip().upper()
    if not text or text.startswith("NONE"):
        return None
    match = re.match(r"^\W*([A-H])\b", text)
    if not match:
        return None
    index = LETTERS.index(match.group(1))
    return index if index < count else None


class OllamaJudge:
    """A local vision model picks among candidates, asked twice.

    Small vision models lean towards one option letter. The question is put
    a second time with the options in reverse order, and an answer counts
    only when both askings name the same reading.
    """

    def __init__(
        self, model: str = "gemma3:4b", host: str = "http://127.0.0.1:11434", timeout: float = 120.0
    ) -> None:
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.name = f"vlm:{model}"
        #: Disputes where the two askings disagreed, for the report.
        self.inconsistent = 0

    async def _ask(self, ctx: DisputeContext, image: str) -> int | None:
        payload = {
            "model": self.model,
            "stream": False,
            "options": {"temperature": 0},
            "messages": [{"role": "user", "content": question(ctx), "images": [image]}],
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(f"{self.host}/api/chat", json=payload)
            response.raise_for_status()
        reply = response.json().get("message", {}).get("content", "")
        return answer_index(reply, len(ctx.candidates))

    async def pick(self, ctx: DisputeContext) -> tuple[int, str] | None:
        if ctx.image is None or ctx.box is None:
            return None
        image = base64.b64encode(crop(Path(ctx.image), ctx.box)).decode()
        first = await self._ask(ctx, image)
        if first is None:
            return None
        flipped = replace(ctx, candidates=list(reversed(ctx.candidates)))
        second = await self._ask(flipped, image)
        if second is None or len(ctx.candidates) - 1 - second != first:
            self.inconsistent += 1
            return None
        return first, f"{self.model} chose «{ctx.candidates[first].text}» twice, options reordered"


class ClaudeJudge:
    """Claude picks among candidates; the call is logged like any LLM call."""

    def __init__(self, llm: Any, model: str | None = None) -> None:
        self.llm = llm
        self.model = model
        self.name = "claude"

    async def pick(self, ctx: DisputeContext) -> tuple[int, str] | None:
        if ctx.image is None or ctx.box is None:
            return None
        image = base64.b64encode(crop(Path(ctx.image), ctx.box)).decode()
        content = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": image},
            },
            {"type": "text", "text": question(ctx)},
        ]
        reply, _call_id = await self.llm.complete(
            [{"role": "user", "content": content}],
            model=self.model,
            caller="core",
            purpose="ocr_tie_break",
            max_tokens=10,
        )
        index = answer_index(reply, len(ctx.candidates))
        if index is None:
            return None
        return index, f"Claude chose option {LETTERS[index]} looking at the page"


def export_dispute(ctx: DisputeContext, folder: Path) -> dict[str, Any]:
    """Write the dispute's crop and question for an outside judge; return the record."""
    folder.mkdir(parents=True, exist_ok=True)
    ident = dispute_id(ctx)
    record: dict[str, Any] = {
        "id": ident,
        "page": ctx.page,
        "left": ctx.left,
        "right": ctx.right,
        "candidates": [
            {"option": LETTERS[i], "text": c.text, "readers": c.readers}
            for i, c in enumerate(ctx.candidates)
        ],
        "question": question(ctx),
        "image": None,
    }
    if ctx.image is not None and ctx.box is not None:
        path = folder / f"{ident}.jpg"
        path.write_bytes(crop(Path(ctx.image), ctx.box))
        record["image"] = str(path)
    return record


class FileJudge:
    """Choices made beforehand: ``{dispute id: option letter or candidate text}``.

    A choice naming text that is not one of the dispute's candidates is
    ignored, as is a dispute that has changed since it was exported (its id
    covers its candidates). An empty choice (or ``"leave": true``) says the
    adjudicator looked and no reading is right: the dispute stays uncertain
    and no later judge is asked. A ``"note"`` is added to the reason.
    """

    def __init__(self, path: Path, *, name: str = "adjudicator") -> None:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        self.choices: dict[str, dict[str, str]] = {}
        for key, value in raw.items():
            entry = value if isinstance(value, dict) else {"choice": value}
            choice = entry.get("choice")
            self.choices[key] = {
                "choice": "" if choice is None else str(choice),
                "by": str(entry.get("by", name)),
                "note": str(entry.get("note") or ""),
                "leave": "yes" if entry.get("leave") or choice in (None, "") else "",
            }
        self.name = name

    async def pick(self, ctx: DisputeContext) -> tuple[int, str] | None:
        entry = self.choices.get(dispute_id(ctx))
        if entry is None:
            return None
        note = f" ({entry['note']})" if entry["note"] else ""
        if entry["leave"]:
            return LEAVE_UNCERTAIN, f"{entry['by']} looked at the page: no reading is right{note}"
        choice = entry["choice"]
        if len(choice) == 1 and choice.upper() in LETTERS:
            index = LETTERS.index(choice.upper())
            if index < len(ctx.candidates):
                return (
                    index,
                    f"{entry['by']} chose option {choice.upper()} looking at the page{note}",
                )
            return None
        for index, candidate in enumerate(ctx.candidates):
            if candidate.text == choice or candidate.key == choice:
                return index, f"{entry['by']} chose «{choice}» looking at the page{note}"
        return None
