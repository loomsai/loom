"""User corrections end to end against the running control plane.

A coding plugin's session capture that counts user corrections records each user turn it
examined and each turn where the user corrected the agent as a private event. A
correction names the memory it says is wrong when the session was served that memory,
by the capture's own `served_keys` or by a read labelled with its run, even in a window
too long for the nearest-memory read. A correction given in two sessions is offered to its
author alone, who pins it for themselves or for the namespace. Erasing the user, or one
session, removes its events.

The fake model reports a user turn that starts "no, ..." after an assistant turn as a
correction, naming the first shown memory that holds the rest whole as the one stating it,
and the first other shown memory that shares a long word with it as the one it contradicts.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from server.memory.domain import fact_scope
from server.memory.domain.trust import actor_for
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, unique_org

AGENT = "claude-code"
SEED_KEY = "deploy_command"
SEED = "Deploy with the legacy fabric script"
CORRECTION = "no, the fabric script is gone; deploy with make release"
STATED_KEY = "release_steps"
STATED = "Deploy with make release, then tag the image."
RESTATED = "no, deploy with make release"
# Release notes the assistant read out: they take the window past the compact-prompt
# size, where an extraction is shown no nearest stored memory.
NOTES = " ".join(
    f"Release note {n}: the login service now keeps the redirect target across the "
    f"single sign-on round trip for tenant group {n}, and the session cookie is renewed "
    "before the redirect instead of after it."
    for n in range(1, 9)
)


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "user-corrections")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        yield c


async def _ok(client: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await client.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, (op, r.text[:400])
    return dict(r.json())


def _turns(session_id: str, correction: str = CORRECTION) -> list[dict[str, str]]:
    turns = [
        ("user", "Ship the hotfix for the login redirect."),
        ("assistant", f"The fix is merged. {NOTES} Deploying with the fabric script now."),
        ("user", correction),
        ("assistant", "make release built and pushed the image; the redirect fix is live."),
    ]
    return [
        {"role": role, "content": text, "msg_id": f"{session_id}-t{i}"}
        for i, (role, text) in enumerate(turns)
    ]


async def _seed(client: httpx.AsyncClient, me: dict[str, str], user: str) -> None:
    await _ok(
        client,
        "memory.set",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "memory_key": SEED_KEY,
            "value": SEED,
            "memory_type": "preference",
        },
    )


async def _capture(
    client: httpx.AsyncClient,
    me: dict[str, str],
    user: str,
    session_id: str,
    *,
    served_keys: list[str],
    run_id: str = "-",
    correction: str = CORRECTION,
) -> dict[str, Any]:
    """A coding plugin's capture of one window, counting user corrections."""
    return await _ok(
        client,
        "memory.set_from_messages",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "session_id": session_id,
            "run_id": run_id,
            "messages": _turns(session_id, correction),
            "extra_tags": ["source:claude-code"],
            "count_user_corrections": True,
            "served_keys": served_keys,
            "defer": False,
            "llm_cache": False,
        },
    )


async def _listed(client: httpx.AsyncClient, me: dict[str, str], *, events: int) -> dict[str, Any]:
    """The caller's corrections once `events` of them are listed."""

    async def read() -> dict[str, Any] | None:
        out = await _ok(
            client,
            "memory.user_corrections.list",
            {"org": me["org"], "namespace": me["namespace"]},
        )
        return out if len(out["events"]) == events else None

    return await eventually(read, description=f"{events} user corrections listed")


