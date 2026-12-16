"""Session search against live ClickHouse on a part that has no text index, as a part
written before the index existed: it is read by scan and ranks the same.

Skips cleanly when LOOM_CH_HOST is unset. The turns sit in a partition of their own
(March 2003), whose index the test clears and builds again.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

ORG = "itest-org"
PARTITION = "200303"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _search(namespace: str, **kw: Any) -> list[tuple[str, str]]:
    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app.conversations import handle_conversation_search

    out = await handle_conversation_search(
        ConversationSearchInput(
            org=ORG,
            namespace=namespace,
            agent="*",
            namespace_scope="this",
            since=datetime(2003, 3, 1, tzinfo=UTC),
            until=datetime(2003, 3, 31, tzinfo=UTC),
            **kw,
        )
    )
    return [(h.ref, h.match) for h in out.hits]


@pytest.mark.asyncio
async def test_a_part_without_the_text_index_ranks_the_same(ch: Any) -> None:
    namespace = f"itest-session-unindexed-{uuid.uuid4().hex[:12]}"
    texts = [
        "the proxy dropped the connection",
        "connection reset by peer, ECONNRESET again",
        "lunch at noon",
    ]
    await ch.insert(
        "loom.conversations",
        [
            {
                "org": ORG,
                "namespace": namespace,
                "agent": "a",
                "thread_id": "t1",
                "msg_id": f"m{i}",
                "role": "user",
                "content": text,
                "ts": datetime(2003, 3, 10, 12, i, tzinfo=UTC),
            }
            for i, text in enumerate(texts)
        ],
    )
    asks = [
        {"query": "connection", "search_mode": "lexical"},
        {"query": "econnreset connection", "search_mode": "lexical"},
        {"phrase": "connection reset"},
    ]
    indexed = [await _search(namespace, **ask) for ask in asks]
    assert indexed == [
        # equal scores: the newer turn first
        [("session:t1#2", "lexical"), ("session:t1#1", "lexical")],
        # neither word is rare in three turns: a turn holding both
        [("session:t1#2", "lexical")],
        [("session:t1#2", "lexical")],
    ]
    await ch.execute(
        f"ALTER TABLE loom.conversations CLEAR INDEX content_text IN PARTITION {PARTITION} "
        "SETTINGS mutations_sync = 2"
    )
    try:
        assert [await _search(namespace, **ask) for ask in asks] == indexed
    finally:
        await ch.execute(
            f"ALTER TABLE loom.conversations MATERIALIZE INDEX content_text "
            f"IN PARTITION {PARTITION} SETTINGS mutations_sync = 2"
        )
