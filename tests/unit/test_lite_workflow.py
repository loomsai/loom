"""The lite workflow is valid YAML with each key once and publishes nothing itself: the
release workflow calls it and publishes both wheels of a final release once the release
is out. The integration suite on Lite runs on a manual dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"


class _UniqueKeys(yaml.SafeLoader):
    """A loader that refuses a key repeated in one mapping, as GitHub does."""


def _mapping(loader: _UniqueKeys, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"{key!r} is already defined", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node)


_UniqueKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _workflow(name: str) -> dict[Any, Any]:
    return dict(yaml.load((WORKFLOWS / name).read_text(), Loader=_UniqueKeys))


def _jobs(name: str = "lite.yml") -> dict[str, Any]:
    return dict(_workflow(name)["jobs"])


def test_lite_publishes_nothing_on_its_own_events() -> None:
    # A push to main or a stray tag never uploads: PyPI takes a version once.
    lite = _workflow("lite.yml")
    assert not any("id-token" in (job.get("permissions") or {}) for job in lite["jobs"].values())
    # PyYAML reads the `on` key as True.
    assert "tags" not in lite[True]["push"] and "workflow_call" in lite[True]


def test_windows_service_installs_only_hashed_wheels() -> None:
    (install,) = [
        line.split()
        for step in _jobs()["windows-service"]["steps"]
        for line in step.get("run", "").splitlines()
        if "pip install" in line
    ]
    assert {"--user", "--require-hashes", "--only-binary=:all:", "--no-deps"} <= set(install)
    # The test's requirements travel with the wheels but must stay out of the release.
    requirements = install[install.index("-r") + 1]
    assert any(
        line.startswith("rm ") and requirements in line.split()
        for step in _jobs("release.yml")["pypi-lite"]["steps"]
        for line in step.get("run", "").splitlines()
    )


def test_a_final_release_publishes_both_wheels_after_the_release_is_out() -> None:
    jobs = _jobs("release.yml")
    assert jobs["lite"]["uses"] == "./.github/workflows/lite.yml"
    # A dry run keeps its files a day and runs apart from the tag's real run.
    assert jobs["lite"]["with"] == {"release": True, "dry_run": "${{ inputs.dry_run == true }}"}
    publish = jobs["pypi-lite"]
    assert publish["environment"]["name"] == "pypi-lite"
    assert publish["permissions"] == {"id-token": "write"}
    assert publish["needs"] == ["version", "release-check", "lite"]
    for condition in (
        "needs.release-check.result == 'success'",
        "needs.lite.result == 'success'",
        "needs.version.outputs.prerelease != 'true'",
    ):
        assert condition in publish["if"]
    assert any(
        str(step.get("uses", "")).startswith("pypa/gh-action-pypi-publish@")
        for step in publish["steps"]
    )


def test_npm_publishes_the_smoked_launcher_after_its_python_package() -> None:
    lite = _jobs()
    publish = _jobs("release.yml")["npm-lite"]
    assert publish["environment"]["name"] == "npm"
    assert "pypi-lite" in publish["needs"]
    assert "needs.pypi-lite.result == 'success'" in publish["if"]
    for job, action in [
        (lite["build"], "upload"),
        (lite["smoke"], "download"),
        (publish, "download"),
    ]:
        assert any(
            step.get("uses", "").startswith(f"actions/{action}-artifact@")
            and step["with"]["name"] == "lite-npm"
            for step in job["steps"]
        )


def test_the_integration_suite_on_lite_runs_on_a_manual_dispatch_alone() -> None:
    integration = _jobs()["integration"]
    # Not when release.yml calls it from a dispatched dry run.
    assert integration["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && !inputs.release }}"
    )
    assert "permissions" not in integration and "environment" not in integration
    assert [step.get("run") for step in integration["steps"]][-1] == "make test-integration-lite"
