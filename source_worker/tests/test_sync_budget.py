"""A turn that paces its reader to the share a server answers: the steps it spaces,
the renewals it sends and when, a renewal the server does not answer, the upstream's
rate-limit answer it reports, a server without shares, and the table reader, which a
share paces only at a declared rate. Every wait is on a scripted clock."""

from __future__ import annotations

import asyncio
import bisect
import random
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any, Literal

import pytest
from loom_source_worker import sync
from loom_source_worker.budget import FEATURE, Pacer, observation
from loom_source_worker.loom_client import ToolCallerLoom
from loom_source_worker.readers.table import TableSource
from loom_source_worker.service_backend import ServiceBackend
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import ReaderError, SyncDocument, ToolResult
from table_fakes import Table, profile
from test_sync_engine import _Backend, _Clock, _refused, _Server, _Upstream
from test_table_reader import _Held, _rows
from test_table_reader import password as password  # the fixture

_THROTTLED = {"status": 429, "headers": {"retry-after": "30"}}
_BUDGET_FIELDS = ("budget_want_rps", "rate_limit_answers")
# A year or a zone offset too large for a datetime: a date parser raises OverflowError.
OUT_OF_RANGE_DATES = (
    "Mon, 01 Jan 99999999999 00:00:00 GMT",
    "Mon, 01 Jan 2026 00:00:00 +999999999999999999",
)


class _Shares(_Server):
    """`_Server` of a build that answers shares: its claims list the feature, and each
    exchange that asks for a share is answered `rps` a second for `lease_s`. `at` keeps
    the clock at each request."""

    def __init__(self, clock: _Clock, rps: float = 2.0, **fields: Any) -> None:
        super().__init__(**fields)
        self.clock, self.rps, self.lease_s = clock, rps, 5.0
        self.at: list[tuple[str, float]] = []

    async def call_tool(self, request: dict[str, Any]) -> ToolResult:
        self.at.append((request["op"].rsplit(".", 1)[-1], self.clock.t))
        return await super().call_tool(request)

    def _share(self, arguments: dict[str, Any], answer: ToolResult) -> ToolResult:
        if not answer.is_error and "budget_want_rps" in arguments:
            answer.structured["budget"] = {"rps": self.rps, "ends_in_s": self.lease_s}
        return answer

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        answer = self._share(arguments, super()._claim(arguments))
        answer.structured["server_features"] = [FEATURE]
        return answer

    def _stored(self, arguments: dict[str, Any]) -> ToolResult:
        return self._share(arguments, super()._stored(arguments))

    def _put(self, arguments: dict[str, Any]) -> ToolResult:
        return self._share(arguments, super()._put(arguments))

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        return self._share(arguments, super()._commit(arguments))

    def _renew(self, arguments: dict[str, Any]) -> ToolResult:
        if self._lost(arguments):
            return _refused("CLAIM_LOST")
        return self._share(arguments, ToolResult({"source_id": "source-1"}, [], False))


class _Slow(_Upstream):
    """A reader whose every fetch takes `fetch_s` on the clock, and whose fetch of a
    `throttled` document, and removal check of a `throttled_removals` one, is answered
    429 with `throttle_headers`."""

    def __init__(self, documents: dict[str, str], clock: _Clock, fetch_s: float) -> None:
        super().__init__(documents, page_size=5)
        self.clock, self.fetch_s = clock, fetch_s
        self.fetched_at: list[float] = []
        self.throttled: set[str] = set()
        self.throttled_removals: set[str] = set()
        self.throttle_headers = {"Retry-After": "30"}

    def _limited(self) -> ReaderError:
        return ReaderError("rate_limited", observation=observation(429, self.throttle_headers))

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        self.fetched_at.append(self.clock.t)
        if document_id in self.throttled:
            raise self._limited()
        return await super().fetch(document_id, deadline=deadline)

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        if document_id in self.throttled_removals:
            raise self._limited()
        return await super().removed(document_id, deadline=deadline)


def _documents(count: int) -> dict[str, str]:
    return {f"doc-{n:02d}": f"text {n}" for n in range(count)}


def _holding(server: _Server, upstream: _Slow) -> None:
    """Hold each document at the revision a fetch answers, which the listing does not
    name: every document is fetched, and none is put, so no exchange renews the share
    while the reader goes through a page."""
    upstream.revisions = False
    for document_id, text in upstream.documents.items():
        server.hold(document_id, upstream.revision(document_id), text)


async def _turn(server: _Server, upstream: _Upstream, clock: _Clock) -> TurnReport:
    async def sleep(seconds: float) -> None:
        clock.t += seconds

    return await run_turn(
        ToolCallerLoom(server.call_tool, org="acme", sleep=sleep),
        _Backend(upstream),
        readers=["mcp_mapped"],
        digests=["d" * 64],
        limits=SyncLimits(),
        now=clock,
        sleep=sleep,
        rand=random.Random(3),
    )


def _carried(server: _Server, op: str) -> list[dict[str, Any]]:
    return [arguments for arguments in server.sent(op) if set(_BUDGET_FIELDS) & set(arguments)]


