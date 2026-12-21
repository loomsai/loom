"""Each action on the release path that caches by default sets the input that turns its cache off.

An action's default is no guarantee: setup-uv's `auto` restores and saves a cache
on a manual dispatch, setup-node caches once a root package.json names npm,
setup-buildx caches the buildx binary it downloads, and trivy-action restores and
saves the Trivy binary and its vulnerability database.
The release path is release.yml and every local workflow it calls, found by
walking each job's `uses:`, so a newly called workflow is checked too."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
# Each action that caches by default, and the input that turns it off when false.
CACHE_OFF = {
    "astral-sh/setup-uv": "enable-cache",
    "actions/setup-node": "package-manager-cache",
    "docker/setup-buildx-action": "cache-binary",
    "aquasecurity/trivy-action": "cache",
}


def _release_workflows() -> dict[str, dict[str, Any]]:
    """The jobs of release.yml and of each local workflow it calls, directly or through another."""
    todo = [".github/workflows/release.yml"]
    workflows: dict[str, dict[str, Any]] = {}
    while todo:
        path = todo.pop()
        if path in workflows:
            continue
        jobs = workflows[path] = yaml.safe_load((ROOT / path).read_text())["jobs"]
        todo += [
            job["uses"].removeprefix("./")
            for job in jobs.values()
            if job.get("uses", "").startswith("./")
        ]
    return workflows


def _caching_steps() -> Iterator[tuple[str, str, str, dict[str, Any]]]:
    for path, jobs in _release_workflows().items():
        for name, job in jobs.items():
            for step in job.get("steps", []):
                action = step.get("uses", "").partition("@")[0]
                if action in CACHE_OFF:
                    yield path, name, action, step


def test_the_release_path_includes_the_workflows_release_calls() -> None:
    assert {
        ".github/workflows/release.yml",
        ".github/workflows/lite.yml",
        ".github/workflows/release-check.yml",
    } <= set(_release_workflows())


def test_every_release_step_that_caches_by_default_turns_its_cache_off() -> None:
    found: set[str] = set()
    cached: list[str] = []
    for path, job, action, step in _caching_steps():
        found.add(action)
        key = CACHE_OFF[action]
        if (step.get("with") or {}).get(key) is not False:
            cached.append(f"{path} job {job}: {action} without `{key}: false`")
    # An action renamed in the workflows would otherwise leave nothing to check.
    assert found == set(CACHE_OFF)
    assert not cached
