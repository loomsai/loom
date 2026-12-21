#!/usr/bin/env python3
"""Render the chart and check `networkPolicy.components`: a component that lists
its destinations reaches those and no other address, every other Loom pod keeps
the any-address rule through `<release>-egress-any`, the lists render before the
policies that stop admitting their components, no case opens the instance metadata
service, empty lists render as the chart did without the key, and a malformed list,
or one that shares an address with `egressExcept`, is refused by name.

    python -m scripts.gates.helm_component_egress

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from scripts.gates.helm_metadata_egress import (
    CHART,
    EVERYTHING,
    LOOM_PODS,
    check_metadata_denied,
    loom_pods,
    reaches,
    render,
    selects,
    sets,
)
from scripts.gates.helm_postgres import refused

ON = sets("networkPolicy.enabled=true", *EVERYTHING)
COMPONENT = "app.kubernetes.io/component"
LISTED = ("203.0.113.9", "2001:db8:a::9")
UNLISTED = ("198.51.100.7", "2001:db8:b::7")
EVERY_ADDRESS = {"0.0.0.0/0", "::/0"}


def lists(component: str, key: str, entries: Any) -> tuple[str, str]:
    return "--set-json", f"networkPolicy.components.{component}.{key}={json.dumps(entries)}"


def cidrs(cidr: str, **entry: Any) -> tuple[str, str]:
    return lists("web", "httpsCidrs", [{"cidr": cidr, "port": 443, **entry}])


WEB_CIDRS = lists(
    "web", "httpsCidrs", [{"cidr": c, "port": 443} for c in ("203.0.113.0/24", "2001:db8:a::/48")]
)
PROXY = {"namespace": "proxy", "matchLabels": {"app": "egress-proxy"}, "port": 3128}
WORKERS_PODS = lists("workers", "httpsPods", [PROXY])


def labels(pod: dict[str, Any]) -> dict[str, str]:
    return pod["metadata"].get("labels", {})


def egress_policies(docs: list[dict[str, Any]], pod: dict[str, str]) -> dict[str, Any]:
    """The egress policies that select a pod's labels, by name."""
    return {
        d["metadata"]["name"]: d["spec"]
        for d in docs
        if d["kind"] == "NetworkPolicy"
        and "Egress" in d["spec"]["policyTypes"]
        and selects(d["spec"], pod)
    }


def admits(rule: dict[str, Any], port: int) -> bool:
    """Whether a rule's ports admit `port`. No ports admit every port, and a named
    port counts as this one, so an unreachable verdict never rests on a name."""
    return not rule.get("ports") or any(
        not isinstance(p.get("port"), int) or p["port"] <= port <= p.get("endPort", p["port"])
        for p in rule["ports"]
    )


def reached_by(docs: list[dict[str, Any]], pod: dict[str, str], address: str) -> set[str]:
    """The policies through which a pod reaches `address` on 443."""
    return {
        name
        for name, spec in egress_policies(docs, pod).items()
        for rule in spec.get("egress", [])
        if admits(rule, 443)
        and (not rule.get("to") or any(reaches(peer, address) for peer in rule["to"]))
    }


def check_unlisted() -> None:
    docs = render(*ON)
    names = sorted(d["metadata"]["name"] for d in docs if d["kind"] == "NetworkPolicy")
    assert names == ["loom", "loom-extractor"], names
    unset = render(*ON, *sets("networkPolicy.components=null"))
    assert docs == unset, "empty lists render apart from no lists"


def check_web_listed(overlay: str, *args: str) -> None:
    what = f"{overlay}, web listed"
    docs = render(*args, *ON, *WEB_CIDRS)
    check_metadata_denied(docs, what)
    pods = {name: labels(pod) for name, pod in loom_pods(docs).items()}
    web = pods["Deployment/loom"]
    for address in UNLISTED:
        assert not reached_by(docs, web, address), f"{what}: the web pods reach {address}"
        # The workers, the hook Jobs, the CronJob and helm test keep the any-address rule.
        for name in LOOM_PODS - {"Deployment/loom"}:
            assert reached_by(docs, pods[name], address) == {"loom-egress-any"}, (what, name)
    for address in LISTED:
        assert reached_by(docs, web, address) == {"loom-egress-web"}, (what, address)
    for name, spec in egress_policies(docs, web).items():
        blocks = {p["ipBlock"]["cidr"] for r in spec["egress"] for p in r["to"] if "ipBlock" in p}
        assert not blocks & EVERY_ADDRESS, f"{what}: {name} opens every address"


