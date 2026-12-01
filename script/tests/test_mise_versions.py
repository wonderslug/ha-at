"""Every mise the workflows install meets the min_version that mise.toml requires."""

from collections.abc import Iterator
from pathlib import Path
import tomllib
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
MISE_ACTION = "jdx/mise-action@"


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _steps(document: Any) -> Iterator[dict[str, Any]]:
    """Yield the steps of every job in a workflow, or of a composite action."""
    if not isinstance(document, dict):
        return
    yield from document.get("runs", {}).get("steps", []) or []
    for job in (document.get("jobs") or {}).values():
        yield from job.get("steps", []) or []


def _pinned_versions() -> list[tuple[str, str]]:
    """Return (file, version) for every mise-action step that pins a mise version."""
    files = sorted((ROOT / ".github").glob("workflows/*.y*ml")) + sorted((ROOT / ".github").glob("actions/**/*.y*ml"))
    return [
        (str(path.relative_to(ROOT)), str(step["with"]["version"]))
        for path in files
        for step in _steps(yaml.safe_load(path.read_text(encoding="utf-8")))
        if str(step.get("uses", "")).startswith(MISE_ACTION) and "version" in (step.get("with") or {})
    ]


@pytest.mark.unit
def test_workflows_install_at_least_the_required_mise() -> None:
    """A workflow pinning an older mise fails at setup, because mise.toml refuses to run below min_version."""
    required = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))["min_version"]
    pinned = _pinned_versions()

    too_old = [f"{file}: {version}" for file, version in pinned if _version(version) < _version(required)]

    assert pinned, "no mise-action step with a version found; the test no longer sees the workflows"
    assert not too_old, f"mise.toml requires {required}, but these install an older mise: {too_old}"
