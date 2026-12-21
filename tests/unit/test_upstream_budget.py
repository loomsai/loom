"""The upstream budget broker (server/core/upstream_budget.py) on fakes: the store each mode
picks, what each operation writes and how durably, conflicts and their backoff, the store
failures that refuse, the KeeperMap compare-and-set, the query tag, and the surfaces'
reading. The statements run against both real stores in
tests/integration/test_upstream_budget_stores.py."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch, gcra, pg, upstream_budget
from server.core.upstream_budget import (
    STATS,
    BudgetKey,
    Declared,
    Deny,
    Grant,
    Reservation,
    Unavailable,
    share_key,
)
from server.settings import settings
from tests.unit.ch_fake import server_error
from tests.unit.upstream_budget_fake import FakeBudgets, install

# The module's own choice of store, under the fakes each test binds.
pytestmark = pytest.mark.budget_store

KEY = BudgetKey("acme", "cred-1", "docs", "search")
NOW = 1_700_000_000.0
# The KeeperMap errors as the HTTP driver raises them.
KEEPER_LOSS = server_error("Coordination error: connection loss. (KEEPER_EXCEPTION)", 999)
NODE_EXISTS = server_error("Transaction failed (Node exists). (KEEPER_EXCEPTION)", 999)
BAD_VERSION = server_error("Transaction failed (Bad version). (KEEPER_EXCEPTION)", 999)
STALE = server_error(
    "stale upstream budget token: while executing 'FUNCTION throwIf(...)'. "
    "(FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"
)
# Another error that echoes the update, and so its throwIf literal.
QUOTED = server_error(
    f"Syntax error: failed at position 1: {upstream_budget._KM_WRITE}. (SYNTAX_ERROR)", 62
)


def _answer(status: int, headers: dict[str, str]) -> gcra.Observation:
    """What an upstream answer says about its limit, as a client's report carries it."""
    return gcra.parse_headers(status, headers, now=NOW)


@pytest.fixture(autouse=True)
def _fresh_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upstream_budget, "STATS", dict.fromkeys(STATS, 0))


@pytest.fixture
def budgets(monkeypatch: pytest.MonkeyPatch) -> FakeBudgets:
    return install(monkeypatch, FakeBudgets(now=NOW))


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(upstream_budget.asyncio, "sleep", sleep)
    return slept


def _stats() -> dict[str, int]:
    return upstream_budget.STATS


