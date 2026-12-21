"""Upstream notes on rows resting on a refuted or set-aside row, end to end.

A requirement or decision resting on a hypothesis that an experiment refutes reads a
`refuted` note naming the experiment, from `memory.get` and from `namespace.worklist`,
whose entry says the dependent's kind and, for a refuted or set-aside dependent, its
state. An edge another person writes to a row already refuted is noted; one the
dependent's own writer writes is not, and a settled note comes back only for a new edge.
Setting a row aside notes its dependents with the reason and note, and restoring it clears
them; setting a dependent aside settles its notes, and the next hop hears of it then.
A decision or requirement set aside for its premise reads `reinstated` once a later
experiment supports that hypothesis; Still holds clears it and keeps the row set aside,
and a restore answers it in `notes_settled`. A decision a second person confirms settles
its note, as Still true does. A namespace without these kinds reads the upstream JSON it
read before, but for the kind a decision's worklist entry names.

The rows are written and read over HTTP with people's tokens. Runs under both
authorities (the `integration-postgres` job names the file). Skips without LOOM_BASE_URL.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

AGENT = "a"
ANA, BO, CY = "ana@loom.test", "bo@loom.test", "cy@loom.test"
HYP = "hyp:ledger-latency"
RUN = "exp:latency-run"
RERUN = "exp:latency-rerun"
REQ = "req:ledger-p50"
FACT = "facts/ledger-store"
DECISION = {
    "agent": AGENT,
    "category": "storage",
    "scenario": "which store the ledger writes go to",
    "reasoning": "Row locks keep the first-minute latency low.",
    "outcome": "Ledger writes take a row lock first.",
}
# A decision as capture writes it, with `memory.set`.
CAPTURED = {"memory_type": "decision", "tags": ["decision", "decision:proposed"]}


class _Team:
    """One namespace of a fresh org and three people writing to it, each signed in as a
    writer: the role that settles an upstream note."""

    def __init__(self, client: httpx.AsyncClient, mint: Callable[..., str], label: str) -> None:
        self.client = client
        self.org, self.ns = unique_org(label), f"{label}-{uuid.uuid4().hex[:8]}"
        self.tokens = {
            s: mint(
                org=self.org,
                namespaces=[self.ns],
                roles=["writer"],
                subject=s,
                is_service_account=False,
            )
            for s in (ANA, BO, CY)
        }

    async def call(self, op: str, who: str = ANA, **body: Any) -> dict[str, Any]:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": self.ns, "agent": AGENT, **body},
            headers={"Authorization": f"Bearer {self.tokens[who]}"},
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def hypothesis(self, who: str = ANA) -> None:
        await self.call(
            "hypothesis.record",
            who,
            memory_key=HYP,
            name="ledger latency",
            claim="Row locks keep the ledger's first-minute latency under 20 ms.",
        )

    async def requirement(self, who: str = ANA, key: str = REQ, **more: Any) -> None:
        await self.call(
            "requirement.record",
            who,
            memory_key=key,
            name=key.removeprefix("req:"),
            statement="The ledger's first-minute p50 latency stays under 20 ms.",
            **more,
        )

    async def decision(self, who: str = ANA, **more: Any) -> str:
        out = await self.call("decision.record", who, **(DECISION | more))
        return str(out["memory_key"])

    async def refute(self, who: str = BO, key: str = HYP) -> None:
        out = await self.call(
            "experiment.record",
            who,
            memory_key=RUN,
            name="latency run",
            tried="Ran the ledger writes under the production load with row locks.",
            result="The first-minute p50 latency was 45 ms.",
            status="done",
            tests=[{"key": key, "outcome": "refutes"}],
        )
        assert [s["status"] for s in out["status_set"]] == ["refuted"], out

    async def support(self, who: str = BO, key: str = HYP) -> None:
        """A second experiment supports `key`, which returns it from refuted."""
        out = await self.call(
            "experiment.record",
            who,
            memory_key=RERUN,
            name="latency rerun",
            tried="Ran the ledger writes again with the lock taken per batch.",
            result="The first-minute p50 latency was 12 ms.",
            status="done",
            tests=[{"key": key, "outcome": "supports"}],
        )
        assert [s["status"] for s in out["status_set"]] == ["supported"], out

    async def link(self, who: str, from_key: str, to_key: str) -> None:
        out = await self.call(
            "memory.link", who, from_key=from_key, to_key=to_key, relation="depends_on"
        )
        assert out["linked"] is True, out

    async def get(self, key: str) -> dict[str, Any]:
        return await self.call("memory.get", memory_key=key)

    async def notes(self, key: str) -> list[tuple[str, str]]:
        """The (upstream key, change) of each upstream note `memory.get` reads on `key`."""
        return [(c["key"], c["change"]) for c in (await self.get(key)).get("upstream_changes", [])]

    async def worklist(self, **more: Any) -> list[dict[str, Any]]:
        out = await self.call("namespace.worklist", kinds=["upstream_changed"], **more)
        return [e for e in out["entries"] if e["kind"] == "upstream_changed"]

    async def set_aside(self, key: str, reason: str, note: str = "", **more: Any) -> Any:
        return await self.call("memory.set_aside", memory_key=key, reason=reason, note=note, **more)


@pytest.fixture
async def new_team(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> AsyncIterator[Callable[[str], _Team]]:
    """A `_Team` per label, on one HTTP client."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120.0) as c:
        yield lambda label: _Team(c, mint_test_token, label)


