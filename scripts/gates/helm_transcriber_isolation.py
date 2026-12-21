#!/usr/bin/env python3
"""Render the chart with the transcriber on and check what its pods can be reached by
and reach: nothing that selects Loom's pods selects them; their policy admits the
release's web and workers pods alone and allows no egress with backend local, or only
the configured peers on their port, and DNS unless switched off, with openai_compatible;
they hold the extractor token alone and run locked down; the models volume and the
endpoint's files are mounted read-only, the files outside every directory a job's
children read; their memory follows modelMemoryMb; a new token restarts them with the
Loom pods; the web and workers pods get the audio and video routes and the job count
unless the operator sets either; a changed backend is a new Service whose pods the other
backend's Service never selects; and each value the chart refuses is refused with its
message.

    python -m scripts.gates.helm_transcriber_isolation

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "loom"
CHILD = ROOT / "extractor" / "loom_extractor" / "child.py"
NAME = "loom-transcriber"
REMOTE_NAME = "loom-transcriber-remote"  # backend openai_compatible
TOKEN = "secrets.extractorToken=" + "t" * 24
ON = ("transcriber.enabled=true", TOKEN)
URL = f"http://{NAME}:8790"
REMOTE_URL = f"http://{REMOTE_NAME}:8790"
ROUTES = "LOOM_DOCUMENT_EXTRACTORS_JSON"
JOBS = "LOOM_KNOWLEDGE_STT_JOBS_IN_FLIGHT"
PEERS = [{"ipBlock": {"cidr": "192.0.2.10/32"}}, {"ipBlock": {"cidr": "2001:db8::10/128"}}]
REMOTE = (
    "transcriber.backend=openai_compatible",
    "transcriber.remote.url=https://stt.example.com/v1",
    "transcriber.remote.model=stt-large",
    "transcriber.remote.tokenSecret.name=stt",
    "transcriber.remote.tokenSecret.key=token",
    "transcriber.remote.caSecret.name=stt-ca",
    "transcriber.remote.caSecret.key=ca.pem",
)
MODELS = {"persistentVolumeClaim": {"claimName": "stt-models", "readOnly": True}}
QUALIFICATION = (
    "transcriber.qualification.configMap.name=qualification",
    "transcriber.qualification.configMap.key=record.json",
)
# Each file setting the chart renders, by the file it names in the files volume.
QUALIFICATION_FILE = {"LOOM_EXTRACTOR_STT_QUALIFICATION_FILE": "qualification.json"}
REMOTE_FILES = {
    "LOOM_EXTRACTOR_STT_REMOTE_TOKEN_FILE": "remote-token",
    "LOOM_EXTRACTOR_STT_REMOTE_CA_FILE": "remote-ca.pem",
    **QUALIFICATION_FILE,
}
DNS = {
    "to": [
        {"namespaceSelector": {}, "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}},
        {"ipBlock": {"cidr": "169.254.20.10/32"}},
    ],
    "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}],
}
# The Loom pods that call the transcriber, by object.
CALLERS = ("Deployment/loom", "StatefulSet/loom-workers")
WORKERS = ("workers.enabled=true",)


def sets(*values: str) -> tuple[str, ...]:
    return tuple(arg for v in values for arg in ("--set", v))


def peers(value: object) -> tuple[str, ...]:
    return ("--set-json", f"transcriber.remote.to={json.dumps(value)}")


def files() -> tuple[str, ...]:
    """A models volume of the operator's and a qualification record."""
    return ("--set-json", f"transcriber.models.volume={json.dumps(MODELS)}", *sets(*QUALIFICATION))


def child_reads() -> tuple[str, ...]:
    """The directories a job's children may read in the image: `child.LINUX_READS`, read
    off its source since this gate runs without the extractor's dependencies, then the
    image's environment and the models (extractor/Dockerfile)."""
    (reads,) = [
        node.value
        for node in ast.parse(CHILD.read_text()).body
        if isinstance(node, ast.Assign)
        and [getattr(t, "id", None) for t in node.targets] == ["LINUX_READS"]
    ]
    return (*ast.literal_eval(reads), "/opt/venv", "/models")


