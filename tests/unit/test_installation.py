"""The install command a person is told to run must work on the install they have.

`pip install marginalia-ai-plugin-history` after `uv tool install marginalia-ai`
reports success and changes nothing the engine can see. `uv tool install`
replaces the environment's whole contents, so naming only the new piece would
quietly remove the old ones.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from research_engine import installation
from research_engine.installation import extra_fix, installer, plugin_command

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _uv(prefix: Path, requirements: str, entrypoints: str = "") -> Path:
    (prefix / "uv-receipt.toml").write_text(
        f"[tool]\nrequirements = [{requirements}]\nentrypoints = [{entrypoints}]\n"
    )
    return prefix


README_INSTALL = '{ name = "marginalia-ai", extras = ["local-inference", "documents"] }'


class TestUvTool:
    def test_a_plugin_is_added_beside_the_extras_already_there(self, tmp_path: Path) -> None:
        prefix = _uv(tmp_path, README_INSTALL)

        assert installer(prefix) == "uv-tool"
        assert plugin_command("history", prefix) == (
            'uv tool install "marginalia-ai[documents,local-inference]" '
            "--with marginalia-ai-plugin-history"
        )

    def test_an_extra_joins_the_extras_already_there(self, tmp_path: Path) -> None:
        assert extra_fix("openai", _uv(tmp_path, README_INSTALL)) == (
            'uv tool install "marginalia-ai[documents,local-inference,openai]"'
        )

    def test_plugins_already_installed_are_kept_with_their_commands(self, tmp_path: Path) -> None:
        prefix = _uv(
            tmp_path,
            README_INSTALL + ', { name = "marginalia-ai-plugin-history" }, '
            '{ name = "marginalia-ai-plugin-logos", extras = ["auth"] }',
            '{ name = "research-engine", from = "marginalia-ai" }, '
            '{ name = "logos-login", from = "marginalia-ai-plugin-logos" }',
        )

        assert plugin_command("academic-journal", prefix) == (
            'uv tool install "marginalia-ai[documents,local-inference]" '
            "--with marginalia-ai-plugin-history "
            '--with-executables-from "marginalia-ai-plugin-logos[auth]" '
            "--with marginalia-ai-plugin-academic-journal"
        )

    def test_the_environment_keeps_its_python(self, tmp_path: Path) -> None:
        """Without it uv rebuilt a 3.14 install on 3.13 while adding a plugin."""
        _uv(tmp_path, '{ name = "marginalia-ai" }')
        receipt = tmp_path / "uv-receipt.toml"
        receipt.write_text(receipt.read_text() + 'python = "3.14"\n')

        assert plugin_command("history", tmp_path) == (
            "uv tool install --python 3.14 marginalia-ai --with marginalia-ai-plugin-history"
        )

    def test_a_pinned_version_stays_pinned(self, tmp_path: Path) -> None:
        prefix = _uv(tmp_path, '{ name = "marginalia-ai", specifier = "==0.6.3" }')
        assert extra_fix("documents", prefix) == (
            'uv tool install "marginalia-ai[documents]==0.6.3"'
        )

    def test_a_wheel_install_stays_on_its_wheel(self, tmp_path: Path) -> None:
        wheel = tmp_path / "marginalia_ai-0.6.3-cp311-abi3-linux_x86_64.whl"
        entry = f'{{ name = "marginalia-ai", path = "{wheel.as_posix()}" }}'
        assert f"marginalia-ai[documents] @ {wheel.as_uri()}" in extra_fix(
            "documents", _uv(tmp_path, entry)
        )

    @pytest.mark.parametrize(
        "receipt",
        [
            "not toml [",
            "[tool]\n",
            '[tool]\nrequirements = [{ name = "marginalia-ai", git = "https://example.com/x" }]\n',
        ],
    )
    def test_a_receipt_it_cannot_restate_adds_in_place(self, tmp_path: Path, receipt: str) -> None:
        """Wrongly restating it could replace a git install with the published one."""
        (tmp_path / "uv-receipt.toml").write_text(receipt)
        command = plugin_command("history", tmp_path)
        assert command.startswith("uv pip install --python ")
        assert command.endswith("marginalia-ai-plugin-history")


def test_pipx_injects_plugins_and_runs_its_own_pip_for_extras(tmp_path: Path) -> None:
    prefix = tmp_path / "marginalia-ai"
    prefix.mkdir()
    (prefix / "pipx_metadata.json").write_text("{}")

    assert plugin_command("history", prefix) == (
        "pipx inject marginalia-ai marginalia-ai-plugin-history"
    )
    assert extra_fix("documents", prefix) == (
        'pipx runpip marginalia-ai install "marginalia-ai[documents]"'
    )


def test_an_environment_you_manage_uses_its_pip(tmp_path: Path) -> None:
    assert installer(tmp_path) == "pip"
    assert extra_fix("documents", tmp_path) == 'python -m pip install "marginalia-ai[documents]"'


class TestIntelMac:
    def test_only_intel_macs_lack_pytorch(self) -> None:
        assert not installation.pytorch_available("darwin", "x86_64")
        assert installation.pytorch_available("darwin", "arm64")
        assert installation.pytorch_available("linux", "x86_64")
        assert installation.pytorch_available("win32", "AMD64")

    def test_no_command_is_offered_that_cannot_work(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(installation, "pytorch_available", lambda: False)

        assert "pip install" not in extra_fix("local-inference", tmp_path)
        assert "RE_INFERENCE_BASE_URL" in extra_fix("local-inference", tmp_path)
        assert extra_fix("document-ai", tmp_path) == installation.NO_PYTORCH
        assert "marginalia-ai[documents]" in extra_fix("documents", tmp_path)
