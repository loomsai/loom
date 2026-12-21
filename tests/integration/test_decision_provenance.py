"""decision.record's answer provenance and decision.precedents over named namespaces,
end to end over HTTP and MCP.

Pins: `in_session` is stored only for a run of the caller's own person, with the decision
addressed to that person and made by the token's principal, and an outcome keeps it; any
other run, and a body's `addressed_to`, is named in `ignored_args`; an MCP call stores
`mcp`; a namespace whose `decision` schema was registered with the fields of an older
build gains the provenance fields on its next decision or outcome; precedents read every
named namespace and say which one each row is from.

The cases that compare a run's person with the caller need a server that enforces auth
(LOOM_AUTH_REQUIRED=true): without it every caller is the same `-`, which is no one's
person.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import auth_on, unique_org  # noqa: E402
from tests.integration.test_mcp import _session_call  # noqa: E402

pytestmark = pytest.mark.asyncio

NS, TEAM = "provenance", "provenance-team"
DECISION = {
    "agent": "claude-code",
    "category": "deploy",
    "reasoning": "The runner image drifted twice this month.",
    "outcome": "pin the runner image by digest",
    "alternatives": ["float on the latest tag"],
}
PROVENANCE = ("answered_via", "addressed_to", "question_id")


@pytest.fixture
async def people(control_plane_url: str, mint_test_token: Any) -> dict[str, Any]:
    """Two people of one team namespace, as the coding plugins send for them, and the
    namespace administrator's token."""
    org = unique_org("decision-provenance")

    def person(subject: str, role: str = "writer") -> str:
        return mint_test_token(
            org=org,
            namespaces=[NS, TEAM],
            roles=[role],
            subject=subject,
            is_service_account=False,
        )

    return {
        "org": org,
        "maya": person("maya@loom.test"),
        "sam": person("sam@loom.test"),
        "admin": person("admin@loom.test", "admin"),
    }


async def _call(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=url, timeout=60.0) as c:
        r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


async def _run(url: str, people: dict[str, Any], who: str) -> str:
    """A run `who` begins as a coding plugin does, with presence off."""
    begun = await _call(
        url,
        people[who],
        "run.begin",
        {
            "org": people["org"],
            "namespace": NS,
            "agent": "claude-code",
            "goal": "Pin the CI runner image",
            "environment": "claude-code",
            "presence": "off",
        },
    )
    return str(begun["run_id"])


async def _precedent(url: str, token: str, org: str, scenario: str) -> dict[str, Any]:
    """The decision of `scenario` read back as a precedent."""
    found = await _call(
        url,
        token,
        "decision.precedents",
        {"org": org, "namespace": NS, "query": scenario, "category": "deploy", "top_k": 25},
    )
    (row,) = [p for p in found["precedents"] if p["scenario"] == scenario]
    return dict(row)


async def test_an_in_session_answer_on_the_persons_own_run_is_stored_for_them(
    control_plane_url: str, people: dict[str, Any]
) -> None:
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, run_id = people["org"], await _run(control_plane_url, people, "maya")
    scenario = "which runner image the deploy job uses"
    body = {
        **DECISION,
        "org": org,
        "namespace": NS,
        "scenario": scenario,
        "run_id": run_id,
        "answered_via": "in_session",
        "decision_maker": "",
        # Whom a decision is for is the server's to say: the body's value is not a field.
        "addressed_to": "human:sam@loom.test",
    }
    out = await _call(control_plane_url, people["maya"], "decision.record", body)
    assert (out["answered_via"], out["addressed_to"]) == ("in_session", "human:maya@loom.test")
    assert out["ignored_args"] == ["addressed_to"]
    row = await _precedent(control_plane_url, people["maya"], org, scenario)
    assert row["memory_key"] == out["memory_key"] and row["namespace"] == NS
    assert {f: row[f] for f in PROVENANCE} == {
        "answered_via": "in_session",
        "addressed_to": "human:maya@loom.test",
        "question_id": "",
    }
    assert row["decision_maker"] == "human:maya@loom.test"
    assert row["record_id"] == out["record_id"]
    assert (row["outcome"], row["reasoning"], row["alternatives"]) == (
        DECISION["outcome"],
        DECISION["reasoning"],
        DECISION["alternatives"],
    )
    # The run's own read lists it the same way.
    got = await _call(
        control_plane_url,
        people["maya"],
        "run.get",
        {"org": org, "namespace": NS, "agent": "claude-code", "run_id": run_id},
    )
    (listed,) = got["decisions"]
    assert {f: listed[f] for f in (*PROVENANCE, "record_id", "namespace")} == {
        **{f: row[f] for f in PROVENANCE},
        "record_id": out["record_id"],
        "namespace": NS,
    }
    # An outcome rewrites the record from the stored one, provenance included.
    done = await _call(
        control_plane_url,
        people["maya"],
        "decision.outcome",
        {"org": org, "namespace": NS, "memory_key": out["memory_key"], "realized_outcome": "held"},
    )
    assert done["updated"] is True
    after = await _precedent(control_plane_url, people["maya"], org, scenario)
    assert {f: after[f] for f in (*PROVENANCE, "decision_maker")} == {
        **{f: row[f] for f in PROVENANCE},
        "decision_maker": "human:maya@loom.test",
    }
    assert after["realized_outcome"] == "held" and after["record_id"] != out["record_id"]


