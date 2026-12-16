"""`id_liveness.live_or_merged`: a memory a consolidation merged into its summary still
exists, a deleted one is gone, and every unknown reads as gone. The head read is a fake
over a table of heads; the ledger read is the store's own statement on clickhouse-local
over the ledger's DDL (skipped without the binary), or a fake where a test counts or
fails the reads."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.ch_params import FIELD_BYTES, format_bind_value
from server.core.naming import NAMESPACE_MAX_LEN
from server.memory.app import id_liveness
from server.memory.app.id_liveness import MERGE_HOPS_MAX, live_or_merged
from server.memory.store import IdHead, consolidation_runs
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

_T = datetime(2026, 2, 3, 4, 5, 6)
# the store's own read, which `_Stores` replaces with one bound to its ledger
_MERGED_INTO = consolidation_runs.merged_into
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


def _head(
    n: int,
    *,
    deleted: datetime | None = None,
    status: str = "active",
    redacted: bool = False,
    namespace: str = "n",
) -> IdHead:
    return IdHead(namespace, _id(n), deleted, status, redacted)


def _run_row(
    sources: Sequence[int],
    output: int | None,
    *,
    at: datetime = _T,
    status: str = "written",
    namespace: str = "n",
    org: str = "o",
    run: int | None = None,
) -> str:
    """One ledger row, as a consolidation records it; `run` fixes its run id, which is
    drawn again each time the fixture's rows are inserted otherwise."""
    ids = ", ".join(f"'{_id(s)}'" for s in sources)
    out = f"'{_id(output)}'" if output is not None else "NULL"
    run_id = f"'{_id(run)}'" if run is not None else "generateUUIDv4()"
    return (
        "INSERT INTO loom.consolidation_runs (run_id, org, namespace, agent, user_id, "
        "source_memory_ids, source_memory_keys, cluster_size, cluster_cohesion, "
        "output_memory_id, output_memory_key, memory_type, status, ran_at) VALUES "
        f"({run_id}, '{org}', '{namespace}', 'a', '-', [{ids}], [], {len(sources) + 1}, 0.9, "
        f"{out}, 'k', 'semantic', '{status}', '{at:%Y-%m-%d %H:%M:%S}')"
    )


_RETENTION = "TTL ran_at + toIntervalDay(180)\n"


class _Ledger:
    """The ledger on clickhouse-local, holding `rows`; counts its statements. The table
    is the production one less its retention, which would drop the fixed-date rows on a
    merge once the wall clock is 180 days past them."""

    def __init__(self, *rows: str) -> None:
        table = ddl("consolidation_runs")
        assert _RETENTION in table
        self.setup = [table.replace(_RETENTION, ""), *rows]
        self.statements = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.statements += 1
        return run(self.setup, sql, params)


class _Stores:
    """The two reads `live_or_merged` makes: heads from a list, the ledger from
    clickhouse-local. Records each head read's ids and namespaces."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, heads: Sequence[IdHead], *runs: str):
        self.heads = list(heads)
        self.ledger = _Ledger(*runs)
        self.head_reads: list[tuple[list[str], list[str]]] = []

        async def _live_heads(
            org: str, ids: Sequence[str], namespaces: Sequence[str] | None = None, *, strong: bool
        ) -> list[IdHead]:
            assert org == "o" and strong
            self.head_reads.append((list(ids), list(namespaces or [])))
            return [
                h for h in self.heads if h.memory_id in ids and h.namespace in (namespaces or [])
            ]

        async def _merged_into(org: str, triples: Any, *, strong: bool) -> dict[Any, str]:
            return await _MERGED_INTO(org, triples, strong=strong, ch=self.ledger)  # type: ignore[arg-type]

        monkeypatch.setattr("server.memory.store.live_heads", _live_heads)
        monkeypatch.setattr(consolidation_runs, "merged_into", _merged_into)


async def _exists(n: int, namespace: str = "n") -> bool:
    pair = (namespace, _id(n))
    answer = await live_or_merged("o", [pair], strong=True)
    assert list(answer) == [pair]
    return answer[pair]


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_merged_memory_exists_through_its_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run tombstoned the memory and wrote a summary that is live: a reader that held
    the memory's id must not read it as deleted."""
    _Stores(monkeypatch, [_head(1, deleted=_T), _head(9)], _run_row([1, 2], 9))
    assert await _exists(1)
    # the same run in another namespace or org explains nothing here
    _Stores(monkeypatch, [_head(1, deleted=_T), _head(9)], _run_row([1], 9, namespace="m"))
    assert not await _exists(1)
    _Stores(monkeypatch, [_head(1, deleted=_T), _head(9)], _run_row([1], 9, org="p"))
    assert not await _exists(1)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_deleted_memory_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """No run names it: the tombstone is its writer's. So is an id no key holds."""
    stores = _Stores(monkeypatch, [_head(1, deleted=_T), _head(9)], _run_row([2], 9))
    assert not await _exists(1)
    assert not await _exists(5)
    assert await _exists(9)
    # a namespace that never ran a consolidation: one ledger read for the tombstoned id
    stores = _Stores(monkeypatch, [_head(1, deleted=_T)])
    assert not await _exists(1)
    assert (len(stores.head_reads), stores.ledger.statements) == (1, 1)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_rejected_or_redacted_head_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its text is not something a reader may rest on, live or merged, and a summary
    that is rejected or redacted carries no merged memory."""
    run_row = _run_row([3, 4, 5], 9)
    stores = _Stores(
        monkeypatch,
        [
            _head(1, status="rejected"),
            _head(2, redacted=True),
            _head(3, deleted=_T, status="rejected"),
            _head(4, deleted=_T, redacted=True),
            _head(9),
        ],
        run_row,
    )
    answer = await live_or_merged("o", [("n", _id(n)) for n in (1, 2, 3, 4)], strong=True)
    assert not any(answer.values())
    assert stores.ledger.statements == 0  # none of them is followed
    for successor in (_head(9, status="rejected"), _head(9, redacted=True)):
        _Stores(monkeypatch, [_head(5, deleted=_T), successor], run_row)
        assert not await _exists(5)


@pytest.mark.asyncio
async def test_a_superseded_head_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Superseded and proposed heads are not deleted: no status but `rejected` is gone.
    Expiry is not a status, so an expired head reads as its status does."""
    stores = _Stores(monkeypatch, [_head(1, status="superseded"), _head(2, status="proposed")])
    assert await _exists(1) and await _exists(2)
    assert stores.ledger.statements == 0
    # one of the id's two keys is deleted, the other live
    _Stores(monkeypatch, [_head(1, deleted=_T), _head(1)])
    assert await _exists(1)


