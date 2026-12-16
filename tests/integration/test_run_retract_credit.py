"""run.retract_credit end to end on the auth-on server: a writer cancels only the labels
its own principal posted on a run, a namespace admin's dry run sees every principal's, a
second call writes nothing, a run the namespace does not hold answers 404, and an admin
and a writer retracting one run at once cancel each label once. A `memory.outcome` label
bound to a run by `X-Loom-Run-Id` goes with the run, an admin cancels one bound to a run
the ledger never held, and the window form cancels only the caller's own labels. A
person's erasure takes their principal and run off a label and its compensation, with a
clean census, and the fold nets the two as before.

Needs a server that enforces auth (the isolation step of CI); skips otherwise, and without
LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ALICE, BOB, ADMIN = "sa:retract-alice", "sa:retract-bob", "sa:retract-admin"


async def _ok(c: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return r.json()


def _net(ch_client: Any, org: str, run_id: str) -> dict[str, int]:
    """The run's labels netted per principal, compensations included."""
    rows = ch_client.query(
        "SELECT actor, sum(event_count) FROM loom.memory_usage_events "
        "WHERE org = {org:String} AND run_id = {rid:String} GROUP BY actor",
        parameters={"org": org, "rid": run_id},
    ).result_rows
    return {str(actor): int(n) for actor, n in rows}


