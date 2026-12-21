"""The reply budget against a running server: a read over HTTP is bounded only by the
call's `reply_chars`, an MCP reply by the lowest of the call's, the connection's
`?reply_chars=` and `mcp_reply_max_chars`; a cut keeps the served prefix and names the call
that reads on, a reply that cannot fit is refused with the least budget that serves one
item, a person preview is served whole or refused, and an expired page answers
`page_expired`.

A case that lowers `mcp_reply_max_chars` changes it through the admin route and removes the
override when it ends, once every process of the server has adopted each change.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.code.domain.units import reply_chars
from server.operations.registry import ALL_OPERATIONS
from tests.integration._eventually import overrides_adopted, wait_until
from tests.integration._resources import minted_identity, unique_org

pytestmark = [pytest.mark.asyncio]

_WORDS = "harbor lantern quartz meadow copper violet summit ember canyon willow "


def _compact(body: Any) -> int:
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False))


async def _seed_memories(http: httpx.AsyncClient, me: dict[str, str], n: int) -> None:
    for i in range(n):
        response = await http.post(
            "/v1/memory.set",
            json={
                "org": me["org"],
                "namespace": me["namespace"],
                "agent": "a",
                "memory_key": f"note-{i:02d}",
                "memory_type": "preference",
                "value": f"budget ledger entry {i}: " + _WORDS * 12,
            },
        )
        assert response.status_code == 200, response.text


def _search(me: dict[str, str], **extra: Any) -> dict[str, Any]:
    return {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "a",
        "query": "budget ledger entry harbor lantern",
        "search_mode": "lexical",
        "top_k": 20,
        **extra,
    }


async def _mcp(
    http: httpx.AsyncClient, tool: str, arguments: dict[str, Any], query: str = ""
) -> dict[str, Any]:
    response = await http.post(
        f"/mcp{query}",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@contextlib.asynccontextmanager
async def _ceiling(base: str, chars: int) -> AsyncIterator[None]:
    """`mcp_reply_max_chars` at `chars` through the admin route, once every process of the
    server has adopted it; the override is removed when the block ends."""
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=30) as admin:
        name = "mcp_reply_max_chars"
        made = await admin.post("/v1/admin/settings.set", json={"name": name, "value": chars})
        assert made.status_code == 200, made.text[:300]
        try:
            await overrides_adopted()
            yield
        finally:
            cleared = await admin.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert cleared.status_code == 200, cleared.text[:300]
            await overrides_adopted()


def _within(result: dict[str, Any], chars: int) -> None:
    """An MCP tool result as sent fits `chars`: each text block, and the structured content
    as a client counts it."""
    for block in result.get("content") or []:
        assert len(block.get("text") or "") <= chars, block.get("text", "")[:200]
    if "structuredContent" in result:
        assert reply_chars(result["structuredContent"]) <= chars


def _keys(text: str) -> set[str]:
    return set(re.findall(r"note-\d\d", text))


async def test_an_http_read_is_cut_to_the_calls_budget_and_a_refusal_names_the_least(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "reply-budget-http")
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        await _seed_memories(http, me, 12)
        full = await http.post("/v1/memory.search", json=_search(me))
        assert full.status_code == 200, full.text
        hits = full.json()["results"]
        assert len(hits) >= 6 and "cut" not in full.json()

        budget = _compact(full.json()) // 2
        cut = await http.post("/v1/memory.search", json=_search(me, reply_chars=budget))
        assert cut.status_code == 200, cut.text
        body = cut.json()
        assert _compact(body) <= budget
        assert body["truncated"] is True and body["cut"]["reason"] == "reply_budget"
        served = [h["memory_key"] for h in body["results"]]
        assert served == [h["memory_key"] for h in hits][: len(served)]
        assert body["cut"]["dropped"] == len(hits) - len(served) > 0

        refused = await http.post("/v1/memory.search", json=_search(me, reply_chars=50))
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "VALIDATION_FAILED"
        assert detail["reason"] == "reply_budget_too_small" and detail["bound_by"] == "call"
        assert detail["narrow"] == ["top_k", "bodies"]
        least = detail["min_reply_chars"]
        retried = await http.post("/v1/memory.search", json=_search(me, reply_chars=least))
        assert retried.status_code == 200, retried.text
        assert _compact(retried.json()) <= least


async def test_a_cut_http_search_carries_no_reader_block_of_a_hit_it_left_out(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """The reader block repeats every memory hit's excerpt: a cut that leaves one out
    leaves the block out on HTTP too, in `memory.search` and in `search.query`."""
    me = minted_identity(mint_test_token, "reply-budget-reader")
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        await _seed_memories(http, me, 12)
        for op, render, hits_of in (
            ("memory.search", {"render": "reader"}, lambda b: b["results"]),
            ("search.query", {}, lambda b: b["memory"]["results"]),
        ):
            full = await http.post(f"/v1/{op}", json=_search(me, **render))
            assert full.status_code == 200, full.text
            block_of = (lambda b: b) if op == "memory.search" else (lambda b: b["memory"])
            assert block_of(full.json())["reader_block"], op
            budget = _compact(full.json()) // 2
            cut = await http.post(f"/v1/{op}", json=_search(me, **render, reply_chars=budget))
            assert cut.status_code == 200, cut.text
            body = cut.json()
            assert _compact(body) <= budget and body["truncated"] is True, op
            served = {h["memory_key"] for h in hits_of(body)}
            assert served and len(served) < len(hits_of(full.json())), op
            assert "reader_block" not in block_of(body), op
            assert _keys(json.dumps(body)) == served, op


async def test_an_offloaded_text_read_under_a_budget_reads_on_from_where_it_was_cut(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "reply-budget-fetch")
    ident = {"org": me["org"], "namespace": me["namespace"], "agent": "a"}
    content = "".join(f"line {i:05d} {_WORDS}\n" for i in range(300))
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        offload = await http.post("/v1/context.offload", json={**ident, "content": content})
        assert offload.status_code == 200, offload.text
        key = offload.json()["blob_key"]
        args: dict[str, Any] = {
            **ident,
            "blob_key": key,
            "offset": 0,
            "limit": 64_000,
            "reply_chars": 6_000,
        }
        read, pages = "", 0
        while True:
            response = await http.post("/v1/context.fetch", json=args)
            assert response.status_code == 200, response.text
            body = response.json()
            assert _compact(body) <= 6_000
            read += body["content"]
            pages += 1
            if "cut" not in body:
                break
            assert body["next_offset"] == len(read)
            assert body["cut"]["next"]["op"] == "context.fetch"
            args = body["cut"]["next"]["arguments"]
        assert read == content and pages > 1


async def test_over_mcp_the_connection_and_the_ceiling_bound_every_reply(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "reply-budget-mcp")
    # Over MCP loom_search reads the token's home namespace.
    me["token"] = mint_test_token(org=me["org"], namespaces=[me["namespace"]])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        await _seed_memories(http, me, 12)
        arguments = {"query": "budget ledger entry harbor lantern", "top_k": 12}
        whole = (await _mcp(http, "loom_search", arguments))["result"]
        assert not whole.get("isError"), whole
        assert len(whole["structuredContent"]["memory"]["results"]) > 3

        answer = await _mcp(http, "loom_search", arguments, "?reply_chars=3000")
        result = answer["result"]
        assert not result.get("isError"), result
        _within(result, 3_000)
        structured = result["structuredContent"]
        assert structured["truncated"] is True
        assert structured["cut"]["reason"] == "reply_budget" and structured["cut"]["dropped"] > 0
        served = [h.get("memory_key") for h in structured["memory"]["results"]]
        ranked = [h.get("memory_key") for h in whole["structuredContent"]["memory"]["results"]]
        assert served and served == ranked[: len(served)]
        # The text names only the hits the reply carries: no excerpt of one it left out.
        assert _keys(result["content"][0]["text"]) == set(served)

        clamped = await _mcp(http, "loom_search", {**arguments, "reply_chars": 900_000})
        applied = clamped["result"]["structuredContent"]["applied"]
        assert {
            "field": "reply_chars",
            "requested": 900_000,
            "served": 48_000,
            "setting": "mcp_reply_max_chars",
        } in applied

        refused = await _mcp(http, "loom_search", arguments, "?reply_chars=40")
        body = refused["result"]
        assert body["isError"] is True
        assert body["structuredContent"]["reason"] == "reply_budget_too_small"
        assert body["structuredContent"]["bound_by"] == "connection"
        assert body["structuredContent"]["narrow"] == ["top_k", "sections", "bodies"]
        assert "Retry with reply_chars" not in body["structuredContent"]["next_step"]

        malformed = await _mcp(http, "loom_search", arguments, "?reply_chars=lots")
        assert malformed["error"]["code"] == -32602


async def test_a_knowledge_search_page_answers_page_expired(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "reply-budget-page")
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        response = await http.post(
            "/v1/knowledge.search",
            json={
                "org": me["org"],
                "namespace": me["namespace"],
                "query": "budget",
                "page": "page/0123456789abcdef0123@5",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["results"] == []
        assert response.json()["abstain_code"] == "page_expired"
        loom = await http.post(
            "/v1/search.query",
            json={
                "org": me["org"],
                "namespace": me["namespace"],
                "query": "budget",
                "page": "page/0123456789abcdef0123@5",
            },
        )
        assert loom.status_code == 200, loom.text
        assert loom.json()["memory"]["abstain_code"] == "page_expired"
        assert loom.json()["knowledge"] == {}


# Each read tool a curated listing offers, by its name.
_READS = {op.mcp_tool_name: op for op in ALL_OPERATIONS if op.read_only}


def _filled(schema: dict[str, Any], seeded: dict[str, Any]) -> dict[str, Any]:
    """Arguments for a tool's required inputs: a seeded value by name, else one of the
    input's type. A value the op refuses is an answer too, and it is held to the ceiling."""
    props = schema.get("properties") or {}
    out: dict[str, Any] = {}
    for name in schema.get("required") or []:
        if name in seeded:
            out[name] = seeded[name]
            continue
        kind = props.get(name, {}).get("type")
        out[name] = {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}.get(
            kind, "harbor"
        )
    return out


