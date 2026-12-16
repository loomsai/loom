"""Session reach against a server that enforces auth: in a shared namespace with recording
off, each member reads only the sessions they wrote; with recording on, every session.

Two people write a turn each while recording is on, then an admin turns it off. The
second member's conversation search, thread list, thread read, ref read and
`memory.recall` then hold no turn of the first member's, nor does a memory's provenance
call the first member's conversation live or its evidence name one, and the same reads
find both once recording is on again (the positive control, so an empty answer cannot
pass by accident)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org


def _post(base: str, token: str | None, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=60)


class _Team:
    """A shared namespace, its admin and two members, each a person."""

    def __init__(self, base: str) -> None:
        from server.auth.jwt import mint_token

        if _post(base, None, "namespace.list_mine", {}).status_code != 401:
            pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
        self.base = base
        self.nonce = uuid.uuid4().hex[:10]
        self.org, self.ns = unique_org("reach"), f"team-{self.nonce}"

        def person(name: str, role: str) -> str:
            return mint_token(
                subject=f"{name}-{self.nonce}@example.com",
                org=self.org,
                namespaces=[self.ns],
                roles=[role],
                ttl_seconds=900,
                is_service_account=False,
            )

        self.admin, self.ana, self.ben = (
            person("admin", "admin"),
            person("ana", "writer"),
            person("ben", "writer"),
        )
        self.ok(self.admin, "conversation.set_logging", {"enabled": True})
        # thread -> a memory key its capture wrote
        self.captured: dict[str, str] = {}

    def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = _post(self.base, token, op, {"org": self.org, "namespace": self.ns, **body})
        assert r.status_code == 200, (op, r.status_code, r.text[:300])
        return dict(r.json())

    def say(self, token: str, thread: str, text: str) -> None:
        msg_id = f"{thread}-m0"
        turn = {"agent": "a", "thread_id": thread, "msg_id": msg_id, "role": "user"}
        self.ok(token, "conversation.append", {**turn, "content": text})
        messages = [{"role": "user", "content": text, "msg_id": msg_id}]
        out = self.ok(
            token,
            "memory.set_from_messages",
            {"agent": "a", "session_id": thread, "messages": messages},
        )
        if out["written"]:
            self.captured[thread] = str(out["written"][0]["memory_key"])

    def recording(self, on: bool) -> None:
        self.ok(self.admin, "conversation.set_logging", {"enabled": on})

    def threads_found(self, token: str, **ask: Any) -> set[str]:
        return set(self.found_by(token, **ask))

    def found_by(self, token: str, **ask: Any) -> dict[str, str]:
        """thread -> the hit's `by`, for a search of both turns' words."""
        query = f"rollout window {self.nonce}"
        body = {"agent": "*", "query": query, "top_k": 20, **ask}
        hits = self.ok(token, "conversation.search", body)
        return {h["thread_id"]: h["by"] for h in hits["hits"]}

    def listed(self, token: str) -> set[str]:
        out = self.ok(token, "conversation.threads", {"agent": "*"})
        return {t["thread_id"] for t in out["threads"]}

    def opened(self, token: str, thread: str) -> dict[str, Any]:
        return self.ok(token, "conversation.get", {"agent": "*", "thread_id": thread})

    def messages(self, token: str, thread: str) -> int:
        got = self.ok(
            token, "conversation.get", {"agent": "*", "thread_id": thread, "include_messages": True}
        )
        return len(got.get("messages") or [])

    def around(self, token: str, thread: str, **at: Any) -> dict[str, Any]:
        """conversation.get of the first turn's ref, addressed at `at`'s namespace or the
        team's."""
        body = {"agent": "*", "ref": f"session:{thread}#1", "window": 1}
        r = _post(
            self.base,
            token,
            "conversation.get",
            {"org": self.org, "namespace": self.ns, **body, **at},
        )
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    def source_open(self, token: str, key: str) -> bool:
        out = self.ok(token, "memory.provenance", {"agent": "a", "memory_key": key})
        assert out["found"], out
        return bool(out["thread_exists"])

    def evidence_links(self, token: str, thread: str) -> set[tuple[str, str, bool]]:
        """The (thread_id, msg_id, recorded) of each evidence item of the memory `thread`'s
        capture wrote."""
        body = {"agent": "a", "session_id": thread, "memory_key": self.captured[thread]}
        out = self.ok(token, "memory.evidence", body)
        assert out["found"] and out["items"], out
        return {(i["thread_id"], i["msg_id"], i["recorded"]) for i in out["items"]}

    def recalled(self, token: str) -> set[str]:
        out = self.ok(token, "memory.recall", {"agent": "*", "query": f"rollout {self.nonce}"})
        return {t["session_id"] for t in out["turns"]}


@pytest.fixture
def team(control_plane_url: str) -> _Team:
    t = _Team(control_plane_url)
    t.say(t.ana, f"ana-{t.nonce}", f"Ana's rollout window {t.nonce} is Tuesday")
    t.say(t.ben, f"ben-{t.nonce}", f"Ben's rollout window {t.nonce} is Friday")
    ana_thread, ben_thread = f"ana-{t.nonce}", f"ben-{t.nonce}"
    wait_until(
        lambda: t.threads_found(t.admin) >= {ana_thread, ben_thread},
        description="both turns searchable",
    )
    wait_until(
        lambda: t.recalled(t.admin) >= {ana_thread, ben_thread},
        description="both turns' evidence recallable",
    )
    return t


