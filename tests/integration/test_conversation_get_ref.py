"""conversation.get {ref} against live ClickHouse: the turns around a search hit's turn,
numbered as session search numbers them, from a recorded session and from one kept only as
extraction evidence. Skips cleanly when LOOM_CH_HOST is unset."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

ORG = "itest-org"
TURNS = 50
# A word only turn 41 of each session holds, so a search finds that turn alone.
WORD, AT = "quokkaridge", 41


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


def _text(turn: int) -> str:
    return f"turn {turn} of the cache layer redesign" + (f" {WORD}" if turn == AT else "")


async def _record(
    ch: Any, namespace: str, session: str, deleted: range | set[int] = range(0)
) -> None:
    """A recorded session of TURNS turns a second apart; the `deleted` turns are deleted."""
    start = datetime.now(UTC) - timedelta(days=1)
    gone = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await ch.insert(
        "loom.conversations",
        [
            {
                "org": ORG,
                "namespace": namespace,
                "agent": "a",
                "thread_id": session,
                "msg_id": f"m{k}",
                "role": "user" if k % 2 else "assistant",
                "content": _text(k),
                "ts": start + timedelta(seconds=k),
                "tombstoned_at": gone if k in deleted else None,
            }
            for k in range(1, TURNS + 1)
        ],
    )


async def _keep(ch: Any, namespace: str, session: str) -> None:
    """A session kept only as evidence, as extraction keeps it: windows of ten messages, the
    second repeating the first's last turn."""
    start = datetime.now(UTC) - timedelta(days=1)
    rows = []
    for window_start in range(1, TURNS + 1, 10):
        written = start + timedelta(minutes=window_start)
        window = range(max(1, window_start - 1), min(TURNS, window_start + 9) + 1)
        for index, k in enumerate(window):
            rows.append(
                {
                    "evidence_id": str(uuid.uuid4()),
                    "org": ORG,
                    "namespace": namespace,
                    "agent": "a",
                    "session_id": session,
                    "role": "user" if k % 2 else "assistant",
                    "content": _text(k),
                    "content_sha256": hashlib.sha256(_text(k).encode()).hexdigest(),
                    "observed_at": start + timedelta(seconds=k),
                    "created_at": written,
                    "metadata": json.dumps({"index": index}),
                }
            )
    await ch.insert("loom.memory_evidence", rows)


async def _search_ref(namespace: str, session: str) -> str:
    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app.conversations import handle_conversation_search

    out = await handle_conversation_search(
        ConversationSearchInput(
            org=ORG,
            namespace=namespace,
            agent="*",
            query=WORD,
            search_mode="lexical",
            namespace_scope="this",
        )
    )
    return next(h.ref for h in out.hits if h.thread_id == session)


async def _get(namespace: str, ref: str, window: int = 3) -> Any:
    from server.knowledge.api.models_conversations import ConversationGetInput
    from server.knowledge.app.conversations import handle_conversation_get

    return await handle_conversation_get(
        ConversationGetInput(org=ORG, namespace=namespace, agent="*", ref=ref, window=window)
    )


@pytest.mark.asyncio
async def test_a_hits_ref_reads_three_turns_each_side_from_either_source(ch: Any) -> None:
    namespace = f"itest-get-ref-{uuid.uuid4().hex[:12]}"
    recorded, kept = f"c-{uuid.uuid4().hex[:8]}", f"e-{uuid.uuid4().hex[:8]}"
    await _record(ch, namespace, recorded)
    await _keep(ch, namespace, kept)
    for session, source in ((recorded, "conversation"), (kept, "evidence")):
        ref = await _search_ref(namespace, session)
        assert ref == f"session:{session}#{AT}"
        out = await _get(namespace, ref)
        assert out.found and (out.source, out.namespace) == (source, namespace)
        assert out.msg_count == TURNS
        assert [t.ref for t in out.turns] == [f"session:{session}#{n}" for n in range(38, 45)]
        assert [t.content for t in out.turns] == [_text(n) for n in range(38, 45)]
        assert [t.said for t in out.turns][:2] == ["assistant", "user"]


@pytest.mark.asyncio
async def test_a_deleted_session_and_a_deleted_turn_answer_as_missing(ch: Any) -> None:
    namespace = f"itest-get-ref-{uuid.uuid4().hex[:12]}"
    gone, live = f"c-{uuid.uuid4().hex[:8]}", f"c-{uuid.uuid4().hex[:8]}"
    await _record(ch, namespace, gone, deleted=range(1, TURNS + 1))
    await _record(ch, namespace, live, deleted={5})
    assert not (await _get(namespace, f"session:{gone}#3")).found
    assert not (await _get(namespace, f"session:{live}#5")).found
    # the others keep their numbers
    out = await _get(namespace, f"session:{live}#4", window=2)
    assert [t.ref for t in out.turns] == [f"session:{live}#{n}" for n in (2, 3, 4, 6)]
    assert not (await _get(namespace, f"session:never-{uuid.uuid4().hex[:6]}#1")).found