def _helm(overlay: str, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "loom", str(CHART), "-f", str(CHART / overlay)]
    cmd += sets("secrets.jwtSecret=" + "j" * 40)
    return subprocess.run([*cmd, *args], capture_output=True, text=True)


def render(*args: str, overlay: str = "values-kind.yaml") -> list[dict[str, Any]]:
    done = _helm(overlay, args)
    assert done.returncode == 0, f"helm template {' '.join(args)}: {done.stderr}"
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def refused(want: str, *args: str) -> None:
    done = _helm("values-kind.yaml", args)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def named(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def _selects(selector: dict[str, Any], labels: dict[str, str]) -> bool:
    """A label selector: matchLabels and matchExpressions (In, NotIn)."""
    if not all(labels.get(k) == v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for e in selector.get("matchExpressions", []):
        inside = labels.get(e["key"]) in e["values"]
        if inside != (e["operator"] == "In"):
            return False
    return True


def _selector(doc: dict[str, Any]) -> dict[str, Any]:
    spec = doc.get("spec", {})
    if doc["kind"] == "Service":
        return {"matchLabels": spec.get("selector") or {}}
    if doc["kind"] == "NetworkPolicy":
        return spec.get("podSelector") or {}
    return spec.get("selector") or {}


def pod_labels(docs: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Each workload's pod labels, by object."""
    out = {}
    for d in docs:
        spec = d.get("spec", {})
        template = (
            spec.get("jobTemplate", {}).get("spec", {}).get("template")
            if d["kind"] == "CronJob"
            else d
            if d["kind"] == "Pod"
            else spec.get("template")
        )
        if template:
            out[f"{d['kind']}/{d['metadata']['name']}"] = template["metadata"].get("labels", {})
    return out


def loom_container(docs: list[dict[str, Any]], what: str) -> dict[str, Any]:
    """The Loom container of `what` (Deployment/loom, StatefulSet/loom-workers)."""
    kind, name = what.split("/")
    pod = named(docs, kind, name)["spec"]["template"]["spec"]
    (container,) = [c for c in pod["containers"] if c["name"] == "loom"]
    return container


def loom_env(docs: list[dict[str, Any]], what: str) -> dict[str, str]:
    """The env of the Loom container of `what`, by name, each name once."""
    names = [e["name"] for e in loom_container(docs, what)["env"]]
    assert len(names) == len(set(names)), f"{what} sets a name twice: {names}"
    return {e["name"]: e.get("value", "") for e in loom_container(docs, what)["env"]}


def pod_template(docs: list[dict[str, Any]], name: str = NAME) -> dict[str, Any]:
    return named(docs, "Deployment", name)["spec"]["template"]


def check_isolated(
    docs: list[dict[str, Any]], *, policy_on: bool, name: str = NAME
) -> dict[str, Any]:
    """The transcriber's objects, held apart from Loom's; its NetworkPolicy spec back."""
    deployment = named(docs, "Deployment", name)
    pod = deployment["spec"]["template"]
    labels = pod["metadata"]["labels"]
    selecting = [
        f"{d['kind']}/{d['metadata']['name']}"
        for d in docs
        if d["kind"]
        in ("Service", "NetworkPolicy", "PodDisruptionBudget", "Deployment", "StatefulSet")
        and d["metadata"]["name"] != name
        and _selector(d)
        and _selects(_selector(d), labels)
    ]
    assert not selecting, f"select the transcriber's pods: {selecting}"
    policy = named(docs, "NetworkPolicy", name)["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"], policy
    # The release's web and workers pods alone, on the transcriber's port.
    (rule,) = policy["ingress"]
    assert rule["ports"] == [{"port": "transcriber"}], rule
    (source,) = rule["from"]
    assert list(source) == ["podSelector"], source
    admitted = sorted(
        w for w, lb in pod_labels(docs).items() if _selects(source["podSelector"], lb)
    )
    assert admitted == sorted(c for c in CALLERS if c in pod_labels(docs)), admitted
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    (container,) = spec["containers"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }, container["securityContext"]
    assert "envFrom" not in container, "the transcriber reads one key of the Secret, not all"
    secret_refs = {e["name"]: e["valueFrom"] for e in container["env"] if "valueFrom" in e}
    assert secret_refs == {
        "LOOM_EXTRACTOR_TOKEN": {
            "secretKeyRef": {"name": secret_name(docs), "key": "LOOM_DOCUMENT_EXTRACTOR_TOKEN"}
        }
    }, secret_refs
    # No volume holds a Loom or ClickHouse secret: the files volume holds the endpoint's
    # token and CA and the qualification record, each from the operator's own object.
    for volume in spec["volumes"]:
        assert "secret" not in volume, volume
        for source in volume.get("projected", {}).get("sources", []):
            ref = source.get("secret") or source.get("configMap")
            assert ref and ref["name"] in ("stt", "stt-ca", "qualification"), source
    mounts = {m["name"]: m for m in container["volumeMounts"]}
    for volume_name in ("models", "files"):
        mount = mounts.get(volume_name, {"readOnly": True})
        assert mount.get("readOnly") is True, mount
    if policy_on:
        loom = named(docs, "NetworkPolicy", "loom")["spec"]
        reach = {"to": [{"podSelector": {"matchLabels": _selector(deployment)["matchLabels"]}}]}
        assert {**reach, "ports": [{"port": 8790}]} in loom["egress"], loom["egress"]
    return policy


def check_files(docs: list[dict[str, Any]], want: dict[str, str], name: str = NAME) -> None:
    """The models volume read-only at /models, and the files volume read-only outside
    every directory a job's children read, so the endpoint's token never reaches them;
    each file setting names its file there, those of `want` alone."""
    (container,) = pod_template(docs, name)["spec"]["containers"]
    mounts = {m["name"]: m for m in container["volumeMounts"]}
    assert mounts["models"] == {"name": "models", "mountPath": "/models", "readOnly": True}
    assert mounts["files"]["readOnly"] is True, mounts["files"]
    root = mounts["files"]["mountPath"]
    under = [r for r in child_reads() if f"{root}/".startswith(f"{r}/")]
    assert not under, f"the files volume {root} is under {under}, which a job's children read"
    named_files = {
        e["name"]: e.get("value") for e in container["env"] if e["name"].endswith("_FILE")
    }
    assert named_files == {k: f"{root}/{v}" for k, v in want.items()}, named_files


def secret_name(docs: list[dict[str, Any]]) -> str:
    """The Secret the Loom pods read the token from."""
    return str(loom_container(docs, CALLERS[0])["envFrom"][0]["secretRef"]["name"])


def check_routes(docs: list[dict[str, Any]], *, jobs: str, url: str = URL) -> None:
    for caller in CALLERS:
        env = loom_env(docs, caller)
        assert json.loads(env[ROUTES]) == {"audio": url, "video": url}, (caller, env.get(ROUTES))
        assert env[JOBS] == jobs, (caller, env.get(JOBS))


def check_backends(local: list[dict[str, Any]], remote: list[dict[str, Any]]) -> None:
    """Each backend has a Service URL of its own, so a Loom pod reads a changed backend's
    capabilities afresh, and neither backend's Service selects the other's pods."""
    check_routes(remote, jobs="2", url=REMOTE_URL)
    assert not [d for d in remote if d["metadata"]["name"] == NAME], "the local objects stay"
    for service, pods in (
        (named(local, "Service", NAME), pod_template(remote, REMOTE_NAME)),
        (named(remote, "Service", REMOTE_NAME), pod_template(local)),
    ):
        labels = pods["metadata"]["labels"]
        assert not _selects(_selector(service), labels), (service["metadata"]["name"], labels)


def check_memory(docs: list[dict[str, Any]], request: str, limit: str) -> None:
    resources = pod_template(docs)["spec"]["containers"][0]["resources"]
    got = resources["requests"]["memory"], resources["limits"]["memory"]
    assert got == (request, limit), got


def annotations(docs: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    return {
        d["metadata"]["name"]: d["spec"]["template"]["metadata"].get("annotations", {})
        for d in docs
        if d["kind"] in ("Deployment", "StatefulSet")
    }


def check_operator_values() -> None:
    """An operator's routes or job count, set any way the Loom pods read settings, leaves
    the chart's out; the transcriber off renders neither."""
    off = yaml.safe_dump_all(render(*sets(*WORKERS)))
    assert NAME not in off and ROUTES not in off and JOBS not in off
    for env, key in ((ROUTES, "document_extractors_json"), (JOBS, "knowledge_stt_jobs_in_flight")):
        for own in (
            (f"env.{env}=7",),
            (f"extraEnv[0].name={env}", "extraEnv[0].value=7"),
            (f"settingsFile.{key}=7",),
            (f"secrets.extra.{env}=7",),
        ):
            docs = render(*sets(*ON, *WORKERS, *own))
            for caller in CALLERS:
                value = loom_env(docs, caller).get(env)
                assert value is None or str(value) == "7", (own, caller, value)
            if env == ROUTES:
                assert URL not in yaml.safe_dump_all(docs), own


def check_refusals() -> None:
    remote = (*sets(*ON, *REMOTE), *peers(PEERS))
    refused("transcriber.profile must be cpu", *sets(*ON, "transcriber.profile=gpu"))
    for count in ("0", "65"):
        refused(
            "transcriber.replicaCount must be 1 to 64",
            *sets(*ON, f"transcriber.replicaCount={count}"),
        )
    refused(
        "transcriber.backend must be local or openai_compatible",
        *sets(*ON, "transcriber.backend=cloud"),
    )
    refused(
        "transcriber.enabled needs secrets.extractorToken (or the key "
        "LOOM_DOCUMENT_EXTRACTOR_TOKEN in secrets.existingSecret)",
        *sets("transcriber.enabled=true"),
    )
    refused(
        "transcriber.remote.url must start with https://",
        *remote,
        *sets("transcriber.remote.url=http://stt.example.com/v1"),
    )
    refused("transcriber.remote.model is required", *remote, *sets("transcriber.remote.model="))
    refused(
        "transcriber.remote.to must be a list of NetworkPolicy peers", *remote, *peers(PEERS[0])
    )
    refused("transcriber.remote.to must name at least one peer", *remote, *peers([]))
    for peer in ({}, "192.0.2.10/32"):
        refused(
            "transcriber.remote.to: each peer needs an ipBlock, a podSelector or a "
            "namespaceSelector",
            *remote,
            *peers([peer]),
        )
    for every in ("0.0.0.0/0", "::/0"):
        refused(
            "transcriber.remote.to must not admit 0.0.0.0/0 or ::/0",
            *remote,
            *peers([{"ipBlock": {"cidr": every}}]),
        )
    for empty in (
        {"podSelector": {}},
        {"namespaceSelector": {}, "podSelector": {"matchLabels": {"app": "stt"}}},
    ):
        refused(
            "transcriber.remote.to must not hold an empty podSelector or namespaceSelector",
            *remote,
            *peers([empty]),
        )
    for port in ("0", "65536"):
        refused(
            "transcriber.remote.port must be 1 to 65535",
            *remote,
            *sets(f"transcriber.remote.port={port}"),
        )
    refused(
        "transcriber.remote.url is set but transcriber.backend is local",
        *sets(*ON, "transcriber.remote.url=https://stt.example.com/v1"),
    )
    refused(
        "transcriber.remote.tokenSecret needs a name and a key",
        *remote,
        *sets("transcriber.remote.tokenSecret.key="),
    )
    for name in (
        "LOOM_EXTRACTOR_TOKEN",
        "LOOM_EXTRACTOR_PORT",
        "LOOM_EXTRACTOR_CONCURRENCY",
        "LOOM_EXTRACTOR_STT_THREADS",
        "LOOM_EXTRACTOR_STT_REMOTE_URL",
    ):
        refused(f"transcriber.env must not set {name}", *sets(*ON, f"transcriber.env.{name}=x"))
    for limit in ("requests", "limits"):
        refused(
            "transcriber memory follows transcriber.modelMemoryMb; set that instead",
            *sets(*ON, f"transcriber.resources.{limit}.memory=4Gi"),
        )
    refused(
        "set it through secrets.extractorToken (or secrets.existingSecret), not env",
        *sets(*ON, "env.LOOM_DOCUMENT_EXTRACTOR_TOKEN=x"),
    )


def main() -> None:
    for overlay in ("values-kind.yaml", "values-eks.yaml"):
        on = (*sets(*ON, *WORKERS, "networkPolicy.enabled=true"),)
        docs = render(*on, overlay=overlay)
        assert check_isolated(docs, policy_on=True)["egress"] == []
        check_routes(docs, jobs="2")
        check_memory(docs, "6144Mi", "8192Mi")
        # The policy off (the EKS overlay turns it on): the Loom pods' egress-only one.
        off = render(*sets(*ON, *WORKERS, "networkPolicy.enabled=false"), overlay=overlay)
        assert check_isolated(off, policy_on=False)["egress"] == []
        # The operator's models volume and qualification record, read-only.
        local = render(*on, *files(), overlay=overlay)
        assert check_isolated(local, policy_on=True)["egress"] == []
        check_files(local, QUALIFICATION_FILE)
        # Remote: the peers on the port, then DNS unless switched off.
        remote = (*on, *sets(*REMOTE, "transcriber.remote.port=8443"), *peers(PEERS))
        docs_remote = render(*remote, *files(), overlay=overlay)
        policy = check_isolated(docs_remote, policy_on=True, name=REMOTE_NAME)
        check_files(docs_remote, REMOTE_FILES, REMOTE_NAME)
        check_backends(docs, docs_remote)
        want = {"to": PEERS, "ports": [{"port": 8443, "protocol": "TCP"}]}
        assert policy["egress"] == [want, DNS], policy["egress"]
        quiet = (*remote, *sets("transcriber.remote.allowDns=false"))
        policy = check_isolated(render(*quiet, overlay=overlay), policy_on=True, name=REMOTE_NAME)
        assert policy["egress"] == [want], policy["egress"]
        # A component's own egress list: -egress-any selects every other release pod, but
        # not the transcriber's, and Loom's policy still reaches it.
        listed = (
            *on,
            "--set-json",
            'networkPolicy.components.web.httpsCidrs=[{"cidr":"192.0.2.10/32","port":443}]',
        )
        docs_listed = render(*listed, overlay=overlay)
        named(docs_listed, "NetworkPolicy", "loom-egress-any")
        assert check_isolated(docs_listed, policy_on=True)["egress"] == []
        if overlay == "values-kind.yaml":  # the EKS overlay's Secret is the operator's
            other = "secrets.extractorToken=" + "u" * 24
            rotated = render(*sets("transcriber.enabled=true", *WORKERS, other))
            before, after = annotations(docs), annotations(rotated)
            changed = sorted(name for name in before if before[name] != after[name])
            want_changed = ["loom", NAME, "loom-workers"]
            assert changed == want_changed, f"a new token restarts {changed}, not {want_changed}"
    bigger = render(
        *sets(*ON, "transcriber.modelMemoryMb=8192", "transcriber.maxMediaSeconds=10800")
    )
    check_memory(bigger, "8192Mi", "10240Mi")
    check_routes(render(*sets(*ON, *WORKERS, "transcriber.replicaCount=4")), jobs="4")
    check_operator_values()
    check_refusals()
    print(
        "transcriber isolation: selectors, policies, token, mounts, memory, restarts, "
        "routes, backends, job count and refusals checked"
    )


if __name__ == "__main__":
    try:
        main()
    except (AssertionError, subprocess.CalledProcessError) as e:
        sys.exit(f"transcriber isolation: {e}")
