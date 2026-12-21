"""Every workflow job that runs ClickHouse takes the one release the run resolved.

The unit job copies its clickhouse binary out of that image, so the
clickhouse-local checks and the integration server parse the same SQL, and
`latest` moving mid-run cannot split them. A release bundle names the release
its run migrated, schema-checked and smoke-tested. One CI job takes the other
release the run resolved, the newest patch of the oldest minor Loom runs on, and
runs the integration cases marked `oldest_clickhouse` on it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from server.core.schema import preflight
from server.core.schema.preflight import MIN_VERSION

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
LOOKUP = Path("dev") / "clickhouse_release.sh"
PREFLIGHT = Path("server") / "core" / "schema" / "preflight.py"
RESOLVED = "${{ needs.clickhouse.outputs.image }}"
OLDEST = "${{ needs.clickhouse.outputs.oldest_image }}"
OLDEST_JOB = "integration-oldest"
FLOOR = ".".join(map(str, MIN_VERSION))


def _jobs(name: str) -> dict[str, dict]:
    return yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else needs


def _env(job: dict) -> dict[str, str]:
    """The job's env and every step's, merged."""
    env = dict(job.get("env", {}))
    for step in job["steps"]:
        env.update(step.get("env", {}))
    return env


def test_ci_jobs_that_run_clickhouse_take_the_resolved_release() -> None:
    jobs = {
        name: job
        for name, job in _jobs("ci.yml").items()
        if any(
            "ci_start_clickhouse" in s.get("run", "") or "LOOM_CLICKHOUSE_IMAGE" in s.get("run", "")
            for s in job["steps"]
        )
    }
    assert {"unit", "schema-check", "integration", OLDEST_JOB} <= set(jobs)
    for name, job in jobs.items():
        assert "clickhouse" in _needs(job), name
        release = OLDEST if name == OLDEST_JOB else RESOLVED
        assert _env(job)["LOOM_CLICKHOUSE_IMAGE"] == release, name


def test_no_ci_job_names_a_clickhouse_image_itself() -> None:
    assert "clickhouse/clickhouse-server:" not in (WORKFLOWS / "ci.yml").read_text()


def test_both_docker_smoke_architectures_take_one_release() -> None:
    job = _jobs("docker-smoke.yml")["quickstart"]
    assert "clickhouse" in _needs(job) and RESOLVED in _env(job).values()


def test_the_release_bundle_and_its_smoke_take_the_checked_release() -> None:
    jobs = _jobs("release.yml")
    for name in ("build", "docker-smoke"):
        assert "clickhouse" in _needs(jobs[name]), name
        assert RESOLVED in _env(jobs[name]).values(), name


def test_the_dev_chart_and_the_release_example_pin_an_admitted_clickhouse() -> None:
    """Fails when a release the chart starts, or the one the release input offers as its
    example, is one Loom refuses to start on."""
    chart = yaml.safe_load((ROOT / "deploy" / "helm" / "loom" / "values.yaml").read_text())
    example = yaml.safe_load((WORKFLOWS / "release.yml").read_text())
    # PyYAML reads the workflow's `on:` key as True.
    description = example[True]["workflow_dispatch"]["inputs"]["clickhouse_image"]["description"]
    (offered,) = re.findall(r"clickhouse/clickhouse-server:([\d.]+\d)", description)
    for image in (chart["devClickhouse"]["image"], f"clickhouse/clickhouse-server:{offered}"):
        assert preflight.admitted(image.rsplit(":", 1)[1]), image


def test_every_line_named_in_the_patch_map_is_at_or_above_the_floor_line() -> None:
    """Fails when the map names a line below `MIN_VERSION`, which the line check refuses
    before the map is read, or a patch of another line than its key."""
    assert MIN_VERSION in preflight.MIN_PATCH_BY_LINE
    for line, patch in preflight.MIN_PATCH_BY_LINE.items():
        assert line >= MIN_VERSION and patch[:2] == line and len(patch) == 4, line


def test_a_failed_lookup_fails_its_step() -> None:
    """`echo "image=$(…)"` exits 0 when the lookup fails; an assignment does not."""
    for name in ("ci.yml", "release.yml", "docker-smoke.yml", "cell-nightly.yml"):
        for line in (WORKFLOWS / name).read_text().splitlines():
            if '>> "$GITHUB_OUTPUT"' in line:
                assert "$(" not in line, (name, line)


def test_the_release_checks_its_clickhouse_before_pinning_it() -> None:
    job = _jobs("release.yml")["clickhouse"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert "server.cli migrate" in script and "make schema-check" in script
    assert "clickhouse" in _needs(_jobs("release.yml")["verify"])


def test_the_release_clickhouse_job_sees_the_candidate_tags() -> None:
    """Without the tags, `prepare.py candidates-on-head` finds no candidate and a
    final resolves `latest` instead of its soaked release."""
    job = _jobs("release.yml")["clickhouse"]
    (checkout,) = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["fetch-depth"] == 0


def test_a_dispatch_names_its_clickhouse_through_the_environment() -> None:
    """The input reaches the shell as data; the script checks it
    (test_release_clickhouse.py)."""
    (step,) = [s for s in _jobs("release.yml")["clickhouse"]["steps"] if s.get("id") == "resolve"]
    assert step["env"]["CLICKHOUSE_IMAGE"] == "${{ inputs.clickhouse_image }}"
    assert "inputs." not in step["run"]
    assert "scripts/release/release_clickhouse.sh" in step["run"]


def test_the_clickhouse_job_resolves_the_oldest_release_too() -> None:
    """Fails when the job has no `oldest_image` output or never looks that release up."""
    job = _jobs("ci.yml")["clickhouse"]
    assert job["outputs"]["oldest_image"] == "${{ steps.resolve.outputs.oldest_image }}"
    (step,) = [s for s in job["steps"] if s.get("id") == "resolve"]
    assert "oldest_image=$(bash dev/clickhouse_release.sh oldest)" in step["run"]
    assert 'echo "oldest_image=$oldest_image" >> "$GITHUB_OUTPUT"' in step["run"]


def test_the_oldest_job_runs_the_marked_cases_in_the_integration_posture() -> None:
    """Fails when the job's environment differs from the integration job's by more than
    the release, when it tests before it migrated and booted, or when it runs another
    selection than the marker's."""
    jobs = _jobs("ci.yml")
    job = jobs[OLDEST_JOB]
    assert job["env"] == {**jobs["integration"]["env"], "LOOM_CLICKHOUSE_IMAGE": OLDEST}
    scripts = [step.get("run", "") for step in job["steps"]]
    words = ("ci_start_clickhouse.sh", "server.cli migrate", "scripts/serve.sh", "pytest ")
    at = [next(i for i, script in enumerate(scripts) if word in script) for word in words]
    assert at == sorted(at)
    assert scripts[at[-1]].split()[:2] == ["pytest", "tests/integration"]
    assert "-m oldest_clickhouse" in scripts[at[-1]]