async def test_a_teammates_run_does_not_vouch_for_the_caller(
    control_plane_url: str, people: dict[str, Any]
) -> None:
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, run_id = people["org"], await _run(control_plane_url, people, "maya")
    scenario = "whether the deploy job retries a flaky push"
    body = {
        **DECISION,
        "org": org,
        "namespace": NS,
        "scenario": scenario,
        "run_id": run_id,
        "answered_via": "in_session",
        "decision_maker": "sam",
    }
    out = await _call(control_plane_url, people["sam"], "decision.record", body)
    assert (out["answered_via"], out["addressed_to"], out["ignored_args"]) == (
        "",
        "",
        ["answered_via"],
    )
    row = await _precedent(control_plane_url, people["sam"], org, scenario)
    assert {f: row[f] for f in PROVENANCE} == dict.fromkeys(PROVENANCE, "")
    assert row["decision_maker"] == "sam"


async def test_the_same_body_over_mcp_stores_mcp(
    control_plane_url: str, people: dict[str, Any]
) -> None:
    org = people["org"]
    scenario = "where the deploy job reads its credentials"
    arguments = {
        **DECISION,
        "org": org,
        "namespace": NS,
        "scenario": scenario,
        "answered_via": "in_session",
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        result = await _session_call(
            c,
            people["maya"],
            "mcp-provenance",
            "loom_op",
            {"op": "decision.record", "arguments": arguments},
        )
    assert result["isError"] is False, result
    out = result["structuredContent"]
    # MCP leaves an empty field out of its answer.
    assert (out["answered_via"], out.get("addressed_to", "")) == ("mcp", "")
    assert out["ignored_args"] == ["answered_via"]
    row = await _precedent(control_plane_url, people["maya"], org, scenario)
    assert (row["answered_via"], row["addressed_to"]) == ("mcp", "")


async def test_a_schema_an_older_build_registered_gains_the_provenance_fields(
    control_plane_url: str, people: dict[str, Any]
) -> None:
    from server.memory.domain.decision_schema import SCHEMA_FIELDS

    org, ns = people["org"], TEAM
    old = [f for f in SCHEMA_FIELDS if f["name"] not in PROVENANCE]
    assert len(old) == len(SCHEMA_FIELDS) - len(PROVENANCE)  # each one is a schema field
    scope = {"org": org, "namespace": ns}
    await _call(
        control_plane_url,
        people["admin"],
        "memory_schema.register",
        {**scope, "name": "decision", "fields": old, "status": "active"},
    )
    out = await _call(
        control_plane_url,
        people["maya"],
        "decision.record",
        {**DECISION, **scope, "scenario": "how long build caches live"},
    )
    assert out["answered_via"] == "" and out["ignored_args"] == []
    done = await _call(
        control_plane_url,
        people["maya"],
        "decision.outcome",
        {**scope, "memory_key": out["memory_key"], "realized_outcome": "no drift", "success": True},
    )
    assert done["updated"] is True
    listed = await _call(control_plane_url, people["maya"], "memory_schema.list", scope)
    (schema,) = [s for s in listed["schemas"] if s["name"] == "decision"]
    assert sorted(f["name"] for f in schema["fields"]) == sorted(f["name"] for f in SCHEMA_FIELDS)
    added = [f for f in schema["fields"] if f["name"] in PROVENANCE]
    assert [(f["type"], f["required"], f["identity"]) for f in added] == [
        ("string", False, False)
    ] * 3


async def test_precedents_read_the_named_namespaces_too(
    control_plane_url: str, people: dict[str, Any]
) -> None:
    org = people["org"]
    scenario = {NS: "how the release job tags images", TEAM: "how the release job signs images"}
    for ns, text in scenario.items():
        await _call(
            control_plane_url,
            people["maya"],
            "decision.record",
            {**DECISION, "org": org, "namespace": ns, "scenario": text},
        )
    body = {"org": org, "namespace": NS, "query": "release job images", "top_k": 25}
    alone = await _call(control_plane_url, people["maya"], "decision.precedents", body)
    assert {p["scenario"]: p["namespace"] for p in alone["precedents"]} == {scenario[NS]: NS}
    both = await _call(
        control_plane_url, people["maya"], "decision.precedents", {**body, "namespaces": [TEAM]}
    )
    found = {p["scenario"]: p["namespace"] for p in both["precedents"]}
    assert {text: found.get(text) for text in scenario.values()} == {
        text: ns for ns, text in scenario.items()
    }
    assert "ignored_args" not in both or both["ignored_args"] == []
    similarities = [p["similarity"] for p in both["precedents"]]
    assert similarities == sorted(similarities, reverse=True)
    assert all(p["record_id"] for p in both["precedents"])
