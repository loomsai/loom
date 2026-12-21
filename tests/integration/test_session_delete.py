"""conversation.delete by a writer, over HTTP: who may delete a session, what the delete
removes and keeps, and the session erasure it leaves to read. Tokens tell the writers
apart only on a server that enforces auth; skips otherwise."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org


@pytest.fixture
def team(control_plane_url: str, mint_test_token: Any) -> dict[str, Any]:
    """A shared namespace that records everyone's sessions, two writers and an admin."""
    if httpx.post(f"{control_plane_url}/v1/conversation.search", json={}).status_code != 401:
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("sess-del")
    team = {
        "url": control_plane_url,
        "org": org,
        "ns": f"team-{uuid.uuid4().hex[:8]}",
        "tokens": {
            "ana": mint_test_token(org=org, roles=["writer"], subject="ana-bot"),
            "ben": mint_test_token(org=org, roles=["writer"], subject="ben-bot"),
            "admin": mint_test_token(org=org, roles=["admin"], subject="team-admin"),
        },
    }
    _ok(team, "admin", "conversation.set_logging", enabled=True)
    return team


def _post(team: dict[str, Any], who: str, op: str, **body: Any) -> httpx.Response:
    payload = {"org": team["org"], "namespace": team["ns"], **body}
    auth = {"Authorization": f"Bearer {team['tokens'][who]}"}
    with httpx.Client(base_url=team["url"], timeout=120.0) as c:
        return c.post(f"/v1/{op}", json=payload, headers=auth)


def _ok(team: dict[str, Any], who: str, op: str, **body: Any) -> dict[str, Any]:
    r = _post(team, who, op, **body)
    assert r.status_code == 200, (op, r.status_code, r.text[:400])
    return r.json()


def _say(team: dict[str, Any], who: str, session: str, text: str) -> None:
    turn = {"msg_id": uuid.uuid4().hex, "role": "user", "content": text}
    _ok(team, who, "conversation.append", agent=f"{who}-agent", thread_id=session, **turn)


def _delete(team: dict[str, Any], who: str, session: str) -> httpx.Response:
    return _post(
        team, who, "conversation.delete", agent="ui", thread_id=session, confirm_thread_id=session
    )


def _rows_left(ch_client: Any, team: dict[str, Any], session: str) -> dict[str, int]:
    left = {}
    for table in ("conversations", "conversation_embeddings", "conversation_threads"):
        left[table] = ch_client.query(
            f"SELECT count() FROM loom.{table} WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND thread_id = {sid:String}",
            parameters={"org": team["org"], "ns": team["ns"], "sid": session},
        ).result_rows[0][0]
    return left


def _store_bundle(ch_client: Any, org: str) -> str:
    """A stored export bundle of the org, as an instance export leaves one: its ledger row,
    the row naming the org and one part. Answers its id."""
    tid = f"bundle-{uuid.uuid4().hex[:12]}"
    now = datetime.now(UTC)
    expires = now + timedelta(days=1)
    ch_client.insert(
        "loom.instance_transfers",
        [[tid, 1, "export", "ready", "test", [org], 1, now, now, expires]],
        column_names=[
            "id",
            "version",
            "kind",
            "status",
            "requested_by",
            "orgs",
            "parts",
            "created_at",
            "updated_at",
            "expires_at",
        ],
    )
    ch_client.insert(
        "loom.instance_transfer_orgs",
        [[org, tid, expires]],
        column_names=["org", "transfer_id", "expires_at"],
    )
    ch_client.insert(
        "loom.instance_transfer_parts",
        [[tid, 0, "bytes", expires]],
        column_names=["transfer_id", "seq", "data", "expires_at"],
    )
    return tid


