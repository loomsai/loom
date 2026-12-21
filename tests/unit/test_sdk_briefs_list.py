"""`agent.briefs.list` sends every filter session.brief_list takes, each besides `mine_only`
only when set, so a call that sets none sends the body it always sent. Each body is checked
against the server's input model, so a key the server does not take fails here."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from loom.briefs import BriefsClient

from server.memory.api.models_session_brief import SessionBriefListInput


class _Recorder:
    """A transport answering session.brief_list with one brief, recording each body."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def post(self, path: str, payload: dict[str, Any], *a: Any, **k: Any) -> Any:
        assert path == "/v1/session.brief_list"
        self.bodies.append(dict(payload))
        return {"briefs": [{"brief_key": "work/ledger"}]}


def _client(transport: _Recorder) -> BriefsClient:
    agent: Any = SimpleNamespace(org="o", namespace="ns", agent="bot", transport=transport)
    return BriefsClient(agent)


def _assert_server_takes(bodies: list[dict[str, Any]]) -> None:
    for body in bodies:
        assert set(body) <= set(SessionBriefListInput.model_fields)
        SessionBriefListInput.model_validate(body)


async def test_each_filter_reaches_the_request_body() -> None:
    transport = _Recorder()
    briefs = await _client(transport).list(
        project="billing",
        mine_only=True,
        from_session="s-7",
        limit=3,
        key_prefixes=("work/", "plan/"),
        state="open",
        repo="github.com/acme/ledger",
        branch="ledger-move",
        saved_within_days=30,
    )
    assert briefs == [{"brief_key": "work/ledger"}]
    assert transport.bodies == [
        {
            "org": "o",
            "namespace": "ns",
            "agent": "bot",
            "project": "billing",
            "mine_only": True,
            "from_session": "s-7",
            "limit": 3,
            "key_prefixes": ["work/", "plan/"],
            "state": "open",
            "repo": "github.com/acme/ledger",
            "branch": "ledger-move",
            "saved_within_days": 30,
        }
    ]
    _assert_server_takes(transport.bodies)


async def test_a_call_that_sets_no_filter_sends_only_the_identity_mine_only_and_limit() -> None:
    transport = _Recorder()
    await _client(transport).list()
    await _client(transport).list(
        from_session="", key_prefixes=[], state="any", repo="", branch="", saved_within_days=0
    )
    identity = {"org": "o", "namespace": "ns", "agent": "bot", "mine_only": False, "limit": 10}
    assert transport.bodies == [identity, identity]
    _assert_server_takes(transport.bodies)
