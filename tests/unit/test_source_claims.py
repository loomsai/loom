"""The claim on a knowledge source (`server.knowledge.app.source_claims`): its key, the
busy and the down answers, waves of many sources, nested takes, releases, and the head
read under the claim."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.core import leases
from server.core.errors import BackendUnavailableError, OverloadedError
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import source_claims
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from tests.unit.claims_fake import FakeLockTable
from tests.unit.source_claims_fake import FakeLeases


def _name(uri: str, namespace: str = "n") -> str:
    return f"knowledge-source:o:{namespace}:{uri}"


def test_claim_name_is_the_ingest_key() -> None:
    """Fails when the key differs from the one every build of the release before takes
    for an ingest, a restore, a move and a dataset approval: during a rolling upgrade
    the two builds would not exclude each other."""
    assert source_claims.claim_name("o", "n", "kb://a.md") == "knowledge-source:o:n:kb://a.md"


async def test_a_claim_is_taken_with_settled_writes_and_jittered_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = FakeLeases.install(monkeypatch)
    async with source_claims.claim_source("o", "n", "a") as held:
        assert held and claims.held == {_name("a")}
    assert claims.held == set()
    [take] = claims.takes
    assert (take.names, take.settle_writes, take.jitter) == ([_name("a")], True, True)
    assert take.wait_s == source_claims.SOURCE_WAIT_S


async def test_holding_source_busy_answers_source_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    claims = FakeLeases.install(monkeypatch)
    claims.busy.add(_name("a"))
    ran = False
    with pytest.raises(OverloadedError) as busy:
        async with source_claims.holding_source("o", "n", "a"):
            ran = True
    assert not ran
    assert busy.value.status_code == 503 and busy.value.code == "OVERLOADED"
    assert busy.value.extra == {"retry_after_s": 2, "reason": "source_busy"}
    assert busy.value.headers() == {"Retry-After": "2"}
    assert busy.value.message == "another write of a holds it; nothing was written. Retry in 2 s."
    with pytest.raises(OverloadedError, match="another write of 2 documents holds it"):
        async with source_claims.holding_sources("o", "n", ["a", "b", "a"]):
            ran = True
    assert not ran


async def test_store_down_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    claims = FakeLeases.install(monkeypatch)
    claims.down = True
    ran = False
    with pytest.raises(BackendUnavailableError) as down:
        async with source_claims.holding_source("o", "n", "a"):
            ran = True
    assert not ran and down.value.status_code == 503


async def test_holding_sources_waves_sorted_unique(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the claims of many sources are not taken as one hold, each name once,
    in sorted order, a wave of at most 100 keys per insert."""
    ch = FakeLockTable()
    waves: list[list[str]] = []
    execute = ch.execute

    async def recording(sql: str, params: Any = None, **kw: Any) -> None:
        if sql == leases.LOCK_INSERT_WAVE:
            waves.append(list(params["names"]))
        await execute(sql, params, **kw)

    monkeypatch.setattr(ch, "execute", recording)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    uris = [f"doc-{i:03d}" for i in range(230)]
    async with source_claims.holding_sources("o", "n", uris[::-1] + uris[:20]):
        assert sorted(ch.keys) == sorted(_name(u) for u in uris)
    names = sorted(_name(u) for u in uris)
    assert waves == [names[:100], names[100:200], names[200:]]
    assert ch.keys == {}


async def test_nested_claim_raises_in_task_and_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a task, or a task it started, takes a claim it holds: it would wait for
    itself and answer busy. A task started after the release takes it."""
    FakeLeases.install(monkeypatch)
    later: list[asyncio.Task[bool]] = []

    async def take_again() -> bool:
        async with source_claims.claim_source("o", "n", "a") as held:
            return held

    async with source_claims.holding_sources("o", "n", ["a", "b"]):
        with pytest.raises(source_claims.ClaimNested, match="taken twice"):
            await take_again()
        with pytest.raises(source_claims.ClaimNested):
            await asyncio.create_task(take_again())
        async with source_claims.claim_source("o", "other", "a") as held:
            assert held  # another namespace's document is another claim
        gate = asyncio.Event()

        async def after_the_release() -> bool:
            await gate.wait()
            return await take_again()

        later.append(asyncio.create_task(after_the_release()))
    gate.set()
    assert await later[0]


async def test_claim_released_on_error_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    def releases() -> int:
        return sum(s in (leases.LOCK_RELEASE, leases.LOCK_RELEASE_WAVE) for s in ch.sql)

    with pytest.raises(RuntimeError):
        async with source_claims.holding_source("o", "n", "a"):
            raise RuntimeError("the write failed")
    assert ch.keys == {} and releases() == 1

    entered = asyncio.Event()

    async def held_until_cancelled() -> None:
        async with source_claims.holding_sources("o", "n", ["a", "b"]):
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(held_until_cancelled())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)  # the shielded release runs to its end
    assert ch.keys == {} and releases() == 2


def _row(uri: str, version: int, **over: Any) -> DocumentRow:
    fields = {
        "org": "o",
        "namespace": "n",
        "source_uri": uri,
        "doc_id": f"id-{uri}-{version}",
        "content": "text",
        "version": version,
        "ingested_at": datetime(2026, 1, 1),
    }
    return DocumentRow(**{**fields, **over})


async def test_heads_under_claim_reads_text_only_when_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the head read under the claim reads every source's text, misses a head
    another write moved (a metadata edit moves the version, not the revision), or is
    not read as an own write (sequentially consistent under the ClickHouse authority, from
    the head under Postgres)."""
    stored = {"a": _row("a", 5), "b": _row("b", 9, revision=3), "c": _row("c", 2)}
    heads_read: list[list[str]] = []
    rows_read: list[list[str]] = []

    async def document_heads(
        org: str, ns: str, uris: list[str], *, deleted: bool, own_write: bool
    ) -> Any:
        assert deleted and own_write
        heads_read.append(uris)
        return {
            u: documents_repo.DocumentHead(stored[u].version, "", "-", 0)
            for u in uris
            if u in stored
        }

    async def get_many_by_uris(org: str, ns: str, uris: list[str], **kw: Any) -> Any:
        assert kw == {"include_superseded": True, "own_write": True}
        if uris:  # the store reads nothing for no source
            rows_read.append(uris)
        return [stored[u] for u in uris if u in stored]

    monkeypatch.setattr(documents_repo, "document_heads", document_heads)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many_by_uris)
    read = {"a": stored["a"], "b": _row("b", 8, revision=3), "c": None, "d": None}
    heads = await source_claims.heads_under_claim("o", "n", read)
    assert heads_read == [["a", "b", "c", "d"]]
    assert rows_read == [["b", "c"]]
    assert heads.moved == {"b", "c"}
    assert heads.rows == {"a": read["a"], "b": stored["b"], "c": stored["c"], "d": None}

    rows_read.clear()
    same = await source_claims.heads_under_claim("o", "n", {"a": stored["a"]})
    assert same.moved == frozenset() and same.rows == {"a": stored["a"]} and rows_read == []


