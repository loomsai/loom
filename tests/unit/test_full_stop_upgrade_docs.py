"""The Helm steps of the full stop from 1.4 (docs/operations/upgrades.md) name objects
and labels the chart they act on renders: step 3 stops a 1.4 release, rollback step 2
stops the release after it, and step 6 resumes that release's analytics export."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from scripts.gates.helm_metadata_egress import EVERYTHING, sets
from scripts.gates.helm_workers import objects, render

ROOT = Path(__file__).resolve().parents[2]
# What every 1.4 chart renders with EVERYTHING on, by the component label of each pod
# template step 3 stops. CI checks out no tags, so it is pinned here.
ON_1_4 = {
    "Deployment/loom": "web",
    "Deployment/loom-workers": "workers",
    "CronJob/loom-analytics-export": "analytics-export",
}
KINDS = {"deploy": "Deployment", "statefulset": "StatefulSet", "cronjob": "CronJob"}


def commands(start: str, end: str) -> str:
    """The shell blocks of the full stop's text from `start` to `end`."""
    text = (ROOT / "docs/operations/upgrades.md").read_text()
    section = text.split("\n## The full stop from 1.4\n", 1)[1].split("\n## ", 1)[0]
    assert start in section, start
    part = section.split(start, 1)[1].split(end, 1)[0]
    return "\n".join(re.findall(r"```bash\n(.*?)```", part, re.DOTALL))


def named(block: str) -> tuple[set[str], set[str]]:
    """The objects and the pod components the kubectl commands name."""
    found = {
        f"{KINDS[k]}/{n}"
        for k, n in re.findall(r"\b(deploy|statefulset|cronjob)[/ ]([\w-]+)", block)
    }
    components = set(re.findall(r"component=([\w-]+)", block))
    for group in re.findall(r"component in \(([^)]*)\)", block):
        components |= set(group.split(","))
    return found, components


def listing_apart(block: str) -> tuple[str, str]:
    """The commands before the block's `# Then:` pod listing, and that listing."""
    steps, rest = block.split("# Then:\n")
    return steps, rest.splitlines()[0]


def pod_components(docs: list[dict[str, Any]]) -> dict[str, str]:
    """Each object whose pods carry the release's labels, by their component."""
    out = {}
    for doc in docs:
        spec = doc.get("spec", {})
        pod = spec.get("template") or spec.get("jobTemplate", {}).get("spec", {}).get("template")
        labels = (pod or {}).get("metadata", {}).get("labels", {})
        if labels.get("app.kubernetes.io/instance") == "loom":
            out[f"{doc['kind']}/{doc['metadata']['name']}"] = labels["app.kubernetes.io/component"]
    return out


def test_step_3_stops_what_a_1_4_release_runs() -> None:
    block = commands("\n3. Stop every process of the old build", "\n4. ")
    steps, listing = listing_apart(block)
    found, components = named(steps)
    assert found == set(ON_1_4)
    assert components == {ON_1_4["CronJob/loom-analytics-export"]}
    # The command under `# Then:` lists what is left of the web, workers and export pods.
    assert named(listing)[1] == set(ON_1_4.values())


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
@pytest.mark.parametrize("tag", ["v1.4.0", "v1.4.1", "v1.4.2"])
def test_the_pin_is_what_each_1_4_chart_renders(tag: str, tmp_path: Path) -> None:
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", tag, "deploy/helm/loom"], capture_output=True
    )
    if archive.returncode:
        pytest.skip(f"no {tag} in this checkout")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(tmp_path, filter="data")
    pods = pod_components(render(*sets(*EVERYTHING), chart=tmp_path / "deploy/helm/loom"))
    assert {k: v for k, v in pods.items() if v in ON_1_4.values()} == ON_1_4


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_rollback_stops_and_step_6_resumes_what_the_chart_renders() -> None:
    rendered = objects(render(*sets(*EVERYTHING)))
    pods = pod_components(list(rendered.values()))
    block = commands("\n2. Pause the jobs and keep the new image", "\n3. ")
    steps, listing = listing_apart(block)
    found, components = named(steps)
    assert found == {"Deployment/loom", "StatefulSet/loom-workers"}
    assert components == {pods["StatefulSet/loom-workers"]}
    # The command under `# Then:` lists what is left of the web, workers and export pods.
    stopped = ["Deployment/loom", "StatefulSet/loom-workers", "CronJob/loom-analytics-export"]
    assert named(listing)[1] == {pods[name] for name in stopped}
    # A scale-down would delete the workers' claims, so rollback step 2 orphans the
    # StatefulSet.
    workers = rendered["StatefulSet/loom-workers"]["spec"]
    assert workers["persistentVolumeClaimRetentionPolicy"]["whenScaled"] == "Delete"
    assert "delete statefulset loom-workers --cascade=orphan" in block
    # Step 6 resumes the export by hand, since an upgrade leaves `suspend` as it is, and
    # exports again the days a stop past this deadline skipped.
    cronjob = rendered["CronJob/loom-analytics-export"]["spec"]
    assert "suspend" not in cronjob
    assert cronjob["startingDeadlineSeconds"] == 3600
