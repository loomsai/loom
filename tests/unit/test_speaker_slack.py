"""The Slack member ids of a person's emails, as a speaker preview resolves them: one
`auth.test` a token, one lookup a workspace and email, and a line instead of a match when
a workspace cannot be asked."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from server.clients import slack
from server.knowledge.app import speaker_documents as docs


@dataclass(frozen=True)
class _Source:
    namespace: str
    name: str
    token: str


def _srcs(*sources: _Source) -> docs.SpeakerSources:
    return docs.SpeakerSources("acme", sources, {}, {}, frozenset())  # type: ignore[arg-type]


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
    out = await docs.resolve_slack_org(srcs, ["ana@acme.com", "ana@acme.com"])
    assert calls["auth"] == ["xoxb-1"]
    assert calls["lookup"] == ["ana@acme.com"]
    for ns in ("eng", "ops", "sales"):
        found, missed = out.of_namespace(ns)
        assert [(f.email, f.workspace, f.member_ids) for f in found] == [
            ("ana@acme.com", "acme", ("U0123ABC",))
        ]
        assert missed == ()
    assert out.all_resolved() == ["U0123ABC"]


async def test_two_tokens_of_one_workspace_look_up_once(calls: dict[str, Any]) -> None:
    calls["members"] = {"ana@acme.com": "U0123ABC"}
    srcs = _srcs(_Source("eng", "general", "xoxb-1"), _Source("ops", "random", "xoxb-2"))
    await docs.resolve_slack_org(srcs, ["ana@acme.com"])
    assert sorted(calls["auth"]) == ["xoxb-1", "xoxb-2"]
    assert calls["lookup"] == ["ana@acme.com"]


async def test_a_token_that_may_not_read_emails_is_a_scope_line(calls: dict[str, Any]) -> None:
    calls["scopes"] = {"xoxb-1": frozenset()}
    out = await docs.resolve_slack_org(_srcs(_Source("eng", "general", "xoxb-1")), ["ana@acme.com"])
    assert out.of_namespace("eng") == (
        (),
        (docs.SlackMiss("general", "slack_email_scope_missing"),),
    )
    assert calls["lookup"] == []


async def test_a_workspace_that_does_not_answer_is_unreachable(calls: dict[str, Any]) -> None:
    calls["fail"] = {"xoxb-1"}
    out = await docs.resolve_slack_org(_srcs(_Source("eng", "general", "xoxb-1")), ["ana@acme.com"])
    assert out.of_namespace("eng") == ((), (docs.SlackMiss("general", "slack_unreachable"),))


async def test_a_failed_lookup_is_unreachable_never_no_member(calls: dict[str, Any]) -> None:
    calls["lookup_fails"] = True
    out = await docs.resolve_slack_org(_srcs(_Source("eng", "general", "xoxb-1")), ["ana@acme.com"])
    assert out.of_namespace("eng") == ((), (docs.SlackMiss("general", "slack_unreachable"),))


async def test_without_an_email_slack_is_not_asked(calls: dict[str, Any]) -> None:
    out = await docs.resolve_slack_org(_srcs(_Source("eng", "general", "xoxb-1")), [])
    assert (out.by_namespace, calls["auth"]) == ({}, [])