async def test_every_read_tool_of_the_curated_toolsets_answers_within_the_ceiling(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """At the lowest ceiling, an oversized fixture's answer from each read tool `core`,
    `coding` and `atomic` list fits it and parses, a refusal or an error included."""
    me = minted_identity(mint_test_token, "reply-budget-every")
    me["token"] = mint_test_token(org=me["org"], namespaces=[me["namespace"]])
    ident = {"org": me["org"], "namespace": me["namespace"]}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=120
    ) as http:
        await _seed_memories(http, me, 30)
        handbook = "doc/reply-budget-handbook"
        added = await http.post(
            "/v1/knowledge.add",
            json={
                **ident,
                "source_uri": handbook,
                "title": "Handbook",
                "content": "".join(f"budget ledger entry {i} {_WORDS}\n" for i in range(800)),
            },
        )
        assert added.status_code == 200, added.text
        offload = await http.post(
            "/v1/context.offload", json={**ident, "agent": "a", "content": _WORDS * 900}
        )
        assert offload.status_code == 200, offload.text
        seeded = {
            "query": "budget ledger entry harbor lantern",
            "question": "what does the budget ledger say?",
            "memory_key": "note-00",
            "key": "note-00",
            "source_uri": handbook,
            "blob_key": offload.json()["blob_key"],
            "pattern": "harbor",
        }
        async with _ceiling(control_plane_url, 8_000):
            called = 0
            for toolset in ("core", "coding", "atomic"):
                listed = await http.post(
                    f"/mcp?toolset={toolset}",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert listed.status_code == 200, listed.text
                for tool in listed.json()["result"]["tools"]:
                    if tool["name"] not in _READS:
                        continue
                    arguments = _filled(tool.get("inputSchema") or {}, seeded)
                    answer = await _mcp(http, tool["name"], arguments, f"?toolset={toolset}")
                    called += 1
                    result = answer.get("result")
                    if result is None:  # a JSON-RPC error carries no reply to fit
                        assert answer["error"]["code"], answer
                        continue
                    _within(result, 8_000)
                    text = result["content"][-1]["text"]
                    if not result.get("isError") and tool["name"] != "loom_search":
                        # JSON, after the coverage sentence of an answer that has one.
                        json.loads(text if text[:1] in "{[" else text.split("\n", 1)[1])
            assert called >= 20


async def test_a_changed_ceiling_bounds_the_next_mcp_reply_and_leaves_http_uncut(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "reply-budget-live")
    me["token"] = mint_test_token(org=me["org"], namespaces=[me["namespace"]])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        await _seed_memories(http, me, 36)
        arguments = {"query": "budget ledger entry harbor lantern", "top_k": 36}
        whole = (await _mcp(http, "loom_search", arguments, "?toolset=core"))["result"]
        assert reply_chars(whole["structuredContent"]) > 20_000
        assert "cut" not in whole["structuredContent"]
        async with _ceiling(control_plane_url, 20_000):
            for toolset in ("core", "coding"):
                answer = await _mcp(http, "loom_search", arguments, f"?toolset={toolset}")
                result = answer["result"]
                assert not result.get("isError"), result
                _within(result, 20_000)
                cut = result["structuredContent"]["cut"]
                assert (cut["reason"], cut["dropped"] > 0) == ("transport_ceiling", True)
            # The ceiling bounds MCP alone: an HTTP call without `reply_chars` is uncut.
            full = await http.post("/v1/memory.search", json=_search(me, top_k=36))
            assert full.status_code == 200, full.text
            assert _compact(full.json()) > 20_000 and "cut" not in full.json()


async def test_insights_rows_past_the_connection_budget_are_refused_or_cut_with_no_next(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "reply-budget-rows")
    me["token"] = mint_test_token(org=me["org"], namespaces=[me["namespace"]])
    ident = {"org": me["org"], "namespace": me["namespace"]}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
    ) as http:
        added = await http.post(
            "/v1/knowledge.add",
            json={**ident, "source_uri": "doc/rows", "content": "rows", "tags": ["kind:rows"]},
        )
        assert added.status_code == 200, added.text

        async def query(sql: str) -> dict[str, Any]:
            arguments = {"op": "insights.query", "arguments": {**ident, "sql": sql}}
            return (await _mcp(http, "loom_op", arguments, "?reply_chars=6000"))["result"]

        wide = await query(
            "SELECT repeat('x', 10000) AS wide, count(tags) AS n FROM loom.documents"
        )
        assert wide["isError"] is True, wide
        refusal = wide["structuredContent"]
        assert refusal["reason"] == "reply_budget_too_small"
        assert refusal["bound_by"] == "connection" and refusal["narrow"] == ["limit", "sql"]
        assert "Retry with reply_chars" not in refusal["next_step"]
        assert refusal["min_reply_chars"] > 10_000
        narrow = await query("SELECT count(tags) AS n FROM loom.documents")
        assert not narrow.get("isError"), narrow
        assert narrow["structuredContent"]["rows"] == [[1]]

        many = await query(
            "SELECT repeat('x', 400) AS wide, arrayJoin(range(40)) AS i, tags FROM loom.documents"
        )
        assert not many.get("isError"), many
        _within(many, 6_000)
        structured = many["structuredContent"]
        served = len(structured["rows"])
        assert 0 < served < 40 and structured["row_count"] == served
        assert structured["truncated"] is True and structured["cut"]["dropped"] == 40 - served
        assert "next" not in structured["cut"]