def test_a_member_reads_only_their_own_sessions_with_recording_off(team: _Team) -> None:
    ana, ben = f"ana-{team.nonce}", f"ben-{team.nonce}"
    team.recording(False)
    assert team.threads_found(team.ben) == {ben}
    assert team.threads_found(team.ana) == {ana}
    assert team.listed(team.ben) == {ben}
    assert team.listed(team.ana) == {ana}
    assert team.messages(team.ben, ana) == 0
    assert team.messages(team.ben, ben) == 1
    # A ref of another member's turn answers as a missing one.
    missing = team.around(team.ben, ana)
    assert missing["found"] is False and missing["turns"] == []
    assert team.around(team.ben, ben)["found"] is True
    assert team.recalled(team.ben) == {ben}
    assert team.recalled(team.ana) == {ana}
    # A thread row records no writer: its title is not served to a member who holds none
    # of the thread's turns.
    team.ok(team.ana, "conversation.create", {"agent": "a", "thread_id": ana, "title": "Tuesday"})
    assert team.opened(team.ben, ana)["found"] is False
    assert team.opened(team.ana, ana)["title"] == "Tuesday"


def test_recording_on_reads_every_session(team: _Team) -> None:
    ana, ben = f"ana-{team.nonce}", f"ben-{team.nonce}"
    team.recording(False)
    team.recording(True)
    assert team.threads_found(team.ben) == {ana, ben}
    # Ben's own session carries no `by`; Ana's names her, by words alone too.
    named = {ana: f"ana-{team.nonce}@example.com", ben: ""}
    assert team.found_by(team.ben) == named
    assert team.found_by(team.ben, search_mode="lexical") == named
    assert team.threads_found(team.ben, mine=True) == {ben}
    assert team.listed(team.ben) == {ana, ben}
    assert team.messages(team.ben, ana) == 1
    # A thread read names each turn's writer as the hit does.
    for thread in (ana, ben):
        body = {"agent": "*", "thread_id": thread, "include_messages": True}
        read = team.ok(team.ben, "conversation.get", body)
        assert [m["by"] for m in read["messages"]] == [named[thread]]
    window = team.around(team.ben, ana)
    assert window["found"] is True and window["turns"][0]["by"] == named[ana]
    assert team.recalled(team.ben) == {ana, ben}


def test_a_ref_is_read_in_the_callers_other_namespace_and_names_it(team: _Team) -> None:
    """A loom_search hit can come from a team namespace while the caller addresses their
    own: the ref is resolved across the caller's namespaces, and the answer names the one
    it read."""
    from server.auth.jwt import mint_token

    personal = f"personal-{team.nonce}"
    ana = mint_token(
        subject=f"ana-{team.nonce}@example.com",
        org=team.org,
        namespaces=[personal, team.ns],
        roles=["writer"],
        ttl_seconds=900,
        is_service_account=False,
    )
    window = team.around(ana, f"ana-{team.nonce}", namespace=personal)
    assert window["found"] is True and window["namespace"] == team.ns
    assert window["source"] == "conversation"
    assert [t["ref"] for t in window["turns"]] == [f"session:ana-{team.nonce}#1"]
    assert f"Ana's rollout window {team.nonce}" in window["turns"][0]["content"]


def test_provenance_calls_a_thread_live_only_in_reach(team: _Team) -> None:
    """Fails when `memory.provenance` calls a conversation live that `conversation.get`
    answers as missing for the caller: with recording off, Ben opens none of Ana's
    threads, while Ana still opens hers."""
    ana, source = f"ana-{team.nonce}", f"source_{team.nonce}"
    body = {"agent": "a", "memory_key": source, "value": "Tuesday"}
    team.ok(team.ana, "memory.set", {**body, "source_trace": f"conversation:{ana}"})
    assert team.source_open(team.ben, source) is True
    team.recording(False)
    assert team.source_open(team.ben, source) is False
    assert team.source_open(team.ana, source) is True


def test_evidence_names_a_turn_only_in_reach(team: _Team) -> None:
    """Fails when a memory's evidence item names a conversation, or a turn in it, that
    `conversation.get` answers as missing for the caller: with recording off, Ben opens
    none of Ana's threads, while Ana still opens hers."""
    ana = f"ana-{team.nonce}"
    assert ana in team.captured, "the capture of Ana's turn wrote no memory"
    linked = {(ana, f"{ana}-m0", True)}
    assert team.evidence_links(team.ben, ana) == linked
    team.recording(False)
    assert team.evidence_links(team.ben, ana) == {("", "", False)}
    assert team.evidence_links(team.ana, ana) == linked


def test_namespace_get_answers_own_and_the_change_time(team: _Team) -> None:
    got = team.ok(team.ben, "namespace.get", {})
    assert got["own"] is False and got["logging_never_set"] is False
    assert got["conversation_logging_set_at"] > 0
