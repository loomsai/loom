#!/usr/bin/env python3
"""Render the chart and check the workers StatefulSet: each workers pod keeps its cache
on a claim of its own, made from a template that never changes with the chart version
and deleted with the pod's ordinal or the StatefulSet; a publish rolls the pods one at a
time without a surge; the pods spread over zones and nodes, never strictly, and skip the
ownership walk on their claims. The web pods keep their cache as `cache` says, a leftover
`workers.cache` is refused, and the EKS overlay runs two Guaranteed workers pods with or
without Postgres. Under the Postgres authority a single workers pod forms no cell of entry
shards (`LOOM_CODE_SHARD_FORMING_S` 0) unless `env`, `extraEnv`, `secrets.extra` or
`settingsFile` sets it.

    python -m scripts.gates.helm_workers

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from scripts.gates.helm_metadata_egress import CHART, REQUIRED, sets

EKS = ("-f", str(CHART / "values-eks.yaml"))
CLOUD = (*EKS, "-f", str(CHART / "values-clickhouse-cloud.yaml"))
KIND = ("-f", str(CHART / "values-kind.yaml"))
WORKERS = sets("workers.enabled=true")
SELECTOR = {"app.kubernetes.io/name": "loom", "app.kubernetes.io/instance": "loom"}
POD_LABELS = {**SELECTOR, "app.kubernetes.io/component": "workers"}
PUBLISHED = "loom.clickhouse.com/published"
CLAIM_REFUSAL = "workers.cache is replaced by workers.claim (storageClassName, size)"
FORMING = "LOOM_CODE_SHARD_FORMING_S"


def template(*args: str, chart: Path = CHART) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "loom", str(chart), *sets(*REQUIRED), *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def render(*args: str, chart: Path = CHART) -> list[dict[str, Any]]:
    done = template(*args, chart=chart)
    assert done.returncode == 0, f"helm template {' '.join(args)}: {done.stderr}"
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def objects(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


def workers(docs: list[dict[str, Any]], name: str = "loom-workers") -> dict[str, Any]:
    found = objects(docs)
    assert f"Deployment/{name}" not in found, "the workers still render as a Deployment"
    assert f"StatefulSet/{name}" in found, f"no StatefulSet/{name} in {sorted(found)}"
    return found[f"StatefulSet/{name}"]


def loom_container(pod: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in pod["spec"]["containers"] if c["name"] == "loom")


def refused(want: str, *args: str) -> None:
    done = template(*args)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def check_statefulset(docs: list[dict[str, Any]]) -> None:
    sts = workers(docs)
    spec = sts["spec"]
    assert spec["selector"] == {"matchLabels": POD_LABELS}, spec["selector"]
    service = objects(docs)[f"Service/{spec['serviceName']}"]
    assert spec["serviceName"] == sts["metadata"]["name"], spec["serviceName"]
    assert service["spec"] == {"clusterIP": "None", "selector": POD_LABELS}, service["spec"]
    assert spec["podManagementPolicy"] == "Parallel", spec.get("podManagementPolicy")
    assert spec["updateStrategy"] == {"type": "RollingUpdate"}, spec.get("updateStrategy")
    assert spec["persistentVolumeClaimRetentionPolicy"] == {
        "whenScaled": "Delete",
        "whenDeleted": "Delete",
    }, spec.get("persistentVolumeClaimRetentionPolicy")
    for gone in ("strategy", "progressDeadlineSeconds"):
        assert gone not in spec, f"the StatefulSet carries {gone}"
    assert "maxSurge" not in yaml.safe_dump(spec)
    pod = spec["template"]
    constraints = pod["spec"]["topologySpreadConstraints"]
    assert not [c for c in constraints if "matchLabelKeys" in c], constraints
    by_key = {c["topologyKey"]: c for c in constraints}
    zone, node = by_key["topology.kubernetes.io/zone"], by_key["kubernetes.io/hostname"]
    assert (zone["maxSkew"], zone["whenUnsatisfiable"]) == (1, "ScheduleAnyway"), zone
    for constraint in (zone, node):
        assert constraint["labelSelector"] == {"matchLabels": POD_LABELS}, constraint
    for key, value in POD_LABELS.items():
        assert pod["metadata"]["labels"][key] == value, pod["metadata"]["labels"]
    check_claim(sts)


def check_spread_never_blocks() -> None:
    """The workers take the skews from values but always schedule anyway: a bound claim
    fixes its pod's zone, and a strict spread would leave the pod Pending."""
    strict = sets(
        "workers.enabled=true",
        "topologySpread.whenUnsatisfiable=DoNotSchedule",
        "topologySpread.zoneSkew=2",
        "topologySpread.nodeSkew=3",
    )
    docs = render(*strict)
    pod = workers(docs)["spec"]["template"]["spec"]
    by_key = {c["topologyKey"]: c for c in pod["topologySpreadConstraints"]}
    zone, node = by_key["topology.kubernetes.io/zone"], by_key["kubernetes.io/hostname"]
    assert (zone["maxSkew"], zone["whenUnsatisfiable"]) == (2, "ScheduleAnyway"), zone
    assert (node["maxSkew"], node["whenUnsatisfiable"]) == (3, "ScheduleAnyway"), node
    web = objects(docs)["Deployment/loom"]["spec"]["template"]["spec"]
    for constraint in web["topologySpreadConstraints"]:
        assert constraint["whenUnsatisfiable"] == "DoNotSchedule", constraint


