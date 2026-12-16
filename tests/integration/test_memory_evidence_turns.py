"""memory.evidence names the recorded turn each evidence row came from: the row's session is
the conversation's thread and its metadata `msg_id` the turn. A deleted conversation takes
its evidence rows with it, a session nobody recorded links nothing, and a capture that names no
turn links its session alone.

Runs against a real server and ClickHouse (LOOM_BASE_URL), on any LLM provider.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

ORG = unique_org("evidence-turns")
NS_REC = f"evturn-rec-{uuid.uuid4().hex[:6]}"
NS_OFF = f"evturn-off-{uuid.uuid4().hex[:6]}"
TURNS = [
    ("u-1", "user", "We deploy the billing service on Tuesdays and Thursdays only."),
    ("a-2", "assistant", "Noted: billing deploys go out on Tuesdays and Thursdays."),
]
LINK_FIELDS = ("thread_id", "msg_id", "recorded")


@pytest.fixture
def token(mint_test_token) -> str:
    # admin: conversation.set_logging
    return mint_test_token(org=ORG, namespaces=[NS_REC, NS_OFF], roles=["admin", "writer"])


def _post(base: str, token: str, ns: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = {"org": ORG, "namespace": ns, "agent": "a", **payload}
    with httpx.Client(base_url=base, timeout=120.0) as c:
        r = c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _record(base: str, token: str, session: str) -> None:
    """The session's turns recorded in NS_REC under their msg_ids."""
    _post(base, token, NS_REC, "conversation.set_logging", {"enabled": True})
    for mid, role, text in TURNS:
        stored = _post(
            base,
            token,
            NS_REC,
            "conversation.append",
            {"thread_id": session, "msg_id": mid, "role": role, "content": text},
        )
        assert stored.get("stored") is True, stored


def _capture(base: str, token: str, ns: str, session: str, *, ids: bool = True) -> str:
    """The session's turns through extraction, each with its msg_id unless `ids` is off; a
    key it wrote."""
    messages = [
        {"role": role, "content": text, **({"msg_id": mid} if ids else {})}
        for mid, role, text in TURNS
    ]
    out = _post(
        base, token, ns, "memory.set_from_messages", {"session_id": session, "messages": messages}
    )
    assert out["written"], out
    return str(out["written"][0]["memory_key"])


def _links(base: str, token: str, ns: str, session: str, key: str) -> dict[str, tuple[Any, ...]]:
    """Each evidence item's link fields, by the turn text it holds."""
    out = _post(base, token, ns, "memory.evidence", {"session_id": session, "memory_key": key})
    assert out["found"], out
    return {it["content"]: tuple(it[f] for f in LINK_FIELDS) for it in out["items"]}


def _linked(
    base: str, token: str, session: str, key: str, want: dict[str, tuple[Any, ...]]
) -> dict[str, tuple[Any, ...]]:
    """Each evidence item's link fields once every item reads as `want` says."""
    seen: dict[str, tuple[Any, ...]] = {}

    def linked() -> bool:
        seen.update(_links(base, token, NS_REC, session, key))
        return bool(seen) and all(want.get(text) == link for text, link in seen.items())

    wait_until(linked, max_wait=30, interval=0.5)
    assert set(seen) <= set(want), seen
    return seen


def test_evidence_opens_the_recorded_turn(control_plane_url: str, token: str) -> None:
    base, session = control_plane_url, f"sess-{uuid.uuid4().hex[:8]}"
    _record(base, token, session)
    key = _capture(base, token, NS_REC, session)
    _linked(base, token, session, key, {text: (session, mid, True) for mid, _, text in TURNS})

    # The delete runs the session's erasure, which removes the turns kept for extraction
    # too: the memory stays, and each of its items holds no excerpt and opens no turn.
    deleted = _post(
        base,
        token,
        NS_REC,
        "conversation.delete",
        {"thread_id": session, "confirm_thread_id": session},
    )
    assert deleted["status"] == "completed", deleted
    out = _post(base, token, NS_REC, "memory.evidence", {"session_id": session, "memory_key": key})
    assert out["found"] and out["items"], out
    gone = {(it["content"], *(it[f] for f in LINK_FIELDS)) for it in out["items"]}
    assert gone == {("", "", "", None)}, out


def test_a_capture_without_msg_id_opens_its_session(control_plane_url: str, token: str) -> None:
    """A capture whose messages name no turn (an older plugin or SDK caller, or a request
    an older server extracted) links each item to its recorded session alone."""
    base, session = control_plane_url, f"sess-{uuid.uuid4().hex[:8]}"
    _record(base, token, session)
    key = _capture(base, token, NS_REC, session, ids=False)
    _linked(base, token, session, key, {text: (session, "", True) for _, _, text in TURNS})


def test_unrecorded_session_links_nothing(control_plane_url: str, token: str) -> None:
    base, session = control_plane_url, f"sess-{uuid.uuid4().hex[:8]}"
    key = _capture(base, token, NS_OFF, session)
    links = _links(base, token, NS_OFF, session, key)
    assert links and all(link == ("", "", False) for link in links.values()), links
