"""The control-state contract (`server.core.control_state.ControlStore`) on both backends:
a key changes only by compare-and-set on its revision and incarnation, and two writers racing
on one key resolve by it.

One suite, two worlds: the KeeperMap backend on the ClickHouse the run points at and the
Postgres backend on a database of its own (`LOOM_PG_DSN`: skipped without one). A write that
read an older value than the key holds changes nothing; of two writers that read one value one
lands and the other decides again, with no lost update. A delete removes the key; a key created
again is another incarnation at revision 1, and a write that read the first one matches nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.control_state import (
    Change,
    ControlStore,
    KeeperControlState,
    Versioned,
    keep,
    mutate,
    write,
)
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@contextlib.asynccontextmanager
async def _keeper() -> AsyncIterator[ControlStore]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield KeeperControlState()
    finally:
        await client.disconnect()


@contextlib.asynccontextmanager
async def _postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ControlStore]:
    from server.core import pg
    from server.core.pg_control_state import PgControlState

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield PgControlState()
        finally:
            await pg.close_pool()


@pytest.fixture(params=["keeper", "postgres"])
async def store(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ControlStore]:
    if request.param == "keeper":
        request.getfixturevalue("ch_client")
        world = _keeper()
    else:
        world = _postgres(monkeypatch)
    async with world as backend:
        yield backend


def _key() -> str:
    return f"live-test:{unique_org('cs')}:{os.urandom(8).hex()}"


async def test_a_key_is_created_once_and_a_write_that_read_an_older_value_changes_nothing(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.read(key) is None
    assert await store.create(key, {"n": 0}) == 1
    created = await store.read(key)
    assert created is not None and created.rev == 1 and created.gen
    assert await store.create(key, {"n": 99}) is False, "a second create loses"
    assert await store.cas(key, 1, created.gen, {"n": 1}) is True
    assert await store.cas(key, 1, created.gen, {"n": 2}) is False, "read at rev 1, key at rev 2"
    assert await store.cas(_key(), 1, created.gen, {"n": 3}) is False, "no such key"
    got = await store.read(key)
    assert got is not None and (got.rev, got.gen, got.body["n"]) == (2, created.gen, 1)


async def test_read_prefix_lists_the_keys_under_it_in_key_order(store: ControlStore) -> None:
    prefix = f"live-prefix:{unique_org('cs')}:{os.urandom(4).hex()}:"
    a, b, c = prefix + "a", prefix + "b", prefix + "c"
    for key in (c, a, b):
        assert await store.create(key, {"n": key[-1]})
    assert [v.key for v in await store.read_prefix(prefix)] == [a, b, c]
    assert [v.key for v in await store.read_prefix(prefix, limit=2)] == [a, b]
    assert await store.read_prefix(prefix + "z") == []


async def test_a_delete_removes_the_key_only_at_the_version_read(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})
    assert await store.cas(key, 1, (await store.read(key)).gen, {"n": 1})  # type: ignore[union-attr]
    cur = await store.read(key)
    assert cur is not None and cur.rev == 2
    assert await store.delete_if(key, 1, cur.gen) is False, "read at rev 1, key at rev 2"
    assert await store.delete_if(key, 2, "another-incarnation") is False
    assert await store.read(key) is not None
    assert await store.delete_if(key, 2, cur.gen) is True
    assert await store.read(key) is None and await store.read_prefix(key) == []


async def test_a_recreated_key_is_another_incarnation_and_a_late_write_matches_nothing(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"n": "first"})
    old = await store.read(key)
    assert old is not None
    assert await store.delete_if(key, old.rev, old.gen) is True
    assert await store.create(key, {"n": "second"}) == 1
    new = await store.read(key)
    assert new is not None and new.rev == 1 and new.gen != old.gen
    assert await store.cas(key, old.rev, old.gen, {"n": "late"}) is False
    assert await store.delete_if(key, old.rev, old.gen) is False
    got = await store.read(key)
    assert got is not None and (got.gen, got.body) == (new.gen, {"n": "second"})


async def test_a_create_sent_again_after_a_delete_is_another_incarnation(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The insert lands and its answer is lost; another client deletes the key before
    `CHClient` sends the insert again. The key that lands then is not the one deleted."""
    from server.core.ch import CHClient

    key = _key()
    async with _keeper() as store:
        assert isinstance(store, KeeperControlState)
        client = store.ch
        other = CHClient()
        await other.connect()
        driver, reconnect = CHClient._statement_client, CHClient._reconnect
        seen: list[Versioned] = []

        class _LosesTheAnswer:
            def __init__(self, inner: Any) -> None:
                self.query = inner.query
                self._command = inner.command

            async def command(self, sql: str, **kwargs: Any) -> Any:
                answer = await self._command(sql, **kwargs)
                if sql.startswith("INSERT INTO loom.control_state"):
                    raise ConnectionResetError("the answer is lost")
                return answer

        def until_reconnected(self: CHClient) -> Any:
            inner = driver(self)
            return _LosesTheAnswer(inner) if self is client and not seen else inner

        async def delete_then_reconnect(self: CHClient, gen: int | None = None) -> None:
            if self is client and not seen:
                second = KeeperControlState(other)
                first = await second.read(key)
                assert first is not None and first.rev == 1
                seen.append(first)
                assert await second.delete_if(key, first.rev, first.gen) is True
            await reconnect(self, gen)

        monkeypatch.setattr(CHClient, "_statement_client", until_reconnected)
        monkeypatch.setattr(CHClient, "_reconnect", delete_then_reconnect)
        try:
            assert await store.create(key, {"n": 0}) == 1
            assert len(seen) == 1, "the insert was sent twice"
            now = await store.read(key)
            assert now is not None and now.rev == 1 and now.gen != seen[0].gen
            assert await store.cas(key, seen[0].rev, seen[0].gen, {"n": "late"}) is False
            assert await store.read(key) == now
        finally:
            await other.disconnect()


