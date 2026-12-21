"""memory.search end-to-end.

Verifies:
  - memory.set on searchable types (semantic/procedural/preference) auto-embeds
  - memory.set on episodic does NOT embed
  - memory.search returns ranked matches by cosine similarity
  - memory_type filter narrows by type
  - user_id filter scopes to a specific user (for preference recall)
  - per-agent isolation (agent_a's memory doesn't appear under agent_b)
  - agent-pipeline-shape: "what did I learn about pattern X" recall
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from loom.errors import ValidationError  # noqa: E402

from tests.integration._eventually import eventually, wait_until  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

# ch_client fixture comes from tests/conftest.py (env-aware so Cloud runs work)


@pytest.mark.asyncio
async def test_semantic_memory_set_writes_embedding(agent, ch_client) -> None:
    """memory.set on a searchable type lands a row in memory_embeddings.
    Wrapped in `eventually` because the embedding insert is
    async_insert=1 — see tests/integration/_eventually.py.
    """
    await agent.memory.set(
        "lesson-learned-1",
        {"pattern": "retry on 5xx", "context": "QueryProcessor"},
        memory_type="semantic",
    )

    async def count_embeddings() -> int:
        rows = ch_client.query(
            "SELECT count() FROM loom.memory_embeddings WHERE namespace = {ns:String}",
            parameters={"ns": agent.namespace},
        ).result_rows
        return int(rows[0][0])

    n = await eventually(count_embeddings, description="embedding row to be flushed")
    assert n >= 1


@pytest.mark.asyncio
async def test_episodic_memory_set_does_not_embed(agent, ch_client) -> None:
    """Episodic memory is session-scoped; not embedded → search can't find it."""
    await agent.memory.set(
        "session-start",
        {"timestamp": "2026-05-13T17:00:00"},
        memory_type="episodic",
    )
    rows = ch_client.query(
        "SELECT count() FROM loom.memory_embeddings WHERE namespace = {ns:String}",
        parameters={"ns": agent.namespace},
    ).result_rows
    assert rows[0][0] == 0


@pytest.mark.asyncio
async def test_memory_search_returns_relevant_match(agent) -> None:
    """agent-pipeline-shape: store a learning, recall it by querying with similar content."""
    await agent.memory.set(
        "pattern_x_lessons",
        {
            "pattern": "NULL pointer in retry loop",
            "fix": "guard with explicit nil check",
        },
        memory_type="semantic",
    )

    async def search_for_hit():
        hits = await agent.memory.search(
            "NULL pointer in retry loop",
            memory_type="semantic",
            top_k=5,
        )
        return hits if hits else None

    hits = await eventually(search_for_hit, description="semantic search to surface the row")
    assert hits[0].memory_key == "pattern_x_lessons"
    assert hits[0].similarity > 0.5  # paraphrase territory for fake-ngram embedder


@pytest.mark.asyncio
async def test_memory_search_orders_by_relevance(agent) -> None:
    """Most-similar memory ranks first."""
    await agent.memory.set(
        "memory_a",
        {"text": "Memory leak in materialized view background merge"},
        memory_type="semantic",
    )
    await agent.memory.set(
        "memory_b",
        {"text": "Authentication bypass in REST handler under specific TLS"},
        memory_type="semantic",
    )

    async def both_visible():
        hits = await agent.memory.search(
            "materialized view background merge memory leak",
            memory_type="semantic",
            top_k=2,
        )
        return hits if len(hits) == 2 else None

    hits = await eventually(both_visible, description="both embedding rows to be flushed")
    assert hits[0].memory_key == "memory_a"
    assert hits[0].distance < hits[1].distance


@pytest.mark.asyncio
async def test_memory_search_filters_by_type(agent) -> None:
    """memory_type filter narrows results to that type."""
    common = {"text": "common payload phrase shared across all the memory types"}
    await agent.memory.set("sem_only", common, memory_type="semantic")
    await agent.memory.set("proc_only", common, memory_type="procedural")
    await agent.memory.set("pref_only", common, memory_type="preference")

    # Poll until the write is searchable (async-insert/index visibility race).
    async def _sem():
        hits = await agent.memory.search(
            "common payload phrase shared", memory_type="semantic", top_k=10
        )
        keys = {h.memory_key for h in hits}
        return keys if "sem_only" in keys else None

    keys = await eventually(_sem, description="sem_only via type-filtered search")
    assert "sem_only" in keys
    assert "proc_only" not in keys
    assert "pref_only" not in keys


