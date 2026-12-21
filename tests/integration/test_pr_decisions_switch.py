"""A repository's PR decision switch over HTTP on a server that requires a token, against a
real ClickHouse: its maintainer turns decision offers off and on with
`code.repo.set_pr_decisions`, the repositories listing shows them the switch and the count
of undecided decisions read back from merged PRs, a reader gets neither, offers off makes
`decision.pr_block` answer no block, and the namespace's erasure takes the switch's row.

The repository is a row of `loom.code_repos` read into the registry; its reader holds a
viewer grant and its maintainer an admin grant on the trunk, as a join and an admin's
grant write them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

PR_TAG = "source-kind:pr_description"
EXTRACTOR = "loom-decisions"


@dataclass
class Trunk:
    client: httpx.AsyncClient
    org: str
    namespace: str
    repo: str  # owner/name
    reader: str  # a viewer token of a member of the repository
    maintainer: str  # an admin token on the trunk

    async def call(self, token: str, op: str, **body: Any) -> httpx.Response:
        return await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": self.namespace, **body},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ok(self, token: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.call(token, op, **body)
        assert r.status_code == 200, (op, r.status_code, r.text[:400])
        answer: dict[str, Any] = r.json()
        return answer

    async def row(self, token: str) -> dict[str, Any]:
        """The trunk's `code.repos` row as `token`'s caller is served it, read past the
        status each process caches and publishes (the fixture sets their age limit near 0),
        which for that age shows a switch set before it (the card keeps a save's answer
        over it)."""
        from server.code.app import index_status

        index_status.reset_repo_status_cache()
        listed = await self.ok(token, "code.repos", repo=self.repo)
        (row,) = [r for r in listed["repos"] if r["namespace"] == self.namespace]
        return row

    async def decide(self, token: str, scenario: str, *, agent: str = EXTRACTOR, **kw: Any) -> str:
        answer = await self.ok(
            token,
            "decision.record",
            agent=agent,
            category="design",
            scenario=scenario,
            reasoning="A merged PR said so.",
            outcome=f"{scenario}: settled",
            **kw,
        )
        key: str = answer["memory_key"]
        return key


async def _grant(org: str, namespace: str, subject: str, role: str) -> None:
    from server.core.datetimes import naive_utc_now
    from server.identity.store import grants

    await grants.insert_row(
        {
            "org": org,
            "namespace": namespace,
            "subject": subject,
            "role": role,
            "granted_at": naive_utc_now().replace(microsecond=0),
            "granted_by": "pr-decisions-suite",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
    )


@pytest.fixture
async def trunk(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Trunk]:
    """A fresh org's repository registered at its trunk, served in this process with sign-in
    required: the real operations, gates and grant cache."""
    from fastapi import FastAPI

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.auth.jwt import mint_token
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import set_registry_repos
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.settings import settings
    from server.transport import http as http_transport

    client = get_client()
    await client.connect()
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_status_ttl_s", 0.001)
    org = unique_org("pr-switch")
    tag = uuid.uuid4().hex[:6]
    namespace, repo = f"code-shop-{tag}", f"acme/shop-{tag}"
    await repo_registry.insert_entry(
        org=org,
        namespace=namespace,
        repo=repo,
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="pr-decisions-suite",
    )
    assert await repo_registry.read_registry()
    await _grant(org, namespace, "maya", "viewer")
    await _grant(org, namespace, "dana", "admin")
    await revocation.refresh()  # what every process loads before it verifies a token

    def token(subject: str, role: str) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=[namespace],
            roles=[role],
            ttl_seconds=600,
            is_service_account=False,
        )

    app = FastAPI()
    app.include_router(http_transport.build_router())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield Trunk(http, org, namespace, repo, token("maya", "viewer"), token("dana", "admin"))
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)
        set_registry_repos([], frozenset())
        await client.disconnect()


async def _versions(org: str, namespace: str) -> list[int]:
    rows = await get_client().query_all(
        "SELECT version FROM loom.code_index_state WHERE org = {org:String} "
        "AND namespace = {ns:String} AND state_key = 'pr_decisions' ORDER BY version",
        {"org": org, "ns": namespace},
    )
    return [int(r["version"]) for r in rows]


async def test_set_and_list_round_trip(trunk: Trunk) -> None:
    """Fails when the maintainer's switch or the time it was set is not what the listing
    then shows, or the same switch sent again writes another version of the row or answers
    another time."""
    row = await trunk.row(trunk.maintainer)
    assert row["pr_decisions"]["offers"] is True  # no row: on
    assert row["pr_decisions"]["namespace"] == trunk.namespace

    out = await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", offers=False)
    assert (out["offers"], out["previous_offers"], out["namespace"]) == (
        False,
        True,
        trunk.namespace,
    )
    assert out["effects"]["offers"] == row["pr_decisions"]["effects"]["offers"]
    assert row["pr_decisions"]["set_at"] == "" < out["set_at"]
    listed = (await trunk.row(trunk.maintainer))["pr_decisions"]
    assert (listed["offers"], listed["set_at"]) == (False, out["set_at"])
    written = await _versions(trunk.org, trunk.namespace)
    assert len(written) == 1

    again = await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", offers=False)
    assert (again["offers"], again["previous_offers"], again["set_at"]) == (
        False,
        False,
        out["set_at"],
    )
    assert await _versions(trunk.org, trunk.namespace) == written

    on = await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", offers=True)
    assert (on["offers"], on["previous_offers"]) == (True, False)
    assert (await trunk.row(trunk.maintainer))["pr_decisions"]["offers"] is True


async def test_read_back_round_trip(trunk: Trunk, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the maintainer's read-back switch is not what the listing then shows,
    turning it on leaves offers other than stored, the same call again moves the time
    read-back counts from, or the answer leaves out why it cannot take effect yet."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    row = (await trunk.row(trunk.maintainer))["pr_decisions"]
    assert (row["read_back"], row["read_back_since"]) == (False, "")
    assert f"undecided decisions on {trunk.repo}" in row["effects"]["read_back"]

    out = await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", read_back=True)
    assert (out["read_back"], out["previous_read_back"], out["offers"]) == (True, False, True)
    assert out["read_back_since"] > ""
    assert "pr_history_off" in out["inactive_because"]
    assert len(out["inactive_lines"]) == len(out["inactive_because"])
    listed = (await trunk.row(trunk.maintainer))["pr_decisions"]
    assert (listed["read_back"], listed["read_back_since"]) == (True, out["read_back_since"])
    assert listed["inactive_because"] == out["inactive_because"]
    written = await _versions(trunk.org, trunk.namespace)

    again = await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", read_back=True)
    assert (again["previous_read_back"], again["read_back_since"]) == (
        True,
        out["read_back_since"],
    )
    assert await _versions(trunk.org, trunk.namespace) == written

    off = await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", read_back=False)
    assert (off["read_back"], off["inactive_because"], off["inactive_lines"]) == (False, [], [])
    assert (await trunk.row(trunk.maintainer))["pr_decisions"]["read_back"] is False


async def test_reader_is_refused_and_sees_no_group(trunk: Trunk) -> None:
    """Fails when a reader of the trunk sets its switch or is shown it."""
    r = await trunk.call(trunk.reader, "code.repo.set_pr_decisions", offers=False)
    assert r.status_code == 403, r.text[:400]
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert await _versions(trunk.org, trunk.namespace) == []
    assert (await trunk.row(trunk.reader)).get("pr_decisions") is None


async def test_review_count_equals_undecided_pr_rows(trunk: Trunk) -> None:
    """Fails when the card's count differs from what its Review link lists: the trunk's
    undecided decisions read back from merged PRs, not a pinned or deleted one nor one
    from another source."""
    proposed = {"stage": "proposed", "tags": [PR_TAG]}
    kept = await trunk.decide(trunk.maintainer, "how uploads retry", **proposed)
    pinned = await trunk.decide(trunk.maintainer, "where retries are logged", **proposed)
    gone = await trunk.decide(trunk.maintainer, "which store holds uploads", **proposed)
    await trunk.decide(trunk.maintainer, "how long a lease lasts", stage="proposed")
    row = await trunk.ok(trunk.maintainer, "memory.get", agent=EXTRACTOR, memory_key=pinned)
    await trunk.ok(
        trunk.maintainer,
        "memory.pin",
        agent=EXTRACTOR,
        memory_key=pinned,
        value=row["value"],
        memory_type="decision",
        tags=row["tags"],
    )
    await trunk.ok(trunk.maintainer, "memory.delete", agent=EXTRACTOR, memory_key=gone)

    assert (await trunk.row(trunk.maintainer))["pr_decisions"]["undecided"] == 1
    # the request the Review link's page sends
    listed = await trunk.ok(
        trunk.maintainer, "memory.list", agent="*", limit=50, tags=[PR_TAG], undecided_only=True
    )
    assert [e["memory_key"] for e in listed["entries"]] == [kept], listed


async def test_review_count_leaves_out_rows_of_other_writers(trunk: Trunk) -> None:
    """Fails when a decision another agent wrote with the read-back's tag is counted as
    one read back from a merged PR."""
    proposed = {"stage": "proposed", "tags": [PR_TAG]}
    await trunk.decide(trunk.maintainer, "how uploads retry", agent="claude", **proposed)
    assert (await trunk.row(trunk.maintainer))["pr_decisions"]["undecided"] == 0
    await trunk.decide(trunk.maintainer, "where retries are logged", **proposed)
    assert (await trunk.row(trunk.maintainer))["pr_decisions"]["undecided"] == 1


async def test_offers_off_block_is_empty(trunk: Trunk) -> None:
    """Fails when a repository whose maintainers turned offers off is offered a block."""
    args = {"repo": trunk.repo, "pr_number": 7, "pr_files": ["src/a.py"]}
    before = await trunk.ok(trunk.maintainer, "decision.pr_block", **args)
    assert before["inactive_because"] == []
    await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", offers=False)
    for token in (trunk.maintainer, trunk.reader):
        answer = await trunk.ok(token, "decision.pr_block", **args)
        assert answer["inactive_because"] == ["offers_off"], answer
        assert answer["block"] == "" and answer["decisions"] == []


async def test_namespace_erasure_removes_the_switch(trunk: Trunk) -> None:
    """Fails when the trunk namespace's erasure leaves the switch's row behind."""
    from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
    from server.erasure.store import steps_memory

    await trunk.ok(trunk.maintainer, "code.repo.set_pr_decisions", offers=False)
    assert await _versions(trunk.org, trunk.namespace)
    await steps_memory.purge_code_index_by_namespace(
        trunk.org,
        trunk.namespace,
        code_tables=code_tables_keyed_by_namespace,
        refresh_views=refresh_code_views,
    )
    assert await _versions(trunk.org, trunk.namespace) == []
