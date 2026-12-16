"""Session recall over a seeded history: 500 sessions of 10 turns, half recorded as
conversations and half kept as extraction evidence only, against live ClickHouse.

Each session is about one of 25 topics. A turn holds four common words (each in about 40% of
the turns, so never rare), the word `the`, and two of its topic's four words (each in about
2% of the turns). Skips cleanly when LOOM_CH_HOST is unset. Each test seeds its own
namespace, so the word statistics are its own.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

ORG = "itest-org"
COMMON = ["update", "change", "test", "code", "function", "error", "file", "run", "check", "value"]
TOPICS = [
    ["kafka", "consumer", "offset", "rebalance"],
    ["invoice", "stripe", "refund", "ledger"],
    ["oauth", "saml", "okta", "login"],
    ["elastic", "analyzer", "stemming", "synonyms"],
    ["jenkins", "pipeline", "artifact", "runner"],
    ["kubernetes", "helm", "ingress", "pod"],
    ["postgres", "vacuum", "replica", "migration"],
    ["react", "hooks", "redux", "component"],
    ["android", "gradle", "kotlin", "emulator"],
    ["smtp", "bounce", "template", "mailer"],
    ["redis", "eviction", "ttl", "memcached"],
    ["paypal", "checkout", "webhook", "payout"],
    ["terraform", "module", "provider", "bucket"],
    ["prometheus", "grafana", "alert", "dashboard"],
    ["fluentd", "logstash", "shipper", "parser"],
    ["rabbitmq", "exchange", "binding", "dlq"],
    ["graphql", "resolver", "mutation", "schema"],
    ["blobstore", "multipart", "upload", "presigned"],
    ["pdf", "render", "fonts", "pagination"],
    ["locale", "translation", "plural", "gettext"],
    ["tensorflow", "embedding", "training", "gpu"],
    ["geojson", "polygon", "tiles", "mapbox"],
    ["ffmpeg", "transcode", "bitrate", "codec"],
    ["websocket", "presence", "typing", "room"],
    ["cron", "backfill", "dag", "airflow"],
]
SESSIONS, TURNS = 500, 10
# Sessions below this are recorded conversations; the rest are kept evidence only.
RECORDED = 250
# A recorded turn longer than the embedded prefix, whose decision sits past it.
LONG_SESSION, LONG_TURN = "c-17", 3
DECISION = "we chose a bluegreen rollout with canary gating"
ONCE_RECORDED, ONCE_KEPT = ("c-42", 6, "inc48213"), ("e-301", 2, "inc77125")

# Ordinary first prompts of a coding task. Most share at most one topic word with the
# history, or two words of different topics, which no turn holds together; the kafka prompt
# names two words of one topic and is about a past session.
ORDINARY_PROMPTS = [
    "add a dark mode toggle to the settings page",
    "fix the flaky test in the date parser",
    "rename the kafka topic in the readme",
    "write a changelog entry for the release",
    "the kafka consumer lags behind after a deploy",
    "bump the react version and fix the build",
    "add pagination to the users endpoint",
    "why is the docker image so large",
    "move the helm chart values to the new format",
    "add a redis health check",
    "translate the error messages to german",
    "set up stripe for the new pricing page",
    "make the grafana panel show weekly totals",
    "store avatars behind presigned links",
    "the oauth callback returns a blank page",
    "speed up the postgres query for the dashboard",
    "add typing indicators to the mobile app",
    "write a script that cleans old log files",
    "add a cron job that sends the weekly mailer",
    "document how to run the terraform plan locally",
]
CUE_PROMPTS = json.loads(
    (Path(__file__).parent / "fixtures" / "history_cue_injection.json").read_text()
)["prompts"]


def _text(session: int, turn: int) -> str:
    topic = TOPICS[session % len(TOPICS)]
    common = [COMMON[(session + turn + k) % len(COMMON)] for k in range(4)]
    words = [common[0], "the", topic[turn % 4], common[1], topic[(turn + 1) % 4], *common[2:]]
    return " ".join(words)


def _history() -> list[tuple[str, int, str]]:
    """(session id, turn, text) of every seeded turn."""
    turns = []
    for i in range(SESSIONS):
        sid = f"c-{i}" if i < RECORDED else f"e-{i}"
        for j in range(TURNS):
            text = _text(i, j)
            if (sid, j) == (LONG_SESSION, LONG_TURN):
                text = " ".join(COMMON[k % len(COMMON)] for k in range(400)) + " " + DECISION
            for once_sid, once_turn, word in (ONCE_RECORDED, ONCE_KEPT):
                if (sid, j) == (once_sid, once_turn):
                    text += f" ticket {word} caused it"
            turns.append((sid, j, text))
    return turns


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _seed(ch: Any, namespace: str, turns: list[tuple[str, int, str]]) -> None:
    """Recorded turns to the conversations, the rest to the evidence (a `both-` session to
    both), said over the last two days; the long turn's embedding holds its first characters
    only, as the writer's."""
    from server.embedding import get_embedder
    from server.knowledge.domain.conversations import EMBEDDED_EXCERPT_CHARS

    start = datetime.now(UTC) - timedelta(days=2)
    recorded, kept = [], []
    for n, (sid, j, text) in enumerate(turns):
        at = start + timedelta(seconds=n)
        role = "user" if j % 2 == 0 else "assistant"
        base = {"org": ORG, "namespace": namespace, "agent": "a", "role": role, "content": text}
        if sid.startswith("c-") or sid.startswith("both-"):
            recorded.append({**base, "thread_id": sid, "msg_id": f"m{j}", "ts": at})
        if not sid.startswith("c-"):
            kept.append(
                {
                    **base,
                    "evidence_id": str(uuid.uuid4()),
                    "session_id": sid,
                    "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "observed_at": at,
                    "created_at": at,
                    "metadata": json.dumps({"index": j}),
                }
            )
    await ch.insert("loom.conversations", recorded)
    if kept:
        await ch.insert("loom.memory_evidence", kept)
    long_turn = [t for sid, j, t in turns if (sid, j) == (LONG_SESSION, LONG_TURN)]
    if not long_turn:
        return
    embedder = get_embedder()
    long_text = long_turn[0]
    vector = await embedder.embed(long_text[:EMBEDDED_EXCERPT_CHARS])
    await ch.insert(
        "loom.conversation_embeddings",
        [
            {
                "org": ORG,
                "namespace": namespace,
                "agent": "a",
                "thread_id": LONG_SESSION,
                "msg_id": f"m{LONG_TURN}",
                "role": "assistant",
                "content_excerpt": long_text[:EMBEDDED_EXCERPT_CHARS],
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "ts": start,
            }
        ],
    )