@pytest.mark.asyncio
async def test_an_id_that_is_no_uuid_is_gone_without_a_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = _Stores(monkeypatch, [])
    assert await live_or_merged("o", [("n", "not-a-uuid"), ("n", "")], strong=True) == {
        ("n", "not-a-uuid"): False,
        ("n", ""): False,
    }
    assert await live_or_merged("o", [], strong=True) == {}
    assert (stores.head_reads, stores.ledger.statements) == ([], 0)
    with pytest.raises(ValueError, match="at most 1000 pairs"):
        await live_or_merged("o", [("n", _id(n)) for n in range(1001)], strong=True)
    # an id in another spelling is the same id, answered under the spelling asked
    stores = _Stores(monkeypatch, [_head(0xAB)])
    asked = ("n", _id(0xAB).upper())
    assert await live_or_merged("o", [asked], strong=True) == {asked: True}


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_left_live_member_deleted_later_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run left a cluster member live and its writer deleted it later, even within the
    run's second: the run does not name it, so its row is not followed."""
    _Stores(monkeypatch, [_head(2, deleted=_T), _head(9)], _run_row([1], 9))
    assert not await _exists(2)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_merged_memory_restored_and_deleted_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restored after the merge and deleted again by its writer: the later tombstone
    carries another time than the run's, so it is not read as the run's."""
    later = _T + timedelta(seconds=1)
    _Stores(monkeypatch, [_head(1, deleted=later), _head(9)], _run_row([1], 9))
    assert not await _exists(1)
    # a sub-second part on the head's time is not another time
    _Stores(
        monkeypatch, [_head(1, deleted=_T.replace(microsecond=999_999)), _head(9)], _run_row([1], 9)
    )
    assert await _exists(1)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_ledger_row_without_ids_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row written without ids names no source, whatever its time and keys: the memory
    it merged reads as gone."""
    _Stores(monkeypatch, [_head(1, deleted=_T), _head(9)], _run_row([], 9), _run_row([], None))
    assert not await _exists(1)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_failed_run_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a run that wrote its summary explains a tombstone: a failed or skipped row
    that names the id, or a written one with no output, is not followed."""
    for row in (
        _run_row([1], 9, status="failed"),
        _run_row([1], 9, status="skipped"),
        _run_row([1], None),
    ):
        _Stores(monkeypatch, [_head(1, deleted=_T), _head(9)], row)
        assert not await _exists(1)


@needs_clickhouse
@pytest.mark.asyncio
async def test_three_merges_deep_exists_and_a_fourth_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summary merged again is followed, `MERGE_HOPS_MAX` times: a chain that ends in a
    live summary within them exists, a longer one reads as gone."""
    assert MERGE_HOPS_MAX == 3
    times = [_T + timedelta(hours=i) for i in range(4)]
    chain = [_run_row([i + 1], i + 2, at=times[i]) for i in range(4)]  # 1 -> 2 -> 3 -> 4 -> 5
    deleted = [_head(i + 1, deleted=times[i]) for i in range(4)]
    stores = _Stores(monkeypatch, [*deleted[:3], _head(4)], *chain[:3])
    assert await _exists(1)
    assert (len(stores.head_reads), stores.ledger.statements) == (4, 3)
    stores = _Stores(monkeypatch, [*deleted, _head(5)], *chain)
    assert not await _exists(1)
    assert await _exists(2)
    assert (len(stores.head_reads), stores.ledger.statements) == (4 + 4, 3 + 3)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_thousand_ids_get_one_row_each(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads do not grow with the pairs: a thousand merged ids are judged in two head
    reads and one ledger read, which sends their triples in two form fields, and the
    ledger answers one row an id, the run of the lowest id, though two runs name each."""
    ids = range(1, 1001)
    summary, second = 5000, 5001
    stores = _Stores(
        monkeypatch,
        [*(_head(n, deleted=_T) for n in ids), _head(summary)],
        # a second row at the same second naming the same ids, inserted first
        _run_row(list(ids), second, run=2),
        _run_row(list(ids), summary, run=1),
    )
    triples = [("n", _id(n), _T) for n in ids]
    merged = await _MERGED_INTO("o", triples, strong=False, ch=stores.ledger)  # type: ignore[arg-type]
    assert merged == {("n", _id(n)): _id(summary) for n in ids}
    stores.ledger.statements = 0
    answer = await live_or_merged("o", [("n", _id(n)) for n in ids], strong=True)
    assert len(answer) == 1000 and all(answer.values())
    assert (len(stores.head_reads), stores.ledger.statements) == (2, 2)
    assert stores.head_reads[1] == ([_id(summary)], ["n"])


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_kept_row_merged_fifty_times_does_not_hide_another_ids_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summary that keeps its key through fifty runs is the output of fifty rows: the
    row that names the id asked is found among them, by its source and its second."""
    others = [_run_row([100 + i], 9, at=_T + timedelta(minutes=i)) for i in range(50)]
    mine = _run_row([1], 9, at=_T + timedelta(minutes=25))
    stores = _Stores(
        monkeypatch, [_head(1, deleted=_T + timedelta(minutes=25)), _head(9)], *others, mine
    )
    assert await _exists(1)
    assert await _MERGED_INTO(
        "o",
        [("n", _id(1), _T + timedelta(minutes=25)), ("n", _id(100), _T + timedelta(minutes=1))],
        strong=False,
        ch=stores.ledger,  # type: ignore[arg-type]
    ) == {("n", _id(1)): _id(9)}


@pytest.mark.asyncio
async def test_merged_into_reads_nothing_for_no_triple() -> None:
    class _Unread:
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            raise AssertionError("no statement is expected")

    assert await _MERGED_INTO("o", [], strong=True, ch=_Unread()) == {}  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_thousand_triples_of_a_long_namespace_travel_a_form_field_at_a_time() -> None:
    """A bound list travels as one form field, which ClickHouse refuses past its
    `http_max_field_value_size`: a thousand triples in a namespace of the longest name
    are read a field at a time, each statement naming its own namespaces and times, and
    every triple is answered."""
    namespace = "n" * NAMESPACE_MAX_LEN
    triples = [(namespace, _id(n), _T + timedelta(seconds=n % 7)) for n in range(1, 1001)]
    sent: list[dict[str, Any]] = []

    class _Recording:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append(params)
            return [
                {"namespace": ns, "source_id": source, "output_id": _id(9000)}
                for ns, source, _ in params["triples"]
            ]

    merged = await _MERGED_INTO("o", triples, strong=False, ch=_Recording())  # type: ignore[arg-type]
    parts = [params["triples"] for params in sent]
    assert len(parts) > 1
    assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in parts)
    assert [triple for part in parts for triple in part] == triples
    for params in sent:
        assert params["namespaces"] == [namespace]
        assert params["times"] == sorted({at for _, _, at in params["triples"]})
        assert params["cap"] == len(params["triples"])
    assert merged == {(namespace, _id(n)): _id(9000) for n in range(1, 1001)}


@pytest.mark.parametrize("failing", ["heads", "ledger"])
@pytest.mark.asyncio
async def test_the_reader_raises_when_a_read_fails(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A read that fails answers no pair: not the live one read before it either."""

    async def _heads(org: str, ids: Any, namespaces: Any = None, *, strong: bool) -> list[IdHead]:
        if failing == "heads":
            raise RuntimeError("head read down")
        return [_head(1), _head(2, deleted=_T)]

    async def _ledger(org: str, triples: Any, *, strong: bool) -> dict[Any, str]:
        raise RuntimeError("ledger read down")

    monkeypatch.setattr("server.memory.store.live_heads", _heads)
    monkeypatch.setattr(id_liveness.consolidation_runs, "merged_into", _ledger)
    with pytest.raises(RuntimeError, match=f"{'head' if failing == 'heads' else 'ledger'} read"):
        await live_or_merged("o", [("n", _id(1)), ("n", _id(2))], strong=True)
