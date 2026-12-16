"""`research-engine doctor` checks the installation before the corpus.

The questions a fresh laptop needs answered: which extras are here, where
settings were read from, whether the database starts, whether the models are
downloaded and how fast they run. Each finding names its remedy.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from research_engine.adapters.inference import models
from research_engine.config.settings import EnvFileResolution, Settings
from research_engine.services.diagnostics import install_check

pytestmark = pytest.mark.unit


def _report() -> install_check.InstallReport:
    return install_check.InstallReport()


def _by_name(report: install_check.InstallReport) -> dict[str, install_check.InstallCheck]:
    return {c.name: c for c in report.checks}


class TestStaticChecks:
    def test_python_is_reported_with_its_path(self) -> None:
        report = _report()
        install_check._python(report)  # noqa: SLF001
        assert _by_name(report)["python"].status == "ok"

    def test_missing_local_inference_is_a_warning_with_the_install_line(self, monkeypatch) -> None:
        monkeypatch.setattr(install_check, "find_spec", lambda name: None)
        for req in (
            install_check.DOCUMENTS_PDF,
            install_check.DOCUMENTS_EPUB,
            install_check.DOCUMENTS_HTML,
            install_check.DOCUMENT_AI,
        ):
            monkeypatch.setattr(type(req), "installed", lambda self: False)
        report = _report()

        install_check._extras(report, Settings(_env_file=None))  # noqa: SLF001

        checks = _by_name(report)
        assert checks["extra local-inference"].status == "warn"
        assert "keyword matching only" in checks["extra local-inference"].detail
        assert checks["extra local-inference"].fix == (
            'python -m pip install "marginalia-ai[local-inference]"'
        )
        assert checks["extra documents"].status == "warn"

    def test_remote_inference_does_not_need_the_extra(self, monkeypatch) -> None:
        monkeypatch.setattr(install_check, "find_spec", lambda name: None)
        report = _report()

        install_check._extras(  # noqa: SLF001
            report,
            Settings(
                _env_file=None, embedding_provider="remote_api", reranker_provider="remote_api"
            ),
        )

        assert _by_name(report)["extra local-inference"].status == "ok"

    def test_settings_file_states(self, tmp_path) -> None:
        found = _report()
        install_check._settings_file(  # noqa: SLF001
            found, EnvFileResolution(tmp_path / ".env", "user config file")
        )
        assert _by_name(found)["settings file"].status == "ok"

        missing = _report()
        install_check._settings_file(  # noqa: SLF001
            missing, EnvFileResolution(None, "no .env found")
        )
        assert _by_name(missing)["settings file"].status == "warn"
        assert _by_name(missing)["settings file"].fix == "research-engine config init"

        broken = _report()
        install_check._settings_file(  # noqa: SLF001
            broken, EnvFileResolution(None, "RE_ENV_FILE=/x (missing)", explicit=True)
        )
        assert _by_name(broken)["settings file"].status == "fail"

    def test_the_api_key_is_a_warning_not_a_failure(self) -> None:
        report = _report()
        install_check._api_key(report, Settings(_env_file=None))  # noqa: SLF001
        check = _by_name(report)["llm api key"]
        assert check.status == "warn"
        assert "search and reading work" in check.detail


class TestModelChecks:
    @pytest.mark.asyncio
    async def test_uncached_models_point_at_models_pull(self, monkeypatch) -> None:
        monkeypatch.setattr(install_check, "find_spec", lambda name: object())
        monkeypatch.setattr(models, "accelerator", lambda: None)
        monkeypatch.setattr(models, "is_cached", lambda name: False)
        monkeypatch.setattr(models, "cached_size_bytes", lambda name: None)
        report = _report()

        await install_check._inference(report, Settings(_env_file=None), time_embed=True)  # noqa: SLF001

        checks = _by_name(report)
        assert checks["model embedding"].fix == "research-engine models pull"
        assert checks["model reranker"].status == "warn"
        assert checks["accelerator"].status == "warn"
        # The default reranker on a CPU is skipped, and the doctor says so.
        assert checks["reranking"].status == "warn"
        # No timed embed without a cached model.
        assert "embedding speed" not in checks

    @pytest.mark.asyncio
    async def test_cached_models_on_an_accelerator_are_fine(self, monkeypatch) -> None:
        monkeypatch.setattr(install_check, "find_spec", lambda name: object())
        monkeypatch.setattr(models, "accelerator", lambda: "cuda")
        monkeypatch.setattr(models, "is_cached", lambda name: True)
        monkeypatch.setattr(models, "cached_size_bytes", lambda name: 2_290_000_000)
        report = _report()

        await install_check._inference(report, Settings(_env_file=None), time_embed=False)  # noqa: SLF001

        checks = _by_name(report)
        assert checks["model embedding"].status == "ok"
        assert "2.29 GB" in checks["model embedding"].detail
        assert "reranking" not in checks

    @pytest.mark.asyncio
    async def test_the_timed_embed_estimates_a_book(self, monkeypatch) -> None:
        class FastEmbedder:
            device = "cpu"

            def __init__(self, *a, **kw) -> None: ...

            async def load(self) -> None: ...

            async def embed_batch(self, texts):
                return [[0.0] for _ in texts]

        import research_engine.adapters.embedding.local_bge as local_bge

        monkeypatch.setattr(local_bge, "LocalBGEEmbedding", FastEmbedder)
        report = _report()

        await install_check._timed_embed(report, Settings(_env_file=None), None)  # noqa: SLF001

        check = _by_name(report)["embedding speed"]
        assert check.status == "ok"
        assert "passages/min on cpu" in check.detail
        assert "300-page book" in check.detail


class TestPluginChecks:
    def test_installed_but_not_running_plugins_get_the_enable_command(self) -> None:
        report = _report()
        statuses = [
            SimpleNamespace(
                plugin_id="history", state="available", discovered=object(), reason=None
            ),
            SimpleNamespace(plugin_id="logos", state="enabled", discovered=object(), reason=None),
            SimpleNamespace(
                plugin_id="gone", state="missing", discovered=None, reason="not installed"
            ),
        ]

        install_check.plugin_checks(report, statuses)

        checks = _by_name(report)
        assert set(checks) == {"plugin history"}
        assert "plugin enable history" in checks["plugin history"].fix


class TestDoctorCommand:
    def test_prints_the_installation_section_then_the_corpus(self, monkeypatch) -> None:
        from research_engine.cli import doctor as doctor_cli
        from research_engine.cli.main import app

        report = _report()
        report.add("settings file", "warn", "none", "research-engine config init")
        report.add("python", "ok", "3.13")

        async def fake_run(*args, **kwargs):
            return doctor_cli.DoctorOutcome(install=report, corpus=None, corpus_error="no database")

        monkeypatch.setattr(doctor_cli, "_run", fake_run)

        result = CliRunner().invoke(app, ["doctor"])

        assert result.exit_code == 0, result.output
        assert "Installation" in result.output
        assert "[warn] settings file: none" in result.output
        assert "fix: research-engine config init" in result.output
        assert "python" not in result.output  # passing checks need --verbose
        assert "Corpus check skipped: no database" in result.output

    def test_a_failed_install_check_exits_nonzero(self, monkeypatch) -> None:
        from research_engine.cli import doctor as doctor_cli
        from research_engine.cli.main import app

        report = _report()
        report.add("database", "fail", "cannot start", "delete the data directory")

        async def fake_run(*args, **kwargs):
            return doctor_cli.DoctorOutcome(install=report, corpus=None)

        monkeypatch.setattr(doctor_cli, "_run", fake_run)

        result = CliRunner().invoke(app, ["doctor", "--no-corpus"])

        assert result.exit_code == 1
        assert "[FAIL] database: cannot start" in result.output