async def test_a_delete_racing_a_compare_and_set_leaves_one_winner(store: ControlStore) -> None:
    for _ in range(10):
        key = _key()
        assert await store.create(key, {"n": 0})
        cur = await store.read(key)
        assert cur is not None
        written, deleted = await asyncio.gather(
            store.cas(key, cur.rev, cur.gen, {"n": 1}), store.delete_if(key, cur.rev, cur.gen)
        )
        got = await store.read(key)
        if written:
            assert got is not None and got.rev == 2 and not deleted
        else:
            assert got is None and deleted


async def test_an_unchanged_decision_writes_nothing_for_the_documents_the_features_keep(
    store: ControlStore,
) -> None:
    key = _key()
    doc = {
        "org": "o",
        "phase": "copy",
        "epoch": "e1",
        "at": 1_780_000_000,
        "closed": False,
        "members": {"ns-a": {"toggle": None, "joining": True}, "ns-b": {"rho_admit": 0.35}},
        "rho_evict": 0.1,
        "names": ["x", "y"],
    }
    assert await store.create(key, doc) == 1

    async def same(cur: Versioned | None) -> Change[str]:
        assert cur is not None
        return write(json.loads(json.dumps(cur.body)), "same")

    done = await mutate(store, key, same)
    assert (done.result, done.rev) == ("same", 1), "nothing was written"
    got = await store.read(key)
    assert got is not None and got.rev == 1 and got.body == doc


async def test_two_writers_that_read_one_value_one_lands_and_the_other_decides_again(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"n": 0, "ids": [], "results": {}})
    both_read = asyncio.Barrier(2)
    decided = {"a": 0, "b": 0}

    def increment(who: str) -> Any:
        async def decide(cur: Versioned | None) -> Change[int]:
            assert cur is not None
            decided[who] += 1
            if decided[who] == 1:
                await both_read.wait()  # both have read rev 1 before either writes
            ids = list(cur.body["ids"])
            if who in ids:
                return keep(cur.body["results"][who])  # this writer's write already landed
            n = cur.body["n"]
            return write(
                {
                    **cur.body,
                    "n": n + 1,
                    "ids": [*ids, who],
                    "results": {**cur.body["results"], who: n},
                },
                n,
            )

        return decide

    a, b = await asyncio.gather(
        mutate(store, key, increment("a")), mutate(store, key, increment("b"))
    )
    got = await store.read(key)
    assert got is not None and got.body["n"] == 2, "no update was lost"
    assert got.rev == 3, "two distinct writes landed, one revision each"
    assert sorted(got.body["ids"]) == ["a", "b"], "each writer recorded its ID in the body"
    assert sorted(got.body["results"].values()) == [0, 1], "each writer recorded its own result"
    assert min(decided.values()) >= 1, "each writer decided at least once (a retry may re-decide)"
    assert {a.result, b.result} == {0, 1}, "the loser decided from the winner's value"