async def _second() -> None:
    """The second of the writes before has passed."""
    await asyncio.sleep(1.1)


async def test_a_refuting_experiment_notes_each_dependent(new_team: Callable[[str], _Team]) -> None:
    team = new_team("kind-notes-refute")
    await team.hypothesis()
    await team.requirement(depends_on=[HYP])
    decision = await team.decision(depends_on=[HYP])
    await _second()
    await team.refute()
    run_actor = (await team.get(RUN))["actor"]
    for key in (REQ, decision):
        (change,) = (await team.get(key))["upstream_changes"]
        assert (change["key"], change["change"]) == (HYP, "refuted"), change
        assert change["cause"] == {
            "kind": "experiment",
            "experiment_key": RUN,
            "reason": None,
            "note": "",
        }
        assert change["changed_by"] == run_actor


async def test_decision_record_depends_on_then_refutation_notes_the_decision(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-decision")
    await team.hypothesis()
    decision = await team.decision(depends_on=[HYP])
    await _second()
    assert await team.notes(decision) == []
    await team.refute()
    assert await team.notes(decision) == [(HYP, "refuted")]
    # The decision's search hit carries the flag too.
    found = await team.call("memory.search", query="ledger writes row lock", top_k=10)
    flags = {h["memory_key"]: h.get("upstream_change") for h in found["results"]}
    assert flags.get(decision) and flags[decision]["change"] == "refuted", flags


async def test_the_worklist_lists_the_note_with_dependent_kind(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-worklist")
    await team.hypothesis()
    await team.requirement(depends_on=[HYP])
    await team.call("memory.set", memory_key=FACT, value="The ledger rests on the hypothesis.")
    await team.link(ANA, FACT, HYP)
    await team.requirement(key="req:ledger-aside", depends_on=[HYP])
    await team.set_aside("req:ledger-aside", "priority")
    await _second()
    await team.refute()
    entries = {e["target_key"]: e for e in await team.worklist()}
    assert set(entries) == {REQ, FACT, "req:ledger-aside"}, entries
    assert entries[REQ]["dependent_kind"] == "requirement"
    assert entries[REQ]["upstream"]["change"] == "refuted"
    # A live dependent has no state, and a row of no kind no kind: both fields are left out.
    assert "dependent_state" not in entries[REQ]
    assert "dependent_kind" not in entries[FACT] and "dependent_state" not in entries[FACT]
    # A row set aside before the refutation hears of it, and its entry names its state.
    aside = entries["req:ledger-aside"]
    assert (aside["dependent_kind"], aside["dependent_state"]) == ("requirement", "set_aside")


async def test_an_edge_written_after_the_refutation_by_another_person_is_noted(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-late")
    await team.hypothesis()
    await team.refute()
    await team.requirement(key="req:ana")
    await team.requirement(key="req:cy", who=CY)
    await _second()
    # Ana links her own requirement to the row she can see is refuted: no note.
    await team.link(ANA, "req:ana", HYP)
    # Bo links Cy's requirement to it: Cy hears of the refutation.
    await team.link(BO, "req:cy", HYP)
    assert await team.notes("req:ana") == []
    assert await team.notes("req:cy") == [(HYP, "refuted")]
    keys = [e["target_key"] for e in await team.worklist(upstream_key=HYP)]
    assert keys == ["req:cy"]


async def test_a_settled_refuted_upstream_is_noted_again_only_for_a_new_edge(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-settled")
    await team.hypothesis()
    await team.requirement(key="req:cy", who=CY)
    await team.refute()
    await _second()
    await team.link(BO, "req:cy", HYP)
    assert await team.notes("req:cy") == [(HYP, "refuted")]
    # Still holds: Cy writes the edge again.
    await team.link(CY, "req:cy", HYP)
    assert await team.notes("req:cy") == []
    assert await team.worklist(upstream_key=HYP) == []
    # A new edge into the refuted row is noted; the settled one stays settled.
    await team.requirement(key="req:dy", who=CY)
    await _second()
    await team.link(BO, "req:dy", HYP)
    assert [e["target_key"] for e in await team.worklist(upstream_key=HYP)] == ["req:dy"]
    assert await team.notes("req:cy") == []


async def test_set_aside_notes_dependents_and_restore_clears(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-aside")
    await team.requirement(key="req:upstream")
    await team.requirement(depends_on=["req:upstream"])
    await _second()
    await team.set_aside("req:upstream", "constraint", note="the contract changed")
    (change,) = (await team.get(REQ))["upstream_changes"]
    assert (change["key"], change["change"]) == ("req:upstream", "set_aside")
    assert change["cause"] == {
        "kind": "set_aside",
        "experiment_key": "",
        "reason": "constraint",
        "note": "the contract changed",
    }
    await team.set_aside("req:upstream", "constraint", restore=True)
    assert await team.notes(REQ) == []


async def test_setting_the_dependent_aside_settles_and_restoring_it_brings_the_note_back(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-restore")
    await team.hypothesis()
    await team.requirement(depends_on=[HYP])
    await _second()
    await team.refute()
    assert await team.notes(REQ) == [(HYP, "refuted")]
    out = await team.set_aside(REQ, "premise", note=HYP)
    assert [(n["upstream_key"], n["change"]) for n in out["notes_settled"]] == [(HYP, "refuted")]
    assert await team.notes(REQ) == []
    restored = await team.set_aside(REQ, "premise", restore=True)
    assert restored["notes_settled"] == []
    assert await team.notes(REQ) == [(HYP, "refuted")]


async def test_a_decision_confirm_settles_its_state_note(new_team: Callable[[str], _Team]) -> None:
    team = new_team("kind-notes-confirm")
    await team.hypothesis()
    decision = await team.decision(depends_on=[HYP])
    await _second()
    await team.refute()
    row = await team.get(decision)
    assert [c["change"] for c in row["upstream_changes"]] == ["refuted"]
    await team.call(
        "decision.review",
        CY,
        memory_id=row["memory_id"],
        action="confirm",
        if_match_sha256=row["content_sha256"],
    )
    assert await team.notes(decision) == []


async def test_the_cascade_moves_one_hop_per_set_aside(new_team: Callable[[str], _Team]) -> None:
    team = new_team("kind-notes-cascade")
    await team.hypothesis()
    await team.requirement(depends_on=[HYP])
    await team.requirement(key="req:downstream", depends_on=[REQ])
    await _second()
    await team.refute()
    assert await team.notes(REQ) == [(HYP, "refuted")]
    # The refutation reaches one hop: the row resting on the requirement hears nothing yet.
    assert await team.notes("req:downstream") == []
    await _second()
    await team.set_aside(REQ, "premise", note=HYP)
    assert await team.notes("req:downstream") == [(REQ, "set_aside")]


async def test_a_dependent_set_aside_for_its_premise_hears_the_premise_return(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-return")
    await team.hypothesis()
    decision = await team.decision(depends_on=[HYP])
    await team.requirement(depends_on=[HYP])
    await team.requirement(key="req:other", depends_on=[HYP])
    await _second()
    await team.refute()
    for key in (decision, REQ):
        await team.set_aside(key, "premise", note=HYP)
    # Set aside for another premise: the hypothesis's return is not its news.
    await team.set_aside("req:other", "premise", note="hyp:another")
    await _second()
    await team.support()
    rerun_actor = (await team.get(RERUN))["actor"]
    (change,) = (await team.get(decision))["upstream_changes"]
    assert (change["key"], change["change"]) == (HYP, "reinstated"), change
    assert change["changed_by"] == rerun_actor and "cause" not in change
    assert await team.notes(REQ) == [(HYP, "reinstated")]
    assert await team.notes("req:other") == []
    entries = {e["target_key"]: e for e in await team.worklist()}
    assert set(entries) == {decision, REQ}, entries
    assert entries[decision]["upstream"]["change"] == "reinstated"
    assert (entries[decision]["dependent_kind"], entries[decision]["dependent_state"]) == (
        "decision",
        "set_aside",
    )
    # Still holds (the dashboard's Keep set aside) clears the note; the row stays aside.
    call = change["keep_call"]
    await team.call(call["op"], **call["arguments"])
    assert await team.notes(decision) == []
    assert (await team.get(decision))["kind_state"]["set_aside"]["reason"] == "premise"
    # A restore ends the requirement's reinstated note and answers it, and nothing else.
    restored = await team.set_aside(REQ, "premise", restore=True)
    assert [(n["upstream_key"], n["change"]) for n in restored["notes_settled"]] == [
        (HYP, "reinstated")
    ]
    assert await team.notes(REQ) == []
    assert await team.worklist() == []


def _at(version: str | int) -> str:
    """The time a version was written, as the JSON answers it: the version is its write's
    epoch nanoseconds."""
    at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=int(version) // 1000)
    return at.isoformat().replace("+00:00", "Z")


async def test_a_namespace_without_kinds_reads_identical_upstream_json(
    new_team: Callable[[str], _Team],
) -> None:
    team = new_team("kind-notes-plain")
    await team.call("memory.set", memory_key=FACT, value="The ledger uses row locks.")
    await team.call(
        "memory.set", memory_key="dec/ledger-reads", value="Reads go to the replica.", **CAPTURED
    )
    recorded = await team.decision()
    await team.call("memory.set", memory_key="facts/dep", value="It rests on the store.")
    keys = [recorded, "dec/ledger-reads", "facts/dep"]
    for key in keys:
        await team.link(ANA, key, FACT)
    await _second()
    # Each claim written again after its edge: the note's reference time is that write.
    assert await team.decision(outcome="Ledger writes take a row lock, then batch.") == recorded
    await team.call(
        "memory.set", memory_key="dec/ledger-reads", value="Reads go to the primary.", **CAPTURED
    )
    await team.call("memory.set", memory_key="facts/dep", value="It rests on the store's locks.")
    then = await team.get(FACT)
    await _second()
    await team.call("memory.set", memory_key=FACT, value="The ledger uses advisory locks.")
    now = await team.get(FACT)

    def revised(key: str, dependent: dict[str, Any]) -> dict[str, Any]:
        """The change a server before refuted and set-aside notes answered on `key`."""
        return {
            "key": FACT,
            "memory_id": now["memory_id"],
            "agent": AGENT,
            "user_id": "-",
            "session_id": "-",
            "relation": "depends_on",
            "change": "revised",
            "changed_at": _at(now["version"]),
            "changed_by": now["actor"],
            "successor": None,
            "since": _at(dependent["version"]),
            "version_then": then["version_text"],
            "version_then_at": _at(then["version"]),
            "version_then_by": then["actor"],
            "version_now": now["version_text"],
            "also_settles_other_writers": 0,
            "keep_call": {
                "op": "memory.link",
                "arguments": {
                    "namespace": team.ns,
                    "from_key": key,
                    "to_key": FACT,
                    "relation": "depends_on",
                    "reaffirm": True,
                    "successor_key": None,
                },
            },
        }

    expected: dict[str, dict[str, Any]] = {}
    for key in keys:
        dependent = await team.get(key)
        expected[key] = revised(key, dependent)
        assert dependent["upstream_changes"] == [expected[key]], key
    entries = {e["target_key"]: e for e in await team.worklist()}
    assert set(entries) == set(keys)
    for key, e in entries.items():
        assert e["upstream"] == expected[key], key
        assert (e["upstream_changed_rows"], e["upstream_dependents_flagged"]) == (1, 3), key
        assert "dependent_state" not in e, key
    # A decision is one of the kinds a row can be set aside as, so its entry names it; the
    # row of no kind reads the entry it read before.
    assert [entries[k].get("dependent_kind") for k in keys] == ["decision", "decision", None]