async def test_a_turn_paces_its_reader_and_renews_while_a_page_is_held() -> None:
    """Fails when two fetches go closer than the share allows, when a slow reader's
    turn sends no renewal, or when a commit is sent only to renew the share."""
    clock = _Clock()
    server, upstream = _Shares(clock, rps=2.0), _Slow(_documents(12), clock, fetch_s=0.0)
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done"
    gaps = [b - a for a, b in zip(upstream.fetched_at, upstream.fetched_at[1:], strict=False)]
    assert min(gaps) >= 0.5 - 1e-9

    clock, baseline = _Clock(), _Server()
    upstream = _Slow(_documents(12), clock, fetch_s=0.0)
    _holding(baseline, upstream)
    await _turn(baseline, upstream, clock)
    clock = _Clock()
    slow, upstream = _Shares(clock, rps=2.0), _Slow(_documents(12), clock, fetch_s=3.0)
    _holding(slow, upstream)
    assert (await _turn(slow, upstream, clock)).outcome == "done"
    assert len(upstream.fetched) == 12 and not slow.sent("put")
    assert slow.sent("renew")
    assert all(one["budget_want_rps"] >= 1.0 for one in slow.sent("renew"))
    assert len(slow.sent("commit")) == len(baseline.sent("commit"))


async def test_the_upstreams_rate_limit_answer_reaches_the_last_commit() -> None:
    """Fails when a 429 the reader met is not reported before the share is released, or
    when its last commit asks for a share."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(4), clock, fetch_s=0.0)
    upstream.throttled = {"doc-02"}
    report = await _turn(server, upstream, clock)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    last = server.sent("commit")[-1]
    assert last["done"] and "budget_want_rps" not in last
    assert last["rate_limit_answers"] == [_THROTTLED]
    reported = [one.get("rate_limit_answers", []) for _, one in server.requests]
    assert sum(map(len, reported)) == 1


async def test_a_rate_limit_a_removal_check_met_ends_the_turn_and_reaches_the_last_commit() -> None:
    """Fails when the turn steps on after a removal check met the upstream's rate limit,
    or when the answer is not reported on the last commit."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(4), clock, fetch_s=0.0)
    _holding(server, upstream)
    upstream.fails = {"doc-01": "protocol"}
    upstream.throttled_removals = {"doc-01"}
    report = await _turn(server, upstream, clock)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    assert upstream.fetched == ["doc-00", "doc-01"]
    assert server.sent("commit")[-1]["rate_limit_answers"] == [_THROTTLED]


@pytest.mark.parametrize("date", OUT_OF_RANGE_DATES)
@pytest.mark.parametrize("header", ["Retry-After", "Date"])
async def test_an_out_of_range_rate_limit_date_ends_the_turn_as_a_rate_limit(
    header: str, date: str
) -> None:
    """Fails when a 429 whose Retry-After or Date is too large for a datetime raises out
    of the turn: the worker would stop, and the source, due again, would stop it on
    every turn."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(4), clock, fetch_s=0.0)
    upstream.throttled = {"doc-02"}
    upstream.throttle_headers = {"Retry-After": "Mon, 01 Jan 2026 00:00:30 GMT", header: date}
    report = await _turn(server, upstream, clock)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    [answer] = server.sent("commit")[-1]["rate_limit_answers"]
    assert answer["headers"][header.lower()] == date


async def test_a_renewal_a_replica_without_the_op_refuses_is_a_wait() -> None:
    """Fails when a 404 on `renew`, from a replica of the build before, ends the turn
    or lets a fetch go before the pacer renewed again one share's length later."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(6), clock, fetch_s=3.0)
    _holding(server, upstream)
    server.scripted["renew"] = [_refused("UNKNOWN_OP")]
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done" and report.counts["unchanged"] == 6
    renewals = [at for op, at in server.at if op == "renew"]
    assert len(renewals) >= 2 and renewals[1] - renewals[0] >= server.lease_s
    held = [at for at in upstream.fetched_at if renewals[0] <= at < renewals[1]]
    assert held == []