Lookup = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def asked(tmp_path: Path) -> Path:
    """The file the stub `docker` appends each image it is asked about to."""
    return tmp_path / "asked"


@pytest.fixture
def lookup(tmp_path: Path, asked: Path) -> Lookup:
    """Run a copy of the lookup script beside a copy of the preflight module (or the text
    `floor` gives it), with a `docker` on PATH that answers `version` for any image."""
    tree = tmp_path / "tree"
    for path in (LOOKUP, PREFLIGHT):
        (tree / path).parent.mkdir(parents=True)
        shutil.copy(ROOT / path, tree / path)
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    # Called as: docker buildx imagetools inspect <image> --format <template>
    docker.write_text('#!/bin/sh\necho "$4" >> "$STUB_ASKED"\necho "$STUB_VERSION"\n')
    docker.chmod(0o755)

    def run(*args: str, version: str, floor: str | None = None) -> subprocess.CompletedProcess[str]:
        if floor is not None:
            (tree / PREFLIGHT).write_text(floor)
        env = {
            **os.environ,
            "PATH": f"{docker.parent}{os.pathsep}{os.environ['PATH']}",
            "STUB_ASKED": str(asked),
            "STUB_VERSION": version,
        }
        return subprocess.run(
            ["bash", str(tree / LOOKUP), *args], env=env, capture_output=True, text=True
        )

    return run


def test_the_oldest_release_is_the_newest_patch_of_the_floor_preflight_names(
    lookup: Lookup, asked: Path
) -> None:
    """Fails when the script cannot read the `MIN_VERSION` line as the module writes it,
    or asks the registry about another tag than that minor's."""
    result = lookup("oldest", version=f"{FLOOR}.5.143")
    assert result.stdout == f"clickhouse/clickhouse-server:{FLOOR}.5.143\n", result.stderr
    assert asked.read_text().split() == [f"clickhouse/clickhouse-server:{FLOOR}"]


def test_the_floor_is_read_from_min_version_and_never_from_the_script(
    lookup: Lookup, asked: Path
) -> None:
    """Fails when the script holds a release of its own: a floor that moves in the
    preflight module would leave the job on the release the script names."""
    result = lookup("oldest", version="31.2.7.9", floor="MIN_VERSION = (31, 2)\n")
    assert result.stdout == "clickhouse/clickhouse-server:31.2.7.9\n", result.stderr
    assert asked.read_text().split() == ["clickhouse/clickhouse-server:31.2"]
    assert not re.search(r"\d+\.\d+", (ROOT / LOOKUP).read_text())


@pytest.mark.parametrize("version", ["31.3.1.1", "31.20.1.1", "3112.1.1", "31.2.1", "head", ""])
def test_a_minor_tag_that_names_no_release_of_that_minor_is_refused(
    lookup: Lookup, version: str
) -> None:
    result = lookup("oldest", version=version, floor="MIN_VERSION = (31, 2)\n")
    assert (result.returncode, result.stdout) == (1, "")
    assert "clickhouse/clickhouse-server:31.2 names no release version" in result.stderr


def test_a_floor_the_script_cannot_read_fails_before_any_lookup(
    lookup: Lookup, asked: Path
) -> None:
    result = lookup("oldest", version="31.2.7.9", floor="MIN_VERSION: tuple = (31, 2)\n")
    assert (result.returncode, result.stdout) == (1, "")
    assert "MIN_VERSION" in result.stderr and not asked.exists()


def test_without_an_argument_the_release_latest_names_is_printed(
    lookup: Lookup, asked: Path
) -> None:
    result = lookup(version="31.9.18.11")
    assert result.stdout == "clickhouse/clickhouse-server:31.9.18.11\n", result.stderr
    assert asked.read_text().split() == ["clickhouse/clickhouse-server:latest"]


def test_an_argument_the_script_does_not_know_is_a_usage_error(lookup: Lookup, asked: Path) -> None:
    result = lookup("newest", version="31.9.18.11")
    assert (result.returncode, result.stdout) == (2, "")
    assert not asked.exists()