def _bundle_left(ch_client: Any, org: str, tid: str) -> tuple[str, int, int]:
    """The bundle's status, its parts left and the rows naming the org."""
    status = ch_client.query(
        "SELECT status FROM loom.instance_transfers FINAL WHERE id = {id:String}",
        parameters={"id": tid},
    ).result_rows[0][0]
    parts = ch_client.query(
        "SELECT count() FROM loom.instance_transfer_parts WHERE transfer_id = {id:String}",
        parameters={"id": tid},
    ).result_rows[0][0]
    named = ch_client.query(
        "SELECT count() FROM loom.instance_transfer_orgs WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows[0][0]
    return status, parts, named


def _deletable(team: dict[str, Any], who: str, words: str) -> set[tuple[str, bool]]:
    hits = _ok(team, who, "conversation.search", agent="*", query=words)["hits"]
    return {(h["thread_id"], h["deletable"]) for h in hits}


@pytest.mark.asyncio
async def test_a_writer_deletes_their_session_for_good_and_its_memories_stay(
    team: dict[str, Any], ch_client: Any
) -> None:
    nonce = uuid.uuid4().hex[:10]
    mine = f"s-{nonce}"
    _say(team, "ana", mine, f"walrus {nonce} rollout plan")
    _say(team, "ana", mine, f"walrus {nonce} rollback plan")
    key = f"user/fact/{nonce}"
    fact = {"agent": "ana-agent", "session_id": mine, "memory_key": key, "value": "keep me"}
    _ok(team, "ana", "memory.set", **fact)

    # The namespace records everyone, so Ben finds Ana's turns, but they are not his.
    assert _deletable(team, "ana", f"walrus {nonce}") == {(mine, True)}
    assert _deletable(team, "ben", f"walrus {nonce}") == {(mine, False)}
    window = _ok(team, "ana", "conversation.get", agent="*", thread_id=mine)
    assert window["deletable"] is True
    hit = _ok(team, "ana", "conversation.search", agent="*", query=f"walrus {nonce}")["hits"][0]
    around = {
        who: _ok(team, who, "conversation.get", agent="*", ref=hit["ref"]) for who in team["tokens"]
    }
    assert {who: out["deletable"] for who, out in around.items()} == {
        "ana": True,
        "ben": False,
        "admin": True,
    }
    refused = _delete(team, "ben", mine)
    assert refused.status_code == 404, refused.text[:400]
    assert _rows_left(ch_client, team, mine)["conversations"] == 2

    bundle = _store_bundle(ch_client, team["org"])
    out = _delete(team, "ana", mine)
    assert out.status_code == 200, out.text[:400]
    done = out.json()
    assert (done["thread_id"], done["status"]) == (mine, "completed")
    assert done["deleted_at"] and done["total"] >= 2
    assert _rows_left(ch_client, team, mine) == {
        "conversations": 0,
        "conversation_embeddings": 0,
        "conversation_threads": 0,
    }
    assert _ok(team, "ana", "conversation.get", agent="*", thread_id=mine)["found"] is False
    # The org's stored bundle held the session's turns too: the delete dropped it.
    assert _bundle_left(ch_client, team["org"], bundle) == ("deleted", 0, 0)
    # The memory learned from the session stays.
    kept = _ok(team, "ana", "memory.get", agent="ana-agent", session_id=mine, memory_key=key)
    assert "keep me" in str(kept)

    # The writer reads the erasure the delete ran, and a second delete finds nothing.
    status = _ok(team, "ana", "erasure.status", erasure_id=done["erasure_id"])
    assert status["status"] == "completed", status
    listed = _ok(team, "ana", "erasure.list")
    assert done["erasure_id"] in {row["erasure_id"] for row in listed["rows"]}
    again = _delete(team, "ana", mine)
    assert again.status_code == 404, again.text[:400]


@pytest.mark.asyncio
async def test_a_session_two_writers_wrote_needs_an_admin(
    team: dict[str, Any], ch_client: Any
) -> None:
    nonce = uuid.uuid4().hex[:10]
    shared = f"s-{nonce}"
    _say(team, "ana", shared, f"heron {nonce} from ana")
    _say(team, "ben", shared, f"heron {nonce} from ben")
    assert _deletable(team, "ana", f"heron {nonce}") == {(shared, False)}
    assert _deletable(team, "admin", f"heron {nonce}") == {(shared, True)}

    refused = _delete(team, "ana", shared)
    assert refused.status_code == 403, refused.text[:400]
    assert f"an admin of '{team['ns']}' can delete it" in refused.text
    assert "ben" not in refused.text  # it names no other writer
    assert _rows_left(ch_client, team, shared)["conversations"] == 2

    out = _delete(team, "admin", shared)
    assert out.status_code == 200 and out.json()["status"] == "completed", out.text[:400]
    assert _rows_left(ch_client, team, shared)["conversations"] == 0