# -- the key ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "parts",
    [
        ("acme", "cred\x00", "docs"),
        ("acme", "c" * 257, "docs"),
        ("", "cred", "docs"),
        ("acme", "cred", "docs", "\ud800"),
        # Parts within 256 characters past Postgres's key limit in all.
        ("\U0001f600" * 256, "\U0001f600" * 256, "\U0001f600" * 256),
    ],
)
def test_a_key_refuses_nul_empty_and_long_parts(parts: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        BudgetKey(*parts)


def test_the_keeper_key_hashes_the_parts_with_no_separator_collision() -> None:
    assert BudgetKey("a", "b,c", "d").keeper_key != BudgetKey("a,b", "c", "d").keeper_key
    assert len(KEY.keeper_key) == 64


# -- the store each mode picks ---------------------------------------------------------------


def test_postgres_rows_under_the_postgres_authority_keeper_keys_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert isinstance(upstream_budget._store(), upstream_budget._PgBudgets)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert isinstance(upstream_budget._store(), upstream_budget._KeeperBudgets)


# -- what each operation writes --------------------------------------------------------------


async def test_a_grant_writes_durably(budgets: FakeBudgets) -> None:
    grant = await upstream_budget.acquire(KEY, 2, "live", principal="live:a")
    assert isinstance(grant, Grant) and grant.tokens == 2
    assert grant.at == datetime.fromtimestamp(NOW, tz=UTC)
    lease = settings.upstream_budget_lease_seconds
    assert (grant.lease_until - grant.at).total_seconds() == lease
    [(key, _, after, durable)] = budgets.log
    assert key == KEY and durable and after.fencing_token == 1
    assert budgets.grants(KEY) == 1 and set(budgets.shares(KEY)) == {share_key("live:a")}


async def test_a_budget_keeps_each_principal_by_its_digest(budgets: FakeBudgets) -> None:
    await upstream_budget.acquire(KEY, 1, "live", principal="user:ana@example.com")
    await upstream_budget.reserve(KEY, "sync", principal="sync", holder="turn-1", want_rps=1.0)
    state = budgets.state(KEY)
    assert set(state.shares) == {share_key("user:ana@example.com"), share_key("sync")}
    assert state.holds["turn-1"].principal == share_key("sync")
    assert "ana" not in json.dumps(gcra.to_json(state))
    assert len(share_key("sync")) == upstream_budget.SHARE_KEY_HEX


async def test_each_call_tags_its_statements_and_leaves_the_callers_tag(
    budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    tags: list[str] = []
    read, write = budgets.read, budgets.write

    async def tagged_read(key: BudgetKey) -> Any:
        tags.append(ch.current_query_tag())
        return await read(key)

    async def tagged_write(*args: Any, **kwargs: Any) -> bool:
        tags.append(ch.current_query_tag())
        return await write(*args, **kwargs)

    monkeypatch.setattr(budgets, "read", tagged_read)
    monkeypatch.setattr(budgets, "write", tagged_write)
    ch.set_query_tag("knowledge.source.list req-1")
    await upstream_budget.acquire(KEY, 1, "live", principal="a")
    await upstream_budget.reserve(KEY, "sync", principal="sync", holder="h", want_rps=1.0)
    await upstream_budget.release(KEY, holder="h")
    await upstream_budget.report(KEY, _answer(429, {"Retry-After": "1"}))
    assert ch.current_query_tag() == "knowledge.source.list req-1"
    assert tags == [
        "upstream_budget.acquire",
        "upstream_budget.acquire",
        "upstream_budget.reserve",
        "upstream_budget.reserve",
        "upstream_budget.release",
        "upstream_budget.release",
        "upstream_budget.report",
        "upstream_budget.report",
    ]


async def test_a_refusal_writes_nothing_or_a_stale_seen_mark(budgets: FakeBudgets) -> None:
    declared = Declared(1.0, burst=1.0)
    assert isinstance(
        await upstream_budget.acquire(KEY, 1, "live", principal="a", declared=declared), Grant
    )
    deny = await upstream_budget.acquire(KEY, 1, "live", principal="a", declared=declared)
    assert isinstance(deny, Deny) and deny.reason == "rate_limited"
    assert deny.retry_after_s == pytest.approx(1.0, abs=1e-5) and deny.paused_until is None
    assert len(budgets.log) == 1  # the first grant's write alone
    deny = await upstream_budget.acquire(KEY, 1, "sync", principal="sync", declared=declared)
    assert isinstance(deny, Deny)
    [*_, (_, before, after, durable)] = budgets.log
    assert not durable and after.tat == before.tat and share_key("sync") in after.shares


async def test_a_pause_answers_its_end(budgets: FakeBudgets) -> None:
    budgets.rows[KEY] = replace(gcra.EMPTY, fencing_token=3, paused_until=NOW + 30)
    deny = await upstream_budget.acquire(KEY, 1, "live", principal="live:a")
    assert isinstance(deny, Deny) and deny.reason == "paused"
    assert deny.paused_until == datetime.fromtimestamp(NOW + 30, tz=UTC)
    reservation = await upstream_budget.reserve(
        KEY, "sync", principal="sync", holder="turn-1", want_rps=5.0
    )
    assert reservation.rps == 0.0 and reservation.until == deny.paused_until


async def test_a_reservation_writes_durably_and_release_drops_it(budgets: FakeBudgets) -> None:
    got = await upstream_budget.reserve(
        KEY, "sync", principal="sync", holder="turn-1", want_rps=3.0, declared=Declared(10.0)
    )
    assert isinstance(got, Reservation) and got.rps == 3.0
    assert (got.until - got.at).total_seconds() == settings.upstream_budget_lease_seconds
    assert budgets.log[-1][3] and set(budgets.holds(KEY)) == {"turn-1"}
    await upstream_budget.release(KEY, holder="turn-1")
    assert not budgets.holds(KEY) and not budgets.log[-1][3]


@pytest.mark.parametrize(
    "call",
    [
        lambda: upstream_budget.acquire(KEY, 0, "live", principal="a"),
        lambda: upstream_budget.acquire(KEY, upstream_budget.MAX_DRAW + 1, "live", principal="a"),
        lambda: upstream_budget.acquire(KEY, 1, "batch", principal="a"),  # type: ignore[arg-type]
        lambda: upstream_budget.acquire(KEY, 1, "live", principal=""),
        lambda: upstream_budget.reserve(KEY, "sync", principal="s", holder="h", want_rps=0),
        lambda: upstream_budget.reserve(KEY, "sync", principal="s", holder="h", want_rps=10_001),
        lambda: upstream_budget.reserve(KEY, "sync", principal="s", holder="", want_rps=1),
    ],
)
async def test_arguments_out_of_bounds_are_refused(
    budgets: FakeBudgets, call: Callable[[], Any]
) -> None:
    with pytest.raises(ValueError):
        await call()
    assert not budgets.log


def test_a_declared_limit_is_positive_and_finite() -> None:
    for rps, burst in ((0.0, None), (-1.0, None), (math.inf, None), (1.0, 0.5), (1.0, math.nan)):
        with pytest.raises(ValueError):
            Declared(rps, burst)


async def test_the_settings_are_read_on_every_call(
    budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "upstream_budget_unknown_rps", 1.0)
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Grant)
    budgets.advance(0.5)
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Deny)
    monkeypatch.setattr(settings, "upstream_budget_unknown_rps", 100.0)
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Grant)
    monkeypatch.setattr(settings, "upstream_budget_sync_weight", 3.0)
    await upstream_budget.acquire(KEY, 1, "sync", principal="sync")
    assert budgets.share(KEY, "sync").weight == 3.0 and budgets.share(KEY, "a").weight == 1.0


