"""The Slack member ids of a person's emails, as a speaker preview resolves them: one
`auth.test` a token, one lookup a workspace and email, every call by the preview's
deadline, and a line instead of a match when a workspace cannot be asked; the workspaces
that answered, kept for the names pass, and the sources no workspace answered for; and
each member's name as the workspace answers it."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.clients import slack
from server.knowledge.app import person_directory
from server.knowledge.app import speaker_documents as docs


@dataclass(frozen=True)
class _Source:
    namespace: str
    name: str
    token: str
    org: str = "acme"
    kind: str = "slack"
    connection_id: str = ""
    credential_mode: str = "shared"
    rate_budget: dict[str, Any] = field(default_factory=dict)

    @property
    def source_id(self) -> str:
        return f"{self.namespace}/{self.name}"


def _srcs(*sources: _Source) -> docs.SpeakerSources:
    return docs.SpeakerSources("acme", sources, {}, frozenset())  # type: ignore[arg-type]


async def _resolve(
    emails: list[str], *, names_wanted: bool = False, deadline: float = math.inf
) -> docs.SlackResolution:
    """The resolution of one workspace's source, `eng/general`."""
    srcs = _srcs(_Source("eng", "general", "xoxb-1"))
    return await docs.resolve_slack_org(srcs, emails, names_wanted=names_wanted, deadline=deadline)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"auth": [], "lookup": [], "scopes": {}, "fail": set(), "members": {}}

    async def auth_test(token: str) -> slack.SlackAuth:
        seen["auth"].append(token)
        if token in seen["fail"]:
            raise RuntimeError("no answer")
        scopes = seen["scopes"].get(token, frozenset({"users:read.email"}))
        return slack.SlackAuth(team_id="T1", url="https://acme.slack.com/", scopes=scopes)

    async def lookup_by_email(token: str, email: str) -> str | None:
        seen["lookup"].append(email)
        await asyncio.sleep(seen.get("slow", 0))
        if seen.get("lookup_fails"):
            raise RuntimeError("rate limited")
        return seen["members"].get(email)

    monkeypatch.setattr(docs, "credential_of", lambda src, warn=False: src.token)
    monkeypatch.setattr(slack, "parse_credential", lambda credential: credential)
    monkeypatch.setattr(slack, "auth_test", auth_test)
    monkeypatch.setattr(slack, "lookup_by_email", lookup_by_email)
    return seen


async def test_namespaces_sharing_a_workspace_ask_once_an_email(calls: dict[str, Any]) -> None:
    calls["members"] = {"ana@acme.com": "U0123ABC"}
    srcs = _srcs(*(_Source(ns, "general", "xoxb-1") for ns in ("eng", "ops", "sales")))
    out = await docs.resolve_slack_org(srcs, ["ana@acme.com", "ana@acme.com"], deadline=math.inf)
    assert calls["auth"] == ["xoxb-1"]
    assert calls["lookup"] == ["ana@acme.com"]
    for ns in ("eng", "ops", "sales"):
        found, missed = out.of_namespace(ns)
        assert [(f.email, f.workspace, f.member_ids) for f in found] == [
            ("ana@acme.com", "acme", ("U0123ABC",))
        ]
        assert missed == ()
    assert out.found_in(["eng", "ops", "sales"]) == [
        docs.SlackFound("ana@acme.com", "acme", ("U0123ABC",))
    ]


async def test_two_tokens_of_one_workspace_look_up_once(calls: dict[str, Any]) -> None:
    calls["members"] = {"ana@acme.com": "U0123ABC"}
    srcs = _srcs(_Source("eng", "general", "xoxb-1"), _Source("ops", "random", "xoxb-2"))
    await docs.resolve_slack_org(srcs, ["ana@acme.com"], deadline=math.inf)
    assert sorted(calls["auth"]) == ["xoxb-1", "xoxb-2"]
    assert calls["lookup"] == ["ana@acme.com"]


async def test_a_token_that_may_not_read_emails_is_a_scope_line(calls: dict[str, Any]) -> None:
    calls["scopes"] = {"xoxb-1": frozenset()}
    out = await _resolve(["ana@acme.com"])
    assert out.of_namespace("eng") == (
        (),
        (docs.SlackMiss("general", "slack_email_scope_missing"),),
    )
    assert calls["lookup"] == []


async def test_a_workspace_that_does_not_answer_is_unreachable(calls: dict[str, Any]) -> None:
    calls["fail"] = {"xoxb-1"}
    out = await _resolve(["ana@acme.com"])
    assert out.of_namespace("eng") == ((), (docs.SlackMiss("general", "slack_unreachable"),))
    assert (out.spaces, out.unanswered) == ((), (("eng", "general"),))


