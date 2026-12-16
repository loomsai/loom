"""Render the chart's alert rules and run them under promtool (`make check-alerts`).

The chart renders as release `loom` in namespace `loom`, with the Postgres authority on so
every group renders, and its job is `loom/loom.loom`: the job every series and expected
label in deploy/helm/loom/rules/tests/*.test.yaml carries. `promtool check rules` reads
the rendered groups, then `promtool test rules` runs each test file against them, with the
placeholders replaced as a release would see them. The objectives' cases run a second time
with the latency fast burn at critical, the severity it moves to once the op budgets are
confirmed on a production deployment.

    python -m scripts.gates.alerts_promtool

Needs `helm` and promtool on PATH, and PyYAML."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from scripts.gates.helm_alerts import POSTGRES
from scripts.gates.helm_metadata_egress import sets

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "loom"
TESTS = CHART / "rules" / "tests"
# What each test file's rule_files names.
RENDERED = "alerts.rules.yaml"
FAST_BURN = "LoomLatencyBudgetFastBurn"
OBJECTIVES = "objectives.test.yaml"
RENDER = (
    *("-f", str(CHART / "values-kind.yaml")),
    *("--set", "secrets.jwtSecret=" + "j" * 40),
    *sets("alerts.prometheusRule.enabled=true", *POSTGRES),
)


def rendered_groups() -> dict[str, Any]:
    cmd = ["helm", "template", "loom", str(CHART), "--namespace", "loom", *RENDER]
    cmd += ["--show-only", "templates/prometheusrule.yaml"]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise SystemExit(f"helm template: {done.stderr}")
    (doc,) = [d for d in yaml.safe_load_all(done.stdout) if d]
    return {"groups": doc["spec"]["groups"]}


def at_critical(groups: dict[str, Any], tests: dict[str, Any]) -> None:
    """Raise the latency fast burn to critical in the rendered rules and in its cases."""
    for group in groups["groups"]:
        for rule in group["rules"]:
            if rule.get("alert") == FAST_BURN:
                rule["labels"]["severity"] = "critical"
    for case in tests["tests"]:
        for check in case.get("alert_rule_test", []):
            if check["alertname"] == FAST_BURN:
                for alert in check["exp_alerts"] or []:
                    alert["exp_labels"]["severity"] = "critical"


def promtool(*args: str, cwd: str) -> int:
    run = subprocess.run(["promtool", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    sys.stdout.write(run.stdout)
    sys.stderr.write(run.stderr)
    return run.returncode


def main() -> int:
    tests = sorted(TESTS.glob("*.test.yaml"))
    if not tests:
        raise SystemExit(f"no promtool tests under {TESTS}")
    groups = rendered_groups()
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, RENDERED).write_text(yaml.safe_dump(groups), encoding="utf-8")
        for test in tests:
            shutil.copy(test, tmp)
        if promtool("check", "rules", RENDERED, cwd=tmp):
            return 1
        if promtool("test", "rules", *(t.name for t in tests), cwd=tmp):
            return 1
    objectives = yaml.safe_load((TESTS / OBJECTIVES).read_text(encoding="utf-8"))
    at_critical(groups, objectives)
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, RENDERED).write_text(yaml.safe_dump(groups), encoding="utf-8")
        Path(tmp, OBJECTIVES).write_text(yaml.safe_dump(objectives), encoding="utf-8")
        return promtool("test", "rules", OBJECTIVES, cwd=tmp)


if __name__ == "__main__":
    raise SystemExit(main())
