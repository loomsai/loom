#!/usr/bin/env python3
"""Render the chart's alert rules and check what the template computes: one
PrometheusRule `<fullname>-alerts` with no placeholder left, the postgres and delivery
groups only beside postgres.host, the chart values in the rules, the readings rules' boot
guards at the startup probe's budget, and every rule scoped to the Prometheus job the
release's pods export under (`loom/` plus the LOOM_OTEL_SERVICE_NAME each configured pod
carries). That name is refused anywhere but otelServiceName.

    python -m scripts.gates.helm_alerts

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import re
import sys
from typing import Any

from scripts.gates.helm_metadata_egress import EVERYTHING, loom_pods, render, sets
from scripts.gates.helm_postgres import CONFIGURED, loom_container, refused

ON = ("alerts.prometheusRule.enabled=true", *EVERYTHING)
POSTGRES = (
    "postgres.host=loom-postgres.example.com",
    "postgres.passwordSecret.name=loom-postgres",
    "postgres.caSecret.name=loom-postgres-ca",
)
PLACEHOLDER = re.compile(r"__[A-Z0-9_]+__")
JOB_MATCHER = re.compile(r'\bjob="([^"]*)"')
BOOT_GUARDED = {
    "LoomBacklogNotRead",
    "LoomSweepReadingsStopped",
    "LoomPostgresStatsReadingsStopped",
}
BOOT_GUARD = re.compile(r"open_fds_ratio\{[^}]*\} offset (\w+)")


def rule_doc(docs: list[dict[str, Any]]) -> dict[str, Any]:
    (doc,) = [d for d in docs if d["kind"] == "PrometheusRule"]
    return doc


def rules(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for g in doc["spec"]["groups"] for r in g["rules"]]


def placeholders(doc: dict[str, Any]) -> set[str]:
    return {p for r in rules(doc) for p in PLACEHOLDER.findall(str(r))}


def web_deadline(docs: list[dict[str, Any]]) -> int:
    """The web Deployment's `progressDeadlineSeconds`."""
    (web,) = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "loom"]
    return int(web["spec"]["progressDeadlineSeconds"])


def boot_guards(found: list[dict[str, Any]]) -> dict[str, str]:
    """The offset of each readings rule's boot guard."""
    guards = {}
    for r in found:
        if r["alert"] in BOOT_GUARDED:
            (guards[r["alert"]],) = BOOT_GUARD.findall(r["expr"])
    return guards


def service_names(docs: list[dict[str, Any]]) -> set[str]:
    pods = loom_pods(docs)
    assert set(pods) >= CONFIGURED, f"found only {sorted(pods)}"
    names = set()
    for name in CONFIGURED:
        env = {e["name"]: e for e in loom_container(pods[name])["env"]}
        names.add(env["LOOM_OTEL_SERVICE_NAME"]["value"])
    return names


def job(*args: str) -> str:
    """The one job every rule selects and carries, checked against the pods' service name."""
    docs = render(*sets(*ON, *POSTGRES), *args)
    (name,) = service_names(docs)
    want = f"loom/{name}"
    for r in rules(rule_doc(docs)):
        assert r["labels"]["job"] == want, (r["alert"], r["labels"])
        matchers = set(JOB_MATCHER.findall(r["expr"]))
        assert matchers == {want}, (r["alert"], matchers, want)
    return want


def main() -> int:
    docs = render(*sets(*ON, *POSTGRES))
    doc = rule_doc(docs)
    assert doc["metadata"]["name"] == "loom-alerts", doc["metadata"]["name"]
    assert not placeholders(doc), placeholders(doc)
    fixture = {"spec": {"groups": [{"rules": [{"alert": "X", "expr": "__NO_SUCH_VALUE__ > 0"}]}]}}
    assert placeholders(fixture) == {"__NO_SUCH_VALUE__"}

    groups = {g["name"] for g in doc["spec"]["groups"]}
    assert {"loom-postgres", "loom-delivery"} <= groups, groups
    bare = {g["name"] for g in rule_doc(render(*sets(*ON)))["spec"]["groups"]}
    assert bare == groups - {"loom-postgres", "loom-delivery"}, bare

    url = "https://runbooks.example.com/loom"
    ratio = "0.37"
    custom = rules(
        rule_doc(
            render(
                *sets(
                    *ON,
                    f"alerts.prometheusRule.runbookUrl={url}",
                    f"alerts.prometheusRule.codeTierFailingRatio={ratio}",
                )
            )
        )
    )
    for r in custom:
        assert r["annotations"]["runbook_url"] == f"{url}#{r['alert'].lower()}", r["alert"]
    (failing,) = [r for r in custom if r["alert"] == "LoomCodeTiersFailing"]
    assert f"> {ratio}" in failing["expr"], failing["expr"]

    # The boot guards are the startup probe's budget, 10 s x 90 by default.
    assert boot_guards(rules(doc)) == dict.fromkeys(BOOT_GUARDED, "900s"), boot_guards(rules(doc))
    slow = rules(rule_doc(render(*sets(*ON, *POSTGRES, "probes.startup.failureThreshold=180"))))
    assert boot_guards(slow) == dict.fromkeys(BOOT_GUARDED, "1800s"), boot_guards(slow)
    # A startup timeout above the period is the time each try takes: the budget, the alerts'
    # boot guards and the rollout's deadline follow it (20 s x 90 tries).
    patient = render(*sets(*ON, *POSTGRES, "probes.startup.timeoutSeconds=20"))
    assert boot_guards(rules(rule_doc(patient))) == dict.fromkeys(BOOT_GUARDED, "1800s")
    assert [web_deadline(rendered) for rendered in (render(*sets(*ON, *POSTGRES)), patient)] == [
        900 + 300,
        1800 + 300,
    ]
    # A process exports before its startup probe passes, so LoomTelemetryAbsent's hold
    # stays fixed.
    (absent,) = [r for r in slow if r["alert"] == "LoomTelemetryAbsent"]
    assert absent["for"] == "15m", absent["for"]

    assert job() == "loom/loom.default"
    assert job("--set", "otelServiceName=loom-eu1") == "loom/loom-eu1"
    staging = job("--namespace", "staging")
    prod = job("--namespace", "prod")
    assert staging == "loom/loom.staging" and prod == "loom/loom.prod", (staging, prod)

    name = "LOOM_OTEL_SERVICE_NAME"
    refused(f"set {name} through otelServiceName, not env", *sets(f"env.{name}=x"))
    refused(
        f"set {name} through otelServiceName, not extraEnv",
        *sets(f"extraEnv[0].name={name}", "extraEnv[0].value=x"),
    )
    refused(
        f"set {name} through otelServiceName, not secrets.extra", *sets(f"secrets.extra.{name}=x")
    )
    refused(
        "set otel_service_name through otelServiceName, not settingsFile",
        *sets("settingsFile.otel_service_name=x"),
    )
    print("alert rules: one job per release, values and groups rendered, no placeholder left")
    return 0


if __name__ == "__main__":
    sys.exit(main())