@pytest.mark.asyncio
async def test_memory_search_filters_by_user_id(agent) -> None:
    """user_id filter scopes preferences to a specific user."""
    await agent.memory.set(
        "prefers_json",
        True,
        memory_type="preference",
        user_id="alice",
    )
    await agent.memory.set(
        "prefers_yaml",
        True,
        memory_type="preference",
        user_id="bob",
    )

    # Poll until the write is searchable (async-insert/index visibility race).
    async def _alice():
        hits = await agent.memory.search(
            "prefers", memory_type="preference", user_id="alice", top_k=10
        )
        keys = {h.memory_key for h in hits}
        return keys if "prefers_json" in keys else None

    keys = await eventually(_alice, description="prefers_json via user_id-filtered search")
    assert "prefers_json" in keys
    assert "prefers_yaml" not in keys  # bob's pref must not leak into alice's filter


@pytest.mark.asyncio
async def test_memory_search_membership_reads_all_agents(detector_agent, validator_agent) -> None:
    """Membership is the read boundary: within ONE namespace a co-member reads
    another agent's rows by default (agent is authorship, not a read gate).
    Passing an explicit agent_id still narrows the search to that one author."""
    await detector_agent.memory.set(
        "detector_lesson",
        {"x": "detector-only content with unique phrase"},
        memory_type="semantic",
    )

    # Default (no agent) → membership read-all: the co-namespace validator
    # SEES the detector's row; isolation takes an explicit agent_id.
    async def _seen():
        hits = await validator_agent.memory.search(
            "detector-only content with unique phrase",
            memory_type="semantic",
            top_k=5,
        )
        keys = {h.memory_key for h in hits}
        return keys if "detector_lesson" in keys else None

    keys = await eventually(_seen, description="cross-agent read within a shared namespace")
    assert "detector_lesson" in keys

    # Explicit agent_id = validator's own agent → narrowed to its own rows,
    # so the detector's row is excluded (isolation on demand).
    hits = await validator_agent.memory.search(
        "detector-only content with unique phrase",
        memory_type="semantic",
        agent_id="validator",
        top_k=5,
    )
    assert "detector_lesson" not in {h.memory_key for h in hits}


@pytest.mark.asyncio
async def test_kinds_first_leads_and_a_summary_is_served_short(agent) -> None:
    """A pull-request summary close to the query outranks a review lesson; with
    `kinds_first` the lesson is served ahead of it, and `short_summaries` serves the
    summary by its head, the stored value one memory.get away."""
    query = "lightweight update of TTL columns"
    summary_key = "review/summary/136432"
    lesson_key = "review/false_positive/ttl-update"
    summary = "PR#136432 (SQL): lightweight update of TTL columns is refused. " + (
        "The lightweight update of TTL columns checks every TTL expression. " * 4
    )
    await agent.memory.set(summary_key, summary, memory_type="semantic", tags=["kind:summary"])
    # in the query's words, so it clears the abstain threshold and is ranked, not filler
    await agent.memory.set(
        lesson_key,
        "Reporting the refused lightweight update of TTL columns as a bug is a false positive.",
        memory_type="semantic",
        tags=["kind:false_positive"],
    )

    async def both_served():
        hits = await agent.memory.search(query, top_k=5)
        return hits if len(hits) == 2 else None

    ranked = await eventually(both_served, description="both embedding rows to be flushed")
    # the control: by rank the summary leads, served as stored
    assert [h.memory_key for h in ranked] == [summary_key, lesson_key]
    assert ranked[0].body_truncated is False and len(ranked[0].content_excerpt) > 200

    hits = await agent.memory.search(
        query, top_k=5, kinds_first=["false_positive"], short_summaries=True
    )
    assert [h.memory_key for h in hits] == [lesson_key, summary_key]
    short = hits[1]
    # the excerpt is of the stored JSON string, so it opens with its quote
    assert short.content_excerpt.startswith('"PR#136432') and len(short.content_excerpt) <= 200
    assert short.body_truncated is True
    # the call names the row's namespace and agent; its user and session are '-', so it names neither
    assert short.next == (
        f'memory.get(namespace="{agent.namespace}", memory_key="{summary_key}", agent="test-agent")'
    )
    assert hits[0].body_truncated is False and "false positive" in hits[0].content_excerpt
    stored = await agent.memory.get(summary_key)
    assert stored is not None and stored["value"] == summary


