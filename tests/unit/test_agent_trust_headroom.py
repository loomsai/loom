"""The agent trusts as deployment totals: live agents counted as the cap counts
(every live namespace of the trust's org carrying its mark; a released one does
not count), the active trusts, those at their --max-agents and those that made
many agents in a short window, folded in SQL with no trust or org label."""

from __future__ import annotations

import pytest

from server.auth import agents
from server.observability import metrics_gauges, otel_probes
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.test_code_state_gauges import _Meter


def _trust(
    name: str,
    *,
    org: str = "acme",
    agent_claim: str = "agent_id",
    active: int = 1,
    max_agents: int = 4,
) -> str:
    return (
        "INSERT INTO loom.machine_identities (name, org, ns_roles, public_keys, issuer, "
        "audience, claims, active, updated_by, updated_at, version, agent_claim, max_agents) "
        f"VALUES ('{name}', '{org}', [], '', 'https://issuer.example', 'loom', "
        f"{{'tenant_id': 't1'}}, {active}, 'op', now64(3), 1, '{agent_claim}', {max_agents})"
    )


def _namespace(
    ns: str, tags: list[str], *, org: str = "acme", active: str = "true", age_s: int = 86_400
) -> str:
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, tags, active, created_at) "
        f"VALUES ('{org}', '{ns}', 'sa:x', {tags!r}, {active}, now() - {age_s})"
    )


_PARAMS = {"surge": 50, "window": 600}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_census_counts_what_the_cap_counts() -> None:
    rows = run(
        [
            ddl("machine_identities"),
            ddl("namespaces"),
            _trust("fleet", max_agents=2),
            _trust("idle", max_agents=10),
            _trust("bot", agent_claim=""),  # one bot, no agents
            _trust("gone", active=0),
            _namespace("fleet-a1", ["machine:fleet"]),
            _namespace("fleet-a2", ["machine:fleet", "x"]),
            _namespace("fleet-a3", ["machine:fleet"], active="false"),  # released: gives way
            _namespace("fleet-a9", ["machine:fleet"], org="other"),  # another org's
            _namespace("fleet-x", ["machine:fleetwood"]),
            _namespace("team", ["x"]),
        ],
        otel_probes._AGENT_TRUSTS_SQL,
        _PARAMS,
    )
    # two live agents of fleet, which is at its cap of 2; two active trusts with a claim
    assert rows == [{"agents": 2, "at_cap": 1, "trusts": 2, "surging": 0}]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_trust_that_made_many_agents_in_the_window_is_surging() -> None:
    fast = [_namespace(f"fast-{i}", ["machine:fast"], age_s=60) for i in range(60)]
    slow = [_namespace(f"slow-{i}", ["machine:slow"], age_s=1_440 * i) for i in range(60)]
    rows = run(
        [
            ddl("machine_identities"),
            ddl("namespaces"),
            _trust("fast", max_agents=100),
            _trust("slow", max_agents=100),
            *fast,
            *slow,
        ],
        otel_probes._AGENT_TRUSTS_SQL,
        _PARAMS,
    )
    # 60 agents in the last ten minutes against 60 spread over a day
    assert rows == [{"agents": 120, "at_cap": 0, "trusts": 2, "surging": 1}]


def test_the_census_reads_the_mark_agents_gives_a_namespace() -> None:
    assert agents.tag("fleet") == "machine:fleet"
    assert f"'{agents.TAG_PREFIX}'" in otel_probes._AGENT_TRUSTS_SQL


def test_the_probe_exports_one_unlabelled_point_per_total(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    sent: list[dict[str, int]] = []

    class _Client:
        def query(self, sql: str, parameters: dict[str, int]) -> object:
            sent.append(parameters)
            return type("R", (), {"result_rows": [(7, 1, 3, 1)]})()

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    monkeypatch.setattr(settings, "otel_trust_surge_agents", 5)
    monkeypatch.setattr(settings, "otel_trust_surge_window_s", 120)
    assert otel_probes._probe_agent_trusts() == {
        "agent_trust_agents": [(7.0, {})],
        "agent_trusts_at_cap": [(1.0, {})],
        "agent_trusts": [(3.0, {})],
        "agent_trusts_surging": [(1.0, {})],
    }
    assert sent == [{"surge": 5, "window": 120}]


def test_the_gauges_are_registered_only_with_a_probe() -> None:
    names = {
        "loom.auth.trust_agents",
        "loom.auth.trusts",
        "loom.auth.trusts_at_cap",
        "loom.auth.trusts_surging",
    }
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict)
    assert not names & set(meter.gauges)
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict, agent_trusts_probe=dict)
    assert names <= set(meter.gauges)
    assert "loom.auth.trust_agents_used_ratio" not in meter.gauges
