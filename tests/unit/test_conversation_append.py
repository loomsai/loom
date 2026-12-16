"""conversation.append's embedding row, and what append and import reply about the
turn's search vector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.unit._fake_credentials import OPENAI_KEY


@pytest.fixture(autouse=True)
def _saved_write_leases(monkeypatch):
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)


def _patch_append(monkeypatch, *, append, embed):
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    async def enabled(org, ns, **k):
        return True

    written = False

    async def record(*a, **k):
        nonlocal written
        await append(*a, **k)
        written = True

    async def exists(*a, **k):
        return written

    rows: list[dict] = []

    async def fake_insert_embedding(row, **k):
        rows.append(row)

    async def recheck(*a, **k):
        return None

    class _Embedder:
        model_name = "fake"
        dim = 3

        async def embed(self, text):
            return await embed(text)

        async def embed_many(self, texts):
            return [await embed(text) for text in texts]

    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", exists)
    monkeypatch.setattr(conversation_repo, "append", record)
    monkeypatch.setattr(conversation_repo, "insert_embedding", fake_insert_embedding)
    monkeypatch.setattr(conversation_repo, "tombstone_embedding_if_message_gone", recheck)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", recheck)
    monkeypatch.setattr(h, "get_embedder", lambda: _Embedder())
    return h, rows


def _turn(content: str = "hi"):
    from server.knowledge.api.models_conversations import ConversationAppendInput

    return ConversationAppendInput(
        org="dev",
        namespace="x",
        agent="a",
        thread_id="t",
        msg_id="m4",
        role="user",
        content=content,
    )


@pytest.mark.asyncio
async def test_the_embedding_row_keeps_the_text_its_vector_was_built_from(monkeypatch) -> None:
    """A re-embed rebuilds a conversation vector from `content_excerpt`, so the row
    holds the text append embedded, not the shorter excerpt a hit shows."""
    embedded: list[str] = []

    async def ok_append(*a, **k):
        return None

    async def embed(text):
        embedded.append(text)
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    content = "a" * 300 + " the deploy moved to friday " + "b" * 3000
    await h.handle_conversation_append(_turn(content))
    [row] = rows
    assert embedded == [content[:2048]]
    assert row["content_excerpt"] == content[:2048]


@pytest.mark.asyncio
async def test_a_failed_message_insert_stores_no_embedding(monkeypatch) -> None:
    """The embedding row is written only once the message row landed: a failed
    insert leaves no turn that search returns and the transcript does not hold."""

    async def failing_append(*a, **k):
        raise RuntimeError("insert failed")

    async def embed(text):
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=failing_append, embed=embed)
    with pytest.raises(RuntimeError):
        await h.handle_conversation_append(_turn())
    assert rows == []


@pytest.mark.asyncio
async def test_a_failed_embed_stores_the_row_with_its_error(monkeypatch) -> None:
    async def ok_append(*a, **k):
        return None

    async def embed(text):
        raise RuntimeError("embedder down")

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    out = await h.handle_conversation_append(_turn())
    assert (out.stored, out.indexed, out.not_indexed) == (True, False, "embed_failed")
    [row] = rows
    assert (row["embedding"], row["embedding_dim"], row["embed_attempts"]) == ([], 0, 0)
    assert row["embed_last_error"] == "RuntimeError: embedder down"
    assert row["embed_failed_at"] is not None
    assert (row["content_excerpt"], row["embedding_model"]) == ("hi", "fake")


@pytest.mark.asyncio
async def test_a_turn_holding_a_credential_is_stored_without_an_embedding_row(monkeypatch) -> None:
    """The message is stored as written; it gets no embedding row and its text never
    reaches the embedder, so conversation.search never ranks it."""
    stored: list = []

    async def ok_append(row, *a, **k):
        stored.append(row)

    async def embed(text):
        raise AssertionError("a credential turn must not reach the embedder")

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    out = await h.handle_conversation_append(_turn(f"my key is {OPENAI_KEY}, keep it safe"))
    assert (out.reason, out.indexed, out.not_indexed) == ("", False, "high_sensitivity")
    assert [r.content for r in stored] == [f"my key is {OPENAI_KEY}, keep it safe"]
    assert rows == []


@pytest.mark.asyncio
async def test_a_large_turn_is_checked_for_a_credential_off_the_event_loop(monkeypatch) -> None:
    """A turn can be megabytes long; checking it on the event loop would stall every
    other request on the replica."""
    import asyncio

    async def ok_append(*a, **k):
        return None

    async def embed(text):
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    checked_in_thread: list[int] = []
    to_thread = asyncio.to_thread

    async def recording_to_thread(fn, *args, **kwargs):
        if fn is h.reads_high:
            checked_in_thread.append(len(args[0]))
        return await to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(h.asyncio, "to_thread", recording_to_thread)
    content = "log line\n" * 400_000
    await h.handle_conversation_append(_turn(content))
    assert checked_in_thread == [len(content)]
    assert len(rows) == 1


# What append and import reply about the turn's search vector (`indexed`, `not_indexed`).

_NOW = datetime(2026, 7, 1, 12, 0, 0)


class _MemoryStore:
    """The conversation store calls append and import make, held in memory: message rows,
    the msg_ids a delete tombstoned, and embedding rows, the newest embedding row of a key
    winning as under FINAL."""

    def __init__(self) -> None:
        self.logging_on = True
        self.retention_days = 0
        self.messages: list = []
        self.tombstoned: set[str] = set()
        self.embeddings: list[dict] = []

    async def namespace_logging_enabled(self, org, ns, **k):
        return self.logging_on

    def _turn(self, agent, thread_id, msg_id) -> list:
        return [
            m
            for m in self.messages
            if (m.agent, m.thread_id, m.msg_id) == (agent, thread_id, msg_id)
        ]

    async def message_exists(self, org, ns, agent, thread_id, msg_id, *, live_only=False, **k):
        if live_only and msg_id in self.tombstoned:
            return False
        return bool(self._turn(agent, thread_id, msg_id))

    async def append(self, row, **k):
        self.messages.append(row)

    async def message_state(self, org, ns, agent, thread_id, msg_id, *, user_id, **k):
        from server.knowledge.store.conversations import StoredMessage

        rows = self._turn(agent, thread_id, msg_id)
        if not rows:
            return None
        row = rows[-1]
        return StoredMessage(
            role=row.role,
            content=row.content,
            user_id=row.user_id,
            run_id=row.run_id,
            ts=row.ts,
            owners=(row.user_id,),
            tombstoned=msg_id in self.tombstoned,
            unsaved=1,
        )

    async def embedding_state(self, org, ns, agent, thread_id, msg_id, *, embedding_model, **k):
        from server.knowledge.store.conversations import StoredEmbedding

        key = (thread_id, msg_id, embedding_model)
        rows = [
            e for e in self.embeddings if (e["thread_id"], e["msg_id"], e["embedding_model"]) == key
        ]
        vectors = 1 if rows and rows[-1]["embedding_dim"] > 0 else 0
        return StoredEmbedding(
            current=vectors,
            unsaved=0,
            foreign=0,
            key_current=vectors,
            version_ts=rows[-1]["ts"] if rows else None,
        )

    async def insert_embedding(self, row, **k):
        self.embeddings.append(row)

    async def nothing(self, *a, **k):
        return None


class _SwitchableEmbedder:
    model_name = "fake"
    dim = 3

    def __init__(self) -> None:
        self.down = False
        self.texts: list[str] = []

    async def embed_many(self, texts):
        self.texts.extend(texts)
        if self.down:
            raise RuntimeError("embedder down")
        return [[0.1, 0.2, 0.3] for _ in texts]


@pytest.fixture
def store(monkeypatch):
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    s = _MemoryStore()
    for name in (
        "namespace_logging_enabled",
        "message_exists",
        "append",
        "message_state",
        "embedding_state",
        "insert_embedding",
    ):
        monkeypatch.setattr(conversation_repo, name, getattr(s, name))
    monkeypatch.setattr(conversation_repo, "tombstone_embedding_if_message_gone", s.nothing)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", s.nothing)

    async def retention(org, ns):
        return s.retention_days

    monkeypatch.setattr(h, "_conversation_retention_days", retention)
    monkeypatch.setattr(h, "naive_utc_now", lambda: _NOW)
    return s


@pytest.fixture
def embedder(monkeypatch):
    from server.knowledge.app import conversations as h

    e = _SwitchableEmbedder()
    monkeypatch.setattr(h, "get_embedder", lambda: e)
    return e


def _import(content: str = "the deploy moved to friday", *, role: str = "user", days_ago: int = 5):
    from server.knowledge.api.models_conversations import ConversationImportInput

    return ConversationImportInput(
        org="dev",
        namespace="x",
        agent="a",
        thread_id="t",
        msg_id="m1",
        role=role,
        content=content,
        ts=_NOW.replace(tzinfo=UTC) - timedelta(days=days_ago),
    )


def _vector_reply(out) -> tuple:
    return (out.stored, out.reason, out.indexed, out.not_indexed)


@pytest.mark.asyncio
async def test_append_reports_indexed(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "", True, "")
    [row] = store.embeddings
    assert row["embedding_dim"] == 3


@pytest.mark.asyncio
async def test_import_embed_failure_reports_not_indexed(store, embedder) -> None:
    """The turn is stored with a vectorless embedding row, and the reply says so."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    out = await h.handle_conversation_import(_import())
    assert _vector_reply(out) == (True, "", False, "embed_failed")
    assert len(store.messages) == 1
    [row] = store.embeddings
    assert (row["embedding_dim"], row["embed_last_error"]) == (0, "RuntimeError: embedder down")