@pytest.mark.asyncio
async def test_a_summary_served_short_names_the_get_that_reads_it(agent) -> None:
    """A summary written under another session, and one written by another user, are
    served short by search.query; the memory.get each one's `next` names reads its stored
    value."""
    query = "lightweight update of TTL columns"
    summaries = {
        "review/summary/136432": (
            {"session_id": "s1"},
            "PR#136432 (SQL): lightweight update of TTL columns is refused. "
            + "The lightweight update of TTL columns checks every TTL expression. " * 4,
        ),
        "review/summary/140001": (
            {"user_id": "u2"},
            "PR#140001 (storage): lightweight update of TTL columns on a replicated table. "
            + "Each replica applies the lightweight update of TTL columns after a merge. " * 4,
        ),
    }
    for key, (writer, text) in summaries.items():
        await agent.memory.set(key, text, memory_type="semantic", tags=["kind:summary"], **writer)

    async def both_served():
        out = await agent.call("search.query", query=query, top_k=5, namespace_scope="this")
        rows = out["memory"]["results"]
        return rows if len(rows) == 2 else None

    rows = await eventually(both_served, description="both embedding rows to be flushed")
    for row in rows:
        assert row["body_truncated"] is True, row["memory_key"]
        got = await _follow(agent, row["next"])
        assert got is not None, row["next"]
        assert got["value"] == summaries[row["memory_key"]][1]


def _get_args(call_text: str) -> dict[str, str]:
    """The fields the `memory.get` in a hit's `next` names, each value a JSON string."""
    return {k: json.loads(v) for k, v in re.findall(r'(\w+)=("(?:[^"\\]|\\.)*")', call_text)}


async def _follow(agent: Any, call_text: str) -> dict[str, Any] | None:
    """The `memory.get` a hit's `next` names, called with every field it names. The SDK's
    agent reads the namespace it is bound to, which the call names."""
    call = _get_args(call_text)
    assert call["namespace"] == agent.namespace, call_text
    return await agent.memory.get(
        call["memory_key"],
        agent_id=call.get("agent"),
        user_id=call.get("user_id"),
        session_id=call.get("session_id"),
    )


@pytest.mark.asyncio
async def test_each_row_of_one_key_names_the_get_that_reads_that_row(agent) -> None:
    """One key holds a row per writer and session. Each row served short names the
    memory.get that reads that row, not the newest row of the key."""
    query = "lightweight update of TTL columns"
    key = "review/summary/136432"
    rows = {
        "PR#136432": {"agent_id": "pr-bot", "session_id": "s1"},
        "PR#136433": {"agent_id": "pr-bot", "session_id": "s2"},
        "PR#136434": {"agent_id": "pr-bot", "user_id": "u2"},
    }
    texts = {}
    for marker, writer in rows.items():
        texts[marker] = (
            f"{marker} (SQL, {writer}): lightweight update of TTL columns is refused. "
            + f"{marker} checks every TTL expression of the lightweight update of TTL columns. " * 3
        )
        await agent.memory.set(key, texts[marker], tags=["kind:summary"], **writer)

    async def all_served():
        out = await agent.call("search.query", query=query, top_k=5, namespace_scope="this")
        served = [r for r in out["memory"]["results"] if r["memory_key"] == key]
        return served if len(served) == 3 else None

    served = await eventually(all_served, description="the three embedding rows to be flushed")
    for row in served:
        marker = next(m for m in texts if m in row["content_excerpt"])
        got = await _follow(agent, row["next"])
        assert got is not None and got["value"] == texts[marker], row["next"]

    # a search narrowed to the writer, the user or the session names the same calls
    narrowed = {
        "agent": ({"agent_id": "pr-bot"}, {"PR#136432", "PR#136433", "PR#136434"}),
        "user": ({"user_id": "u2"}, {"PR#136434"}),
        "session": ({"session_id": "s1"}, {"PR#136432"}),
    }
    for name, (narrowing, expected) in narrowed.items():
        hits = await agent.memory.search(query, top_k=5, short_summaries=True, **narrowing)
        mine = [h for h in hits if h.memory_key == key]
        markers = {next(m for m in texts if m in h.content_excerpt) for h in mine}
        assert expected <= markers, (name, markers)
        for h in mine:
            marker = next(m for m in texts if m in h.content_excerpt)
            got = await _follow(agent, h.next)
            assert got is not None and got["value"] == texts[marker], (name, h.next)


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