_PREVIEW_AUDIT = (
    "SELECT count() FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type = 'erasure.speaker_preview'"
)


async def _person_in(org: str, namespaces: list[str]) -> None:
    """A person who speaks in meetings of each of `namespaces`."""
    from server.knowledge.domain.discussion import Participant
    from server.knowledge.store import sources as sources_store
    from tests.integration import _speakers

    ana = Participant("Ana Ruiz", "ana.ruiz@acme.test", "zoom-ana")
    ben = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
    for ns in namespaces:
        src = _speakers.source(org, ns, "Weekly planning", "recording")
        await sources_store.insert_source(src)
        for n in range(3):
            lines = [
                ("Ana Ruiz", f"We ship part {n} of the export on Friday after the review."),
                ("Ben Ortiz", "Then the demo moves to Monday morning."),
            ]
            await _speakers.meeting(src, f"Planning {n}", lines, [ana, ben])


async def test_a_person_preview_is_served_whole_or_refused_and_each_call_is_audited(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A preview a confirmation acts on is never cut: without `reply_chars` it is served
    whole; under a smaller one it is refused, listing nothing, with the least budget that
    serves it; a retry there serves it whole again. Each call writes its audit row."""
    from tests.integration._consolidation import process_stores

    org = unique_org("reply-budget-preview")
    namespaces = [f"eng-{uuid.uuid4().hex[:8]}", f"ops-{uuid.uuid4().hex[:8]}"]
    async with process_stores(control_plane_url):
        await _person_in(org, namespaces)
    # A preview across namespaces is an org admin's, signed in as a person.
    admin = mint_test_token(org=org, roles=["org_admin"], subject="ada", is_service_account=False)
    body = {"org": org, "namespaces": namespaces, "identifiers": {"emails": ["ana.ruiz@acme.test"]}}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {admin}"}, timeout=90
    ) as http:
        served = await http.post("/v1/erasure.speaker_preview", json=body)
        assert served.status_code == 200, served.text
        first = served.json()
        assert len(first["namespaces"]) == 2 and "cut" not in first
        size = _compact(first)

        refused = await http.post(
            "/v1/erasure.speaker_preview", json={**body, "reply_chars": size // 2}
        )
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["reason"] == "reply_budget_too_small" and detail["bound_by"] == "call"
        assert detail["narrow"] == ["namespaces"] and detail["min_reply_chars"] >= size
        assert "source_uri" not in refused.text and "Planning" not in refused.text

        retried = await http.post(
            "/v1/erasure.speaker_preview", json={**body, "reply_chars": detail["min_reply_chars"]}
        )
        assert retried.status_code == 200, retried.text
        again = retried.json()
        assert "cut" not in again

        def listed(answer: dict[str, Any]) -> dict[str, Any]:
            return {k: v for k, v in answer.items() if k not in ("as_of", "preview_id")}

        assert listed(again) == listed(first)
    # The refused call is audited as each served one is.
    wait_until(
        lambda: ch_client.query(_PREVIEW_AUDIT, parameters={"org": org}).result_rows[0][0] >= 3,
        description="the three previews' audit rows",
    )
    assert ch_client.query(_PREVIEW_AUDIT, parameters={"org": org}).result_rows[0][0] == 3
