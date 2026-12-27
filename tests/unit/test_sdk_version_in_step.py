"""Core asks for the SDK version it is developed against.

The unit suite runs core beside the SDK in this checkout, so it passes whatever
core's requirement says. In December 2026 core imported three names from the SDK
that no published SDK had, still accepted the published one, and could not start
when installed from scratch.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

import research_engine_sdk

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def test_core_requires_at_least_the_sdk_in_this_checkout() -> None:
    project = tomllib.loads((ROOT / "packages/core/pyproject.toml").read_text())["project"]
    requirements = [Requirement(line) for line in project["dependencies"]]
    (sdk,) = [r for r in requirements if r.name == "marginalia-ai-sdk"]
    floors = [s.version for s in sdk.specifier if s.operator == ">="]

    assert floors == [research_engine_sdk.__version__], (
        "core's floor for marginalia-ai-sdk and the SDK's version move together"
    )


def test_the_release_workflow_tests_with_that_sdk() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    pinned = re.findall(r"marginalia-ai-sdk==([0-9.]+[0-9])", workflow)
    pinned += re.findall(r"marginalia_ai_sdk-([0-9.]+[0-9])-py3", workflow)

    assert pinned
    assert set(pinned) == {research_engine_sdk.__version__}
