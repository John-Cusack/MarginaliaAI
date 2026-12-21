"""Kraken as a page reader: a neural recognizer trained on historical print.

Kraken lives in its own environment (it pins its own PyTorch), so it is run as
a program: the `kraken` executable of that environment, the baseline
segmenter, and a recognition model such as CATMuS-Print, which was trained on
French print from the sixteenth century to the twentieth. Its errors are a
different model's errors from Tesseract's and from the Internet Archive's
ABBYY, which is what a consensus needs.

Loading the model takes longer than reading a page, so `read_batch` reads many
pages in one run; `read` is the one-page case.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import tempfile
from pathlib import Path

from research_engine.adapters.ocr import PageRequest, PageText, ReaderFailed, ReaderUnavailable

INSTALL_HINT = (
    "Kraken is not installed. In a separate environment: `uv venv ~/.local/share/kraken && "
    "uv pip install -p ~/.local/share/kraken kraken`, then fetch a print model, e.g. "
    "`~/.local/share/kraken/bin/kraken get 10.5281/zenodo.10592716` (CATMuS-Print), and pass "
    "--kraken ~/.local/share/kraken/bin/kraken --kraken-model <model file>."
)


#: Pages per Kraken run in `read_batch`.
BATCH = 40


class KrakenReader:
    needs_image = True

    def __init__(
        self,
        *,
        model: Path,
        executable: str = "kraken",
        device: str | None = None,
        timeout: float = 600.0,
        name: str = "kraken",
    ) -> None:
        self.model = model
        self.executable = executable
        self.device = device
        self.timeout = timeout
        self.name = name

    def settings(self) -> str:
        model = Path(self.model)
        size = model.stat().st_size if model.is_file() else 0
        return f"model={model.name} bytes={size} segment=baseline"

    async def check(self) -> str:
        if shutil.which(self.executable) is None:
            raise ReaderUnavailable(INSTALL_HINT)
        if not Path(self.model).is_file():
            raise ReaderUnavailable(f"No Kraken model at {self.model}. {INSTALL_HINT}")
        proc = await asyncio.create_subprocess_exec(
            self.executable,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return f"{out.decode(errors='replace').strip()} model={Path(self.model).name}"

    def command(self, pairs: list[tuple[Path, Path]]) -> list[str]:
        args = [self.executable]
        if self.device:
            args += ["-d", self.device]
        for image, output in pairs:
            args += ["-i", str(image), str(output)]
        return [*args, "segment", "-bl", "ocr", "-m", str(self.model)]

    async def _run(self, pairs: list[tuple[Path, Path]]) -> str:
        """Run Kraken over the pairs; return its error output's tail if it failed."""
        proc = await asyncio.create_subprocess_exec(
            *self.command(pairs),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        # The model load, then a few seconds a page.
        limit = self.timeout + 30.0 * (len(pairs) - 1)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), limit)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ReaderFailed(f"kraken took longer than {limit:.0f} s") from exc
        if proc.returncode != 0:
            tail = err.decode(errors="replace").strip().splitlines()[-3:]
            return " / ".join(tail) or "kraken failed"
        return ""

    def _text(self, output: Path) -> PageText | None:
        if not output.exists():
            return None
        raw = output.read_text(encoding="utf-8", errors="replace")
        if not raw.strip():
            return None
        return PageText(raw=raw, notes={"model": Path(self.model).name})

    async def read(self, page: PageRequest) -> PageText:
        if page.image is None:
            raise ReaderFailed("no page image")
        with tempfile.TemporaryDirectory(prefix="kraken-") as tmp:
            output = Path(tmp) / "page.txt"
            error = await self._run([(page.image, output)])
            text = self._text(output)
        if text is None:
            raise ReaderFailed(error or "kraken read no text")
        return text

    async def read_batch(self, images: list[Path]) -> dict[Path, PageText]:
        """Read many pages, loading the model once per `BATCH` pages.

        Pages Kraken could not read are left out; `read` tries them again
        one at a time.
        """
        results: dict[Path, PageText] = {}
        for start in range(0, len(images), BATCH):
            chunk = images[start : start + BATCH]
            with tempfile.TemporaryDirectory(prefix="kraken-") as tmp:
                pairs = [(image, Path(tmp) / f"{n:04d}.txt") for n, image in enumerate(chunk)]
                # A timeout still leaves the pages read before it.
                with contextlib.suppress(ReaderFailed):
                    await self._run(pairs)
                for image, output in pairs:
                    text = self._text(output)
                    if text is not None:
                        results[image] = text
        return results
