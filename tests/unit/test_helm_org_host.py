"""The chart's org hosts: `orgHost.suffix` sets LOOM_ORG_HOST_SUFFIX and the ingress's
wildcard rule, and the setting named anywhere else beside it fails the render."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from scripts.gates.helm_metadata_egress import CHART, REQUIRED, render, sets

pytestmark = pytest.mark.skipif(
    not shutil.which("helm"), reason="needs helm (the CI helm job runs it)"
)

SUFFIX = ("orgHost.suffix=orgs.example.com", "ingress.enabled=true", "trustedProxies=10.0.0.0/8")


def test_the_suffix_sets_the_setting_and_the_wildcard_rule() -> None:
    docs = render(*sets(*SUFFIX))
    web = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "loom")
    env = {
        e["name"]: e.get("value") for e in web["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["LOOM_ORG_HOST_SUFFIX"] == "orgs.example.com"
    ingress = next(d for d in docs if d["kind"] == "Ingress")
    assert "*.orgs.example.com" in [rule.get("host") for rule in ingress["spec"]["rules"]]


@pytest.mark.parametrize(
    "elsewhere",
    [
        ("env.LOOM_ORG_HOST_SUFFIX=x",),
        ("secrets.extra.LOOM_ORG_HOST_SUFFIX=x",),
        ("extraEnv[0].name=LOOM_ORG_HOST_SUFFIX", "extraEnv[0].value=x"),
        ("settingsFile.org_host_suffix=x",),
    ],
)
def test_the_setting_named_beside_the_suffix_fails_the_render(elsewhere: tuple[str, ...]) -> None:
    cmd = ["helm", "template", "loom", str(CHART), *sets(*REQUIRED, *SUFFIX, *elsewhere)]
    done = subprocess.run(cmd, capture_output=True, text=True)
    assert done.returncode != 0
    assert "set LOOM_ORG_HOST_SUFFIX through orgHost.suffix alone" in done.stderr
