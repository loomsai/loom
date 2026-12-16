"""Conversations plane — append, list, search."""

from __future__ import annotations

import sys
import uuid
from datetime import datetime
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


async def _admin_post(mint, agent, control_plane_url: str, op: str, body: dict) -> dict:
    """POST `op` with an admin token for the agent's org (`mint` is the
    `mint_test_token` fixture): namespace settings need one, and the `agent` fixture
    is writer-scoped on purpose."""

    tok = mint(org=agent.org, roles=["admin"], subject="test-suite-admin")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as c:
        r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {tok}"})
        r.raise_for_status()
        return r.json()


@pytest.fixture(autouse=True)
async def _recording_on(agent, control_plane_url: str, mint_test_token):
    """Opt the test namespace into transcript recording.

    Conversation recording is opt-in per namespace and the
    `agent` fixture mints a fresh, never-registered namespace, so the gate in
    `conversation_repo.namespace_logging_enabled` fails closed and every append
    below would be an accepted no-op. Declaring the opt-in here is what a real
    namespace owner does from the dashboard's Conversations page.

    Deliberately not folded into the `agent` fixture: that would silently turn
    recording on for every integration test, which is the opposite of the
    default, and would hide a regression in the gate itself.

    Needs its own ADMIN token — `conversation.set_logging` is a namespace
    setting, and `agent` is writer-scoped on purpose.
    """
    await _admin_post(
        mint_test_token,
        agent,
        control_plane_url,
        "conversation.set_logging",
        {"org": agent.org, "namespace": agent.namespace, "enabled": True},
    )


@pytest.mark.asyncio
async def test_append_then_list_chronological(agent) -> None:
    """Three appends; list returns them oldest→newest with metadata intact."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    msgs = [
        ("user", "first question"),
        ("assistant", "first answer"),
        ("user", "second question"),
    ]
    msg_ids = [uuid.uuid4().hex for _ in msgs]
    for mid, (role, content), i in zip(msg_ids, msgs, range(len(msgs)), strict=False):
        r = await agent.conversations.append(
            tid,
            mid,
            role,
            content,
            tokens=10 + i,
            metadata={"client": "test"},
        )
        assert r["msg_id"] == mid
        assert r["ts"]

    page = await agent.conversations.list(tid, limit=10)
    assert page["next_cursor"] is None
    rows = page["rows"]
    assert len(rows) == 3
    for row, (role, content) in zip(rows, msgs, strict=False):
        assert row["role"] == role
        assert row["content"] == content
        assert row["metadata"] == {"client": "test"}


@pytest.mark.asyncio
async def test_search_semantic_returns_relevant(agent) -> None:
    """search() ranks semantically-similar rows above unrelated ones.

    Search fuses the turns' words with cosine similarity over their embeddings,
    so a question about "preferences" can match a statement of one, and an
    unrelated chitchat row stays out of the top hits.
    """
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    await agent.conversations.append(
        tid, uuid.uuid4().hex, "user", "I prefer ClickHouse for analytics"
    )
    await agent.conversations.append(
        tid, uuid.uuid4().hex, "assistant", "Got it; I will use ClickHouse"
    )
    await agent.conversations.append(
        tid, uuid.uuid4().hex, "user", "what is the weather today"
    )  # unrelated

    hits = await agent.conversations.search("ClickHouse analytics preference", top_k=2)
    contents = [h["content_excerpt"] for h in hits["hits"]]
    # Top 2 hits must be the two ClickHouse messages, not the weather one.
    assert "I prefer ClickHouse for analytics" in contents
    assert "Got it; I will use ClickHouse" in contents
    assert "what is the weather today" not in contents


@pytest.mark.asyncio
async def test_search_filters_by_role(agent) -> None:
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    await agent.conversations.append(tid, uuid.uuid4().hex, "user", "marker xyz")
    await agent.conversations.append(tid, uuid.uuid4().hex, "assistant", "marker xyz")

    only_user = await agent.conversations.search("marker", role="user", top_k=10)
    roles = {h["said"] for h in only_user["hits"]}
    assert roles == {"user"}


@pytest.mark.asyncio
async def test_list_pagination(agent) -> None:
    """Append 7 messages with limit=3 — walk via cursor sees all 7 exactly once."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    ids = [uuid.uuid4().hex for _ in range(7)]
    for mid, i in zip(ids, range(7), strict=False):
        await agent.conversations.append(tid, mid, "user", f"msg {i}")

    seen: list[str] = []
    cursor = None
    for _ in range(5):  # safety bound
        page = await agent.conversations.list(tid, limit=3, cursor=cursor)
        seen.extend(r["msg_id"] for r in page["rows"])
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert seen == ids