# Every toolset that lists `loom_memory_get`, a union included.
_TOOLSETS = ("core", "coding", "atomic", "all", "readonly", "coding+tracker", "assistant")


def _mcp(base: str, token: str, toolset: str, method: str, params: dict[str, Any]) -> Any:
    """One MCP JSON-RPC call on a `?toolset=` connection, and its result."""
    rpc = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post(
            f"/mcp?toolset={toolset}",
            json=rpc,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
    assert r.status_code == 200, r.text[:400]
    return r.json()["result"]


def _mcp_get(base: str, token: str, toolset: str, call_text: str) -> dict[str, Any]:
    """`loom_memory_get` on `toolset`, called with exactly the fields the `memory.get` in a
    hit's `next` names, each one a property the toolset's listing gives the tool."""
    arguments = _get_args(call_text)
    tools = _mcp(base, token, toolset, "tools/list", {})["tools"]
    listed = next(t for t in tools if t["name"] == "loom_memory_get")["inputSchema"]
    assert set(arguments) <= set(listed["properties"]), (toolset, call_text)
    params = {"name": "loom_memory_get", "arguments": arguments}
    return dict(_mcp(base, token, toolset, "tools/call", params))


def test_a_read_scoped_token_follows_each_summary_to_its_row(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Under a token pinned to one user, an own-user token and an own-session token, each
    summary served short names a memory.get that reads its own row with the same token:
    over HTTP, and over MCP on every toolset with exactly the arguments the hint names.
    search.query takes no user or session, so the unpinned tokens read through
    memory.search."""
    org, ns = unique_org("short-summary"), f"ss-{uuid.uuid4().hex[:8]}"

    def mint(**claims: Any) -> str:
        subject = f"sa:short-summary-{uuid.uuid4().hex[:6]}"
        return str(
            mint_test_token(org=org, namespaces=[ns], ttl_seconds=900, subject=subject, **claims)
        )

    query = "lightweight update of TTL columns"
    key = "review/summary/136432"
    writer = mint()
    texts = {}
    for marker, user_id, session_id in (
        ("PR#136432", "u1", "s1"),
        ("PR#136433", "u1", "s2"),
        ("PR#136434", "u2", "s1"),
    ):
        texts[marker] = (
            f"{marker} (SQL, {user_id}/{session_id}): lightweight update of TTL columns. "
            + f"{marker} checks every TTL expression of the lightweight update of TTL columns. " * 3
        )
        body = {"org": org, "namespace": ns, "agent": "pr-bot", "user_id": user_id}
        body |= {"session_id": session_id, "memory_key": key, "value": texts[marker]}
        _post(control_plane_url, writer, "memory.set", {**body, "tags": ["kind:summary"]})

    def marker_of(row: dict[str, Any]) -> str:
        return next(m for m in texts if m in row["content_excerpt"])

    def follow(token: str, row: dict[str, Any]) -> None:
        call = _get_args(row["next"])
        assert row["body_truncated"] is True, row
        # only the fields the hint names, and the org an HTTP body carries
        got = _post(control_plane_url, token, "memory.get", {"org": org, **call})
        assert got["value"] == texts[marker_of(row)], row["next"]
        for toolset in _TOOLSETS:
            res = _mcp_get(control_plane_url, token, toolset, row["next"])
            value = (res.get("structuredContent") or {}).get("value")
            assert value == texts[marker_of(row)], (toolset, row["next"], res)

    pinned = mint(read_user_id="u1")
    search = {"org": org, "namespace": ns, "query": query, "top_k": 5, "namespace_scope": "this"}

    def pinned_rows() -> list[dict[str, Any]]:
        rows = _post(control_plane_url, pinned, "search.query", search)["memory"]["results"]
        return rows if len(rows) == 2 else []

    rows = wait_until(pinned_rows, description="u1's two embedding rows to be flushed")
    assert sorted(marker_of(r) for r in rows) == ["PR#136432", "PR#136433"]
    for row in rows:
        follow(pinned, row)

    own_user = mint(read_scope="own_user")
    mine = {**search, "user_id": "u1", "short_summaries": True}
    out = _post(control_plane_url, own_user, "memory.search", mine)
    assert sorted(marker_of(r) for r in out["results"]) == ["PR#136432", "PR#136433"]
    for row in out["results"]:
        follow(own_user, row)

    own_session = mint(read_scope="own_session")
    for session_id, marker in (("s1", "PR#136432"), ("s2", "PR#136433")):
        narrowed = {**mine, "session_id": session_id}
        out = _post(control_plane_url, own_session, "memory.search", narrowed)
        assert [marker_of(r) for r in out["results"]] == [marker]
        follow(own_session, out["results"][0])


@pytest.mark.asyncio
async def test_memory_search_returns_empty_when_nothing_set(agent) -> None:
    """Fresh namespace → empty search results."""
    hits = await agent.memory.search("anything", top_k=10)
    assert hits == []


# ============================================================
# Extra fixtures for the isolation test
# ============================================================


@pytest.fixture
async def detector_agent(control_plane_url: str):
    from loom import Agent

    ns = f"ms-{uuid.uuid4().hex[:8]}"
    async with Agent(
        org="clickhouse",
        namespace=ns,
        agent="detector",
        base_url=control_plane_url,
    ) as a:
        yield a


@pytest.fixture
async def validator_agent(detector_agent, control_plane_url: str):
    from loom import Agent

    async with Agent(
        org="clickhouse",
        namespace=detector_agent.namespace,
        agent="validator",
        base_url=control_plane_url,
    ) as a:
        yield a


# Four decisions on retries, each tagged by kind and service; one is a draft.
_FACETED = {
    "retry/billing": (
        "Billing retries a failed charge with exponential backoff.",
        ["kind:decision", "service:billing"],
    ),
    "retry/search": (
        "Search retries a failed shard read with exponential backoff.",
        ["kind:decision", "service:search"],
    ),
    "retry/billing-note": (
        "Billing notes each failed charge retry with exponential backoff.",
        ["service:billing"],
    ),
    "retry/billing-draft": (
        "Billing retries a failed refund with exponential backoff.",
        ["kind:decision", "service:billing", "wip"],
    ),
}
_RETRIES = "failed retries with exponential backoff"


async def _faceted(agent: Any) -> None:
    """Writes `_FACETED` and waits until an unfiltered search serves all four."""
    for key, (text, tags) in _FACETED.items():
        await agent.memory.set(key, text, memory_type="semantic", tags=tags)

    async def all_served() -> set[str] | None:
        keys = {h.memory_key for h in await agent.memory.search(_RETRIES, top_k=10)}
        return keys if keys >= set(_FACETED) else None

    await eventually(all_served, description="the four embedding rows to be flushed")


async def _legs_held(agent: Any, **fields: Any) -> set[str]:
    """The keys a raw memory.search serves, after checking the legs held the filter: the
    post-fusion belt ran and dropped nothing, and no chunk statement failed open."""
    out = await agent.call("memory.search", query=_RETRIES, top_k=10, **fields)
    work = out.get("retrieval_work") or {}
    assert work.get("tag_filter_dropped") == 0, work
    assert not any("chunk" in str(d) for d in out.get("degraded") or []), out.get("degraded")
    return {h["memory_key"] for h in out["results"]}


@pytest.mark.asyncio
async def test_tags_every_keeps_only_rows_carrying_every_tag(agent) -> None:
    await _faceted(agent)
    facets = ["kind:decision", "service:billing"]

    async def keys(**fields: Any) -> set[str]:
        return {h.memory_key for h in await agent.memory.search(_RETRIES, top_k=10, **fields)}

    # any one of the tags: all four; every one: the two billing decisions
    assert await keys(tags=facets) == set(_FACETED)
    assert await keys(tags=facets, tags_every=True) == {"retry/billing", "retry/billing-draft"}
    assert await keys(tags=facets, tags_every=True, exclude_tags=["wip"]) == {"retry/billing"}
    assert await _legs_held(agent, tags=facets, tags_every=True) == {
        "retry/billing",
        "retry/billing-draft",
    }
    with pytest.raises(ValidationError) as refused:
        await agent.memory.search(_RETRIES, tags=facets, tags_every=True, tags_soft=True)
    assert "tags_every" in str(refused.value.detail)


@pytest.mark.asyncio
async def test_an_excluded_tag_is_never_served_and_the_window_fills_from_the_rest(agent) -> None:
    await _faceted(agent)
    kept = set(_FACETED) - {"retry/billing-draft"}
    for top_k in (3, 10):
        hits = await agent.memory.search(_RETRIES, top_k=top_k, exclude_tags=["wip"])
        # fewer rows than top_k are left once the draft goes, and each of them is served
        assert {h.memory_key for h in hits} == kept, top_k
    # hard under tags_soft too: the boosted draft is still left out
    hits = await agent.memory.search(
        _RETRIES, top_k=10, tags=["wip"], tags_soft=True, exclude_tags=["wip"], include_tags=True
    )
    assert {h.memory_key for h in hits} == kept
    assert all("wip" not in (h.tags or []) for h in hits)
    assert await _legs_held(agent, exclude_tags=["wip"]) == kept


@pytest.mark.asyncio
async def test_a_search_at_another_time_holds_every_tag_and_the_excluded_ones(agent) -> None:
    await _faceted(agent)
    # a record time after the writes, which the version history holds by now
    at = datetime.now(UTC) + timedelta(seconds=1)

    async def keys(**fields: Any) -> set[str]:
        hits = await agent.memory.search(_RETRIES, top_k=10, known_as_of=at, **fields)
        return {h.memory_key for h in hits}

    async def history_holds_all() -> set[str] | None:
        found = await keys()
        return found if found == set(_FACETED) else None

    await eventually(history_holds_all, description="the four versions in the history")
    facets = ["kind:decision", "service:billing"]
    assert await keys(tags=facets, tags_every=True) == {"retry/billing", "retry/billing-draft"}
    assert await keys(exclude_tags=["wip"]) == set(_FACETED) - {"retry/billing-draft"}
    assert await keys(tags=facets, tags_every=True, exclude_tags=["wip"]) == {"retry/billing"}


# The same four facets on documents: a billing decision, its draft and a search decision.
_FACETED_DOCS = {
    "retry-billing.md": ["kind:decision", "service:billing"],
    "retry-billing-draft.md": ["kind:decision", "service:billing", "wip"],
    "retry-search.md": ["kind:decision", "service:search"],
}


@pytest.mark.asyncio
async def test_search_query_holds_its_tag_filter_in_memory_and_documents(agent) -> None:
    """Fails when `search.query` leaves `tags_every` or `exclude_tags` out of its memory or
    its knowledge leg: that section would serve a row carrying one of the tags alone, or
    the draft the request left out."""
    await _faceted(agent)
    for uri, tags in _FACETED_DOCS.items():
        text = f"Decision {uri}: failed retries run with exponential backoff."
        await agent.call("knowledge.add", source_uri=uri, title=uri, content=text, tags=tags)

    async def sections(**fields: Any) -> tuple[set[str], set[str]]:
        out = await agent.call(
            "search.query",
            query=_RETRIES,
            top_k=10,
            namespace_scope="this",
            sections=["memory", "knowledge"],
            **fields,
        )
        assert "ignored_args" not in out, out["ignored_args"]
        memory = {h["memory_key"] for h in out["memory"].get("results", [])}
        knowledge = {h["source_uri"] for h in out["knowledge"].get("results", [])}
        return memory, knowledge

    async def all_served() -> tuple[set[str], set[str]] | None:
        found = await sections()
        return found if found == (set(_FACETED), set(_FACETED_DOCS)) else None

    await eventually(all_served, description="every row and document in both sections")
    facets = ["kind:decision", "service:billing"]
    assert await sections(tags=facets, tags_every=True) == (
        {"retry/billing", "retry/billing-draft"},
        {"retry-billing.md", "retry-billing-draft.md"},
    )
    assert await sections(exclude_tags=["wip"]) == (
        set(_FACETED) - {"retry/billing-draft"},
        set(_FACETED_DOCS) - {"retry-billing-draft.md"},
    )
    assert await sections(tags=facets, tags_every=True, exclude_tags=["wip"]) == (
        {"retry/billing"},
        {"retry-billing.md"},
    )