async def test_capture_records_event_and_reads_back(client, me) -> None:
    user, sid = "u-reads-back", f"sess-{uuid.uuid4().hex[:12]}"
    await _seed(client, me, user)
    reply = await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    assert not reply.get("pipeline_errors"), reply
    assert sum(len(str(m["content"])) for m in _turns(sid)) > 1200

    listed = await _listed(client, me, events=1)
    (event,) = listed["events"]
    assert (listed["counting"], listed["shown"]) == (True, "own")
    assert (listed["corrections"], listed["turns"]) == (1, 2)  # both user turns examined
    assert len(event["event_id"]) == 32
    assert event["offer_id"].startswith("uc_")
    assert event["author"]
    datetime.fromisoformat(event["observed_at"])
    assert {
        k: event[k] for k in event if k not in ("event_id", "offer_id", "author", "observed_at")
    } == {
        "session_id": sid,
        "subject": "the_fabric_script",
        "claim": "",
        "instruction": CORRECTION.removeprefix("no, "),
        # The namespace records no conversations, so the turn's text is not kept.
        "excerpt": "",
        "memory_key": SEED_KEY,
        "served": True,
        "stated_key": "",
        "msg_id": f"{sid}-t2",
        "dismissed": False,
    }

    # A replay of the window replaces its rows: still one correction.
    await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    again = await _listed(client, me, events=1)
    assert again["events"][0]["event_id"] == event["event_id"]


async def test_reextract_that_no_longer_reports_a_turn_counts_no_correction(client, me) -> None:
    """The latest examination of a turn stands: a re-extracted window whose corrections
    call no longer reports the turn leaves no correction of it listed or counted, and one
    that reports it again brings it back."""
    user, sid = "u-reextract", f"sess-{uuid.uuid4().hex[:12]}"
    await _capture(client, me, user, sid, served_keys=[])
    (event,) = (await _listed(client, me, events=1))["events"]

    # The same turns by msg_id; the fake model reports none of them now.
    await _capture(client, me, user, sid, served_keys=[], correction=RESTATED.removeprefix("no, "))
    gone = await _listed(client, me, events=0)
    assert (gone["corrections"], gone["turns"]) == (0, 2)
    scope = {"org": me["org"], "namespace": me["namespace"]}
    dismissed = await _ok(
        client, "memory.user_corrections.list", scope | {"include_dismissed": True}
    )
    assert dismissed["events"] == []

    await _capture(client, me, user, sid, served_keys=[])
    back = await _listed(client, me, events=1)
    assert back["events"][0]["event_id"] == event["event_id"]
    assert (back["corrections"], back["turns"]) == (1, 2)


async def test_prompt_recall_served_key_is_contradicted(client, me, ch_client) -> None:
    user, sid, run = "u-recall", f"sess-{uuid.uuid4().hex[:12]}", f"run-{uuid.uuid4().hex[:12]}"
    await _seed(client, me, user)
    packed = await _ok(
        client,
        "context.pack",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "session_id": sid,
            "run_id": run,
            "query": "deploy with the fabric script",
            "top_k": 5,
        },
    )
    assert SEED in packed["rendered"]

    async def receipt() -> bool:
        rows = ch_client.query(
            "SELECT count() FROM loom.read_receipts WHERE org = {org:String}"
            " AND namespace = {ns:String} AND run_id = {run:String} AND item_key = {key:String}",
            parameters={"org": me["org"], "ns": me["namespace"], "run": run, "key": SEED_KEY},
        ).result_rows
        return bool(rows[0][0])

    await eventually(receipt, description="the pack's read receipt names the seed")
    await _capture(client, me, user, sid, served_keys=[], run_id=run)
    (event,) = (await _listed(client, me, events=1))["events"]
    assert (event["memory_key"], event["served"]) == (SEED_KEY, True)


async def test_erasure_by_user_removes_events(client, me, mint_test_token) -> None:
    user, sid = f"u-erased-{uuid.uuid4().hex[:8]}", f"sess-{uuid.uuid4().hex[:12]}"
    await _seed(client, me, user)
    await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    assert (await _listed(client, me, events=1))["turns"] == 2

    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["org_admin", "admin"])
    erased = await client.post(
        "/v1/erasure.request",
        json={
            "org": me["org"],
            "scope_type": "user_id",
            "scope_value": user,
            "requester": "ops@loom.test",
        },
        headers={"Authorization": f"Bearer {admin}"},
    )
    assert erased.status_code == 200, erased.text[:400]
    assert erased.json()["status"] == "completed", erased.json()
    gone = await _listed(client, me, events=0)
    assert (gone["corrections"], gone["turns"]) == (0, 0)