@pytest.mark.asyncio
async def test_create_then_append_with_reasoning(agent) -> None:
    """conversation.create attaches title + run_id; append rows carry
    a first-class reasoning column distinct from content."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    run = f"run-{uuid.uuid4().hex[:6]}"

    created = await agent.conversations.create(
        tid,
        title="Sprint planning",
        run_id=run,
        metadata={"sprint": "q3-2026"},
    )
    assert created["thread_id"] == tid

    await agent.conversations.append(
        tid,
        uuid.uuid4().hex,
        "user",
        "Should we ship X?",
        reasoning="Evaluating X against quarterly OKRs",
        run_id=run,
    )

    rows = (await agent.conversations.list(tid, run_id=run, limit=5))["rows"]
    assert len(rows) == 1
    assert rows[0]["content"] == "Should we ship X?"
    assert rows[0]["reasoning"] == "Evaluating X against quarterly OKRs"
    assert rows[0]["run_id"] == run


@pytest.mark.asyncio
async def test_run_id_filter_isolates_messages(agent) -> None:
    """list(run_id=...) and search(run_id=...) only return messages from
    that run."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    run_a = f"runA-{uuid.uuid4().hex[:6]}"
    run_b = f"runB-{uuid.uuid4().hex[:6]}"

    await agent.conversations.append(tid, uuid.uuid4().hex, "user", "in run A", run_id=run_a)
    await agent.conversations.append(tid, uuid.uuid4().hex, "user", "in run B", run_id=run_b)

    only_a = (await agent.conversations.list(tid, run_id=run_a, limit=10))["rows"]
    only_b = (await agent.conversations.list(tid, run_id=run_b, limit=10))["rows"]
    assert [r["content"] for r in only_a] == ["in run A"]
    assert [r["content"] for r in only_b] == ["in run B"]


@pytest.mark.asyncio
async def test_thread_scope_isolation(agent) -> None:
    """A message in thread A doesn't show up in thread B's list."""
    a = f"thr-a-{uuid.uuid4().hex[:6]}"
    b = f"thr-b-{uuid.uuid4().hex[:6]}"
    await agent.conversations.append(a, uuid.uuid4().hex, "user", "in thread A")
    await agent.conversations.append(b, uuid.uuid4().hex, "user", "in thread B")

    rows_a = (await agent.conversations.list(a, limit=10))["rows"]
    rows_b = (await agent.conversations.list(b, limit=10))["rows"]
    assert [r["content"] for r in rows_a] == ["in thread A"]
    assert [r["content"] for r in rows_b] == ["in thread B"]


@pytest.mark.asyncio
async def test_a_compacted_turn_leaves_search(agent, ch_client) -> None:
    """conversation.compact tombstones the summarised turns' embeddings with the turns,
    so search returns only what conversation.list still shows. The summary is embedded
    but, as a system turn, is not a hit: search serves what the user and assistant said."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    nonce = uuid.uuid4().hex[:10]
    old = [uuid.uuid4().hex for _ in range(4)]
    for i, mid in enumerate(old):
        role = "user" if i % 2 == 0 else "assistant"
        await agent.conversations.append(tid, mid, role, f"zebra migration {nonce} turn {i}")
    await agent.conversations.append(tid, uuid.uuid4().hex, "user", f"zebra migration {nonce} last")

    before = await agent.conversations.search(f"zebra migration {nonce}", thread_id=tid)
    assert set(old) <= {h["msg_id"] for h in before["hits"]}

    out = await agent.call(
        "conversation.compact", {"thread_id": tid, "keep_recent": 1, "min_to_compact": 2}
    )
    assert out["compacted"] is True, out

    after = await agent.conversations.search(f"zebra migration {nonce}", thread_id=tid)
    rows = (await agent.conversations.list(tid, limit=50))["rows"]
    listed = {r["msg_id"] for r in rows}
    hit_ids = {h["msg_id"] for h in after["hits"]}
    assert not hit_ids & set(old), after["hits"]
    assert hit_ids <= listed
    assert out["summary_msg_id"] not in hit_ids, after["hits"]
    [summary] = [r for r in rows if r["msg_id"] == out["summary_msg_id"]]
    stored = ch_client.query(
        "SELECT agent, thread_id, role, content_excerpt, embedding_dim > 0, tombstoned_at, "
        "user_id, run_id, embed_attempts, embed_last_error, embed_failed_at, "
        "embedding_model != '', org, namespace, toDateTime(ts) "
        "FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND msg_id = {mid:String}",
        parameters={"org": agent.org, "ns": agent.namespace, "mid": out["summary_msg_id"]},
    ).result_rows
    [row] = [tuple(r) for r in stored]
    assert row[:14] == (
        agent.agent,
        tid,
        "system",
        summary["content"][:2048],
        True,
        None,
        "-",
        "-",
        1,
        "",
        None,
        True,
        agent.org,
        agent.namespace,
    )
    # Placed where the turns it replaces began, as the summary message is.
    assert row[14].replace(tzinfo=None) == datetime.fromisoformat(
        rows[0]["ts"].replace("Z", "+00:00")
    ).replace(tzinfo=None, microsecond=0)

    # A re-run finds only the summary before the kept turn: nothing new to compact.
    again = await agent.call(
        "conversation.compact", {"thread_id": tid, "keep_recent": 1, "min_to_compact": 1}
    )
    assert (again["compacted"], again["reason"]) == (False, "already-compacted"), again


@pytest.mark.asyncio
async def test_a_turn_another_agent_logged_survives_compaction(agent) -> None:
    """Two agents logging one turn share its embedding row: one agent's compaction
    leaves the turn searchable while the other's copy is still live, and the row passes
    to that agent, so the compacting agent's own search drops it."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    nonce = uuid.uuid4().hex[:10]
    other = f"{agent.agent}-peer"
    shared = uuid.uuid4().hex
    old = [shared, *(uuid.uuid4().hex for _ in range(3))]
    # The peer logs the turn first, so this agent's copy is the newer one, the row a
    # FINAL read keeps. Its own idempotency key: the SDK's is derived from the thread
    # and msg id alone.
    await agent.call(
        "conversation.append",
        {
            "thread_id": tid,
            "msg_id": shared,
            "role": "user",
            "content": f"okapi rollout {nonce} turn 0",
        },
        agent_id=other,
        idempotency_key=uuid.uuid4().hex,
    )
    for i, mid in enumerate(old):
        role = "user" if i % 2 == 0 else "assistant"
        await agent.conversations.append(tid, mid, role, f"okapi rollout {nonce} turn {i}")
    await agent.conversations.append(tid, uuid.uuid4().hex, "user", f"okapi rollout {nonce} last")

    out = await agent.call(
        "conversation.compact", {"thread_id": tid, "keep_recent": 1, "min_to_compact": 2}
    )
    assert out["compacted"] is True, out

    mine = await agent.conversations.search(f"okapi rollout {nonce}", thread_id=tid)
    assert not {h["msg_id"] for h in mine["hits"]} & set(old), mine["hits"]
    theirs = await agent.conversations.search(
        f"okapi rollout {nonce}", thread_id=tid, agent_id=other
    )
    assert shared in {h["msg_id"] for h in theirs["hits"]}, theirs["hits"]