@pytest.mark.asyncio
async def test_import_high_sensitivity_reports_not_indexed(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    out = await h.handle_conversation_import(_import(f"my key is {OPENAI_KEY}, keep it safe"))
    assert _vector_reply(out) == (True, "", False, "high_sensitivity")
    assert len(store.messages) == 1
    assert (store.embeddings, embedder.texts) == ([], [])


@pytest.mark.asyncio
async def test_import_system_turn_reports_role(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    out = await h.handle_conversation_import(_import("compaction summary", role="system"))
    assert _vector_reply(out) == (True, "", False, "role")
    assert len(store.messages) == 1
    assert (store.embeddings, embedder.texts) == ([], [])


@pytest.mark.asyncio
async def test_replayed_import_reembeds_and_reports_indexed(store, embedder) -> None:
    """Re-sending an import whose embed failed embeds the stored turn again; a later
    re-send finds that vector and embeds nothing."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    first = await h.handle_conversation_import(_import())
    assert _vector_reply(first) == (True, "", False, "embed_failed")

    embedder.down = False
    replayed = await h.handle_conversation_import(_import())
    assert _vector_reply(replayed) == (True, "duplicate", True, "")
    assert embedder.texts == ["the deploy moved to friday"] * 2
    assert [e["embedding_dim"] for e in store.embeddings] == [0, 3]

    again = await h.handle_conversation_import(_import())
    assert _vector_reply(again) == (True, "duplicate", True, "")
    assert len(embedder.texts) == 2
    assert len(store.messages) == 1


@pytest.mark.asyncio
async def test_replayed_import_of_an_unembedded_turn_reports_why(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    await h.handle_conversation_import(_import("compaction summary", role="system"))
    out = await h.handle_conversation_import(_import("compaction summary", role="system"))
    assert _vector_reply(out) == (True, "duplicate", False, "role")


@pytest.mark.asyncio
async def test_append_duplicate_reports_the_stored_vector(store, embedder) -> None:
    """A re-sent append writes and embeds nothing; its reply reads the stored vector."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    embedder.down = False
    failed = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(failed) == (True, "duplicate", False, "embed_failed")

    store.embeddings[0] = {**store.embeddings[0], "embedding_dim": 3}
    embedded = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(embedded) == (True, "duplicate", True, "")
    assert len(embedder.texts) == 1
    assert len(store.messages) == 1


@pytest.mark.asyncio
async def test_not_stored_is_not_indexed(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    store.logging_on = False
    off = await h.handle_conversation_import(_import())
    assert _vector_reply(off) == (False, "logging_disabled", False, "")

    store.logging_on = True
    store.retention_days = 30
    too_old = await h.handle_conversation_import(_import(days_ago=60))
    assert _vector_reply(too_old) == (False, "deleted", False, "")
    assert (store.messages, store.embeddings, embedder.texts) == ([], [], [])


@pytest.mark.asyncio
async def test_a_replayed_import_past_retention_reports_its_vector_and_embeds_nothing(
    store, embedder
) -> None:
    """Retention will remove the stored turn, so its re-sent import finishes no vector and
    reports the one the turn holds."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    await h.handle_conversation_import(_import(days_ago=20))
    embedder.down = False
    store.retention_days = 10
    failed = await h.handle_conversation_import(_import(days_ago=20))
    assert _vector_reply(failed) == (True, "duplicate", False, "embed_failed")
    assert len(embedder.texts) == 1

    store.embeddings[0] = {**store.embeddings[0], "embedding_dim": 3}
    embedded = await h.handle_conversation_import(_import(days_ago=20))
    assert _vector_reply(embedded) == (True, "duplicate", True, "")
    assert len(embedder.texts) == 1
    assert len(store.embeddings) == 1


def _vector_row(msg_id: str) -> dict:
    """An embedding row holding a vector, as compaction writes for its summary turn."""
    return {
        "thread_id": "t",
        "msg_id": msg_id,
        "embedding_model": "fake",
        "embedding_dim": 3,
        "ts": _NOW,
    }


@pytest.mark.asyncio
async def test_a_resent_append_of_a_deleted_turn_reports_deleted(store, embedder) -> None:
    """The turn was deleted after it landed, its embedding row still live (another agent
    holds the shared row): the re-sent append is not a duplicate holding a vector."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    store.tombstoned.add("m4")
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (False, "deleted", False, "")
    assert out.ts == _NOW
    assert (len(store.messages), len(store.embeddings), len(embedder.texts)) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_resent_append_is_judged_on_the_stored_turn(store, embedder) -> None:
    """A client that reuses a msg_id with other text gets the answer for the stored turn."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    out = await h.handle_conversation_append(_turn(f"my key is {OPENAI_KEY}, keep it safe"))
    assert _vector_reply(out) == (True, "duplicate", True, "")
    assert embedder.texts == ["the deploy moved to friday"]


@pytest.mark.asyncio
async def test_a_resent_summary_turn_reports_its_vector(store, embedder) -> None:
    """A compaction summary is a system turn that holds a vector: a duplicate reports the
    vector before the role, and embeds nothing."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_import(_import("compaction summary", role="system"))
    await h.handle_conversation_append(
        _turn("compaction summary").model_copy(update={"role": "system"})
    )
    store.embeddings += [_vector_row("m1"), _vector_row("m4")]

    imported = await h.handle_conversation_import(_import("compaction summary", role="system"))
    assert _vector_reply(imported) == (True, "duplicate", True, "")
    appended = await h.handle_conversation_append(
        _turn("compaction summary").model_copy(update={"role": "system"})
    )
    assert _vector_reply(appended) == (True, "duplicate", True, "")
    assert (embedder.texts, len(store.embeddings)) == ([], 2)


@pytest.mark.asyncio
async def test_a_replayed_import_whose_rows_were_erased_reports_deleted(
    store, embedder, monkeypatch
) -> None:
    """Erasure removed the turn's rows between the dedupe check and the state read."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    await h.handle_conversation_import(_import())

    async def erased(*a, **k):
        return None

    monkeypatch.setattr(conversation_repo, "message_state", erased)
    out = await h.handle_conversation_import(_import())
    assert _vector_reply(out) == (False, "deleted", False, "")
    assert (len(store.embeddings), len(embedder.texts)) == (1, 1)


@pytest.mark.asyncio
async def test_a_late_failed_embed_reports_the_vector_a_concurrent_write_stored(
    store, embedder
) -> None:
    """A replay's embed that fails after a concurrent write stored the key's vector writes
    nothing and reports that vector."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    await h.handle_conversation_import(_import())
    [row] = store.messages
    out = await h._store_turn_embedding(
        conversation_repo,
        row,
        _import(),
        "m1",
        row.ts,
        h.EmbeddedTurn("x", [], 0, "fake", "down"),
        guard_existing_vector=True,
    )
    assert _vector_reply(out) == (True, "", True, "")
    assert [e["embedding_dim"] for e in store.embeddings] == [3]


@pytest.mark.asyncio
async def test_a_duplicate_does_not_report_another_agents_vector(
    store, embedder, monkeypatch
) -> None:
    """The key's one embedding row holds another agent's different turn logged under the
    same thread_id and msg_id, so this turn has no vector of its own."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.knowledge.store.conversations import StoredEmbedding

    await h.handle_conversation_append(_turn("the deploy moved to friday"))

    async def other_agents_row(*a, **k):
        return StoredEmbedding(current=0, unsaved=0, foreign=0, key_current=1, key_other_agent=1)

    monkeypatch.setattr(conversation_repo, "embedding_state", other_agents_row)
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "duplicate", False, "embed_failed")