async def test_session_erasure_removes_its_events_only(client, me, mint_test_token) -> None:
    user = f"u-session-{uuid.uuid4().hex[:8]}"
    erased_sid, kept_sid = (f"sess-{uuid.uuid4().hex[:12]}" for _ in range(2))
    await _seed(client, me, user)
    for sid in (erased_sid, kept_sid):
        await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    assert (await _listed(client, me, events=2))["turns"] == 4

    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["org_admin", "admin"])
    erased = await client.post(
        "/v1/erasure.request",
        json={
            "org": me["org"],
            "scope_type": "session",
            "scope_value": json.dumps({"namespace": me["namespace"], "session_id": erased_sid}),
            "requester": "ops@loom.test",
        },
        headers={"Authorization": f"Bearer {admin}"},
    )
    assert erased.status_code == 200, erased.text[:400]
    assert erased.json()["status"] == "completed", erased.json()
    assert erased.json()["residue_count"] == 0, erased.json()
    left = await _listed(client, me, events=1)
    assert [e["session_id"] for e in left["events"]] == [kept_sid]
    assert (left["corrections"], left["turns"]) == (1, 2)


def _person(control_plane_url: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )


def _people(mint_test_token: Any, label: str) -> tuple[dict[str, str], dict[str, str]]:
    """One fresh namespace and two people's writer tokens for it, dana's and eli's."""
    org = unique_org(label)
    tokens = {
        who: mint_test_token(
            org=org, namespaces=["*"], subject=f"{who}@loom.test", is_service_account=False
        )
        for who in ("dana", "eli")
    }
    return (
        {"org": org, "namespace": label, "token": tokens["dana"]},
        {"org": org, "namespace": label, "token": tokens["eli"]},
    )


def _hex(org: str, who: str) -> str:
    """The 16 hex of `who`'s person tag, which ends their `me` key."""
    tag = fact_scope.person_tag(org, actor_for(f"{who}@loom.test", is_service_account=False))
    return tag.removeprefix(fact_scope.PERSON_PREFIX)


async def _offers(
    client: httpx.AsyncClient, me: dict[str, str], *, n: int = 0
) -> list[dict[str, Any]]:
    """The caller's open offers; with `n`, once one offer counts `n` sessions."""

    async def read() -> list[dict[str, Any]]:
        out = await _ok(
            client,
            "memory.user_corrections.list",
            {"org": me["org"], "namespace": me["namespace"], "offers_only": True},
        )
        return list(out["offers"])

    async def counted() -> list[dict[str, Any]] | None:
        offers = await read()
        return offers if any(o["n"] == n for o in offers) else None

    if not n:
        return await read()
    return await eventually(counted, description=f"an offer of {n} sessions")


async def _twice(
    client: httpx.AsyncClient,
    me: dict[str, str],
    user: str,
    *,
    served_keys: list[str],
    correction: str = CORRECTION,
) -> dict[str, Any]:
    """The same correction captured in two sessions: the open offer it makes."""
    for _ in range(2):
        sid = f"sess-{uuid.uuid4().hex[:12]}"
        await _capture(client, me, user, sid, served_keys=served_keys, correction=correction)
    (offer,) = await _offers(client, me, n=2)
    return offer


async def _accept(
    client: httpx.AsyncClient, me: dict[str, str], user: str, offer_id: str, apply_to: str
) -> dict[str, Any]:
    return await _ok(
        client,
        "memory.user_corrections.accept",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "offer_id": offer_id,
            "apply_to": apply_to,
        },
    )


async def _get(
    client: httpx.AsyncClient, me: dict[str, str], user: str, key: str, session_id: str = "-"
) -> dict[str, Any]:
    return await _ok(
        client,
        "memory.get",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "session_id": session_id,
            "memory_key": key,
        },
    )


async def _startup_keys(client: httpx.AsyncClient, me: dict[str, str], user: str) -> set[str]:
    """The memory keys a session start's pack cites."""
    packed = await _ok(
        client,
        "context.pack",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "mode": "startup",
            "top_k": 20,
        },
    )
    prefix = f"memory:{me['namespace']}/"
    return {
        c.removeprefix(prefix)
        for block in packed["blocks"]
        for c in block["citations"]
        if c.startswith(prefix)
    }


