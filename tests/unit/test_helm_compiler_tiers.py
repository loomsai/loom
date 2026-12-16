"""No compiler tier runs on the chart's web pods: with workers.enabled off they set each
compiler-tier switch to "false" unless the operator names it
(`scripts/gates/helm_compiler_tiers.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_compiler_tiers
from server.observability.problems import COMPILER_TIER_SWITCHES

needs_helm = pytest.mark.skipif(
    not shutil.which("helm"), reason="needs helm (the CI helm job runs it)"
)


@needs_helm
def test_the_web_pods_switch_every_compiler_tier_off() -> None:
    helm_compiler_tiers.main()


@needs_helm
def test_a_tier_switch_the_chart_does_not_name_fails_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = (*COMPILER_TIER_SWITCHES, "code_scip_java_delta_enabled")
    monkeypatch.setattr(helm_compiler_tiers, "compiler_tier_switches", lambda: names)
    with pytest.raises(AssertionError, match="LOOM_CODE_SCIP_JAVA_DELTA_ENABLED"):
        helm_compiler_tiers.main()


def test_the_gate_reads_the_switches_the_server_reports_on() -> None:
    assert helm_compiler_tiers.compiler_tier_switches() == COMPILER_TIER_SWITCHES
