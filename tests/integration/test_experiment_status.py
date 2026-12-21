"""A hypothesis's status follows its evidence, end to end.

`experiment.record` sets the status of each hypothesis it supports or refutes, naming
the experiment, and its writer reads it at once; a later experiment's assessment wins. A
`refutes` link sets it only from an experiment, the same link again assesses nothing anew,
nor does the same result recorded by another writer or at a moved experiment's key, and
one from a planned experiment counts once the experiment is recorded done. Deleting,
clearing, retiring or retyping the experiment opens the hypothesis again, and recording a
deleted one again answers the status it sets; moving it keeps the status under the new key, and a
moved refuted hypothesis stays refuted. Erasing the experiment's writer opens it again.
Another writer's row of the key, a row `newest_wins` retired, a restored row and a copy in
another namespace read the evidence of their namespace. A team experiment never labels a
user's or a session's hypothesis, and a user's labels a team one.

Runs against a real Control Plane (LOOM_BASE_URL), under either storage authority.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

HYP, EXP = "hyp:ledger-latency", "exp:latency-run"
CLAIM = "The ledger read keeps p99 under 50 ms at 2,000 rps"


class _Caller:
    """Calls ops over HTTP in one namespace of a fresh org, as the token of each name."""

    def __init__(self, c: httpx.AsyncClient, org: str, namespace: str, tokens: dict[str, str]):
        self.c, self.org, self.namespace, self.tokens = c, org, namespace, tokens

    async def raw(self, op: str, *, who: str = "admin", **body: Any) -> httpx.Response:
        sent = {"org": self.org, "namespace": self.namespace, "agent": "a", **body}
        token = self.tokens[who]
        return await past_rate_limit(
            lambda: self.c.post(
                f"/v1/{op}", json=sent, headers={"Authorization": f"Bearer {token}"}
            )
        )

    async def call(self, op: str, *, who: str = "admin", **body: Any) -> dict[str, Any]:
        r = await self.raw(op, who=who, **body)
        assert r.status_code == 200, (op, r.status_code, r.text[:500])
        out: dict[str, Any] = r.json()
        return out

    async def hypothesis(self, key: str = HYP, **kw: Any) -> dict[str, Any]:
        return await self.call(
            "hypothesis.record", memory_key=key, name="ledger latency", claim=CLAIM, **kw
        )

    async def experiment(self, key: str = EXP, **kw: Any) -> dict[str, Any]:
        body = {"name": "latency run", "tried": "Replayed the ledger trace", "status": "done"}
        return await self.call("experiment.record", memory_key=key, **{**body, **kw})

    async def state(self, key: str = HYP, **kw: Any) -> tuple[str, str]:
        got = await self.call("memory.get", memory_key=key, **kw)
        state = got["kind_state"] or {}
        return state.get("status", ""), state.get("status_by", "")


@asynccontextmanager
async def _namespace(
    control_plane_url: str, mint_test_token: Any, name: str, **register: Any
) -> AsyncIterator[_Caller]:
    org, namespace = unique_org(name), f"{name}-{uuid.uuid4().hex[:8]}"
    tokens = {
        "admin": mint_test_token(
            org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops"
        ),
        # A writer pinned to one user, and one pinned to one of that user's sessions.
        "u1": mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["writer"],
            subject="ana",
            read_scope="own_user",
            read_user_id="u1",
        ),
        "u2": mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["writer"],
            subject="ben",
            read_scope="own_user",
            read_user_id="u2",
        ),
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        caller = _Caller(c, org, namespace, tokens)
        if register:
            await caller.call("namespace.register", owner_email="ops@loom.test", **register)
        yield caller


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Caller]:
    async with _namespace(control_plane_url, mint_test_token, "exp-status") as caller:
        yield caller


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


async def test_a_refuting_experiment_sets_refuted_naming_it(ns: _Caller) -> None:
    await ns.hypothesis()
    out = await ns.experiment(tests=[{"key": HYP, "outcome": "refutes"}], result="p99 80 ms")
    assert out["edges_written"] == 1 and out["tests_missing"] == []
    assert [(s["memory_key"], s["status"], s["status_by"]) for s in out["status_set"]] == [
        (HYP, "refuted", EXP)
    ]
    got = await ns.call("memory.get", memory_key=HYP)
    assert got["kind_state"] == {
        "kind": "hypothesis",
        "status": "refuted",
        "status_by": EXP,
        "status_on": _today(),
        "set_aside": None,
    }


async def test_the_writer_reads_the_status_at_once(ns: _Caller) -> None:
    await ns.hypothesis()
    await ns.experiment(tests=[{"key": HYP, "outcome": "supports"}], result="p99 30 ms")
    # The same token, no wait.
    assert await ns.state() == ("supported", EXP)


async def test_a_later_supporting_experiment_sets_supported(ns: _Caller) -> None:
    await ns.hypothesis()
    await ns.experiment(tests=[{"key": HYP, "outcome": "refutes"}], result="p99 80 ms")
    later = "exp:latency-rerun"
    out = await ns.experiment(
        later, name="latency rerun", tests=[{"key": HYP, "outcome": "supports"}]
    )
    assert [(s["status"], s["status_by"]) for s in out["status_set"]] == [("supported", later)]
    assert await ns.state() == ("supported", later)


async def test_a_refutes_link_from_a_fact_sets_nothing(ns: _Caller) -> None:
    await ns.hypothesis()
    await ns.call("memory.set", memory_key="fact:ledger-p99", value="Ledger p99 was 80 ms")
    out = await ns.call("memory.link", from_key="fact:ledger-p99", to_key=HYP, relation="refutes")
    assert "status_set" not in out and "status_deferred" not in out
    assert await ns.state() == ("open", "")


async def test_a_refutes_link_from_an_experiment_sets_refuted(ns: _Caller) -> None:
    await ns.hypothesis()
    await ns.experiment()
    out = await ns.call("memory.link", from_key=EXP, to_key=HYP, relation="Refute")
    assert out["relation"] == "refutes"
    assert [(s["status"], s["status_by"]) for s in out["status_set"]] == [("refuted", EXP)]
    assert await ns.state() == ("refuted", EXP)


async def test_linking_an_evidence_edge_again_is_no_new_assessment(ns: _Caller) -> None:
    await ns.hypothesis()
    later = "exp:latency-rerun"
    await ns.experiment()
    await ns.experiment(later, name="latency rerun")
    await ns.call("memory.link", from_key=EXP, to_key=HYP, relation="supports")
    await ns.call("memory.link", from_key=later, to_key=HYP, relation="refutes")
    assert await ns.state() == ("refuted", later)
    # The same link again, as a retried client sends it: no new evidence.
    out = await ns.call("memory.link", from_key=EXP, to_key=HYP, relation="supports")
    assert "status_set" not in out
    assert await ns.state() == ("refuted", later)


async def _refuted_then_supported(ns: _Caller) -> str:
    """H refuted by the experiment with result "p99 80 ms", then supported by a later
    one, whose key it returns."""
    await ns.hypothesis()
    await ns.experiment(tests=[{"key": HYP, "outcome": "refutes"}], result="p99 80 ms")
    later = "exp:latency-rerun"
    await ns.experiment(later, name="latency rerun", tests=[{"key": HYP, "outcome": "supports"}])
    assert await ns.state() == ("supported", later)
    return later


async def test_another_writer_recording_the_same_result_assesses_nothing_anew(
    ns: _Caller,
) -> None:
    later = await _refuted_then_supported(ns)
    tests = [{"key": HYP, "outcome": "refutes"}]
    # Writer b records the experiment with writer a's result: the same assessment.
    for agent in ("b", "a", "b"):
        out = await ns.experiment(tests=tests, result="p99 80 ms", agent=agent)
        assert out["edges_written"] == 0 and out["status_set"] == [], (agent, out)
        assert await ns.state() == ("supported", later)
    # Another result is a new assessment, declared now.
    out = await ns.experiment(tests=tests, result="p99 95 ms", agent="b")
    assert out["edges_written"] == 1
    assert await ns.state() == ("refuted", EXP)


async def test_a_moved_experiment_recorded_with_the_same_result_assesses_nothing_anew(
    ns: _Caller,
) -> None:
    later = await _refuted_then_supported(ns)
    moved = "exp:latency-run-2"
    await ns.call("memory.move", from_key=EXP, to_key=moved)
    assert await ns.state() == ("supported", later)
    tests = [{"key": HYP, "outcome": "refutes"}]
    out = await ns.experiment(moved, tests=tests, result="p99 80 ms")
    assert out["edges_written"] == 0 and out["status_set"] == []
    assert await ns.state() == ("supported", later)


async def test_an_outcome_edge_from_a_planned_experiment_counts_once_it_is_done(
    ns: _Caller,
) -> None:
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import edge_row, link_edge
    from tests.integration._in_process import stores

    await ns.hypothesis()
    # User u1's planned experiment, and a `refutes` edge from it that a writer outside
    # `memory.link`'s check wrote (a token pinned to one user may not call memory.link).
    await ns.experiment(status="planned", result="", user_id="u1")
    link = MemoryLinkInput(org=ns.org, namespace=ns.namespace, from_key=EXP, to_key=HYP)
    async with stores():
        await link_edge(edge_row(link, EXP, HYP, "refutes", "sa:other"))
    # A recompute reads it and leaves the hypothesis open: the experiment is planned.
    out = await ns.hypothesis(agent="b")
    assert (out["kind_state"]["status"], out["kind_state"]["status_by"]) == ("open", "")
    assert await ns.state() == ("open", "")
    # Recorded done, naming no test, it counts.
    await ns.experiment(user_id="u1", result="p99 80 ms")
    assert await ns.state() == ("refuted", EXP)


async def test_a_planned_experiment_takes_no_outcome(ns: _Caller) -> None:
    await ns.hypothesis()
    r = await ns.raw(
        "experiment.record",
        memory_key=EXP,
        name="latency run",
        tried="Replay the ledger trace",
        status="planned",
        tests=[{"key": HYP, "outcome": "refutes"}],
    )
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "planned_has_outcome"
    await ns.experiment(status="planned", result="")
    r = await ns.raw("memory.link", from_key=EXP, to_key=HYP, relation="refutes")
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "planned_has_outcome"
    # Inconclusive is a tests link, which assesses nothing.
    out = await ns.experiment(status="planned", tests=[{"key": HYP, "outcome": "inconclusive"}])
    assert out["edges_written"] == 1 and await ns.state() == ("open", "")


async def _refuted(ns: _Caller, exp: str = EXP, **kw: Any) -> dict[str, Any]:
    await ns.hypothesis()
    out = await ns.experiment(exp, tests=[{"key": HYP, "outcome": "refutes"}], **kw)
    assert await ns.state() == ("refuted", exp)
    return out


async def test_deleting_the_experiment_reopens_the_hypothesis(ns: _Caller) -> None:
    await _refuted(ns)
    await ns.call("memory.delete", memory_key=EXP)
    assert await ns.state() == ("open", "")


async def test_recording_a_deleted_experiment_again_answers_the_status_it_sets(
    ns: _Caller,
) -> None:
    tests = [{"key": HYP, "outcome": "refutes"}]
    await _refuted(ns, result="p99 80 ms")
    await ns.call("memory.delete", memory_key=EXP)
    assert await ns.state() == ("open", "")
    # The same result under new conditions (the delete refuses the deleted text): its edge
    # stands, so it writes none, and the experiment counts again.
    out = await ns.experiment(tests=tests, result="p99 80 ms", conditions="staging")
    assert out["edges_written"] == 0
    assert [(s["memory_key"], s["status"], s["status_by"]) for s in out["status_set"]] == [
        (HYP, "refuted", EXP)
    ]
    assert await ns.state() == ("refuted", EXP)


async def test_clearing_the_experiments_writer_reopens_the_hypothesis(ns: _Caller) -> None:
    await _refuted(ns, agent="b")
    await ns.call("memory.clear", agent="b", confirm_subject="b")
    assert await ns.state() == ("open", "")


async def test_superseding_the_experiment_reopens_the_hypothesis(ns: _Caller) -> None:
    await _refuted(ns)
    other = await ns.experiment("exp:latency-recount", name="latency recount")
    linked = await ns.call(
        "memory.link", from_key="exp:latency-recount", to_key=EXP, relation="contradicts"
    )
    assert linked["conflict_opened"] is True
    await ns.call(
        "conflicts.resolve",
        memory_id=other["memory_id"],
        decision="revise",
        reason="the recount replaces the run",
    )
    assert await ns.state() == ("open", "")


async def test_retyping_the_experiment_reopens_the_hypothesis(ns: _Caller) -> None:
    await _refuted(ns)
    await ns.call(
        "memory.set", memory_key=EXP, memory_type="semantic", value="The ledger trace replay"
    )
    assert await ns.state() == ("open", "")


async def test_moving_the_experiment_keeps_the_status(ns: _Caller) -> None:
    await _refuted(ns)
    moved = "exp:latency-run-2"
    out = await ns.call("memory.move", from_key=EXP, to_key=moved)
    # The evidence edge moves with it; the answer lists the watched edges alone.
    assert out["edges_carried"] == []
    assert await ns.state() == ("refuted", moved)


async def test_moving_a_refuted_hypothesis_keeps_refuted(ns: _Caller) -> None:
    await _refuted(ns)
    moved = "hyp:ledger-latency-2"
    await ns.call("memory.move", from_key=HYP, to_key=moved)
    assert await ns.state(moved) == ("refuted", EXP)


async def test_erasing_the_experiments_writer_reopens_the_hypothesis(ns: _Caller) -> None:
    await _refuted(ns, user_id="u1")
    requested = await ns.call(
        "erasure.request", scope_type="user_id", scope_value="u1", requester="ops@loom.test"
    )
    assert requested["status"] != "failed", requested

    async def _completed() -> bool:
        got = await ns.call("erasure.status", erasure_id=requested["erasure_id"])
        return bool(got["status"] == "completed")

    await eventually(_completed, max_wait=120.0, description="the erasure to complete")
    assert await ns.state() == ("open", "")


async def test_a_second_identitys_hypothesis_reads_the_refuting_evidence(ns: _Caller) -> None:
    await _refuted(ns)
    out = await ns.hypothesis(agent="b")
    assert (out["kind_state"]["status"], out["kind_state"]["status_by"]) == ("refuted", EXP)


@pytest.mark.parametrize("by", ["hypothesis.record", "memory.set"])
async def test_a_writer_whose_row_newest_wins_retired_reads_the_refuting_evidence(
    control_plane_url: str, mint_test_token: Any, by: str
) -> None:
    async with _namespace(
        control_plane_url, mint_test_token, "exp-newest", default_conflict_policy="newest_wins"
    ) as ns:
        await ns.hypothesis(status="supported")
        await ns.hypothesis(agent="b")
        await ns.experiment(tests=[{"key": HYP, "outcome": "refutes"}])
        if by == "hypothesis.record":
            out = await ns.hypothesis()
            assert (out["kind_state"]["status"], out["kind_state"]["status_by"]) == (
                "refuted",
                EXP,
            )
        else:
            await ns.call("memory.set", memory_key=HYP, memory_type="hypothesis", value=CLAIM)
        assert await ns.state() == ("refuted", EXP)
        every = {"agent": "*", "user_id": "*", "session_id": "*"}
        listed = await ns.call("memory.list", memory_type="hypothesis", **every)
        live = [e for e in listed["entries"] if e["memory_key"] == HYP]
        assert live and all("kind-status:supported" not in e["tags"] for e in live)
        found: list[dict[str, Any]] = []

        async def _searched() -> bool:
            nonlocal found
            out = await ns.call("memory.search", query="ledger read p99", top_k=10)
            found = [h for h in out["results"] if h["memory_key"] == HYP]
            return bool(found)

        await eventually(_searched, max_wait=20.0, description=f"{HYP} searchable")
        assert {h["kind_state"]["status"] for h in found} == {"refuted"}


async def test_restoring_a_hypothesis_recomputes_it(ns: _Caller) -> None:
    held = await ns.hypothesis()
    # A fact that contradicts it retires it once resolved.
    fact = await ns.call(
        "memory.set", memory_key="fact:ledger-p99", value="The ledger read p99 is 80 ms"
    )
    await ns.call("memory.link", from_key="fact:ledger-p99", to_key=HYP, relation="contradicts")
    await ns.call(
        "conflicts.resolve", memory_id=fact["memory_id"], decision="revise", reason="measured"
    )
    # Refuted while it is retired: no live row to label.
    await ns.experiment()
    out = await ns.call("memory.link", from_key=EXP, to_key=HYP, relation="refutes")
    assert "status_set" not in out
    restored = await ns.call("memory.restore", memory_key=HYP)
    assert restored["restored"] is True and restored["memory_id"] == held["memory_id"]
    assert await ns.state() == ("refuted", EXP)


async def test_a_copied_hypothesis_reads_the_evidence_of_its_namespace(ns: _Caller) -> None:
    await _refuted(ns)
    other = f"{ns.namespace}-copy"
    await ns.call(
        "memory.copy_to",
        from_org=ns.org,
        from_namespace=ns.namespace,
        memory_key=HYP,
        to_namespace=other,
    )
    assert await ns.state(namespace=other, agent="-") == ("open", "")


async def test_a_team_experiment_never_labels_a_user_scoped_hypothesis(ns: _Caller) -> None:
    await ns.hypothesis(user_id="u1")
    await ns.experiment(tests=[{"key": HYP, "outcome": "refutes"}])
    assert await ns.state(user_id="u1") == ("open", "")


async def test_a_user_scoped_experiment_labels_a_team_hypothesis(ns: _Caller) -> None:
    await ns.hypothesis()
    await ns.experiment(user_id="u1", tests=[{"key": HYP, "outcome": "refutes"}])
    assert await ns.state() == ("refuted", EXP)


async def test_another_sessions_experiment_never_labels_a_session_hypothesis(
    ns: _Caller,
) -> None:
    await ns.hypothesis(user_id="u1", session_id="s1")
    await ns.experiment(user_id="u1", session_id="s2", tests=[{"key": HYP, "outcome": "refutes"}])
    assert await ns.state(user_id="u1", session_id="s1") == ("open", "")
    # The session's own experiment labels it.
    mine = "exp:latency-run-s1"
    await ns.experiment(
        mine, user_id="u1", session_id="s1", tests=[{"key": HYP, "outcome": "refutes"}]
    )
    assert await ns.state(user_id="u1", session_id="s1") == ("refuted", mine)