@pytest.mark.asyncio
async def test_a_runs_credit_is_retracted_per_principal_and_once(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("retract"), "credit"
    alice = mint_test_token(org=org, namespaces=[ns], subject=ALICE)
    bob = mint_test_token(org=org, namespaces=[ns], subject=BOB)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject=ADMIN)
    base = {"org": org, "namespace": ns, "agent": "bot"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        r = await c.post("/v1/run.get", json={**base, "run_id": "r"})
        if r.status_code == 200:
            pytest.skip("the server does not enforce auth")
        await _ok(c, alice, "memory.set", {**base, "memory_key": "ci/runner", "value": "drifted"})
        run_id = (await _ok(c, alice, "run.begin", {**base, "goal": "fix CI"}))["run_id"]
        done = await _ok(
            c,
            alice,
            "run.complete",
            {**base, "run_id": run_id, "status": "completed", "memories_used": ["ci/runner"]},
        )
        assert (done["used_applied"], done["evidence_applied"]) == (1, 1)
        await _ok(
            c,
            bob,
            "memory.outcome_run",
            {**base, "run_id": run_id, "outcome": "used", "memory_keys": ["ci/runner"]},
        )
        mine, theirs = f"process:{ALICE}", f"process:{BOB}"

        async def labelled() -> bool:
            return _net(ch_client, org, run_id) == {mine: 2, theirs: 1}

        await eventually(labelled, description="the run's labels to flush")

        retract = {**base, "run_id": run_id}
        out = await _ok(c, bob, "run.retract_credit", retract)
        assert (out["used_retracted"], out["evidence_retracted"], out["events_written"]) == (
            1,
            0,
            1,
        )
        assert _net(ch_client, org, run_id) == {mine: 2, theirs: 0}

        dry = await _ok(c, admin, "run.retract_credit", {**retract, "dry_run": True})
        assert (dry["used_retracted"], dry["evidence_retracted"], dry["events_written"]) == (
            1,
            1,
            0,
        )
        assert dry["dry_run"] is True and _net(ch_client, org, run_id) == {mine: 2, theirs: 0}

        first = await _ok(c, alice, "run.retract_credit", retract)
        again = await _ok(c, alice, "run.retract_credit", retract)
        assert (first["used_retracted"], first["evidence_retracted"]) == (1, 1)
        assert first["events_written"] == 2 and again["events_written"] == 0
        assert (again["used_retracted"], again["evidence_retracted"]) == (0, 0)
        assert _net(ch_client, org, run_id) == {mine: 0, theirs: 0}

        missing = await c.post(
            "/v1/run.retract_credit",
            json={**base, "run_id": "no-such-run"},
            headers={"Authorization": f"Bearer {alice}"},
        )
        assert missing.status_code == 404, missing.text[:400]

        # An admin and a writer at once: the namespace's claim runs them one after the
        # other, so each label is cancelled once and no net goes below zero.
        again_id = (await _ok(c, alice, "run.begin", {**base, "goal": "fix CI again"}))["run_id"]
        await _ok(
            c,
            alice,
            "run.complete",
            {**base, "run_id": again_id, "status": "completed", "memories_used": ["ci/runner"]},
        )
        await _ok(
            c,
            bob,
            "memory.outcome_run",
            {**base, "run_id": again_id, "outcome": "used", "memory_keys": ["ci/runner"]},
        )

        async def relabelled() -> bool:
            return _net(ch_client, org, again_id) == {mine: 2, theirs: 1}

        await eventually(relabelled, description="the second run's labels to flush")
        both = {**base, "run_id": again_id}
        outs = await asyncio.gather(
            _ok(c, admin, "run.retract_credit", both), _ok(c, alice, "run.retract_credit", both)
        )
        assert sum(o["events_written"] for o in outs) == 3
        assert _net(ch_client, org, again_id) == {mine: 0, theirs: 0}


def _labels_by_actor(ch_client: Any, org: str) -> dict[str, int]:
    """Every principal's labels in the org netted, in any run or none."""
    rows = ch_client.query(
        "SELECT actor, sum(event_count) FROM loom.memory_usage_events "
        "WHERE org = {org:String} AND actor != '' GROUP BY actor",
        parameters={"org": org},
    ).result_rows
    return {str(actor): int(n) for actor, n in rows}


@pytest.mark.asyncio
async def test_a_run_bound_outcome_and_a_window_of_own_labels_are_retracted(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("retract-window"), "credit"
    alice = mint_test_token(org=org, namespaces=[ns], subject=ALICE)
    bob = mint_test_token(org=org, namespaces=[ns], subject=BOB)
    base = {"org": org, "namespace": ns, "agent": "bot"}
    mine, theirs = f"process:{ALICE}", f"process:{BOB}"
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        r = await c.post("/v1/run.get", json={**base, "run_id": "r"})
        if r.status_code == 200:
            pytest.skip("the server does not enforce auth")
        await _ok(c, alice, "memory.set", {**base, "memory_key": "ci/runner", "value": "drifted"})
        run_id = (await _ok(c, alice, "run.begin", {**base, "goal": "fix CI"}))["run_id"]
        outcome = {**base, "memory_key": "ci/runner", "outcome": "used"}
        bound = await c.post(
            "/v1/memory.outcome",
            json=outcome,
            headers={"Authorization": f"Bearer {alice}", "X-Loom-Run-Id": run_id},
        )
        assert bound.status_code == 200 and bound.json()["recorded"], bound.text[:400]

        async def bound_labelled() -> bool:
            return _net(ch_client, org, run_id) == {mine: 1}

        await eventually(bound_labelled, description="the run-bound outcome to flush")
        out = await _ok(c, alice, "run.retract_credit", {**base, "run_id": run_id})
        assert (out["used_retracted"], out["events_written"]) == (1, 1)
        assert _net(ch_client, org, run_id) == {mine: 0}

        # Outside any run: one label of alice's and one of bob's, in the same window.
        await _ok(c, alice, "memory.outcome", outcome)
        await _ok(c, bob, "memory.outcome", outcome)

        async def unbound_labelled() -> bool:
            return _labels_by_actor(ch_client, org) == {mine: 1, theirs: 1}

        await eventually(unbound_labelled, description="the unbound outcomes to flush")
        window = {**base, "since": since}
        dry = await _ok(c, alice, "run.retract_credit", {**window, "dry_run": True})
        assert (dry["used_retracted"], dry["events_written"]) == (1, 0)
        # The run's label and its compensation are both in the window and net to zero.
        done = await _ok(c, alice, "run.retract_credit", window)
        assert (done["used_retracted"], done["events_written"], done["more"]) == (1, 1, False)
        assert _labels_by_actor(ch_client, org) == {mine: 0, theirs: 1}
        again = await _ok(c, alice, "run.retract_credit", window)
        assert again["events_written"] == 0


@pytest.mark.asyncio
async def test_an_admin_retracts_a_run_the_ledger_never_held(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """`X-Loom-Run-Id` names any run: a label bound to one the namespace's ledger never
    began is out of a writer's run form, an admin cancels it, and a run with neither a
    ledger row nor a label answers 404 to the admin too."""
    org, ns = unique_org("retract-unledgered"), "credit"
    alice = mint_test_token(org=org, namespaces=[ns], subject=ALICE)
    bob = mint_test_token(org=org, namespaces=[ns], subject=BOB)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject=ADMIN)
    base = {"org": org, "namespace": ns, "agent": "bot"}
    run_id = f"client-run-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        r = await c.post("/v1/run.get", json={**base, "run_id": "r"})
        if r.status_code == 200:
            pytest.skip("the server does not enforce auth")
        await _ok(c, alice, "memory.set", {**base, "memory_key": "ci/runner", "value": "drifted"})
        bound = await c.post(
            "/v1/memory.outcome",
            json={**base, "memory_key": "ci/runner", "outcome": "used"},
            headers={"Authorization": f"Bearer {bob}", "X-Loom-Run-Id": run_id},
        )
        assert bound.status_code == 200 and bound.json()["recorded"], bound.text[:400]

        async def labelled() -> bool:
            return _net(ch_client, org, run_id) == {f"process:{BOB}": 1}

        await eventually(labelled, description="the bound outcome to flush")

        async def status(token: str, rid: str) -> int:
            r = await c.post(
                "/v1/run.retract_credit",
                json={**base, "run_id": rid},
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code

        assert await status(alice, run_id) == 404
        out = await _ok(c, admin, "run.retract_credit", {**base, "run_id": run_id})
        assert (out["used_retracted"], out["events_written"]) == (1, 1)
        assert _net(ch_client, org, run_id) == {f"process:{BOB}": 0}
        again = await _ok(c, admin, "run.retract_credit", {**base, "run_id": run_id})
        assert (again["used_retracted"], again["events_written"]) == (0, 0)
        assert await status(admin, "never-posted") == 404


@pytest.mark.asyncio
async def test_a_persons_erasure_takes_them_off_their_labels_and_the_fold_still_nets(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A person's run credit, retracted, then the person erased on the live server: the
    label and its compensation read `<erased>` in principal and run, the receipt's census
    is clean, and the fold's identity read nets the two as it did before."""
    from server.auth.jwt import mint_token
    from server.memory.workers import usage_fold

    org, ns = unique_org("retract-erase"), "credit"
    person = f"rita-{uuid.uuid4().hex[:8]}"
    rita = mint_token(
        person,
        org,
        [ns],
        ["writer"],
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        ttl_seconds=600,
    )
    alice = mint_test_token(org=org, namespaces=[ns], subject=ALICE)
    eraser = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject=ADMIN
    )
    base = {"org": org, "namespace": ns, "agent": "bot"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        r = await c.post("/v1/run.get", json={**base, "run_id": "r"})
        if r.status_code == 200:
            pytest.skip("the server does not enforce auth")
        # A service's memory: the person's erasure leaves it, for the fold to read.
        await _ok(c, alice, "memory.set", {**base, "memory_key": "ci/runner", "value": "drifted"})
        run_id = (await _ok(c, rita, "run.begin", {**base, "goal": "fix CI"}))["run_id"]
        complete = {"run_id": run_id, "status": "completed", "memories_used": ["ci/runner"]}
        await _ok(c, rita, "run.complete", {**base, **complete})
        me = f"human:{person}"

        async def labelled() -> bool:
            return _net(ch_client, org, run_id) == {me: 2}

        await eventually(labelled, description="the person's labels to flush")
        out = await _ok(c, rita, "run.retract_credit", {**base, "run_id": run_id})
        assert out["events_written"] == 2 and _net(ch_client, org, run_id) == {me: 0}
        ((mid,),) = ch_client.query(
            "SELECT DISTINCT toString(memory_id) FROM loom.memory_usage_events "
            "WHERE org = {org:String} AND run_id = {rid:String}",
            parameters={"org": org, "rid": run_id},
        ).result_rows

        def fold() -> list[dict[str, Any]]:
            return list(
                ch_client.query(
                    usage_fold.IDENTITY_STATEMENT,
                    parameters=usage_fold._scope_params([(org, ns, mid)]),
                ).named_results()
            )

        before = fold()
        assert [r["retractions"] for r in before] == [2]

        erased = await _ok(
            c,
            eraser,
            "erasure.request",
            {"org": org, "scope_type": "user_id", "scope_value": person, "requester": "ops"},
        )
        assert erased["status"] == "completed"
        census = erased["census"]
        assert census["loom.memory_usage_events"] == 0 and set(census.values()) == {0}, census
        left = ch_client.query(
            "SELECT actor, run_id, count(), sum(event_count) FROM loom.memory_usage_events "
            "WHERE org = {org:String} AND actor != '' GROUP BY actor, run_id",
            parameters={"org": org},
        ).result_rows
        assert [tuple(r) for r in left] == [("<erased>", "<erased>", 4, 0)]
        assert fold() == before