def check_both_listed(overlay: str, *args: str) -> None:
    what = f"{overlay}, both listed"
    docs = render(*args, *ON, *WEB_CIDRS, *WORKERS_PODS)
    check_metadata_denied(docs, what)
    policies = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    # Helm applies one kind in render order: each list exists before `-egress-any` or
    # the release policy stops admitting its component.
    order = [n for n in policies if n == "loom" or n.startswith("loom-egress-")]
    assert order == ["loom-egress-web", "loom-egress-workers", "loom-egress-any", "loom"], order
    rest = policies["loom-egress-any"]
    assert rest["podSelector"]["matchExpressions"] == [
        {"key": COMPONENT, "operator": "NotIn", "values": ["web", "workers"]}
    ], rest["podSelector"]
    for name, pod in loom_pods(docs).items():
        listed = labels(pod).get(COMPONENT) in ("web", "workers")
        assert selects(rest, labels(pod)) is not listed, (what, name)
        for address in UNLISTED:
            assert bool(reached_by(docs, labels(pod), address)) is not listed, (what, name)
    assert policies["loom-egress-workers"]["egress"] == [
        {
            "to": [
                {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "proxy"}},
                    "podSelector": {"matchLabels": {"app": "egress-proxy"}},
                }
            ],
            "ports": [{"port": 3128, "protocol": "TCP"}],
        }
    ], f"{what}: the workers' pod peer"


def check_refusals() -> None:
    """Each malformed list is refused by name. `refused` renders with the EKS overlay,
    so every case sets `networkPolicy.enabled` itself."""
    enabled = sets("networkPolicy.enabled=true")
    refused("needs networkPolicy.enabled: true", *sets("networkPolicy.enabled=false"), *WEB_CIDRS)
    refused("needs workers.enabled: true", *enabled, *sets("workers.enabled=false"), *WORKERS_PODS)
    no_labels = {"namespace": "proxy", "port": 3128}
    for want, args in (
        ("lists every address", cidrs("0.0.0.0/0")),
        ("lists every address", cidrs("::/0")),
        ("overlaps networkPolicy.egressExcept 169.254.169.254/32", cidrs("128.0.0.0/1")),
        ("overlaps networkPolicy.egressExcept 169.254.169.254/32", cidrs("169.254.169.252/30")),
        ("overlaps networkPolicy.egressExcept fd00:ec2::254/128", cidrs("fd00::/8")),
        ("overlaps networkPolicy.egressExcept fd00:ec2::254/128", cidrs("fd00:ec2::254/127")),
        ("is not an IPv4 or IPv6 network", cidrs("192.0.2.0/33")),
        ("is not an IPv4 or IPv6 network", cidrs("fd00::/129")),
        ("is not an IPv4 or IPv6 network", cidrs("1:2:3:4:5:6:7::1/64")),
        (
            "egressExcept entry 169.254.169.254 is not an IPv4 or IPv6 network",
            (*WEB_CIDRS, "--set-json", 'networkPolicy.egressExcept=["169.254.169.254"]'),
        ),
        ("needs a port", cidrs("203.0.113.0/24", port=None)),
        ("needs a port", cidrs("203.0.113.0/24", port=0)),
        ("needs a namespace and nonempty matchLabels", lists("workers", "httpsPods", [no_labels])),
        (
            "needs a namespace and nonempty matchLabels",
            lists("workers", "httpsPods", [{**no_labels, "matchLabels": {}}]),
        ),
        ("only web and workers take egress lists", lists("extractor", "httpsCidrs", [])),
        ("takes only httpsCidrs and httpsPods", lists("web", "httpCidrs", [])),
        ("httpsPods must be a list", lists("web", "httpsPods", "proxy")),
    ):
        refused(want, *enabled, *args)


def check_beside_except() -> None:
    """A range next to an `egressExcept` address renders, and the address stays shut."""
    for cidr in ("169.254.169.255/32", "fd00:ec2::256/127"):
        check_metadata_denied(render(*ON, *cidrs(cidr)), f"web lists {cidr}")


def main() -> None:
    eks = ("-f", str(CHART / "values-eks.yaml"))
    cloud = (*eks, "-f", str(CHART / "values-clickhouse-cloud.yaml"))
    check_unlisted()
    for overlay, args in (("defaults", ()), ("eks overlay", eks), ("cloud overlay", cloud)):
        check_web_listed(overlay, *args)
        check_both_listed(overlay, *args)
    check_beside_except()
    check_refusals()
    print("component egress: listed components reach only their lists; other pods keep the rule")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"component egress: {e}")