def check_claim(sts: dict[str, Any], size: str = "100Gi", storage_class: str = "") -> None:
    (claim,) = sts["spec"]["volumeClaimTemplates"]
    assert claim["metadata"] == {"name": "cache", "labels": POD_LABELS}, claim["metadata"]
    spec = claim["spec"]
    assert spec["accessModes"] == ["ReadWriteOnce"], spec
    assert spec["resources"] == {"requests": {"storage": size}}, spec
    assert spec.get("storageClassName", "") == storage_class, spec
    assert "dataSource" not in spec and "dataSourceRef" not in spec, spec
    pod = sts["spec"]["template"]["spec"]
    assert "cache" not in {v["name"] for v in pod["volumes"]}, pod["volumes"]
    mounts = {m["name"]: m["mountPath"] for m in loom_container({"spec": pod})["volumeMounts"]}
    assert mounts["cache"] == "/app/var", mounts


def check_fs_group(docs: list[dict[str, Any]], what: str) -> None:
    context = workers(docs)["spec"]["template"]["spec"]["securityContext"]
    assert context["fsGroup"] == 999, (what, context)
    assert context["fsGroupChangePolicy"] == "OnRootMismatch", (what, context)


def check_claim_template_is_stable() -> None:
    """The claim template is immutable: no pod label, annotation or chart version in it."""
    labelled = sets("workers.enabled=true", "podLabels.team=search", "podAnnotations.owner=search")
    want = workers(render(*labelled))["spec"]["volumeClaimTemplates"]
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "loom"
        shutil.copytree(CHART, chart)
        meta = yaml.safe_load((chart / "Chart.yaml").read_text())
        meta.update(version="99.0.0", appVersion="99.0.0")
        (chart / "Chart.yaml").write_text(yaml.safe_dump(meta))
        bumped = workers(render(*labelled, chart=chart))["spec"]["volumeClaimTemplates"]
    assert bumped == want, (want, bumped)
    check_claim(workers(render(*labelled)))


def check_publish_adds_no_surge() -> None:
    # The token reaches the pods on an upgrade only.
    plain = workers(render("--is-upgrade", *WORKERS))
    published = workers(render("--is-upgrade", *WORKERS, *sets("mustMatchChange.publish=ci")))
    annotations = published["spec"]["template"]["metadata"]["annotations"]
    assert annotations.pop(PUBLISHED) == "ci", annotations
    assert published["spec"] == plain["spec"], "a publish changes the StatefulSet's spec"


def check_long_name() -> None:
    docs = render(*WORKERS, *sets("fullnameOverride=" + "x" * 63))
    (sts,) = [d for d in docs if d["kind"] == "StatefulSet"]
    name = sts["metadata"]["name"]
    assert len(name) <= 52 and name.endswith("-workers"), name
    assert f"Service/{name}" in objects(docs) and sts["spec"]["serviceName"] == name, name


def check_web_cache_unchanged() -> None:
    """With the workers off, the web pods' volumes and storage request are as `cache` says."""
    docs = render(*sets("workers.enabled=false", "workers.replicaCount=2"))
    found = objects(docs)
    for name in ("StatefulSet/loom-workers", "Service/loom-workers"):
        assert name not in found, name
    assert "PodDisruptionBudget/loom-workers" not in found
    web = found["Deployment/loom"]["spec"]["template"]
    volumes = {v["name"]: v for v in web["spec"]["volumes"]}
    assert volumes["tmp"] == {"name": "tmp", "emptyDir": {"sizeLimit": "4Gi"}}, volumes["tmp"]
    assert volumes["runtime"] == {
        "name": "runtime",
        "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"},
    }, volumes["runtime"]
    assert volumes["cache"] == {"name": "cache", "emptyDir": {"sizeLimit": "20Gi"}}
    requests = loom_container(web)["resources"]["requests"]
    assert requests["ephemeral-storage"] == "24Gi", requests

    source = '{"apiGroup":"snapshot.storage.k8s.io","kind":"VolumeSnapshot","name":"warm"}'
    docs = render(
        *sets("cache.volume=ephemeral", "cache.ephemeral.storageClassName=fast"),
        "--set-json",
        f"cache.ephemeral.dataSourceRef={source}",
    )
    web = objects(docs)["Deployment/loom"]["spec"]["template"]
    volumes = {v["name"]: v for v in web["spec"]["volumes"]}
    assert volumes["cache"] == {
        "name": "cache",
        "ephemeral": {
            "volumeClaimTemplate": {
                "metadata": {"labels": SELECTOR},
                "spec": {
                    "accessModes": ["ReadWriteOnce"],
                    "storageClassName": "fast",
                    "dataSourceRef": {
                        "apiGroup": "snapshot.storage.k8s.io",
                        "kind": "VolumeSnapshot",
                        "name": "warm",
                    },
                    "resources": {"requests": {"storage": "50Gi"}},
                },
            }
        },
    }, volumes["cache"]
    requests = loom_container(web)["resources"]["requests"]
    assert requests["ephemeral-storage"] == "4Gi", requests


