"""A read of several keys returns a key that was written again, and its located version
merged away, between the read's two statements.

Under the ClickHouse authority `get_many_by_keys` locates each key's head under FINAL and
fetches the located rows by `(memory_id, version)` without it. The keys are written
through a live server; the read runs here, on the same store, through a client that
writes the key's next version through the public op and merges `loom.memory` after the
locate has answered and before the fetch is sent. Skips without LOOM_BASE_URL and
LOOM_CH_HOST (tests/integration/conftest.py), and under the Postgres authority, whose
read is one statement over the authority's heads.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from tests.integration._consolidation import Call, caller, process_stores
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

AGENT = "keyed-reader"
KEYS = ["relocate/a", "relocate/b", "relocate/c"]
MOVED = KEYS[1]
# A merge of the table on a store other tests write to: asked for until this deadline.
MERGE_WAIT_S = 120.0

_Rows = list[dict[str, Any]]


def _text() -> str:
    """A fact unlike every other: no conflict check reads two of them as one."""
    return f"Fact {uuid.uuid4().hex} holds for {uuid.uuid4().hex} and {uuid.uuid4().hex}"


class Space:
    """One namespace of a fresh org with three keys written through the server, and the
    store's own client of this process."""

    def __init__(self, call: Call, ch: Any, ch_client: Any, org: str) -> None:
        self.call, self.ch, self.sync = call, ch, ch_client
        self.org, self.ns = org, f"kv-{uuid.uuid4().hex[:8]}"
        self.wrote: dict[str, dict[str, Any]] = {}

    async def set(self, key: str) -> dict[str, Any]:
        """The key's next version through `memory.set`: what the op answered and the text."""
        text = _text()
        r = await self.call(
            "memory.set",
            {"namespace": self.ns, "agent": AGENT, "memory_key": key, "value": text},
        )
        assert r.status_code == 200, r.text
        self.wrote[key] = {**r.json(), "text": text}
        return self.wrote[key]

    async def delete(self, key: str) -> None:
        r = await self.call(
            "memory.delete", {"namespace": self.ns, "agent": AGENT, "memory_key": key}
        )
        assert r.status_code == 200, r.text

    async def merged_away(self, row: dict[str, Any]) -> None:
        """Merges `loom.memory` until it no longer holds the located version of `row`. A
        merge refused while another one holds the parts is asked for again."""
        gone = {
            "org": self.org,
            "ns": self.ns,
            "mid": str(row["memory_id"]),
            "v": int(row["version"]),
        }

        async def merged() -> bool:
            try:
                self.sync.command("OPTIMIZE TABLE loom.memory FINAL")
            except DatabaseError:
                return False
            held = self.sync.query(
                "SELECT count() FROM loom.memory WHERE org = {org:String}"
                " AND namespace = {ns:String} AND memory_id = {mid:UUID}"
                " AND version = {v:UInt64}",
                parameters=gone,
            ).result_rows
            return int(held[0][0]) == 0

        await eventually(
            merged, max_wait=MERGE_WAIT_S, description="the located version is merged away"
        )

    async def read(self, between: _Between) -> list[Any]:
        """`get_many_by_keys` of the three keys through `between`."""
        import server.memory.store as memory_repo
        from server.identity.domain.read_scope import WHOLE_NAMESPACE

        return await memory_repo.get_many_by_keys(
            memory_repo.Identity(org=self.org, namespace=self.ns, agent=AGENT),
            KEYS,
            scope=WHOLE_NAMESPACE,
            ch=between,  # type: ignore[arg-type]
        )


class _Between:
    """The store's client. `then` is awaited with the rows of each locate once it has
    answered, so what it does lands before the fetch of those rows is sent."""

    def __init__(self, ch: Any, then: Callable[[_Rows], Awaitable[None]]) -> None:
        self._ch, self._then = ch, then
        self.locates = self.fetches = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> _Rows:
        rows: _Rows = await self._ch.query_all(sql, params=params)
        if "FROM loom.memory FINAL" in sql:
            self.locates += 1
            await self._then(rows)
        else:
            self.fetches += 1
        return rows


def _moved(rows: _Rows) -> dict[str, Any]:
    [row] = [r for r in rows if r["memory_key"] == MOVED]
    return row


@pytest.fixture
async def space(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> AsyncIterator[Space]:
    from server.core import pg

    if pg.enabled():
        pytest.skip("the ClickHouse authority's case: the Postgres read is one statement")
    org = unique_org("keyed-read")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="keyed-read")
    async with process_stores(control_plane_url) as ch:
        space = Space(caller(control_plane_url, token, org), ch, ch_client, org)
        for key in KEYS:
            await space.set(key)
        yield space


async def test_a_key_rewritten_and_merged_between_the_two_statements_is_read_at_its_new_version(
    space: Space,
) -> None:
    """Fails when the read answers two of three live keys, the rewritten key at the
    version or the text it held before the rewrite, or the keys out of the order the
    locate named them in."""
    first = dict(space.wrote)
    order: list[str] = []

    async def rewrite_once(located: _Rows) -> None:
        if not order:
            order.extend(r["memory_key"] for r in located)
            await space.set(MOVED)
            await space.merged_away(_moved(located))

    between = _Between(space.ch, rewrite_once)
    rows = await space.read(between)
    assert sorted(order) == KEYS and [r.memory_key for r in rows] == order
    assert space.wrote[MOVED]["version"] > first[MOVED]["version"]
    for row in rows:
        wrote = space.wrote[row.memory_key]
        assert (row.memory_id, row.version, row.value) == (
            wrote["memory_id"],
            wrote["version"],
            wrote["text"],
        )
    # The locate, the short fetch, then the moved key alone located and fetched.
    assert (between.locates, between.fetches) == (2, 2)


async def test_a_key_deleted_and_merged_between_the_two_statements_is_left_out(
    space: Space,
) -> None:
    """Fails when a key whose head became a tombstone after the locate raises, or stays
    in the answer."""
    deleted: list[bool] = []

    async def delete_once(located: _Rows) -> None:
        if not deleted:
            deleted.append(True)
            await space.delete(MOVED)
            await space.merged_away(_moved(located))

    between = _Between(space.ch, delete_once)
    rows = await space.read(between)
    assert sorted(r.memory_key for r in rows) == [KEYS[0], KEYS[2]]
    assert (between.locates, between.fetches) == (2, 1)


async def test_a_key_rewritten_and_merged_on_every_round_raises_and_answers_nothing_short(
    space: Space,
) -> None:
    """Fails when a key that moves before every fetch is silently left out of the answer,
    or when the read goes on locating it past its bound."""
    from server.core.errors import BackendUnavailableError
    from server.memory.store.relocate import RELOCATE_ROUNDS

    async def rewrite(located: _Rows) -> None:
        await space.set(MOVED)
        await space.merged_away(_moved(located))

    between = _Between(space.ch, rewrite)
    with pytest.raises(BackendUnavailableError) as refused:
        await space.read(between)
    assert refused.value.status_code == 503
    assert (between.locates, between.fetches) == (1 + RELOCATE_ROUNDS, 1 + RELOCATE_ROUNDS)
