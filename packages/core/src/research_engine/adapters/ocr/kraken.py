"""Kraken as a page reader: a neural recognizer trained on historical print.

Kraken lives in its own environment (it pins its own PyTorch), so it is run as
a program: the `kraken` executable of that environment, the baseline
segmenter, and a recognition model such as CATMuS-Print, which was trained on
French print from the sixteenth century to the twentieth. Its errors are a
different model's errors from Tesseract's and from the Internet Archive's
ABBYY, which is what a consensus needs.
"""

from __future__ import annotations

import asyncio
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

    def command(self, image: Path, output: Path) -> list[str]:
        args = [self.executable]
        if self.device:
            args += ["-d", self.device]
        return [
            *args,
            "-i",
            str(image),
            str(output),
            "segment",
            "-bl",
            "ocr",
            "-m",
            str(self.model),
        ]

    async def read(self, page: PageRequest) -> PageText:
        if page.image is None:
            raise ReaderFailed("no page image")
        with tempfile.TemporaryDirectory(prefix="kraken-") as tmp:
            output = Path(tmp) / "page.txt"
            proc = await asyncio.create_subprocess_exec(
                *self.command(page.image, output),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), self.timeout)
            except TimeoutError as exc:
                proc.kill()
                raise ReaderFailed(f"kraken took longer than {self.timeout:.0f} s") from exc
            if proc.returncode != 0 or not output.exists():
                tail = err.decode(errors="replace").strip().splitlines()[-3:]
                raise ReaderFailed(" / ".join(tail) or "kraken failed")
            raw = output.read_text(encoding="utf-8", errors="replace")
        if not raw.strip():
            raise ReaderFailed("kraken read no text")
        return PageText(raw=raw, notes={"model": Path(self.model).name})