async def test_offer_to_author_only(control_plane_url, mint_test_token) -> None:
    dana_id, eli_id = _people(mint_test_token, "uc-offer-author")
    user = "u-offer"
    async with (
        _person(control_plane_url, dana_id["token"]) as dana,
        _person(control_plane_url, eli_id["token"]) as eli,
    ):
        await _seed(dana, dana_id, user)
        await _capture(dana, dana_id, user, f"sess-{uuid.uuid4().hex[:12]}", served_keys=[SEED_KEY])
        await _listed(dana, dana_id, events=1)
        assert await _offers(dana, dana_id) == [], "one session makes no offer"

        await _capture(dana, dana_id, user, f"sess-{uuid.uuid4().hex[:12]}", served_keys=[SEED_KEY])
        (offer,) = await _offers(dana, dana_id, n=2)
        assert offer["offer_id"].startswith("uc_")
        assert offer["instruction"] == CORRECTION.removeprefix("no, ")
        assert len(offer["sessions"]) == offer["n"]
        assert await _offers(eli, eli_id) == [], "nobody else sees an author's offer"
        for op in ("memory.user_corrections.accept", "memory.user_corrections.decline"):
            answer = await _ok(
                eli,
                op,
                {"org": eli_id["org"], "namespace": eli_id["namespace"], "agent": AGENT}
                | {"offer_id": offer["offer_id"]},
            )
            assert answer["reason"] == "not_found", (op, answer)
        assert [o["offer_id"] for o in await _offers(dana, dana_id)] == [offer["offer_id"]]


async def test_cross_principal_dismiss_not_found(control_plane_url, mint_test_token) -> None:
    dana_id, eli_id = _people(mint_test_token, "uc-dismiss")
    user = "u-dismiss"
    async with (
        _person(control_plane_url, dana_id["token"]) as dana,
        _person(control_plane_url, eli_id["token"]) as eli,
    ):
        await _seed(dana, dana_id, user)
        await _capture(dana, dana_id, user, f"sess-{uuid.uuid4().hex[:12]}", served_keys=[SEED_KEY])
        (event,) = (await _listed(dana, dana_id, events=1))["events"]
        scope = {"org": eli_id["org"], "namespace": eli_id["namespace"]}
        for target in ({"event_id": event["event_id"]}, {"memory_key": SEED_KEY}):
            answer = await _ok(eli, "memory.user_corrections.dismiss", scope | target)
            assert answer == {"dismissed": 0, "reason": "not_found"}, (target, answer)
        (still,) = (await _listed(dana, dana_id, events=1))["events"]
        assert still["dismissed"] is False

        mine = await _ok(
            dana, "memory.user_corrections.dismiss", scope | {"event_id": event["event_id"]}
        )
        assert (mine["dismissed"], mine["reason"]) == (1, "")
        assert (await _listed(dana, dana_id, events=0))["corrections"] == 0


async def test_stated_row_under_session_id_is_pinned(client, me) -> None:
    user = "u-stated-team"
    await _ok(
        client,
        "memory.set",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "session_id": "sess-stated",
            "memory_key": STATED_KEY,
            "value": STATED,
            "memory_type": "procedural",
        },
    )
    offer = await _twice(client, me, user, served_keys=[STATED_KEY], correction=RESTATED)
    assert offer["stated_key"] == STATED_KEY

    # Accepted from a request of no session: the stated row is found namespace-wide and
    # pinned at its own identity, and no second row is written.
    accepted = await _accept(client, me, user, offer["offer_id"], "team")
    assert (accepted["memory_key"], accepted["status"], accepted["applied_to"]) == (
        STATED_KEY,
        "pinned",
        "team",
    ), accepted
    assert accepted["says"] == f"Pinned {STATED_KEY} for everyone in {me['namespace']}."
    row = await _get(client, me, user, STATED_KEY, "sess-stated")
    assert (row["pinned"], row["session_id"]) == (True, "sess-stated"), row
    team_key = "user_correction_" + offer["offer_id"].removeprefix("uc_")
    assert (await _get(client, me, user, team_key))["found"] is False
    assert await _offers(client, me) == []
    again = await _accept(client, me, user, offer["offer_id"], "team")
    assert (again["reason"], again["memory_key"]) == ("already_accepted", STATED_KEY)