@pytest.fixture
async def seeded(ch: Any) -> str:
    namespace = f"itest-session-recall-{uuid.uuid4().hex[:12]}"
    await _seed(ch, namespace, _history())
    return namespace


async def _search(namespace: str, **kw: Any) -> Any:
    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app.conversations import handle_conversation_search

    return await handle_conversation_search(
        ConversationSearchInput(
            org=ORG, namespace=namespace, agent="*", namespace_scope="this", **kw
        )
    )


async def _conversations_section(namespace: str, prompt: str, *, cue: bool) -> str:
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    out = await handle_context_pack(
        ContextPackInput(
            org=ORG,
            namespace=namespace,
            agent="a",
            query=prompt,
            include_conversations=True,
            history_cue=cue,
            only_sections=["conversations"],
        )
    )
    return out.sections.get("conversations", "")


@pytest.mark.asyncio
async def test_a_once_only_word_ranks_its_turn_first_from_either_source(seeded: str) -> None:
    for sid, turn, word in (ONCE_RECORDED, ONCE_KEPT):
        out = await _search(seeded, query=f"{word} caused", search_mode="lexical")
        first = out.hits[0]
        assert (first.thread_id, first.ref) == (sid, f"session:{sid}#{turn + 1}")
        assert first.source == ("conversation" if sid.startswith("c-") else "evidence")


@pytest.mark.asyncio
async def test_a_decision_past_the_embedded_prefix_is_found_by_its_words(seeded: str) -> None:
    query = "bluegreen rollout canary gating"
    hybrid = await _search(seeded, query=query, search_mode="hybrid")
    assert hybrid.hits[0].ref == f"session:{LONG_SESSION}#{LONG_TURN + 1}"
    # its embedding holds only the filler before it
    semantic = await _search(seeded, query=query, search_mode="semantic")
    assert all(h.thread_id != LONG_SESSION for h in semantic.hits)


@pytest.mark.asyncio
async def test_one_source_per_session(ch: Any) -> None:
    namespace = f"itest-session-recall-{uuid.uuid4().hex[:12]}"
    said = "the zebrafish fixture moved to the shared bucket"
    await _seed(
        ch,
        namespace,
        [*_history()[:20], ("both-1", 0, said), ("e-kept", 0, said)],
    )
    out = await _search(namespace, query="zebrafish", search_mode="lexical")
    assert sorted((h.thread_id, h.source) for h in out.hits) == [
        ("both-1", "conversation"),
        ("e-kept", "evidence"),
    ]


@pytest.mark.asyncio
async def test_no_cue_precision(seeded: str) -> None:
    injected = [
        prompt
        for prompt in ORDINARY_PROMPTS
        if await _conversations_section(seeded, prompt, cue=False)
    ]
    assert len(injected) <= 2, injected
    # the gate still admits a prompt about a past session
    assert "the kafka consumer lags behind after a deploy" in injected


@pytest.mark.asyncio
async def test_cue_words_alone_inject_nothing(seeded: str) -> None:
    assert len(CUE_PROMPTS) == 10
    for prompt in CUE_PROMPTS:
        assert await _conversations_section(seeded, prompt, cue=True) == "", prompt