async def test_heads_under_claim_reads_a_source_that_names_a_person_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source whose row, as read before the claim, names a person is not
    read whole again under it (a user erasure writes `<erased>` over the name in place,
    at the same version, so the write would store the name it read), when a rewrite in
    place counts as a moved head (its caller would plan again), when a source that names
    no person is read whole, or when a source read whole at another version than the one
    the write read is not moved."""
    ana = "human:ana@example.com"
    read = {
        "protected": _row("protected", 5, protected_by=ana),
        "published": _row("published", 5, published_by=ana),
        "reviewed": _row("reviewed", 5, hidden_visible_by=ana),
        "plain": _row("plain", 5, title="as read"),
        "erased": _row("erased", 5, protected_by=ERASED, title="as read"),
        "written": _row("written", 5, protected_by=ana),
        "gone": _row("gone", 5, protected_by=ana),
    }
    stored = {
        "protected": _row("protected", 5, protected_by=ERASED),
        "published": _row("published", 5, published_by=ERASED),
        "reviewed": _row("reviewed", 5, hidden_visible_by=ERASED),
        "plain": _row("plain", 5),
        "erased": _row("erased", 5, protected_by=ERASED),
        # An older build's write, which takes no claim, landed between the two reads.
        "written": _row("written", 6),
    }
    rows_read: list[list[str]] = []

    async def document_heads(org: str, ns: str, uris: list[str], **kw: Any) -> Any:
        return {u: documents_repo.DocumentHead(5, "", "-", 0) for u in uris}

    async def get_many_by_uris(org: str, ns: str, uris: list[str], **kw: Any) -> Any:
        assert kw == {"include_superseded": True, "own_write": True}
        rows_read.append(uris)
        return [stored[u] for u in uris if u in stored]

    monkeypatch.setattr(documents_repo, "document_heads", document_heads)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many_by_uris)
    heads = await source_claims.heads_under_claim("o", "n", read)
    named = ["protected", "published", "reviewed", "written", "gone"]
    assert rows_read == [named]
    assert heads.rows == {
        **{u: stored.get(u) for u in named},
        "plain": read["plain"],
        "erased": read["erased"],
    }
    assert heads.moved == {"written", "gone"}


async def test_held_keys_reads_the_task_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeLeases.install(monkeypatch)
    keys = [("n", "a"), ("n", "b"), ("m", "a")]
    assert source_claims.held_keys("o", keys) == frozenset()
    async with source_claims.claim_keys("o", [("n", "a"), ("m", "a")]):
        assert source_claims.held_keys("o", keys) == {("n", "a"), ("m", "a")}
        assert await asyncio.create_task(_held_in_child(keys)) == {("n", "a"), ("m", "a")}
    assert source_claims.held_keys("o", keys) == frozenset()


async def _held_in_child(keys: list[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    return source_claims.held_keys("o", keys)


async def test_claim_or_held_inside_bulk_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """An effect of a write on a document the route holds takes no claim of its own; one
    on a document outside the hold takes it, and a busy one answers False."""
    claims = FakeLeases.install(monkeypatch)
    claims.busy.add(_name("z"))
    async with source_claims.holding_sources("o", "n", [f"d{i}" for i in range(150)]):
        async with source_claims.claim_or_held("o", "n", "d120") as held:
            assert held
        async with source_claims.claim_or_held("o", "n", "y") as held:
            assert held and _name("y") in claims.held
        async with source_claims.claim_or_held("o", "n", "z") as held:
            assert not held
    assert [t.names[0] for t in claims.takes] == [_name("d0"), _name("y"), _name("z")]
    assert claims.takes[1].wait_s == 0