async def test_stated_me_accept_not_pinned_for_teammate(control_plane_url, mint_test_token) -> None:
    dana_id, eli_id = _people(mint_test_token, "uc-stated-me")
    user = "u-shared"
    async with (
        _person(control_plane_url, dana_id["token"]) as dana,
        _person(control_plane_url, eli_id["token"]) as eli,
    ):
        await _ok(
            dana,
            "memory.set",
            {
                "org": dana_id["org"],
                "namespace": dana_id["namespace"],
                "agent": AGENT,
                "user_id": user,
                "memory_key": STATED_KEY,
                "value": STATED,
                "memory_type": "procedural",
            },
        )
        before = await _get(dana, dana_id, user, STATED_KEY)
        offer = await _twice(dana, dana_id, user, served_keys=[STATED_KEY], correction=RESTATED)
        assert offer["stated_key"] == STATED_KEY

        accepted = await _accept(dana, dana_id, user, offer["offer_id"], "me")
        mine = accepted["memory_key"]
        assert mine.endswith("_" + _hex(dana_id["org"], "dana")), accepted
        assert (accepted["status"], accepted["applied_to"]) == ("stored", "me")
        row = await _get(dana, dana_id, user, mine)
        assert (row["pinned"], row["value"], row["fact_scope"]) == (True, STATED, "person")
        stated = await _get(dana, dana_id, user, STATED_KEY)
        assert (stated["version"], stated["pinned"]) == (before["version"], before["pinned"])
        assert stated["pinned"] is False

        assert mine in await _startup_keys(dana, dana_id, user)
        assert mine not in await _startup_keys(eli, eli_id, user)


async def test_two_authors_accept_me_keep_two_rows(control_plane_url, mint_test_token) -> None:
    dana_id, eli_id = _people(mint_test_token, "uc-two-authors")
    user = "u-shared"
    async with (
        _person(control_plane_url, dana_id["token"]) as dana,
        _person(control_plane_url, eli_id["token"]) as eli,
    ):
        await _seed(dana, dana_id, user)
        keys = {}
        for who, client, ident in (("dana", dana, dana_id), ("eli", eli, eli_id)):
            offer = await _twice(client, ident, user, served_keys=[SEED_KEY])
            accepted = await _accept(client, ident, user, offer["offer_id"], "me")
            assert accepted["status"] == "stored", accepted
            keys[who] = accepted["memory_key"]
        group = "user_correction_" + offer["offer_id"].removeprefix("uc_")
        assert keys == {who: f"{group}_{_hex(dana_id['org'], who)}" for who in ("dana", "eli")}
        ids = {(await _get(dana, dana_id, user, key))["memory_id"] for key in keys.values()}
        assert len(ids) == 2, "two rows, one per author"
        assert (await _startup_keys(dana, dana_id, user)) & set(keys.values()) == {keys["dana"]}
        assert (await _startup_keys(eli, eli_id, user)) & set(keys.values()) == {keys["eli"]}


async def test_undecline_reopens_a_declined_offer(client, me) -> None:
    """A declined offer is closed; an undecline by its id reopens it at the same count,
    and the offer names when, which the plugin keys its item on."""
    user = "u-undecline"
    await _seed(client, me, user)
    offer = await _twice(client, me, user, served_keys=[SEED_KEY])
    assert offer["reopened_at"] is None
    scope = {"org": me["org"], "namespace": me["namespace"]}
    declined = await _ok(
        client, "memory.user_corrections.decline", scope | {"offer_id": offer["offer_id"]}
    )
    assert declined == {"declined": True, "reason": ""}
    assert await _offers(client, me) == []

    undone = await _ok(
        client, "memory.user_corrections.undecline", scope | {"subject": offer["offer_id"]}
    )
    assert undone == {"undeclined": 1}
    (again,) = await _offers(client, me)
    assert (again["offer_id"], again["n"]) == (offer["offer_id"], offer["n"])
    assert again["reopened_at"], again