async def _log_under_two_agents(agent, tid: str, mid: str, mine: str, peers: str) -> None:
    """`agent` logs `mine`, then its peer logs `peers` under the same ids, so the
    peer's copy is the embedding row FINAL keeps."""
    for agent_id, content in ((None, mine), (f"{agent.agent}-peer", peers)):
        await agent.call(
            "conversation.append",
            {"thread_id": tid, "msg_id": mid, "role": "user", "content": content},
            user_id="u-1",
            agent_id=agent_id,
            idempotency_key=uuid.uuid4().hex,
        )


def _save_body(tid: str, mid: str, content: str) -> dict[str, str]:
    return {
        "conversation_id": tid,
        "message_id": mid,
        "role": "user",
        "content": content,
        "user_id": "u-1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("short_peer_row", [False, True], ids=["as-written", "earlier-build"])
async def test_saving_a_turn_another_agent_also_logged_indexes_it(
    agent, ch_client, short_peer_row: bool
) -> None:
    """Two agents that logged the identical turn share its embedding row. When the
    peer's copy holds that row, as this build writes it or with the shorter excerpt
    an earlier build wrote, saving the first agent's copy indexes it instead of
    refusing with EMBEDDING_KEY_CONFLICT."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    mid = uuid.uuid4().hex
    content = f"tapir handoff {uuid.uuid4().hex[:10]} " + "and the long tail " * 30
    await _log_under_two_agents(agent, tid, mid, content, content)
    if short_peer_row:
        ch_client.command(
            "ALTER TABLE loom.conversation_embeddings "
            "UPDATE content_excerpt = substringUTF8(content_excerpt, 1, 240) "
            "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String} "
            "AND msg_id = {mid:String} AND agent = {peer:String} SETTINGS mutations_sync = 2",
            parameters={
                "org": agent.org,
                "ns": agent.namespace,
                "tid": tid,
                "mid": mid,
                "peer": f"{agent.agent}-peer",
            },
        )

    out = await agent.call(
        "conversation.save_message",
        _save_body(tid, mid, content),
        idempotency_key=uuid.uuid4().hex,
    )
    assert out["indexed"] is True, out
    saved = await agent.call(
        "conversation.search_saved_messages", {"query": content[:60], "user_id": "u-1"}
    )
    assert mid in {h["message_id"] for h in saved["hits"]}, saved["hits"]


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_prefix", [0, 240, 2048], ids=["distinct", "240", "2048"])
async def test_saving_a_turn_whose_key_another_agent_indexes_differently_conflicts(
    agent, shared_prefix: int
) -> None:
    """A msg_id is unique per agent only. When a peer's different turn holds the
    shared embedding row, saving this agent's turn refuses with 409 rather than
    replace the peer's vector, also when the two turns share the first 240 or
    2,048 characters, the cuts an embedding row's excerpt holds."""
    from loom.errors import LoomError

    tid = f"thr-{uuid.uuid4().hex[:6]}"
    mid = uuid.uuid4().hex
    nonce = uuid.uuid4().hex[:10]
    head = (f"tapir {nonce} " + "shared opening words " * 120)[:shared_prefix]
    mine = f"{head}tapir mine {nonce}"
    await _log_under_two_agents(agent, tid, mid, mine, f"{head}tapir peer {nonce}")

    with pytest.raises(LoomError) as e:
        await agent.call(
            "conversation.save_message",
            _save_body(tid, mid, mine),
            idempotency_key=uuid.uuid4().hex,
        )
    assert e.value.status == 409, e.value.detail
    assert e.value.detail.get("code") == "EMBEDDING_KEY_CONFLICT", e.value.detail


@pytest.mark.asyncio
async def test_the_embedding_row_keeps_the_embedded_text_and_a_hit_shows_its_start(
    agent, ch_client
) -> None:
    """A long turn's embedding row keeps the 2,048 characters its vector was built
    from, which a re-embed reads; a search hit shows 200 characters around the match."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    nonce = uuid.uuid4().hex[:10]
    content = f"gazelle {nonce} " * 200  # about 3,800 characters, all on topic
    mid = uuid.uuid4().hex
    appended = await agent.conversations.append(tid, mid, "user", content)

    stored = ch_client.query(
        "SELECT msg_id, agent, thread_id, role, content_excerpt, embedding_dim > 0, "
        "tombstoned_at, user_id, run_id, embed_attempts, embed_last_error, embed_failed_at, "
        "embedding_model, toDateTime(ts) "
        "FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND msg_id = {mid:String}",
        parameters={"org": agent.org, "ns": agent.namespace, "mid": mid},
    ).result_rows
    [row] = [tuple(r) for r in stored]
    assert row[:12] == (
        mid,
        agent.agent,
        tid,
        "user",
        content[:2048],
        True,
        None,
        "-",
        "-",
        1,
        "",
        None,
    )
    # The model is the live embedder's: vector_search reads only rows of that model,
    # and the search below finds this one.
    assert row[12]
    # The row's time is the turn's, as append returned it.
    assert row[13].replace(tzinfo=None) == datetime.fromisoformat(
        appended["ts"].replace("Z", "+00:00")
    ).replace(tzinfo=None, microsecond=0)

    hits = await agent.conversations.search(f"gazelle {nonce}", thread_id=tid)
    [hit] = [h for h in hits["hits"] if h["msg_id"] == mid]
    assert hit["content_excerpt"] == " ".join(content.split())[:200] + "…"


@pytest.mark.asyncio
async def test_threads_offset_pages_neither_repeat_nor_drop_a_thread(agent) -> None:
    """Five threads walked two at a time: every thread appears on exactly one page."""
    tids = [f"thr-{uuid.uuid4().hex[:6]}" for _ in range(5)]
    for tid in tids:
        await agent.conversations.append(tid, uuid.uuid4().hex, "user", f"hello from {tid}")

    seen: list[str] = []
    for offset in range(0, 8, 2):
        page = await agent.call("conversation.threads", limit=2, offset=offset, agent="*")
        assert len(page["threads"]) <= 2
        seen.extend(t["thread_id"] for t in page["threads"])

    assert sorted(seen) == sorted(tids)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_turn", [True, False], ids=["same-turn", "different-turn"])
async def test_saving_a_key_another_user_owns_refuses_as_owner_mismatch(
    agent, same_turn: bool
) -> None:
    """Ownership is judged before the turn: a peer's row owned by another user
    refuses with owner_mismatch whether it holds this turn or a different one."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    mid = uuid.uuid4().hex
    nonce = uuid.uuid4().hex[:10]
    peers = f"tapir owned {nonce}"
    await agent.call(
        "conversation.append",
        {"thread_id": tid, "msg_id": mid, "role": "user", "content": peers},
        user_id="u-2",
        agent_id=f"{agent.agent}-peer",
        idempotency_key=uuid.uuid4().hex,
    )

    out = await agent.call(
        "conversation.save_message",
        _save_body(tid, mid, peers if same_turn else f"tapir mine {nonce}"),
        idempotency_key=uuid.uuid4().hex,
    )
    assert out["indexed"] is False, out
    assert out["reason"] == "owner_mismatch", out


@pytest.mark.asyncio
async def test_an_import_losing_a_key_to_a_peer_turn_in_flight_writes_nothing(
    agent, ch_client
) -> None:
    """A peer's different turn under the key whose vector is not written yet (its
    import still embedding) refuses the import with 409 before any row is stored."""
    from loom.errors import LoomError

    tid = f"thr-{uuid.uuid4().hex[:6]}"
    mid = uuid.uuid4().hex
    nonce = uuid.uuid4().hex[:10]
    peer = f"{agent.agent}-peer"
    await agent.call(
        "conversation.import",
        {"thread_id": tid, "msg_id": mid, "role": "user", "content": f"tapir peer {nonce}"},
        agent_id=peer,
        idempotency_key=uuid.uuid4().hex,
    )
    params = {"org": agent.org, "ns": agent.namespace, "tid": tid, "mid": mid}
    # The peer's turn as it stands while its vector is still being built.
    ch_client.command(
        "DELETE FROM loom.conversation_embeddings WHERE org = {org:String} "
        "AND namespace = {ns:String} AND thread_id = {tid:String} AND msg_id = {mid:String}",
        parameters=params,
    )

    with pytest.raises(LoomError) as e:
        await agent.call(
            "conversation.import",
            {"thread_id": tid, "msg_id": mid, "role": "user", "content": f"tapir mine {nonce}"},
            idempotency_key=uuid.uuid4().hex,
        )
    assert e.value.status == 409, e.value.detail
    assert e.value.detail.get("code") == "EMBEDDING_KEY_CONFLICT", e.value.detail
    rows = ch_client.query(
        "SELECT agent FROM loom.conversations WHERE org = {org:String} "
        "AND namespace = {ns:String} AND thread_id = {tid:String} AND msg_id = {mid:String}",
        parameters=params,
    ).result_rows
    assert [r[0] for r in rows] == [peer], rows


@pytest.mark.asyncio
async def test_a_save_losing_a_key_to_a_peer_turn_in_flight_writes_nothing(
    agent, ch_client
) -> None:
    """A save of a different turn while a peer's import is still embedding refuses
    with 409, so the import's vector, written next, takes the key it checked."""
    from loom.errors import LoomError

    tid = f"thr-{uuid.uuid4().hex[:6]}"
    mid = uuid.uuid4().hex
    nonce = uuid.uuid4().hex[:10]
    peer = f"{agent.agent}-peer"
    await agent.call(
        "conversation.import",
        {"thread_id": tid, "msg_id": mid, "role": "user", "content": f"tapir peer {nonce}"},
        agent_id=peer,
        idempotency_key=uuid.uuid4().hex,
    )
    params = {"org": agent.org, "ns": agent.namespace, "tid": tid, "mid": mid}
    # The peer's turn as it stands while its vector is still being built.
    ch_client.command(
        "DELETE FROM loom.conversation_embeddings WHERE org = {org:String} "
        "AND namespace = {ns:String} AND thread_id = {tid:String} AND msg_id = {mid:String}",
        parameters=params,
    )

    with pytest.raises(LoomError) as e:
        await agent.call(
            "conversation.save_message",
            _save_body(tid, mid, f"tapir mine {nonce}"),
            idempotency_key=uuid.uuid4().hex,
        )
    assert e.value.status == 409, e.value.detail
    assert e.value.detail.get("code") == "EMBEDDING_KEY_CONFLICT", e.value.detail
    for table in ("conversations", "conversation_embeddings"):
        rows = ch_client.query(
            f"SELECT agent FROM loom.{table} WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND thread_id = {tid:String} "
            "AND msg_id = {mid:String}",
            parameters=params,
        ).result_rows
        assert [r[0] for r in rows] == ([peer] if table == "conversations" else []), rows


@pytest.mark.asyncio
async def test_conversation_import_persists_ts_provenance_dedupes_and_enforces_retention(
    agent, control_plane_url: str, ch_client, mint_test_token
) -> None:
    """conversation.import stores historical ts + imported provenance, dedupes on replay,
    and rejects turns older than namespace retention with no message or embedding row."""
    import asyncio
    from datetime import UTC, timedelta

    ns_info = await agent.call("namespace.get", {})
    await _admin_post(
        mint_test_token,
        agent,
        control_plane_url,
        "namespace.register",
        {
            "org": agent.org,
            "namespace": agent.namespace,
            "owner_email": ns_info["owner_email"],
            "retention_days": 30,
        },
    )

    tid = f"imp-{uuid.uuid4().hex[:8]}"
    recent_ts = (datetime.now(UTC) - timedelta(days=5)).replace(microsecond=123000)
    imported = await agent.call(
        "conversation.import",
        {
            "thread_id": tid,
            "msg_id": "imp-1",
            "role": "user",
            "content": "imported historical turn",
            "ts": recent_ts.isoformat(),
            "source_class": "imported",
            "metadata": {"source_class": "observed"},
        },
        idempotency_key=uuid.uuid4().hex,
    )
    assert imported["stored"] is True
    assert imported["reason"] == ""

    thread = await agent.call("conversation.get", {"thread_id": tid, "include_messages": True})
    assert len(thread["messages"]) == 1
    msg = thread["messages"][0]
    assert msg["msg_id"] == "imp-1"
    assert msg["content"] == "imported historical turn"
    assert msg["metadata"]["source_class"] == "imported"
    got_ts = datetime.fromisoformat(msg["ts"].replace("Z", "+00:00"))
    if got_ts.tzinfo is None:
        got_ts = got_ts.replace(tzinfo=UTC)
    assert got_ts == recent_ts

    replayed = await agent.call(
        "conversation.import",
        {
            "thread_id": tid,
            "msg_id": "imp-1",
            "role": "user",
            "content": "imported historical turn",
            "ts": recent_ts.isoformat(),
            "source_class": "imported",
            "metadata": {"source_class": "observed"},
        },
        idempotency_key=uuid.uuid4().hex,
    )
    assert replayed["stored"] is True
    assert replayed["reason"] == "duplicate"

    expired_ts = datetime.now(UTC) - timedelta(days=60)
    expired = await agent.call(
        "conversation.import",
        {
            "thread_id": tid,
            "msg_id": "imp-expired",
            "role": "user",
            "content": "too old to keep",
            "ts": expired_ts.isoformat(),
            "source_class": "imported",
        },
        idempotency_key=uuid.uuid4().hex,
    )
    assert expired["stored"] is False
    assert expired["reason"] == "deleted"

    params = {"org": agent.org, "ns": agent.namespace, "tid": tid}
    msg_rows = ch_client.query(
        "SELECT msg_id FROM loom.conversations "
        "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String}",
        parameters=params,
    ).result_rows
    assert [r[0] for r in msg_rows] == ["imp-1"]

    # Overlapping concurrent imports of the same message ID must land one physical row.
    conc_payload = {
        "thread_id": tid,
        "msg_id": "imp-concurrent",
        "role": "user",
        "content": "concurrent import turn",
        "ts": recent_ts.isoformat(),
        "source_class": "imported",
    }
    res_a, res_b = await asyncio.gather(
        agent.call("conversation.import", conc_payload, idempotency_key=uuid.uuid4().hex),
        agent.call("conversation.import", conc_payload, idempotency_key=uuid.uuid4().hex),
    )
    assert res_a["stored"] is True and res_b["stored"] is True

    conc_rows = ch_client.query(
        "SELECT msg_id FROM loom.conversations "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND thread_id = {tid:String} AND msg_id = 'imp-concurrent'",
        parameters=params,
    ).result_rows
    assert [r[0] for r in conc_rows] == ["imp-concurrent"]

    emb_rows = ch_client.query(
        "SELECT msg_id FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String} "
        "AND tombstoned_at IS NULL AND embedding_dim > 0",
        parameters=params,
    ).result_rows
    assert sorted(r[0] for r in emb_rows) == ["imp-1", "imp-concurrent"]

    expired_emb_rows = ch_client.query(
        "SELECT count() FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String} "
        "AND msg_id = 'imp-expired'",
        parameters=params,
    ).result_rows
    assert expired_emb_rows[0][0] == 0


@pytest.mark.asyncio
async def test_undo_import_tombstones_its_batch_and_a_reimport_answers_deleted(
    agent, ch_client
) -> None:
    """`conversation.undo_import` tombstones one batch's turns and their vectors, a page
    per call until `more` is false. The other batch's turns and a turn appended to a
    shared thread read back with every field as before, a thread left with no turn loses
    its title and keeps its live row, and a re-import of an undone turn answers
    `deleted`."""
    from datetime import UTC, timedelta

    undone, kept = (f"imp_{uuid.uuid4().hex[:16]}" for _ in range(2))
    shared, only_undone, only_kept = (f"undo-{uuid.uuid4().hex[:8]}" for _ in range(3))
    start = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)

    def turn(tid: str, mid: str, batch: str, i: int) -> dict:
        return {
            "thread_id": tid,
            "msg_id": mid,
            "role": ("user", "assistant")[i % 2],
            "content": f"imported turn {mid} about the staging deploy",
            "ts": (start + timedelta(seconds=i)).isoformat(),
            "metadata": {"import_batch": batch, "source": "claude-code"},
        }

    turns = [
        turn(shared, "s-1", undone, 0),
        turn(shared, "s-2", kept, 1),
        turn(only_undone, "u-1", undone, 2),
        turn(only_undone, "u-2", undone, 3),
        turn(only_kept, "k-1", kept, 4),
    ]
    for body in turns:
        r = await agent.call("conversation.import", body, idempotency_key=uuid.uuid4().hex)
        assert (r["stored"], r["reason"]) == (True, ""), r
    appended = await agent.call(
        "conversation.append",
        {"thread_id": shared, "msg_id": "live-1", "role": "user", "content": "typed live"},
    )
    assert appended["stored"] is True

    # The rows the titler writes for recent threads, titled from their opening turns.
    for tid in (shared, only_undone):
        ch_client.command(
            "INSERT INTO loom.conversation_threads (org, namespace, agent, thread_id, title) "
            "VALUES ({org:String}, {ns:String}, {agent:String}, {tid:String}, {title:String})",
            parameters={
                "org": agent.org,
                "ns": agent.namespace,
                "agent": agent.agent,
                "tid": tid,
                "title": f"title of {tid}",
            },
        )

    params = {"org": agent.org, "ns": agent.namespace, "tids": [shared, only_undone, only_kept]}
    scope = (
        "FROM loom.conversations WHERE org = {org:String} AND namespace = {ns:String} "
        "AND thread_id IN {tids:Array(String)}"
    )

    def kept_rows() -> list[tuple]:
        return ch_client.query(
            f"SELECT * {scope} AND msg_id IN ('s-2', 'k-1', 'live-1') ORDER BY thread_id, msg_id",
            parameters=params,
        ).result_rows

    def live() -> list[str]:
        rows = ch_client.query(
            f"SELECT msg_id {scope} AND tombstoned_at IS NULL ORDER BY msg_id", parameters=params
        ).result_rows
        return [r[0] for r in rows]

    def live_vectors() -> list[str]:
        rows = ch_client.query(
            "SELECT msg_id FROM loom.conversation_embeddings FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND thread_id IN {tids:Array(String)} "
            "AND tombstoned_at IS NULL AND embedding_dim > 0 ORDER BY msg_id",
            parameters=params,
        ).result_rows
        return [r[0] for r in rows]

    async def messages(tid: str) -> list[dict]:
        got = await agent.call("conversation.get", {"thread_id": tid, "include_messages": True})
        return got["messages"]

    everything = ["k-1", "live-1", "s-1", "s-2", "u-1", "u-2"]
    before = kept_rows()
    before_shared = [m for m in await messages(shared) if m["msg_id"] != "s-1"]
    before_kept = await messages(only_kept)
    assert len(before) == 3 and len(before_shared) == 2 and len(before_kept) == 1
    titled = await agent.call("conversation.get", {"thread_id": only_undone})
    assert (titled["found"], titled["title"]) == (True, f"title of {only_undone}")
    assert live() == everything and live_vectors() == everything

    async def undo(dry_run: bool) -> dict:
        body = {"batch_id": undone, "dry_run": dry_run}
        return await agent.call("conversation.undo_import", body, idempotency_key=uuid.uuid4().hex)

    counted = await undo(dry_run=True)
    assert (counted["turns_removed"], counted["threads"], counted["more"]) == (3, 2, False)
    assert live() == everything

    removed, calls = 0, 0
    while True:
        r = await undo(dry_run=False)
        removed, calls = removed + r["turns_removed"], calls + 1
        if not r["more"]:
            break
        assert calls < 5, r
    assert removed == 3
    assert live() == ["k-1", "live-1", "s-2"]
    assert live_vectors() == ["k-1", "live-1", "s-2"]
    assert kept_rows() == before
    assert [m for m in await messages(shared) if m["msg_id"] != "s-1"] == before_shared
    assert await messages(only_kept) == before_kept
    assert [m["msg_id"] for m in await messages(shared)] == ["s-2", "live-1"]
    emptied = await agent.call("conversation.get", {"thread_id": only_undone})
    assert (emptied["found"], emptied["title"], emptied["msg_count"]) == (True, "", 0)
    kept_thread = await agent.call("conversation.get", {"thread_id": shared})
    assert (kept_thread["found"], kept_thread["title"]) == (True, f"title of {shared}")

    again = await undo(dry_run=False)
    assert (again["turns_removed"], again["threads"], again["more"]) == (0, 0, False)
    assert (await undo(dry_run=True))["turns_removed"] == 0

    reimported = await agent.call("conversation.import", turns[2], idempotency_key=uuid.uuid4().hex)
    assert (reimported["stored"], reimported["reason"]) == (False, "deleted")
    survivor = await agent.call("conversation.import", turns[1], idempotency_key=uuid.uuid4().hex)
    assert (survivor["stored"], survivor["reason"]) == (True, "duplicate")
    assert live() == ["k-1", "live-1", "s-2"]


