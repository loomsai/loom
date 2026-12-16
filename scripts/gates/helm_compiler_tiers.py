#!/usr/bin/env python3
"""Render the chart and check that no web pod runs a compiler tier: with workers.enabled
off the web pods set each switch of `COMPILER_TIER_SWITCHES`
(server/observability/problems.py) to "false" unless env, extraEnv or settingsFile names
it, and the chart refuses those switches in secrets.extra. With workers.enabled the web
pods run no workers and set none of them, nor do the workers pods. A web pod runs one
scip-clang job, a workers pod workers.scipClangJobs.

    python -m scripts.gates.helm_compiler_tiers

Needs `helm` on PATH and PyYAML. The CI helm job installs no project dependencies, so
the switches are read from problems.py's source rather than imported.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from scripts.gates.helm_metadata_egress import CHART, REQUIRED, loom_pods, render, sets

PROBLEMS = Path(__file__).resolve().parents[2] / "server" / "observability" / "problems.py"
CLANG_JOBS = "LOOM_CODE_SCIP_CLANG_JOBS"
PY_DELTA = "LOOM_CODE_SCIP_PY_DELTA_ENABLED"
WORKERS_ON = ("--set", "workers.enabled=true")


def compiler_tier_switches() -> tuple[str, ...]:
    for node in ast.parse(PROBLEMS.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "COMPILER_TIER_SWITCHES" for t in node.targets
        ):
            return tuple(ast.literal_eval(node.value))
    raise AssertionError(f"no COMPILER_TIER_SWITCHES in {PROBLEMS}")


def template(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "loom", str(CHART), *sets(*REQUIRED), *args]
    return subprocess.run(cmd, capture_output=True, text=True)


def scip_env(docs: list[dict[str, Any]], pod: str) -> list[tuple[str, str]]:
    """The compiler-tier switches and the scip-clang jobs the pod's container sets."""
    spec = loom_pods(docs)[pod]["spec"]
    (container,) = [c for c in spec["containers"] if c["name"] == "loom"]
    return [
        (e["name"], e.get("value"))
        for e in container["env"]
        if e["name"] == CLANG_JOBS
        or (e["name"].startswith("LOOM_CODE_SCIP_") and e["name"].endswith("_ENABLED"))
    ]


def check(docs: list[dict[str, Any]], pod: str, want: list[tuple[str, str]], what: str) -> None:
    got = Counter(scip_env(docs, pod))
    missing = sorted((Counter(want) - got).elements())
    unexpected = sorted((got - Counter(want)).elements())
    assert not missing and not unexpected, f"{what}, {pod}: missing {missing}, has {unexpected}"


def refused(want: str, *args: str) -> None:
    done = template(*args)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def main() -> None:
    names = sorted(f"LOOM_{switch.upper()}" for switch in compiler_tier_switches())
    one_job = (CLANG_JOBS, "1")
    off = [(name, "false") for name in names]
    web, workers = "Deployment/loom", "StatefulSet/loom-workers"

    docs = render()
    check(docs, web, [*off, one_job], "defaults")
    assert workers not in loom_pods(docs), "defaults render a workers StatefulSet"

    docs = render(*WORKERS_ON)
    check(docs, web, [one_job], "workers.enabled")
    check(docs, workers, [(CLANG_JOBS, "4")], "workers.enabled")

    # A switch the operator sets reaches the web pods as set, once.
    others = [(name, "false") for name in names if name != PY_DELTA]
    for how, args in (
        ("env", ("--set-string", f"env.{PY_DELTA}=true")),
        (
            "extraEnv",
            ("--set", f"extraEnv[0].name={PY_DELTA}", "--set-string", "extraEnv[0].value=true"),
        ),
    ):
        docs = render(*args)
        check(docs, web, [*others, (PY_DELTA, "true"), one_job], how)
        docs = render(*WORKERS_ON, *args)
        check(docs, web, [(PY_DELTA, "true"), one_job], f"{how}, workers.enabled")
        check(docs, workers, [(PY_DELTA, "true"), (CLANG_JOBS, "4")], f"{how}, workers.enabled")
    # The environment wins over the settings file, so the chart sets nothing there.
    field = PY_DELTA.removeprefix("LOOM_").lower()
    docs = render("--set", f"settingsFile.{field}=true")
    check(docs, web, [*others, one_job], "settingsFile")

    # secrets.extra reaches the pod through envFrom, which the env entry would override.
    for name in names:
        refused(f"set {name} through env, not secrets.extra", "--set", f"secrets.extra.{name}=x")
    refused(
        f"set {PY_DELTA} through env, not secrets.extra",
        *WORKERS_ON,
        "--set",
        f"secrets.extra.{PY_DELTA}=x",
    )

    docs = render(*WORKERS_ON, "--set-string", f"env.{CLANG_JOBS}=2")
    check(docs, web, [(CLANG_JOBS, "2")], "env scip-clang jobs")
    check(docs, workers, [(CLANG_JOBS, "2")], "env scip-clang jobs")
    print("compiler tiers: the web pods run none; the workers pods keep the defaults")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"compiler tiers: {e}")