def check_pdb() -> None:
    found = objects(render(*sets("workers.enabled=true", "workers.replicaCount=2")))
    pdb = found["PodDisruptionBudget/loom-workers"]["spec"]
    labels = found["StatefulSet/loom-workers"]["spec"]["template"]["metadata"]["labels"]
    match = pdb["selector"]["matchLabels"]
    assert all(labels.get(k) == v for k, v in match.items()), (match, labels)
    web = found["Deployment/loom"]["spec"]["template"]["metadata"]["labels"]
    assert not all(web.get(k) == v for k, v in match.items()), (match, web)


def check_hosted() -> None:
    """The EKS overlay, ClickHouse only or under the Postgres one, runs two Guaranteed pods."""
    for overlays in (EKS, CLOUD):
        sts = workers(render(*overlays))
        assert sts["spec"]["replicas"] == 2, (overlays, sts["spec"]["replicas"])
        resources = loom_container(sts["spec"]["template"])["resources"]
        guaranteed = {"cpu": "13", "memory": "64Gi"}
        assert resources["limits"] == guaranteed, (overlays, resources)
        assert resources["requests"] == {**guaranteed, "ephemeral-storage": "4Gi"}, resources
        check_claim(sts, size="1Ti", storage_class="gp3")
    check_claim(workers(render(*KIND, *WORKERS)), size="10Gi")


def check_single_pod_forms_no_cell() -> None:
    """Under the Postgres authority one workers pod gets the forming window 0, so it clones
    before it runs; two pods, a ClickHouse-only pod and a value in `env`, `extraEnv`,
    `secrets.extra` or `settingsFile` get no entry from the chart."""

    def forming(*args: str) -> list[str]:
        env = loom_container(workers(render(*args))["spec"]["template"])["env"]
        return [str(e["value"]) for e in env if e["name"] == FORMING]

    one = (*CLOUD, *sets("workers.replicaCount=1"))
    assert forming(*one) == ["0"], forming(*one)
    assert forming(*CLOUD) == [], "two workers pods form a cell"
    assert forming(*WORKERS) == [], "ClickHouse-only has no entry shards"
    assert forming(*one, *sets(f"env.{FORMING}=60")) == ["60"]
    assert forming(*one, *sets("settingsFile.code_shard_forming_s=60")) == []
    assert forming(*one, *sets(f"secrets.extra.{FORMING}=60")) == []
    extra = sets(f"extraEnv[0].name={FORMING}", "extraEnv[0].value=60")
    assert forming(*one, *extra) == ["60"]


def main() -> None:
    check_statefulset(render(*WORKERS))
    for what, args in (
        ("defaults", WORKERS),
        ("kind", (*KIND, *WORKERS)),
        ("eks", EKS),
        ("cloud", CLOUD),
    ):
        check_fs_group(render(*args), what)
    check_claim_template_is_stable()
    fast = render(*WORKERS, *sets("workers.claim.storageClassName=fast"))
    check_claim(workers(fast), storage_class="fast")
    check_publish_adds_no_surge()
    check_long_name()
    for leftover in ("workers.cache.ephemeral.size=200Gi", "workers.cache.volume=emptyDir"):
        refused(CLAIM_REFUSAL, *sets("workers.enabled=true", leftover))
        refused(CLAIM_REFUSAL, *sets("workers.enabled=false", leftover))
        # The upgrade note's way out for values the release keeps.
        render(*sets("workers.enabled=true", leftover, "workers.cache=null"))
    refused("--reset-then-reuse-values", *WORKERS, *sets("workers.claim.size="))
    check_spread_never_blocks()
    check_web_cache_unchanged()
    check_pdb()
    check_hosted()
    check_single_pod_forms_no_cell()
    print("workers: a StatefulSet with a claim per pod; web cache unchanged; refusals hold")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"workers: {e}")