async def test_a_renewal_over_the_servers_rate_limit_waits_its_retry_after() -> None:
    """Fails when a 429 on `renew` ends the turn, or when a fetch goes before the wait it
    asked for has passed and a renewal was answered."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(6), clock, fetch_s=3.0)
    _holding(server, upstream)
    limited = _refused("RATE_LIMITED", retry_after_s=20)
    server.scripted["renew"] = [limited, limited]
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done" and report.counts["unchanged"] == 6
    renewals = [at for op, at in server.at if op == "renew"]
    # One wait of the client's, one hold of the pacer's, then the renewal answered.
    assert renewals[2] - renewals[0] >= 40.0
    fetched = [at for at in upstream.fetched_at if renewals[0] <= at < renewals[2]]
    assert fetched == []


async def test_a_server_without_shares_gets_no_budget_field_and_no_renewal() -> None:
    """Fails when a turn against a server of the build before sends a field after its
    claim that the server does not read, sends `renew`, or waits for a share."""
    clock = _Clock()
    server, upstream = _Server(), _Slow(_documents(12), clock, fetch_s=0.0)
    upstream.throttled = {"doc-05"}
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done"
    assert server.sent("claim")[0]["budget_want_rps"] == 1.0
    assert not server.sent("renew")
    for op in ("stored", "put", "commit"):
        assert _carried(server, op) == []
    assert clock.t == 0.0


class _Before(Pacer):
    """The pacing of a worker of the build before shares: none. It reads no field of an
    answer, so a turn sends and parses what a turn of that build does."""

    def take(self, answer: Mapping[str, Any], *, features: frozenset[str] | None = None) -> bool:
        return False


class _Answering(_Server):
    """`_Server` whose every answer carries this build's `server_features`, with a word
    no build serves yet, and a `budget`, asked for or not."""

    async def call_tool(self, request: dict[str, Any]) -> ToolResult:
        answer = await super().call_tool(request)
        if not answer.is_error:
            answer.structured["server_features"] = [FEATURE, "a_later_word"]
            answer.structured["budget"] = {"rps": 0.0, "ends_in_s": 1.0, "paused_for_s": 30.0}
        return answer


async def test_a_worker_of_the_build_before_ignores_the_budget_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an answer's `server_features` or `budget` changes what a worker that
    reads neither sends, uploads or reports: a worker of the build before keeps its
    readers' pacing against this build's answers, as against its own."""
    monkeypatch.setattr(sync, "Pacer", _Before)
    turns = []
    for server in (_Server(), _Answering()):
        clock = _Clock()
        report = await _turn(server, _Slow(_documents(12), clock, fetch_s=0.0), clock)
        turns.append((report, server.requests, clock.t))
    assert turns[0] == turns[1]
    report, requests, waited = turns[1]
    assert (report.outcome, report.counts["uploaded"], waited) == ("done", 12, 0.0)
    assert not [one for op, one in requests if op != "claim" and set(_BUDGET_FIELDS) & set(one)]


class _TableShares(_Held):
    """A table source's server that answers the turn `budget` as its share."""

    def __init__(self, budget: dict[str, Any]) -> None:
        super().__init__()
        self.budget = budget

    def _share(self, arguments: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        if "budget_want_rps" in arguments:
            answer["budget"] = dict(self.budget)
        return answer

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        answer.update(server_features=[FEATURE], budget=dict(self.budget))
        return answer

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._share(arguments, await super().stored(arguments))

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._share(arguments, await super().put(arguments))

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._share(arguments, await super().commit(arguments))

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("renew", arguments)
        return self._share(arguments, {"source_id": "source-1"})


class _TimedTable(Table):
    """The scripted table, keeping the clock at each fetch's statement."""

    def __init__(self, clock: _Clock, count: int) -> None:
        super().__init__(_rows(count))
        self.clock = clock
        self.fetched_at: list[float] = []

    async def handle_async_request(self, request: Any) -> Any:
        response = await super().handle_async_request(request)
        if self.sent[-1][0] == "body":
            self.fetched_at.append(self.clock.t)
        return response


async def _table_turn(loom: _TableShares, rows: int, password: Path) -> tuple[_TimedTable, float]:
    """A table source's turn over `rows` rows: the table, and the seconds the turn's
    pacer slept."""
    clock = _Clock()
    clock.t = asyncio.get_running_loop().time()  # the reader's deadline is on the loop's
    table, slept = _TimedTable(clock, rows), [0.0]
    held = profile(password)

    async def sleep(seconds: float) -> None:
        slept[0] += seconds
        clock.t += seconds

    backend = ServiceBackend(
        [held], {"table": partial(TableSource, transport=table, resolve=table.resolve)}
    )
    loom.digest = held.digest
    report = await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(documents_per_turn=rows),
        now=clock,
        sleep=sleep,
        rand=random.Random(5),
    )
    assert report.outcome == "done" and report.counts["uploaded"] == rows
    return table, slept[0]


async def test_table_reader_turn_rate(password: Path) -> None:
    """Fails when a table source's turn, whose database answers no rate limit, waits for
    a share no namespace admin declared (it would read about 18,000 rows an hour), or
    goes past a declared rate."""
    loom = _TableShares({"rps": 5.0, "ends_in_s": 5.0, "declared": False})
    table, slept = await _table_turn(loom, 2000, password)
    assert slept == 0.0 and len(table.fetched_at) == 2000
    assert not loom.sent("renew")
    after_claim = [arguments for op, arguments in loom.ops if op != "claim"]
    assert not [one for one in after_claim if set(_BUDGET_FIELDS) & set(one)]

    loom = _TableShares({"rps": 50.0, "ends_in_s": 5.0, "declared": True})
    table, slept = await _table_turn(loom, 2000, password)
    at = table.fetched_at
    assert len(at) == 2000 and slept >= (2000 - 1) / 50 - 1e-6
    busiest = max(bisect.bisect_left(at, first + 1.0 - 1e-6) - n for n, first in enumerate(at))
    assert busiest <= 50