async def test_many_writers_on_one_key_lose_no_update(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"ids": []})
    lost = 0
    real = type(store).cas

    async def counting(self: Any, k: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        nonlocal lost
        landed = await real(self, k, rev, gen, body)
        lost += 0 if landed else 1
        return landed

    type(store).cas = counting  # type: ignore[method-assign]
    try:

        def decide_for(uid: str) -> Any:
            async def decide(cur: Versioned | None) -> Change[None]:
                assert cur is not None
                ids = list(cur.body["ids"])
                if uid in ids:
                    return keep(None)
                return write({"ids": [*ids, uid]}, None)

            return decide

        async def writer(who: int) -> None:
            for i in range(10):
                await mutate(store, key, decide_for(f"{who}-{i}"))

        await asyncio.gather(*(writer(w) for w in range(8)))
    finally:
        type(store).cas = real  # type: ignore[method-assign]
    got = await store.read(key)
    assert got is not None and got.rev == 81
    assert sorted(got.body["ids"]) == sorted(f"{w}-{i}" for w in range(8) for i in range(10))
    assert lost > 0, "eight writers on one key raced and the losers decided again"


async def test_a_decision_that_writes_nothing_leaves_the_revision(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})

    async def decide(cur: Versioned | None) -> Change[str]:
        return keep("already so")

    done = await mutate(store, key, decide)
    assert (done.result, done.rev) == ("already so", 1)


async def test_two_creations_of_one_key_meet_and_one_lands(store: ControlStore) -> None:
    key = _key()
    both = asyncio.Barrier(2)

    def creator(who: str) -> Any:
        calls = 0

        async def decide(cur: Versioned | None) -> Change[str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                await both.wait()  # both read no key before either creates
            return write({"who": who}, "created") if cur is None else keep("found")

        return decide

    one, other = await asyncio.gather(
        mutate(store, key, creator("a")), mutate(store, key, creator("b"))
    )
    assert sorted([one.result, other.result]) == ["created", "found"]


async def test_a_writer_that_lost_its_lease_cannot_overwrite_a_newer_document(
    store: ControlStore,
) -> None:
    """The old holder read the key, the new holder wrote, and the old holder's compare-and-set
    arrives after: it matches nothing, and the newer document stays."""
    key = _key()
    assert await store.create(key, {"n": "first"}) == 1
    old = await store.read(key)
    assert old is not None
    assert await store.cas(key, old.rev, old.gen, {"n": "new holder"}) is True
    assert await store.cas(key, old.rev, old.gen, {"n": "old holder"}) is False
    got = await store.read(key)
    assert got is not None and (got.rev, got.body) == (2, {"n": "new holder"})


async def test_a_late_writer_lands_before_the_new_holder_and_the_new_holder_decides_again(
    store: ControlStore,
) -> None:
    """The old holder's compare-and-set lands before the new holder has written: it stands, and
    the new holder's compare-and-set on the revision it read fails, so the new holder decides
    again from the old holder's document."""
    key = _key()
    assert await store.create(key, {"n": "first"}) == 1
    seen: list[Any] = []

    async def decide(cur: Versioned | None) -> Change[str]:
        assert cur is not None
        seen.append(cur.body)
        if len(seen) == 1:  # the old holder's write lands while the new holder decides
            assert await store.cas(key, cur.rev, cur.gen, {"n": "old holder"}) is True
        return write({"n": "new holder", "after": cur.body["n"]}, "w")

    done = await mutate(store, key, decide)
    assert seen == [{"n": "first"}, {"n": "old holder"}]
    got = await store.read(key)
    assert got is not None and got.rev == done.rev == 3
    assert got.body == {"n": "new holder", "after": "old holder"}