@pytest.mark.parametrize(("fair", "granted"), [(True, 5), (False, 9)])
async def test_the_fair_share_setting_holds_a_principal_to_its_share(
    budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch, fair: bool, granted: int
) -> None:
    # A rate of 10 and a burst of 10: with b active, a's share is 5, and off it takes all.
    monkeypatch.setattr(settings, "upstream_budget_unknown_rps", 10.0)
    monkeypatch.setattr(settings, "upstream_budget_fair_share", fair)
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="b"), Grant)
    answers = [await upstream_budget.acquire(KEY, 1, "live", principal="a") for _ in range(12)]
    assert sum(isinstance(a, Grant) for a in answers) == granted


# -- conflicts -------------------------------------------------------------------------------


async def test_five_conflicts_then_a_grant(
    budgets: FakeBudgets, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upstream_budget.random, "uniform", lambda lo, hi: hi)
    budgets.conflicts = 5
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Grant)
    assert sleeps == [0.005, 0.01, 0.02, 0.04, 0.08]
    assert _stats()["conflicts"] == 5 and _stats()["contended"] == 0


async def test_six_conflicts_answer_contended(
    budgets: FakeBudgets, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    drawn: list[tuple[float, float]] = []
    monkeypatch.setattr(
        upstream_budget.random, "uniform", lambda lo, hi: drawn.append((lo, hi)) or hi
    )
    budgets.conflicts = 6
    deny = await upstream_budget.acquire(KEY, 1, "live", principal="a")
    assert isinstance(deny, Deny) and deny.reason == "contended" and deny.paused_until is None
    assert deny.retry_after_s == pytest.approx(gcra.MIN_WAIT_S * 2**upstream_budget.CAS_ATTEMPTS)
    assert drawn == [(0, min(0.2, 0.005 * 2**k)) for k in range(6)]
    assert _stats()["contended"] == 1 and not budgets.log
    budgets.conflicts = 6
    got = await upstream_budget.reserve(KEY, "sync", principal="s", holder="h", want_rps=1.0)
    # Nothing for one lease: a holder renews no sooner than it renews a granted share.
    lease_s = settings.upstream_budget_lease_seconds
    assert got.rps == 0.0 and (got.until - got.at).total_seconds() == lease_s


async def test_a_lost_seen_mark_is_not_retried(budgets: FakeBudgets) -> None:
    budgets.rows[KEY] = replace(gcra.EMPTY, fencing_token=1, paused_until=NOW + 5)
    budgets.conflicts = 1
    deny = await upstream_budget.acquire(KEY, 1, "live", principal="a")
    assert isinstance(deny, Deny) and deny.reason == "paused"
    assert budgets.conflicts == 0 and _stats()["conflicts"] == 0


# -- refusals of a store that cannot answer --------------------------------------------------


async def test_a_store_that_is_down_refuses(budgets: FakeBudgets) -> None:
    budgets.down = True
    with pytest.raises(Unavailable) as raised:
        await upstream_budget.acquire(KEY, 1, "live", principal="a")
    assert raised.value.status_code == 503
    with pytest.raises(Unavailable):
        await upstream_budget.reserve(KEY, "sync", principal="s", holder="h", want_rps=1.0)
    assert _stats()["unavailable"] == 2


async def test_a_store_past_its_wait_refuses(
    budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upstream_budget, "STORE_WAIT_S", 0.05)

    async def hang(key: BudgetKey) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(budgets, "read", hang)
    with pytest.raises(Unavailable):
        await upstream_budget.acquire(KEY, 1, "live", principal="a")
    assert _stats()["unavailable"] == 1


async def test_no_time_left_sends_no_statement(budgets: FakeBudgets) -> None:
    budgets.down = True  # a statement would raise ConnectionError
    with pytest.raises(Unavailable, match="no time is left"):
        await upstream_budget.acquire(KEY, 1, "live", principal="a", within_s=0)


# -- report, release and states_for ----------------------------------------------------------


async def test_an_empty_observation_sends_no_statement(budgets: FakeBudgets) -> None:
    budgets.down = True
    obs = _answer(200, {"Content-Type": "text/plain"})
    await upstream_budget.report(KEY, obs)
    assert obs.empty and _stats()["unwritten_reports"] == 0


async def test_a_throttle_is_written_durably(budgets: FakeBudgets) -> None:
    await upstream_budget.report(KEY, _answer(429, {"Retry-After": "30"}), declared=Declared(10.0))
    [(_, _, after, durable)] = budgets.log
    assert durable and after.paused_until == NOW + 30 and after.learned_rps == 5.0
    assert budgets.paused(KEY) == 30.0


async def test_an_unwritten_observation_is_counted_not_raised(
    budgets: FakeBudgets, caplog: pytest.LogCaptureFixture
) -> None:
    budgets.down = True
    with caplog.at_level("INFO", logger=upstream_budget.log.name):
        await upstream_budget.report(KEY, _answer(429, {"Retry-After": "30"}))
    assert _stats() == {"conflicts": 0, "contended": 0, "unavailable": 0, "unwritten_reports": 1}
    [record] = [r for r in caplog.records if r.name == upstream_budget.log.name]
    assert record.levelname == "INFO" and "op=report" in record.getMessage()


async def test_a_contended_observation_counts_as_unwritten(
    budgets: FakeBudgets, sleeps: list[float]
) -> None:
    budgets.conflicts = upstream_budget.CAS_ATTEMPTS
    await upstream_budget.report(KEY, _answer(429, {"Retry-After": "30"}))
    assert not budgets.log
    assert _stats() == {
        "conflicts": upstream_budget.CAS_ATTEMPTS,
        "contended": 0,
        "unavailable": 0,
        "unwritten_reports": 1,
    }


async def test_release_swallows_a_store_error(budgets: FakeBudgets) -> None:
    budgets.down = True
    await upstream_budget.release(KEY, holder="turn-1")


async def test_states_for_reads_what_the_surfaces_show(budgets: FakeBudgets) -> None:
    hour = int(NOW // 3600)
    budgets.rows[KEY] = replace(
        gcra.EMPTY,
        fencing_token=4,
        declared_rps=10.0,
        learned_rps=4.0,
        paused_until=NOW + 60,
        throttled=((hour - 30, 9), (hour - 1, 2), (hour, 1)),
        shares={"live:a": gcra.Share(1.0, "live", NOW - 1, NOW)},
        holds={"turn-1": gcra.Hold("sync", 1.0, NOW + 3)},
    )
    other = BudgetKey("acme", "cred-1", "docs", "default")
    budgets.rows[other] = replace(gcra.EMPTY, fencing_token=1, paused_until=NOW - 1)
    budgets.rows[BudgetKey("globex", "cred-1", "docs")] = replace(gcra.EMPTY, fencing_token=1)
    budgets.rows[BudgetKey("acme", "cred-1", "docs", "bulk")] = replace(gcra.EMPTY, fencing_token=1)
    named = [("cred-1", "docs", "search"), ("cred-1", "docs", "default"), ("cred-2", "docs", "x")]
    found = await upstream_budget.states_for("acme", named)
    assert set(found) == {("cred-1", "docs"), ("cred-2", "docs")}
    assert found[("cred-2", "docs")] == []
    passed, paused = found[("cred-1", "docs")]
    assert passed.key == other and passed.paused_until is None and passed.rate_rps == 5.0
    assert paused.rate_rps == 4.0 and paused.declared_rps == 10.0 and paused.learned_rps == 4.0
    assert paused.paused_until == datetime.fromtimestamp(NOW + 60, tz=UTC)
    assert paused.throttled_24h == 3 and paused.principals == 2


async def test_states_for_refuses_a_pause_no_datetime_holds(budgets: FakeBudgets) -> None:
    budgets.rows[KEY] = replace(gcra.EMPTY, fencing_token=1, paused_until=1e12)  # past year 9999
    with pytest.raises(Unavailable):
        await upstream_budget.states_for("acme", [("cred-1", "docs", "search")])
    assert _stats()["unavailable"] == 1


async def test_states_for_refuses_too_many_budgets(budgets: FakeBudgets) -> None:
    named = [(f"cred-{i}", "docs", "default") for i in range(upstream_budget.MAX_BUDGETS + 1)]
    with pytest.raises(ValueError):
        await upstream_budget.states_for("acme", named)
    assert await upstream_budget.states_for("acme", []) == {}


@pytest.mark.parametrize(
    "named", [[("cred\x00", "docs", "default")], [("cred", "", "default")], [("cred", "docs")]]
)
async def test_states_for_refuses_a_bad_name_before_any_statement(
    budgets: FakeBudgets, named: list[tuple[str, ...]]
) -> None:
    budgets.down = True  # a statement would raise ConnectionError
    with pytest.raises(ValueError):
        await upstream_budget.states_for("acme", named)  # type: ignore[arg-type]


# -- the Postgres store ----------------------------------------------------------------------


class _Rows:
    """`loom.upstream_budgets` in memory, answering the store's four statements by their
    parameters as Postgres would, the epoch columns as float8."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, ...], dict[str, Any]] = {}
        self.sent: list[str] = []
        self.fail: BaseException | None = None
        self.durable: list[bool] = []

    @staticmethod
    def _columns(values: tuple[Any, ...]) -> dict[str, Any]:
        tat, declared, header, learned, clean, last, paused, shares, holds, throttled = values
        return {
            "tat": tat,
            "declared_rps": declared,
            "header_rps": header,
            "learned_rps": learned,
            "clean_since": clean,
            "last_decrease": last,
            "paused_until": None if paused == -math.inf else paused,
            # The pool's codec sends JSON text and decodes it back.
            "shares": json.loads(json.dumps(shares)),
            "holds": json.loads(json.dumps(holds)),
            "throttled": json.loads(json.dumps(throttled)),
        }

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.sent.append(sql)
        if self.fail is not None:
            raise self.fail
        key = args[:4]
        if sql == upstream_budget._PG_READ:
            row = self.rows.get(key)
            empty = dict.fromkeys(["fencing_token", *self._columns((None,) * 10)])
            return (row or empty) | {"now": NOW}
        if sql == upstream_budget._PG_INSERT:
            if key in self.rows:
                return None
            self.rows[key] = {"fencing_token": 1, **self._columns(args[4:14])}
            return {"fencing_token": 1}
        assert sql == upstream_budget._PG_UPDATE
        token, durable = args[4], args[15]
        row = self.rows.get(key)
        if row is None or row["fencing_token"] != token:
            return {"fencing_token": None, "set_config": "off"}
        self.durable.append(durable)
        self.rows[key] = {"fencing_token": token + 1, **self._columns(args[5:15])}
        return {"fencing_token": token + 1, "set_config": "on" if durable else "off"}

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.sent.append(sql)
        assert sql == upstream_budget._PG_SCAN
        org, creds, ups, classes = args
        named = set(zip(creds, ups, classes, strict=True))
        return [
            {"credential_id": k[1], "upstream": k[2], "method_class": k[3], **row, "now": NOW}
            for k, row in self.rows.items()
            if k[0] == org and k[1:] in named
        ]


class _NoKeeper:
    async def query_one(self, *_a: Any, **_k: Any) -> Any:
        raise AssertionError("a KeeperMap statement under the Postgres authority")

    query_all = execute = query_one


@pytest.fixture
def pg_rows(monkeypatch: pytest.MonkeyPatch) -> _Rows:
    rows = _Rows()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchrow", rows.fetchrow)
    monkeypatch.setattr(pg, "fetch", rows.fetch)
    monkeypatch.setattr(upstream_budget.ch, "get_client", lambda: _NoKeeper())
    return rows


async def test_postgres_creates_then_updates_on_the_token_it_read(pg_rows: _Rows) -> None:
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Grant)
    assert pg_rows.sent == [upstream_budget._PG_READ, upstream_budget._PG_INSERT]
    await upstream_budget.report(KEY, _answer(429, {"Retry-After": "30"}))
    row = pg_rows.rows[("acme", "cred-1", "docs", "search")]
    assert row["fencing_token"] == 2 and row["paused_until"] == NOW + 30
    assert row["shares"][share_key("a")]["cls"] == "live" and pg_rows.durable == [True]
    deny = await upstream_budget.acquire(KEY, 1, "sync", principal="sync")
    assert isinstance(deny, Deny) and deny.reason == "paused"
    assert pg_rows.durable == [True, False]  # the seen mark skips the flush
    found = await upstream_budget.states_for("acme", [("cred-1", "docs", "search")])
    [state] = found[("cred-1", "docs")]
    assert state.learned_rps == 2.5 and state.principals == 2


async def test_postgres_a_stale_token_is_a_conflict(pg_rows: _Rows, sleeps: list[float]) -> None:
    await upstream_budget.acquire(KEY, 1, "live", principal="a")
    store = upstream_budget._PgBudgets()
    state, _ = await store.read(KEY)
    assert await store.write(KEY, state, state, durable=True)
    assert not await store.write(KEY, state, state, durable=True)  # its token moved on
    assert not await store.write(KEY, gcra.EMPTY, state, durable=True)  # the row exists


async def test_postgres_a_bad_row_refuses(pg_rows: _Rows) -> None:
    await upstream_budget.acquire(KEY, 1, "live", principal="a")
    pg_rows.rows[("acme", "cred-1", "docs", "search")]["fencing_token"] = "junk"
    with pytest.raises(Unavailable):
        await upstream_budget.acquire(KEY, 1, "live", principal="a")


@pytest.mark.parametrize(
    "error", [pg.PostgresUnavailableError("down"), pg.PostgresRefusedError(ValueError("bad"))]
)
async def test_postgres_failures_refuse(
    pg_rows: _Rows, error: BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    pg_rows.fail = error
    with pytest.raises(Unavailable):
        await upstream_budget.acquire(KEY, 1, "live", principal="a")
    [record] = [r for r in caplog.records if r.name == upstream_budget.log.name]
    assert "cred-1" not in record.getMessage()  # never the credential's id
    assert record.levelname == (
        "ERROR" if isinstance(error, pg.PostgresRefusedError) else "WARNING"
    )


# -- the KeeperMap store ---------------------------------------------------------------------


class _Keeper:
    """`loom.upstream_budgets_km` in memory: a strict-mode create fails "Node exists" on a
    key that exists, an UPDATE of a key whose token moved fails its throwIf, and `fail` or
    `raise_on_write` make the reads or the writes raise."""

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, Any]] = {}
        self.sent: list[str] = []
        self.fail: BaseException | None = None
        self.raise_on_write: BaseException | None = None

    async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
        self.sent.append(sql)
        if self.fail is not None:
            raise self.fail
        assert sql == upstream_budget._KM_READ
        row = self.keys.get(params["k"])
        found = [(row["fencing_token"], row["state"])] if row else []
        return {"now_us": int(NOW * 1e6), "found": found}

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.sent.append(sql)
        if self.raise_on_write is not None:
            raise self.raise_on_write
        key = params["k"]
        if sql == upstream_budget._KM_CREATE:
            if key in self.keys:
                raise NODE_EXISTS
            self.keys[key] = {
                "fencing_token": 1,
                "state": params["state"],
                "org": params["org"],
                "credential_id": params["cred"],
                "upstream": params["up"],
                "method_class": params["mc"],
            }
            return
        assert sql == upstream_budget._KM_WRITE
        row = self.keys.get(key)
        if row is None:
            return
        if row["fencing_token"] != params["t"]:
            raise STALE
        row |= {"fencing_token": params["t1"], "state": params["state"]}

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
        self.sent.append(sql)
        assert sql == upstream_budget._KM_SCAN
        return [
            {**self.keys[k], "now_us": int(NOW * 1e6)} for k in params["keys"] if k in self.keys
        ]


@pytest.fixture
def keeper(monkeypatch: pytest.MonkeyPatch) -> _Keeper:
    keys = _Keeper()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(upstream_budget.ch, "get_client", lambda: keys)
    return keys


async def test_keeper_creates_then_updates_in_two_statements_a_grant(keeper: _Keeper) -> None:
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Grant)
    assert keeper.sent == [upstream_budget._KM_READ, upstream_budget._KM_CREATE]
    keeper.sent.clear()
    assert isinstance(await upstream_budget.acquire(KEY, 1, "live", principal="a"), Grant)
    assert keeper.sent == [upstream_budget._KM_READ, upstream_budget._KM_WRITE]
    [row] = keeper.keys.values()
    assert row["fencing_token"] == 2
    assert json.loads(row["state"])["shares"][share_key("a")]["cls"] == "live"
    keeper.sent.clear()
    found = await upstream_budget.states_for("acme", [("cred-1", "docs", "search")])
    [state] = found[("cred-1", "docs")]
    assert state.key == KEY and state.principals == 1
    assert keeper.sent == [upstream_budget._KM_SCAN]


def test_keeper_update_raises_unless_the_token_is_the_one_read() -> None:
    # The statement answers whether it landed: a moved token fails its throwIf, read by
    # `_keeper_conflict` as a conflict, and an error that only quotes the statement is not.
    sql = upstream_budget._KM_WRITE
    assert "throwIf(fencing_token != {t:UInt64}" in sql and "keeper_map_strict_mode = 1" in sql
    assert upstream_budget._STALE in sql and upstream_budget._keeper_conflict(STALE)
    assert upstream_budget._STALE in str(QUOTED) and not upstream_budget._keeper_conflict(QUOTED)


def test_keeper_states_for_reads_the_named_keys_alone() -> None:
    assert "WHERE budget_key IN {keys:Array(String)}" in upstream_budget._KM_SCAN
    assert f"LIMIT {upstream_budget.MAX_BUDGETS}" in upstream_budget._KM_SCAN


async def test_keeper_a_write_another_writer_beat_is_lost(keeper: _Keeper) -> None:
    await upstream_budget.acquire(KEY, 1, "live", principal="a")
    store = upstream_budget._KeeperBudgets(keeper)
    state, _ = await store.read(KEY)
    assert await store.write(KEY, state, state, durable=True)
    assert not await store.write(KEY, state, state, durable=True)  # the token moved on


@pytest.mark.parametrize("error", [BAD_VERSION, NODE_EXISTS, STALE])
async def test_keeper_bad_version_node_exists_and_the_throw_if_are_conflicts(
    keeper: _Keeper, error: BaseException
) -> None:
    await upstream_budget.acquire(KEY, 1, "live", principal="a")
    store = upstream_budget._KeeperBudgets(keeper)
    state, _ = await store.read(KEY)
    keeper.raise_on_write = error
    assert not await store.write(KEY, state, state, durable=True)
    assert not await store.write(KEY, gcra.EMPTY, state, durable=True)


async def test_keeper_a_write_sent_again_after_it_landed_only_grants_less(
    keeper: _Keeper, sleeps: list[float]
) -> None:
    real = keeper.execute
    resent: list[str] = []

    async def sent_twice_once(sql: str, params: dict[str, Any]) -> None:
        await real(sql, params)
        if not resent:
            resent.append(sql)
            await real(sql, params)  # the driver's retry of a create that landed

    keeper.execute = sent_twice_once  # type: ignore[method-assign]
    limit = Declared(10.0, burst=10.0)
    granted = [
        await upstream_budget.acquire(KEY, 1, "live", principal="a", declared=limit)
        for _ in range(12)
    ]
    # The landed create read as a conflict and the draw was decided again: the budget
    # counted a grant nobody uses, so of its burst of 10 it answered 9.
    assert resent == [upstream_budget._KM_CREATE] and _stats()["conflicts"] == 1
    assert sum(isinstance(g, Grant) for g in granted) == 9
    [row] = keeper.keys.values()
    assert gcra.from_json(1, json.loads(row["state"])).tat == pytest.approx(NOW + 1.0)


@pytest.mark.parametrize(
    ("where", "error"), [("read", KEEPER_LOSS), ("write", KEEPER_LOSS), ("write", QUOTED)]
)
async def test_keeper_a_connection_loss_or_an_error_quoting_the_update_refuses(
    keeper: _Keeper, where: str, error: BaseException
) -> None:
    if where == "read":
        keeper.fail = error
    else:
        await upstream_budget.acquire(KEY, 1, "live", principal="a")
        keeper.raise_on_write = error
    with pytest.raises(Unavailable):
        await upstream_budget.acquire(KEY, 1, "live", principal="a")
    assert _stats() == {"conflicts": 0, "contended": 0, "unavailable": 1, "unwritten_reports": 0}
