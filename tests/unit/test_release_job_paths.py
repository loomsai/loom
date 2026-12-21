"""Which release.yml jobs run, worked out from the workflow's own `if:`s.

A small evaluator for the expressions the release workflow uses, with GitHub's
rule that an `if` naming no status function also needs every job upstream to
have succeeded (an implicit `success()`), run over the paths a release takes:
the tag push, recovery on the published tag, a dry run, and a
failed build. Only a published release runs the tag paths for real, so this is
where they are checked before one."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.unit.workflow_expressions import expression_value

ROOT = Path(__file__).resolve().parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
STATUS = re.compile(r"\b(success|failure|always|cancelled)\(\)")


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _upstream(name: str) -> set[str]:
    seen: set[str] = set()
    todo = _needs(JOBS[name])
    while todo:
        job = todo.pop()
        if job not in seen:
            seen.add(job)
            todo += _needs(JOBS[job])
    return seen


def run(
    *,
    event: str,
    dry_run: bool | None,
    published: bool,
    fail: frozenset[str] = frozenset(),
    prerelease: bool = False,
    engine: str = "true",
) -> set[str]:
    """The jobs that run, every one that runs succeeding unless named in `fail`. A push
    passes `dry_run=None`, where GitHub's inputs read as null."""
    result: dict[str, str] = {}
    outputs = {
        ("preflight", "outputs.images_published"): "true" if published and not dry_run else "",
        ("version", "outputs.prerelease"): "true" if prerelease else "false",
        # lite.yml's: whether the chdb-core release Lite pins is on PyPI.
        ("lite", "outputs.engine_published"): engine,
    }
    plain = {"inputs.dry_run": dry_run, "github.event_name": event}

    for name in JOBS:  # the file lists each job after the ones it needs
        direct = set(_needs(JOBS[name]))

        # needs.X.* is defined for a direct need only; on GitHub anything else is null.
        def lookup(job: str, field: str, direct: set[str] = direct) -> str | None:
            if job not in direct:
                return None
            return result[job] if field == "result" else outputs[job, field]

        context = {"N": lookup, "C": plain.__getitem__}
        condition = JOBS[name].get("if", "")
        implicit = not STATUS.search(str(condition))
        ready = all(result[up] == "success" for up in _upstream(name)) if implicit else True
        runs = ready and (not condition or bool(expression_value(str(condition), context)))
        result[name] = ("failure" if name in fail else "success") if runs else "skipped"
    return {name for name, state in result.items() if state != "skipped"}


BUILD = {"version", "preflight", "clickhouse", "build", "verify", "rust-package", "lite"}
REGISTRIES = {"pypi", "pypi-lite", "npm", "npm-lite", "mcp-registry", "crates-io"}
RELEASE = {"github-release", "sign-files", "attach-signatures"}
OUTSIDE = {"release-check", "sdk-check"}
PUBLISH = RELEASE | REGISTRIES | OUTSIDE


def test_a_tag_push_builds_tags_and_publishes_to_every_registry() -> None:
    ran = run(event="push", dry_run=None, published=False)
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | PUBLISH


def test_recovery_on_the_published_tag_reaches_every_registry() -> None:
    """No image is built, tagged or signed again: their signatures are verified,
    and the registries still publish."""
    ran = run(event="workflow_dispatch", dry_run=False, published=True)
    assert ran == BUILD | {"sign", "docker-smoke"} | PUBLISH


def test_a_dispatch_on_a_tag_whose_images_are_not_out_builds_them_and_publishes() -> None:
    ran = run(event="workflow_dispatch", dry_run=False, published=False)
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | PUBLISH


def test_a_prerelease_tag_skips_the_mcp_listing_and_the_stable_crate() -> None:
    ran = run(event="push", dry_run=None, published=False, prerelease=True)
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | RELEASE | OUTSIDE | {
        "pypi",
        "npm",
    }


def test_a_dry_run_builds_and_smokes_and_publishes_nothing() -> None:
    ran = run(event="workflow_dispatch", dry_run=True, published=True)
    assert ran == BUILD | {"docker", "docker-smoke"}


@pytest.mark.parametrize(("event", "dry_run"), [("push", None), ("workflow_dispatch", False)])
@pytest.mark.parametrize(
    "failed",
    ["docker", "docker-tag", "sign", "docker-smoke", "verify", "rust-package", "preflight"],
)
def test_a_failure_before_the_release_publishes_nothing(
    failed: str, event: str, dry_run: bool | None
) -> None:
    ran = run(event=event, dry_run=dry_run, published=False, fail=frozenset({failed}))
    assert not ran & PUBLISH


