"""Config resolution: which file, and where each value came from.

The bug this guards: `env_file: ".env"` resolves against the process working
directory, so running the CLI from a different directory silently reads a
different file — or none — and a spend ceiling that fails to load looks exactly
like one that loaded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from research_engine.config.settings import (
    ENV_PREFIX,
    Settings,
    describe_settings,
    find_env_file,
    load_settings,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Keep the developer's real environment, and real home directory, out of these tests."""
    for key in list(__import__("os").environ):
        if key.startswith(ENV_PREFIX):
            monkeypatch.delenv(key, raising=False)
    # The user-level file is the last resort of the lookup; a developer's own
    # ~/.research-engine/.env must not be what these tests find.
    monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(tmp_path_factory.mktemp("data")))
    # `config init` creates the ingest folder; not under the developer's ~/Documents.
    inbox = tmp_path_factory.mktemp("inbox") / "Marginalia"
    monkeypatch.setattr("research_engine.config.settings.default_ingest_dir", lambda: inbox)


def _project(tmp_path: Path, env_body: str | None = None) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    if env_body is not None:
        (tmp_path / ".env").write_text(env_body)
    return tmp_path


# --- Locating the file -----------------------------------------------------


def test_finds_env_file_in_the_starting_directory(tmp_path: Path) -> None:
    root = _project(tmp_path, "RE_DEFAULT_LANGUAGE=en\n")
    resolution = find_env_file(root)
    assert resolution.path == root / ".env"
    assert resolution.exists


def test_finds_env_file_from_a_subdirectory(tmp_path: Path) -> None:
    """The actual trap: running the CLI from anywhere below the project root."""
    root = _project(tmp_path, "RE_DEFAULT_LANGUAGE=en\n")
    deep = root / "packages" / "core" / "src"
    deep.mkdir(parents=True)

    resolution = find_env_file(deep)
    assert resolution.path == root / ".env"


def test_search_stops_at_the_project_root(tmp_path: Path) -> None:
    """It must not wander up into $HOME and read a stranger's .env."""
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / ".env").write_text("RE_DEFAULT_LANGUAGE=de\n")
    inner = _project(outer / "project")

    resolution = find_env_file(inner)
    assert resolution.path is None
    assert not resolution.exists


def test_missing_env_file_is_reported_not_guessed(tmp_path: Path) -> None:
    root = _project(tmp_path)
    resolution = find_env_file(root)
    assert resolution.path is None
    assert "no .env found" in resolution.reason


