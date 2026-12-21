"""A worker turn's share of its source's upstream budget, against a running server and the
budget store it uses: the claim reserves the share, each exchange that asks renews it, the
turn's last commit releases it, a rate-limit answer the worker reports pauses every caller
of the budget, a worker that sends no budget field holds nothing and is served as before,
and a renewal by anyone but the source's worker subject is answered as for a source that
does not exist (docs/architecture/upstream-budgets.md#remote-holders)."""

from __future__ import annotations

import hashlib
from typing import Any

from server.core.upstream_budget import share_key
from tests.integration._resources import unique_org
from tests.integration.broker_fleet import in_process
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    HOST,
    POLL,
    WORKER,
    _assigned,
    _claimed,
    _post,
    _upload,
)

CLAIM = "knowledge.source.worker.claim"
RENEW = "knowledge.source.worker.renew"
COMMIT = "knowledge.source.worker.commit"


def _key(org: str) -> tuple[str, str, str, str]:
    """The budget of the source `notes` assigned to `WORKER`, as the server keys it: the
    worker subject's connection `notes-1`, named by the subject's digest."""
    return (org, f"connection:{share_key(WORKER)}/notes-1", "mcp", "default")


def _holder(claim: str) -> str:
    """How the budget names the turn of `claim`: the turn lease's holder."""
    return "ws:" + hashlib.sha256(claim.encode()).hexdigest()


def _budget(answer: Any) -> dict[str, Any]:
    assert answer.status_code == 200, answer.text[:300]
    budget = answer.json()["budget"]
    assert budget is not None, answer.text[:300]
    return dict(budget)


def test_a_turn_holds_its_share_until_its_last_commit(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim that asks for a share is not answered one, an exchange that asks
    does not renew it, or the turn's last commit leaves its hold on the budget."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-share"
    )
    claimed = _post(control_plane_url, worker, CLAIM, {"org": org, **POLL, "budget_want_rps": 2})
    turn = claimed.json()
    assert turn["status"] == "claimed" and "budget_reservations" in turn["server_features"]
    # One principal on an undeclared budget: the share is what the turn asked for.
    first = _budget(claimed)
    assert (first["rps"], first["paused_for_s"], first["declared"]) == (2.0, 0.0, False)
    assert 0 < first["ends_in_s"] <= 60, first

    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    want = {"budget_want_rps": 3}
    for op, body in (
        (RENEW, mine),
        ("knowledge.source.worker.put", {**mine, **_upload("page-1", "The first page.")}),
        ("knowledge.source.worker.stored", mine),
        (COMMIT, {**mine, "seq": 1, "checkpoint": "cursor-1"}),
    ):
        renewed = _budget(_post(control_plane_url, worker, op, {**body, **want}))
        assert (renewed["rps"], renewed["paused_for_s"]) == (3.0, 0.0), (op, renewed)
    assert in_process({}, "holds", _key(org)) == [_holder(turn["claim"])]

    ended = _post(control_plane_url, worker, COMMIT, {**mine, "seq": 2, "done": True, **want})
    assert ended.status_code == 200 and "budget" not in ended.json(), ended.text[:300]
    assert in_process({}, "holds", _key(org)) == []
    late = _post(control_plane_url, worker, RENEW, {**mine, **want})
    assert late.status_code == 409 and late.json()["detail"]["code"] == "CLAIM_LOST"


def test_a_reported_rate_limit_pauses_every_caller_of_the_budget(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a 429 the worker reports does not pause the budget before its share is
    renewed, when a sync draw on the same budget is let through during the pause, or when
    the source list does not show the pause to a namespace admin."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-pause"
    )
    turn = _claimed(control_plane_url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    answer = {"status": 429, "headers": {"retry-after": "30"}}
    body = {**mine, "seq": 1, "budget_want_rps": 2, "rate_limit_answers": [answer]}
    paused = _budget(_post(control_plane_url, worker, COMMIT, body))
    assert paused["rps"] == 0.0 and 25 < paused["paused_for_s"] <= 30, paused
    assert paused["ends_in_s"] >= paused["paused_for_s"] - 1, paused

    drawn = in_process({}, "sync_draw", _key(org))
    assert (drawn["granted"], drawn["reason"]) == (False, "paused"), drawn
    assert 0 < drawn["retry_after_s"] <= 30, drawn
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    listed = _post(
        control_plane_url, admin, "knowledge.source.list", {"org": org, "namespace": HOME}
    )
    (source,) = listed.json()["sources"]
    assert source["rate"]["state"] == "paused" and source["rate"]["paused_until"], source["rate"]


def test_a_worker_that_sends_no_budget_field_holds_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a worker built before budget shares is answered a share it did not ask
    for, is refused, or leaves a hold on its source's budget."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-unpaced"
    )
    turn = _claimed(control_plane_url, worker, org)
    assert "budget" not in turn
    assert {"budget_reservations", "contract_v2"} <= set(turn["server_features"])
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    for op, body in (
        ("knowledge.source.worker.put", {**mine, **_upload("page-1", "The first page.")}),
        ("knowledge.source.worker.stored", mine),
        (COMMIT, {**mine, "seq": 1, "checkpoint": "cursor-1"}),
    ):
        answer = _post(control_plane_url, worker, op, body)
        assert answer.status_code == 200 and "budget" not in answer.json(), (op, answer.text)
    assert in_process({}, "holds", _key(org)) == []
    ended = _post(control_plane_url, worker, COMMIT, {**mine, "seq": 2, "done": True})
    assert ended.status_code == 200 and ended.json()["status"] == "ok", ended.text[:300]


def test_knowledge_source_worker_renew_out_of_reach_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a caller outside the namespace is not refused by its role, or when a
    writer of the namespace who is not the source's worker subject is answered otherwise
    than for a source that does not exist, or is shown anything of the source."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-renew-reach"
    )
    turn = _claimed(control_plane_url, worker, org)
    mine = {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "claim": turn["claim"],
        "budget_want_rps": 1,
    }
    secrets = (turn["claim"], turn["source"]["source_id"], WORKER)
    for token in (
        mint_test_token(org=org, namespaces=["elsewhere"], roles=["writer"], subject="wes"),
        mint_test_token(org=unique_org("other"), namespaces=[HOME], roles=["writer"]),
    ):
        refused = _post(control_plane_url, token, RENEW, mine)
        assert refused.status_code == 403, refused.text[:300]
        assert not any(s in refused.text for s in secrets), refused.text[:300]

    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    theirs = _post(control_plane_url, writer, RENEW, mine)
    missing = _post(control_plane_url, worker, RENEW, {**mine, "name": "absent"})
    assert theirs.status_code == missing.status_code == 409, (theirs.text, missing.text)
    assert theirs.json()["detail"]["code"] == missing.json()["detail"]["code"] == "CLAIM_LOST"
    assert not any(s in theirs.text for s in secrets), theirs.text[:300]
    # The worker's own renewal still answers its share.
    assert _budget(_post(control_plane_url, worker, RENEW, mine))["rps"] == 1.0