@pytest.mark.parametrize("failed", ["verify", "clickhouse", "preflight"])
def test_a_failure_on_the_published_tag_smokes_and_publishes_nothing(failed: str) -> None:
    ran = run(event="workflow_dispatch", dry_run=False, published=True, fail=frozenset({failed}))
    assert not ran & ({"docker-smoke"} | PUBLISH)


def test_a_tag_push_whose_images_are_published_builds_and_tags_none() -> None:
    """A re-run of every job, or the tag pushed again at the same commit: what is
    out is verified, not signed."""
    ran = run(event="push", dry_run=None, published=True)
    assert ran == BUILD | {"sign", "docker-smoke"} | PUBLISH


@pytest.mark.parametrize(("event", "dry_run"), [("push", None), ("workflow_dispatch", False)])
@pytest.mark.parametrize("failed", ["docker-smoke", "sign"])
def test_a_failed_smoke_or_signature_on_the_published_tag_publishes_nothing(
    failed: str, event: str, dry_run: bool | None
) -> None:
    ran = run(event=event, dry_run=dry_run, published=True, fail=frozenset({failed}))
    assert not ran & PUBLISH


def test_a_dry_run_whose_build_fails_smokes_nothing() -> None:
    ran = run(event="workflow_dispatch", dry_run=True, published=False, fail=frozenset({"docker"}))
    assert "docker-smoke" not in ran


def test_a_failed_release_step_signs_and_publishes_nothing() -> None:
    ran = run(
        event="workflow_dispatch", dry_run=False, published=True, fail=frozenset({"github-release"})
    )
    assert not ran & (PUBLISH - {"github-release"})


@pytest.mark.parametrize("failed", ["sign-files", "attach-signatures"])
def test_a_failed_file_signature_attaches_nothing_and_skips_the_release_check(failed: str) -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({failed}))
    assert not ran & (({"attach-signatures"} | OUTSIDE | REGISTRIES) - {failed})


@pytest.mark.parametrize("failed", ["lite", "pypi-lite"])
def test_a_failed_lite_holds_a_finals_sdk_that_runs_it(failed: str) -> None:
    held = {"pypi", "sdk-check", "npm-lite"} | ({"pypi-lite"} if failed == "lite" else set())
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({failed}))
    assert not ran & held and PUBLISH - held - {failed} <= ran


def test_before_lites_engine_is_published_a_final_publishes_no_lite_and_holds_nothing() -> None:
    ran = run(event="push", dry_run=None, published=False, engine="false")
    assert "pypi-lite" not in ran
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | PUBLISH - {
        "pypi-lite",
        "npm-lite",
    }


def test_a_failed_lite_before_its_engine_is_published_holds_only_lite() -> None:
    # lite's engine job answered false, so the SDK does not wait on a Lite that no
    # final publishes yet, whichever later lite.yml job failed.
    ran = run(event="push", dry_run=None, published=False, engine="false", fail=frozenset({"lite"}))
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | PUBLISH - {
        "pypi-lite",
        "npm-lite",
    }


def test_when_pypi_did_not_say_whether_lites_engine_is_out_a_final_holds_its_sdk() -> None:
    # A final's SDK pins its own Lite: shipping it while that Lite went unpublished
    # would hand out an SDK whose Lite does not install.
    ran = run(event="push", dry_run=None, published=False, engine="unknown")
    assert not ran & {"pypi-lite", "npm-lite", "pypi", "sdk-check"}


def test_a_candidates_sdk_does_not_wait_on_lite() -> None:
    ran = run(
        event="push", dry_run=None, published=False, prerelease=True, fail=frozenset({"lite"})
    )
    assert "pypi" in ran and not ran & {"pypi-lite", "npm-lite"}


def test_a_failed_outside_check_blocks_registry_publication() -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({"release-check"}))
    assert not ran & (REGISTRIES | {"sdk-check"})


@pytest.mark.parametrize("failed", ["pypi", "npm"])
def test_a_failed_sdk_publish_blocks_the_outside_sdk_check(failed: str) -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({failed}))
    assert "sdk-check" not in ran


def test_a_failed_crate_publish_still_checks_pypi_and_npm_from_outside() -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({"crates-io"}))
    assert "sdk-check" in ran
    # The crate is installed from crates.io only once that job passed.
    assert JOBS["sdk-check"]["with"]["rust_sdk_version"].startswith(
        "${{ needs.crates-io.result == 'success' && "
    )
