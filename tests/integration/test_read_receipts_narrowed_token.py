"""Read receipts of a document read under a token narrowed to a user or a session.

`knowledge.search` and `knowledge.get` take no user and no session, so no call completes
the scope of an `own_session` token, or of an `own_user` token with no pin. The read is
served, and its receipt is filed under the token's subject with user and session `-`,
under the run the request carries: the user and session the request names were never
validated and are not recorded. A token pinned to a user is filed as that user. A user's
erasure leaves the receipt that names no user and deletes the one that names the user;
the erasure of the token's subject deletes it. A thousand such reads write a thousand
receipts.

These need a server that enforces auth (the isolation step of CI) and skip otherwise:
with auth off a token narrows nothing.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually, overrides_adopted  # noqa: E402
from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402
from tests.integration.test_mcp_session_run_scope import _require_auth  # noqa: E402
from tests.integration.test_read_receipts import (  # noqa: E402
    _landed,
    _read,
    _receipts,
    _receipts_deleted,
    _request_id,
    _run_id,
    _token_id,
)

pytestmark = pytest.mark.asyncio

SUBJECT = "support-bot"
TEXT = "The refund window is 30 days from the day an order is delivered."
QUERY = "refund window"
USER, SESSION = "u-17", "chat-4"

# The two narrowed tokens whose scope a document op cannot complete.
_UNRESOLVED = [
    pytest.param({"read_scope": "own_user"}, id="own_user with no pin"),
    pytest.param({"read_scope": "own_session"}, id="own_session"),
]


class _Desk:
    """One org with a support namespace that holds one document, and the tokens that
    read it. The namespace's name carries a suffix: a rate override names a namespace
    in every org."""

    def __init__(self, base: str, mint: Callable[..., str]) -> None:
        self.base, self.mint = base, mint
        self.org = unique_org("rr-narrowed")
        self.ns = f"support-{uuid.uuid4().hex[:6]}"
        self.uri = f"doc://policies/refunds-{uuid.uuid4().hex[:6]}"

    def bot_token(self, **claims: Any) -> str:
        """The support bot's token, narrowed by `claims`."""
        return self.mint(org=self.org, namespaces=[self.ns], subject=SUBJECT, **claims)

    def agent(self, token: str, name: str = "support") -> Any:
        from loom import Agent

        return Agent(org=self.org, namespace=self.ns, agent=name, base_url=self.base, api_key=token)

    def writer(self) -> Any:
        """A writer of the namespace whose token is not narrowed."""
        return self.agent(self.mint(org=self.org, namespaces=[self.ns], subject="writer"), "w")

    def admin(self) -> Any:
        """The org's admin, who runs erasures; no timeout, as an erasure reads for the
        time the server declares for it."""
        roles = ["org_admin", "admin", "writer"]
        token = self.mint(org=self.org, namespaces=["*"], roles=roles, subject="org-admin")
        return self.agent(token, "platform-admin")

    def body(self, op: str) -> dict[str, Any]:
        """What a read of the document through `op` sends."""
        if op == "knowledge.get":
            return {"source_uri": self.uri}
        return {"query": QUERY, "namespace_scope": "this", "top_k": 1}

    async def read(self, token: str, op: str, run: str = "", **named: Any) -> tuple[str, str]:
        """One read of the document under `token`: its request id and the token's id."""
        rid = _request_id("narrowed")
        async with self.agent(token) as bot:
            answer = await _read(bot, op, run, request_id=rid, **self.body(op), **named)
        served = [answer] if op == "knowledge.get" else answer["results"]
        assert [(hit["source_uri"], hit["revision"]) for hit in served] == [(self.uri, 1)]
        return rid, _token_id(token)

    async def paced(self, *, clear: bool = False) -> None:
        """Raise, or with `clear` restore, the search caps of this org and namespace with
        the operator's override: a thousand searches are then the test's own pace."""
        operator = self.mint(org="*", roles=["platform_admin"], subject="receipts-operator")
        cap = {"clear": True} if clear else {"capacity": 2000, "rate": 400}
        async with httpx.AsyncClient(base_url=self.base, timeout=30.0) as http:
            for scope in ({"namespace": self.ns}, {"org": self.org}):
                got = await http.post(
                    "/v1/admin/ratelimit.set",
                    json={**scope, "op_class": "knowledge.search", **cap},
                    headers={"Authorization": f"Bearer {operator}"},
                )
                assert got.status_code == 200, got.text[:300]
        await overrides_adopted()


@pytest_asyncio.fixture
async def desk(control_plane_url: str, mint_test_token: Callable[..., str]) -> AsyncIterator[_Desk]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as http:
        await _require_auth(http)
    made = _Desk(control_plane_url, mint_test_token)
    async with made.writer() as writer:
        await writer.knowledge.add(TEXT, source_uri=made.uri, tags=["policy"])

        async def searched() -> bool:
            out = await _read(writer, "knowledge.search", **made.body("knowledge.search"))
            return [hit["source_uri"] for hit in out["results"]] == [made.uri]

        await eventually(searched, description="the search returns the document")
    yield made


@pytest.mark.parametrize("op", ["knowledge.search", "knowledge.get"])
@pytest.mark.parametrize("claims", _UNRESOLVED)
async def test_a_document_search_under_an_own_user_token_is_filed_under_the_tokens_subject(
    desk: _Desk, ch_client: Any, op: str, claims: dict[str, str]
) -> None:
    run = _run_id("support")
    async with desk.writer() as writer:
        await writer.run.begin(goal="answer a refund question", run_id=run)
        rid, token_id = await desk.read(desk.bot_token(**claims), op, run)
        [row] = await _landed(ch_client, desk.ns, desk.org, request_id=rid)
        assert (row["kind"], row["item_key"], row["version"]) == ("document", desk.uri, 1)
        assert (row["operation"], row["actor"], row["token_id"]) == (op, SUBJECT, token_id)
        assert (row["user_id"], row["session_id"], row["run_id"]) == ("-", "-", run)
        # the run lists the read for a caller whose token is not narrowed
        answer = await writer.run.reliance(run)
    [item] = answer["items"]
    assert (item["kind"], item["key"], item["state"]) == ("document", desk.uri, "returned")
    [revision] = item["revisions"]
    assert (revision["versions"], revision["past_time"]) == (["1"], False)