@pytest.mark.asyncio
async def test_undo_import_blanks_the_title_a_stopped_call_left(agent, ch_client) -> None:
    """A call that stopped after its mutation leaves the title of the thread it emptied,
    and no page reaches that thread again. The next call blanks the title and the titler's
    refusal mark; every other field of the thread row reads back as before."""
    from datetime import UTC, timedelta

    batch = f"imp_{uuid.uuid4().hex[:16]}"
    tid = f"undo-{uuid.uuid4().hex[:8]}"
    ts = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0)
    body = {
        "thread_id": tid,
        "msg_id": "m-1",
        "role": "user",
        "content": "imported turn about the staging deploy",
        "ts": ts.isoformat(),
        "metadata": {"import_batch": batch, "source": "claude-code"},
    }
    r = await agent.call("conversation.import", body, idempotency_key=uuid.uuid4().hex)
    assert (r["stored"], r["reason"]) == (True, ""), r
    params = {"org": agent.org, "ns": agent.namespace, "agent": agent.agent, "tid": tid}
    ch_client.command(
        "INSERT INTO loom.conversation_threads (org, namespace, agent, thread_id, title, "
        "metadata, run_id, user_id, created_at, updated_at) VALUES ({org:String}, "
        "{ns:String}, {agent:String}, {tid:String}, 'title of the thread', "
        "'{\"k\": 1, \"title_refused\": true}', 'run-1', 'u-1', "
        "toDateTime('2026-01-02 03:04:05'), toDateTime('2026-01-03 00:00:00'))",
        parameters=params,
    )
    # What the stopped call's waited mutation left: its turn tombstoned, the title kept.
    ch_client.command(
        "ALTER TABLE loom.conversations UPDATE tombstoned_at = now() "
        "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String} "
        "SETTINGS mutations_sync = 2",
        parameters=params,
    )

    def thread_row() -> list[tuple]:
        return ch_client.query(
            "SELECT org, namespace, agent, thread_id, title, metadata, run_id, user_id, "
            "created_at, tombstoned_at FROM loom.conversation_threads FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String}",
            parameters=params,
        ).result_rows

    [before] = thread_row()
    dry = {"batch_id": batch, "dry_run": True}
    r = await agent.call("conversation.undo_import", dry, idempotency_key=uuid.uuid4().hex)
    assert (r["turns_removed"], r["threads"], r["more"]) == (0, 1, False)  # the title left
    assert thread_row() == [before]
    r = await agent.call(
        "conversation.undo_import", {"batch_id": batch}, idempotency_key=uuid.uuid4().hex
    )
    assert (r["turns_removed"], r["threads"], r["more"]) == (0, 1, False)
    assert thread_row() == [(*before[:4], "", '{"k": 1}', *before[6:])]
    again = await agent.call(
        "conversation.undo_import", {"batch_id": batch}, idempotency_key=uuid.uuid4().hex
    )
    assert (again["turns_removed"], again["threads"], again["more"]) == (0, 0, False)
    r = await agent.call("conversation.undo_import", dry, idempotency_key=uuid.uuid4().hex)
    assert (r["turns_removed"], r["threads"], r["more"]) == (0, 0, False)