def test_explicit_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, "RE_DEFAULT_LANGUAGE=en\n")
    elsewhere = tmp_path / "other.env"
    elsewhere.write_text("RE_DEFAULT_LANGUAGE=fr\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(elsewhere))

    resolution = find_env_file(root)
    assert resolution.path == elsewhere.resolve()


def test_override_pointing_at_nothing_is_loud_not_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typo'd RE_ENV_FILE must not silently fall through to a found .env."""
    root = _project(tmp_path, "RE_DEFAULT_LANGUAGE=en\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(tmp_path / "nope.env"))

    resolution = find_env_file(root)
    assert resolution.path is None
    assert "missing" in resolution.reason


# --- Loading ---------------------------------------------------------------


def test_values_load_from_the_resolved_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / "custom.env"
    env.write_text("RE_DEFAULT_LANGUAGE=de\nRE_LLM_BUDGET_USD=12.5\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(env))

    settings = load_settings()
    assert settings.default_language == "de"
    assert settings.llm_budget_usd == 12.5


def test_environment_beats_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / "custom.env"
    env.write_text("RE_DEFAULT_LANGUAGE=de\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(env))
    monkeypatch.setenv(f"{ENV_PREFIX}DEFAULT_LANGUAGE", "fr")

    assert load_settings().default_language == "fr"


# --- Reporting -------------------------------------------------------------


def test_report_attributes_each_value_to_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / "custom.env"
    env.write_text("RE_DEFAULT_LANGUAGE=de\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(env))
    monkeypatch.setenv(f"{ENV_PREFIX}SEARCH_WINDOW_MAX_TOKENS", "50")

    resolution = find_env_file(tmp_path)
    settings = Settings(_env_file=resolution.path)  # type: ignore[arg-type]
    by_name = {r.name: r for r in describe_settings(settings, resolution)}

    assert by_name["default_language"].source == "env file"
    assert by_name["search_window_max_tokens"].source == "environment"
    assert by_name["search_window_min_tokens"].source == "default"


def test_report_never_prints_secret_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / "custom.env"
    env.write_text("RE_ANTHROPIC_API_KEY=sk-ant-supersecret\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(env))

    resolution = find_env_file(tmp_path)
    settings = Settings(_env_file=resolution.path)  # type: ignore[arg-type]
    report = {r.name: r for r in describe_settings(settings, resolution)}["anthropic_api_key"]

    assert report.value == "SET"
    assert "supersecret" not in report.value
    assert report.source == "env file"


def test_a_value_equal_to_the_default_is_still_attributed_to_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact confusion this command exists to end.

    `.env` set a value to the same string as the default, so comparing value
    to default said "default" and the file looked unread. (It was `db_url`,
    back when that had a default; any string-valued setting shows it.)
    """
    default_model = type(Settings()).model_fields["embedding_model"].default
    env = tmp_path / "custom.env"
    env.write_text(f"RE_EMBEDDING_MODEL={default_model}\n")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(env))

    resolution = find_env_file(tmp_path)
    settings = Settings(_env_file=resolution.path)  # type: ignore[arg-type]
    report = {r.name: r for r in describe_settings(settings, resolution)}["embedding_model"]

    assert report.value == default_model
    assert report.source == "env file"


def test_env_file_keys_tolerate_comments_blanks_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / "custom.env"
    env.write_text(
        "# a comment\n\n"
        "export RE_DEFAULT_LANGUAGE=en\n"
        "  RE_SEARCH_WINDOW_MAX_TOKENS = 40 \n"
        "MALFORMED_LINE\n"
    )
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(env))

    resolution = find_env_file(tmp_path)
    settings = Settings(_env_file=resolution.path)  # type: ignore[arg-type]
    by_name = {r.name: r for r in describe_settings(settings, resolution)}

    assert by_name["default_language"].source == "env file"
    assert by_name["search_window_max_tokens"].source == "env file"


# --- The user-level file ------------------------------------------------------


def _user_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str = "") -> Path:
    data_dir = tmp_path / "home" / ".research-engine"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(data_dir))
    target = data_dir / ".env"
    target.write_text(body)
    return target


def test_the_user_file_is_found_when_no_checkout_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An MCP client starts the server from a directory that is not the user's."""
    target = _user_file(monkeypatch, tmp_path, "RE_LOG_LEVEL=DEBUG\n")
    elsewhere = tmp_path / "Applications"
    elsewhere.mkdir()

    resolution = find_env_file(elsewhere)

    assert resolution.path == target.resolve()
    assert "user config file" in resolution.reason
    assert not resolution.explicit


def test_a_checkout_env_file_still_beats_the_user_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user_file(monkeypatch, tmp_path)
    root = _project(tmp_path / "checkout", "RE_LOG_LEVEL=INFO\n")

    resolution = find_env_file(root)

    assert resolution.path == root / ".env"


def test_an_explicit_env_file_beats_the_user_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user_file(monkeypatch, tmp_path)
    explicit = tmp_path / "instance.env"
    explicit.write_text("")
    monkeypatch.setenv(f"{ENV_PREFIX}ENV_FILE", str(explicit))

    assert find_env_file(tmp_path).path == explicit.resolve()


def test_the_missing_report_names_both_places_looked(tmp_path: Path) -> None:
    resolution = find_env_file(_project(tmp_path))

    assert resolution.path is None
    assert "user config file" in resolution.reason


def test_user_file_follows_the_data_dir_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research_engine.config.settings import user_env_file

    monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(tmp_path / "elsewhere"))
    assert user_env_file() == tmp_path / "elsewhere" / ".env"

    monkeypatch.delenv(f"{ENV_PREFIX}DATA_DIR")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    assert user_env_file() == tmp_path / "home" / ".research-engine" / ".env"


# --- `config init` writes it --------------------------------------------------


class TestConfigInit:
    def _run(self, *args: str):
        from typer.testing import CliRunner

        from research_engine.cli.main import app

        return CliRunner().invoke(app, ["config", "init", *args])

    def test_writes_the_user_file_and_says_what_is_next(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data_dir = tmp_path / "data"
        monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(data_dir))

        result = self._run()

        assert result.exit_code == 0, result.output
        written = data_dir / ".env"
        assert written.is_file()
        body = written.read_text()
        # Not at a terminal: no key was asked for, and the line is a commented template.
        assert "# RE_ANTHROPIC_API_KEY=" in body
        assert "# RE_DB_URL=" in body
        assert "mcp-config" in result.output
        if __import__("os").name != "nt":
            assert (written.stat().st_mode & 0o777) == 0o600

    def test_refuses_to_overwrite_without_force(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = _user_file(monkeypatch, tmp_path, "RE_LOG_LEVEL=DEBUG\n")

        result = self._run()

        assert result.exit_code == 1
        assert "already exists" in result.output
        assert target.read_text() == "RE_LOG_LEVEL=DEBUG\n"

        forced = self._run("--force")
        assert forced.exit_code == 0, forced.output
        assert "RE_LOG_LEVEL=DEBUG" not in target.read_text()

    def test_offers_the_model_download_without_starting_it_off_a_terminal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CliRunner is not a terminal: the hint is printed, nothing is fetched."""
        from research_engine.adapters.inference import models
        from research_engine.cli import models as models_cli

        monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(models, "is_cached", lambda name: False)
        monkeypatch.setattr(models_cli, "local_inference_installed", lambda: True)
        monkeypatch.setattr(
            models_cli, "pull_models", lambda *a, **k: pytest.fail("must not download")
        )

        result = self._run()

        assert result.exit_code == 0, result.output
        assert "Search models not downloaded" in result.output
        assert "research-engine models pull" in result.output

    def test_names_the_ingest_folder_and_the_assistant_profile(self, tmp_path: Path) -> None:
        from research_engine.config.settings import default_ingest_dir, user_env_file

        result = self._run()

        assert result.exit_code == 0, result.output
        body = user_env_file().read_text()
        assert f"RE_INGEST_DIRS={default_ingest_dir()}" in body
        assert "RE_MCP_PROFILE=assistant" in body
        assert default_ingest_dir().is_dir()
        assert "Files for the assistant to add go in" in result.output

    def test_a_database_url_is_written_when_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data_dir = tmp_path / "data"
        monkeypatch.setenv(f"{ENV_PREFIX}DATA_DIR", str(data_dir))
        url = "postgresql+asyncpg://re:pw@db.lan:5432/research_engine"

        result = self._run("--db-url", url)

        assert result.exit_code == 0, result.output
        assert f"RE_DB_URL={url}" in (data_dir / ".env").read_text()
        # What it wrote is what settings read back.
        assert Settings(_env_file=data_dir / ".env").db_url == url


def test_config_show_masks_the_database_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`config init` sends people to `config show`; it must not print the password."""
    settings = Settings(_env_file=None, db_url="postgresql+asyncpg://re:do-not-print@db.lan/corpus")

    reports = {r.name: r for r in describe_settings(settings, find_env_file(tmp_path))}

    assert "do-not-print" not in reports["db_url"].value
    assert reports["db_url"].value == "postgresql+asyncpg://re:***@db.lan/corpus"