@pytest.mark.parametrize("claims", _UNRESOLVED)
async def test_the_user_named_to_the_transport_is_not_recorded(
    desk: _Desk, ch_client: Any, claims: dict[str, str]
) -> None:
    """The op's input has no user or session field, so the ones the body names reach the
    transport's trace and nothing checks them against the token."""
    named = {"user_id": USER, "session_id": SESSION}
    rid, _ = await desk.read(desk.bot_token(**claims), "knowledge.get", **named)
    [row] = await _landed(ch_client, desk.ns, desk.org, request_id=rid)
    assert (row["actor"], row["user_id"], row["session_id"]) == (SUBJECT, "-", "-")


async def test_a_narrowed_token_whose_scope_resolves_is_filed_as_before(
    desk: _Desk, ch_client: Any
) -> None:
    pinned = desk.bot_token(read_scope="own_user", read_user_id=USER)
    rid, _ = await desk.read(pinned, "knowledge.search")
    [row] = await _landed(ch_client, desk.ns, desk.org, request_id=rid)
    assert (row["actor"], row["user_id"], row["session_id"]) == (SUBJECT, USER, "-")


async def _erased(admin: Any, user: str) -> dict[str, Any]:
    """A user erasure's result once it completes: a run that finds a receipt behind its
    step names the table as its only residue and is run again."""

    async def completed() -> dict[str, Any] | None:
        result = await admin.erasure.request_user_id(user, requester="ops@example.com")
        if result["status"] == "completed":
            return dict(result)
        assert set(result["residue"]) == {"loom.read_receipts"}, result
        return None

    return await eventually(
        completed, max_wait=60.0, interval=1.0, description=f"the erasure of {user} completes"
    )


@pytest.mark.slow
async def test_a_users_erasure_neither_deletes_nor_counts_such_a_receipt(
    desk: _Desk, ch_client: Any
) -> None:
    """The receipt filed under the subject names no user, though its request named
    `u-17`: the erasure of `u-17` leaves it and deletes the one that names the user."""
    unresolved = desk.bot_token(read_scope="own_user")
    under_subject, _ = await desk.read(unresolved, "knowledge.get", user_id=USER)
    pinned = desk.bot_token(read_scope="own_user", read_user_id=USER)
    as_user, _ = await desk.read(pinned, "knowledge.get")
    for rid in (under_subject, as_user):
        await _landed(ch_client, desk.ns, desk.org, request_id=rid)

    async with desk.admin() as admin:
        result = await _erased(admin, USER)

    assert result["residue_count"] == 0
    # the one receipt that names the user, whichever run of the erasure deleted it
    assert _receipts_deleted(result) <= 1
    assert _receipts(ch_client, desk.ns, desk.org, request_id=as_user) == []
    [kept] = _receipts(ch_client, desk.ns, desk.org, request_id=under_subject)
    assert (kept["actor"], kept["user_id"]) == (SUBJECT, "-")


@pytest.mark.slow
async def test_the_subjects_erasure_deletes_it(desk: _Desk, ch_client: Any) -> None:
    rid, _ = await desk.read(desk.bot_token(read_scope="own_session"), "knowledge.get")
    [row] = await _landed(ch_client, desk.ns, desk.org, request_id=rid)
    assert (row["actor"], row["user_id"]) == (SUBJECT, "-")

    async with desk.admin() as admin:
        result = await _erased(admin, SUBJECT)

    assert result["residue_count"] == 0
    assert _receipts(ch_client, desk.ns, desk.org, request_id=rid) == []


async def test_a_thousand_reads_under_a_narrowed_token_write_a_thousand_receipts(
    desk: _Desk, ch_client: Any
) -> None:
    """Twenty searches at a time, each answering one passage: every search answers and
    every answer leaves its receipt, none of them under a user."""
    reads, at_a_time = 1000, 20
    headers = {"Authorization": f"Bearer {desk.bot_token(read_scope='own_session')}"}
    body = {"org": desk.org, "namespace": desk.ns, **desk.body("knowledge.search")}
    slots = asyncio.Semaphore(at_a_time)

    await desk.paced()
    try:
        async with httpx.AsyncClient(base_url=desk.base, timeout=60.0) as http:

            async def search() -> list[str]:
                async with slots:
                    answered = await past_rate_limit(
                        lambda: http.post("/v1/knowledge.search", json=body, headers=headers)
                    )
                assert answered.status_code == 200, answered.text[:300]
                return [hit["source_uri"] for hit in answered.json()["results"]]

            served = await asyncio.gather(*(search() for _ in range(reads)))
    finally:
        await desk.paced(clear=True)
    assert served == [[desk.uri]] * reads

    async def by_user() -> dict[str, int]:
        counted = ch_client.query(
            "SELECT user_id, count() FROM loom.read_receipts"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND actor = {actor:String} AND operation = 'knowledge.search'"
            " GROUP BY user_id",
            parameters={"org": desk.org, "ns": desk.ns, "actor": SUBJECT},
        ).result_rows
        users = {str(user): int(rows) for user, rows in counted}
        return users if sum(users.values()) >= reads else {}

    landed = await eventually(by_user, max_wait=60.0, description="every search is receipted")
    assert landed == {"-": reads}