async def test_a_source_with_no_usable_token_is_unanswered(
    calls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source whose credential no longer opens drops out of the answer: a
    member id in its namespace would read as having no name in the chat source."""
    monkeypatch.setattr(docs, "credential_of", lambda src, warn=False: "")
    out = await _resolve([], names_wanted=True)
    assert (calls["auth"], out.spaces, out.unanswered) == ([], (), (("eng", "general"),))


async def test_a_failed_lookup_is_unreachable_never_no_member(calls: dict[str, Any]) -> None:
    calls["lookup_fails"] = True
    out = await _resolve(["ana@acme.com"])
    assert out.of_namespace("eng") == ((), (docs.SlackMiss("general", "slack_unreachable"),))


async def test_a_lookup_not_answered_by_the_deadline_is_unreachable(
    calls: dict[str, Any],
) -> None:
    """Fails when a slow lookup runs past the preview's deadline: the lookups would take
    the namespace blocks' time and the client's."""
    calls["members"], calls["slow"] = {"ana@acme.com": "U0123ABC"}, 30.0
    started = time.monotonic()
    out = await _resolve(["ana@acme.com"], deadline=started + 0.05)
    assert time.monotonic() - started < 5
    assert out.of_namespace("eng") == ((), (docs.SlackMiss("general", "slack_unreachable"),))


async def test_without_an_email_slack_is_not_asked(calls: dict[str, Any]) -> None:
    out = await _resolve([])
    assert (out.by_namespace, calls["auth"]) == ({}, [])


async def test_the_workspaces_that_answered_are_kept_with_their_sources_and_finds(
    calls: dict[str, Any],
) -> None:
    """Fails when a later names pass would ask `auth.test` again, or could not tell which
    namespaces a workspace reads."""
    calls["members"] = {"ana@acme.com": "U0123ABC"}
    srcs = _srcs(_Source("eng", "general", "xoxb-1"), _Source("ops", "random", "xoxb-2"))
    out = await docs.resolve_slack_org(srcs, ["ana@acme.com"], deadline=math.inf)
    [space] = out.spaces
    assert space.sources == (("eng", "general"), ("ops", "random"))
    assert space.drawer.source_id == "eng/general"  # the lower id: whose budget it draws on


async def test_with_member_ids_given_and_no_email_only_the_workspace_is_asked(
    calls: dict[str, Any],
) -> None:
    out = await _resolve([], names_wanted=True)
    assert (calls["auth"], calls["lookup"], out.by_namespace) == (["xoxb-1"], [], {})
    assert [s.sources for s in out.spaces] == [(("eng", "general"),)]


# ============================================================
# The chat workspace's member names
# ============================================================


@pytest.fixture
def users(monkeypatch: pytest.MonkeyPatch, calls: dict[str, Any]) -> dict[str, Any]:
    seen: dict[str, Any] = {"info": [], "names": {}, "fail": False}

    async def user_info(token: str, user: str) -> slack.SlackUser:
        seen["info"].append((token, user))
        await asyncio.sleep(seen.get("slow", 0))
        if seen["fail"]:
            raise RuntimeError("rate limited")
        if user not in seen["names"]:
            raise slack.NotFound("users.info: user_not_found", status=404)
        return slack.SlackUser(user, seen["names"][user], "", False, False)

    monkeypatch.setattr(slack, "user_info", user_info)
    return seen


def _space() -> docs.SlackSpace:
    src = _Source("eng", "general", "xoxb-1")
    return docs.SlackSpace("xoxb-1", src, (("eng", "general"),))  # type: ignore[arg-type]


async def test_the_names_pass_names_each_member_the_workspace_holds(
    users: dict[str, Any],
) -> None:
    users["names"] = {"U07": "ana.r", "B01": "Deploy Bot"}
    out = await person_directory.member_names(
        _space(), ["U07", "B01", "U99"], deadline=float("inf")
    )
    assert out == person_directory.MemberNames({"U07": "ana.r", "B01": "Deploy Bot"})
    # The workspace's own token, the one auth.test answered: no second auth.test.
    assert users["info"] == [("xoxb-1", "U07"), ("xoxb-1", "B01"), ("xoxb-1", "U99")]


async def test_a_names_pass_that_fails_or_runs_out_of_time_reads_unread(
    users: dict[str, Any],
) -> None:
    users["fail"] = True
    out = await person_directory.member_names(_space(), ["U07"], deadline=float("inf"))
    assert not out.readable and out.names == {}
    # Past the deadline no call starts.
    users["fail"], users["info"] = False, []
    out = await person_directory.member_names(_space(), ["U07"], deadline=0.0)
    assert not out.readable and users["info"] == []


async def test_a_names_call_not_answered_by_the_deadline_ends_the_pass_unread(
    users: dict[str, Any],
) -> None:
    """Fails when a `users.info` call already running goes on past the deadline."""
    users["names"], users["slow"] = {"U07": "ana.r"}, 30.0
    started = time.monotonic()
    out = await person_directory.member_names(_space(), ["U07"], deadline=started + 0.05)
    assert time.monotonic() - started < 5
    assert not out.readable and out.names == {}
