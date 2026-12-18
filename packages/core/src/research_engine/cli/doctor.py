"""`research-engine doctor` — check the installation, then the corpus."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    from research_engine.services.diagnostics.corpus_check import CorpusReport
    from research_engine.services.diagnostics.install_check import InstallReport

doctor_app = typer.Typer(no_args_is_help=False)

_MARK = {True: "FAIL", False: "ok"}
_STATUS_MARK = {"ok": "  ok", "warn": "warn", "fail": "FAIL", "skip": "skip"}


@dataclass
class DoctorOutcome:
    install: InstallReport | None
    corpus: CorpusReport | None
    corpus_error: str | None = None


@doctor_app.callback(invoke_without_command=True)
def doctor(
    ctx: typer.Context,
    samples: int = typer.Option(5, "--samples", help="Offending ids to show per failing check."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="List passing checks too."),
    install: bool = typer.Option(
        True, "--install/--no-install", help="Check the installation first."
    ),
    corpus: bool = typer.Option(
        True, "--corpus/--no-corpus", help="Check the corpus against its invariants."
    ),
    quick: bool = typer.Option(
        False, "--quick", help="Skip the timed embedding, which loads the model."
    ),
) -> None:
    """Check this installation, then the stored data, and name what fixes each finding.

    The installation section answers what a fresh laptop needs to know: the
    Python version, which extras are installed, where settings were read
    from, whether the database starts and its schema is current, whether the
    models are downloaded and how fast they run here, and which installed
    plugins are not running. The corpus section asks the invariants the test
    suite asserts on fixtures of the rows actually stored.

    Reports only; nothing is written. Exits non-zero on a failed check.
    """
    if ctx.invoked_subcommand is not None:
        return
    outcome = asyncio.run(_run(samples, install=install, corpus=corpus, quick=quick))
    failed = False
    if outcome.install is not None:
        _print_install(outcome.install, verbose=verbose)
        failed = failed or bool(outcome.install.failures)
    if outcome.corpus is not None:
        _print(outcome.corpus, verbose=verbose)
        failed = failed or bool(outcome.corpus.critical)
    elif outcome.corpus_error:
        typer.echo(f"Corpus check skipped: {outcome.corpus_error}\n")
    if failed:
        raise typer.Exit(code=1)


async def _run(sample_size: int, *, install: bool, corpus: bool, quick: bool) -> DoctorOutcome:
    from research_engine.config import load_settings
    from research_engine.config.settings import find_env_file
    from research_engine.services.diagnostics.install_check import (
        check_install,
        plugin_checks,
    )

    settings = load_settings()
    outcome = DoctorOutcome(install=None, corpus=None)
    if install:
        outcome.install = await check_install(
            settings, find_env_file(warn=False), time_embed=not quick
        )
    if not corpus:
        return outcome

    from research_engine.composition import build_container
    from research_engine.services.diagnostics.corpus_check import CorpusChecker

    try:
        container = await build_container(settings)
    except Exception as exc:  # noqa: BLE001 - reported, with the install findings above it
        outcome.corpus_error = str(exc).splitlines()[0][:200]
        return outcome
    try:
        if outcome.install is not None:
            try:
                from research_engine.plugins.activation import PluginActivationManager

                statuses = await PluginActivationManager(container.plugin_activations).inventory()
                plugin_checks(outcome.install, statuses)
            except Exception as exc:  # noqa: BLE001
                outcome.install.add("plugins", "warn", f"could not be listed: {exc}")
        outcome.corpus = await CorpusChecker(container.engine).run(sample_size=sample_size)
    finally:
        await container.close()
    return outcome


def _print_install(report: InstallReport, *, verbose: bool) -> None:
    typer.echo("Installation\n")
    for check in report.checks:
        if check.status == "ok" and not verbose:
            continue
        typer.echo(f"  [{_STATUS_MARK[check.status]}] {check.name}: {check.detail}")
        if check.fix:
            typer.echo(f"         fix: {check.fix}")
    shown = [c for c in report.checks if c.status != "ok" or verbose]
    if not shown:
        typer.echo("  Everything checked is in place.")
    elif not verbose:
        oks = len(report.checks) - len(shown)
        if oks:
            typer.echo(f"\n  {oks} check(s) passed; --verbose lists them.")
    typer.echo("")


def _print(report: CorpusReport, *, verbose: bool) -> None:
    checks = report.sorted_checks()
    total = checks[0].total if checks else 0
    typer.echo(f"Corpus check — {total or 0} passages\n")

    for check in checks:
        if check.skipped:
            continue
        if not check.failed and not verbose:
            continue
        mark = _MARK[check.failed]
        line = f"  [{mark:>4}] {check.name}"
        if check.failed:
            line += f"  ({check.count})"
        typer.echo(line)
        if not check.failed:
            continue
        typer.echo(f"         {check.description}")
        for sample in check.samples:
            typer.echo(f"         - {sample}")
        if check.remedy:
            typer.echo(f"         fix: {check.remedy}")
        typer.echo("")

    if report.skipped:
        # A check that could not run verified nothing. Saying so is the whole
        # difference between "clean" and "unexamined".
        typer.echo(f"  {len(report.skipped)} check(s) could not run:")
        for check in report.skipped:
            typer.echo(
                f"         - {check.name}: {check.description.split('— could not run: ')[-1]}"
            )
        typer.echo("")

    failures = report.failures
    if not failures:
        typer.echo("  All checks that ran passed.")
        return

    critical = len(report.critical)
    typer.echo(
        f"\n{len(failures)} check(s) failed, {critical} critical."
        if critical
        else f"\n{len(failures)} check(s) failed, none critical."
    )