@pytest.mark.asyncio
async def test_import_reply_carries_indexed(agent, ch_client) -> None:
    """Each import reply says whether its turn holds a search vector, and why not; a
    re-sent import reports the vector it found."""
    from datetime import UTC, timedelta

    tid = f"idx-{uuid.uuid4().hex[:8]}"
    ts = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    api_key = "sk-" + "proj-" + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    turns = {
        "plain": ("user", "the deploy moved to friday"),
        "system": ("system", "compaction summary of the thread"),
        "secret": ("user", f"for the nightly export use the key {api_key}"),
    }

    async def send(msg_id: str) -> dict:
        role, content = turns[msg_id]
        body = {"thread_id": tid, "msg_id": msg_id, "role": role, "content": content, "ts": ts}
        return await agent.call("conversation.import", body, idempotency_key=uuid.uuid4().hex)

    def vector_reply(r: dict) -> tuple:
        return (r["stored"], r["reason"], r["indexed"], r["not_indexed"])

    assert vector_reply(await send("plain")) == (True, "", True, "")
    assert vector_reply(await send("system")) == (True, "", False, "role")
    assert vector_reply(await send("secret")) == (True, "", False, "high_sensitivity")
    assert vector_reply(await send("plain")) == (True, "duplicate", True, "")
    assert vector_reply(await send("system")) == (True, "duplicate", False, "role")

    rows = ch_client.query(
        "SELECT msg_id FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = {tid:String} "
        "AND tombstoned_at IS NULL AND embedding_dim > 0",
        parameters={"org": agent.org, "ns": agent.namespace, "tid": tid},
    ).result_rows
    assert [r[0] for r in rows] == ["plain"]


@pytest.mark.asyncio
async def test_an_exact_error_code_is_found_by_its_words_with_a_ref(agent) -> None:
    """The words ranking finds a turn by an identifier the embedding may not carry, and
    a phrase keeps only the turns holding its words in order."""
    tid = f"thr-{uuid.uuid4().hex[:6]}"
    code = f"ECONNRESET{uuid.uuid4().hex[:6]}"
    await agent.conversations.append(tid, uuid.uuid4().hex, "user", "deploy the proxy")
    await agent.conversations.append(
        tid, uuid.uuid4().hex, "assistant", f"the deploy failed with {code} twice"
    )

    async def search(**body: object) -> list[dict]:
        payload = {**agent.conversations._identity(None), "top_k": 5, **body}
        out = await agent.transport.post("/v1/conversation.search", payload)
        return out["hits"]

    [hit] = await search(query=code, search_mode="lexical")
    assert (hit["ref"], hit["said"], hit["match"]) == (f"session:{tid}#2", "assistant", "lexical")
    assert code in hit["content_excerpt"]
    assert [h["ref"] for h in await search(phrase=f"failed with {code}")] == [hit["ref"]]
    assert await search(phrase=f"{code} failed") == []
