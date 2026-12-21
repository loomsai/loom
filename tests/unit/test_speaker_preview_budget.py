"""A speaker preview's chat lookups draw from the upstream budget of the first served
source that holds the token: `auth.test` and each email lookup once, on that source's
credential and never another's; a budget that refuses past the live wait leaves the
workspace unreachable, with no request sent, and the preview still answers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
import pytest

from server.clients import upstream_draw
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import speaker_documents as docs
from tests.unit.slack_fake import TOKEN, FakeSlack
from tests.unit.upstream_budget_fake import FakeBudgets

EMAILS = ["ana@example.com", "bo@example.com"]


@dataclass(frozen=True)
class _Source:
    namespace: str
    name: str
    source_id: str
    org: str = "acme"
    kind: str = "slack"
    connection_id: str = ""
    # What the draw reads of a source's declared rate: none.
    credential_mode: str = "shared"
    rate_budget: dict[str, Any] = field(default_factory=dict)


# Two served chat sources of two namespaces holding one token; "s-a" has the lower id.
SOURCES = (_Source("ops", "random", "s-b"), _Source("eng", "general", "s-a"))


def _srcs() -> docs.SpeakerSources:
    return docs.SpeakerSources("acme", SOURCES, {}, frozenset())  # type: ignore[arg-type]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeSlack:
    monkeypatch.setattr(docs, "credential_of", lambda src, warn=False: TOKEN)
    slack = FakeSlack().install(monkeypatch)
    for member in ("U0123ABC", "U0456DEF"):
        slack.queue(
            "users.lookupByEmail", httpx.Response(200, json={"ok": True, "user": {"id": member}})
        )
    return slack


@pytest.fixture
def drawn(monkeypatch: pytest.MonkeyPatch) -> list[BudgetKey]:
    keys: list[BudgetKey] = []
    acquire = upstream_budget.acquire

    async def counted(key, n, cls, *, principal, declared=None, within_s=None):
        keys.append(key)
        return await acquire(key, n, cls, principal=principal, declared=declared, within_s=within_s)

    monkeypatch.setattr(upstream_budget, "acquire", counted)
    return keys


async def test_erasure_lookup_draws_token_key_once(
    fake: FakeSlack, drawn: list[BudgetKey], upstream_budgets: FakeBudgets
) -> None:
    out = await docs.resolve_slack_org(_srcs(), EMAILS, deadline=math.inf)
    # Every draw names the lower id's credential; the lookups' documented rate makes the
    # second one wait, so it asks twice and is granted once.
    assert {k.credential_id for k in drawn} == {"source:s-a"}
    key = BudgetKey("acme", "source:s-a", "slack", "auth.test")
    assert upstream_budgets.grants(key) == 1
    assert upstream_budgets.grants(replace(key, method_class="users.lookupByEmail")) == 2
    assert fake.methods() == ["auth.test", *["users.lookupByEmail"] * len(EMAILS)]
    assert [(f.email, f.member_ids) for f in out.found_in(["eng", "ops"])] == [
        ("ana@example.com", ("U0123ABC",)),
        ("bo@example.com", ("U0456DEF",)),
    ]


async def test_a_refused_budget_leaves_the_workspace_unreachable_with_nothing_sent(
    fake: FakeSlack, upstream_budgets: FakeBudgets
) -> None:
    key = BudgetKey("acme", "source:s-a", "slack", "auth.test")
    pause = upstream_draw.LIVE_WAIT_S + 60
    upstream_budgets.rows[key] = replace(gcra.EMPTY, paused_until=upstream_budgets.now + pause)
    out = await docs.resolve_slack_org(_srcs(), EMAILS, deadline=math.inf)
    assert fake.requests == []
    for ns, name in (("eng", "general"), ("ops", "random")):
        assert out.of_namespace(ns) == ((), (docs.SlackMiss(name, "slack_unreachable"),))
