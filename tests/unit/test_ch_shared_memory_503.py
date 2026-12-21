"""CHClient answers ClickHouse running short of the server's or the user's memory (code
241 with "(total)", or the user's limit as "(for user)" or "User memory limit exceeded",
or an awaited mutation's 341 that quotes such a 241 as the error a part failed with) as a
503 OVERLOADED the caller retries, not a 500, and logs ClickHouse's line for it at most
once per interval; a statement's own memory cap stays its own error."""

from __future__ import annotations

from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.core.ch as ch_mod
from server.core.ch_errors import is_passing_state, is_shared_memory_limit
from server.core.errors import OverloadedError

# captured from ClickHouse 26.10 with max_server_memory_usage at 4 GiB
_TOTAL = (
    "Received ClickHouse exception, code: 241, server response: Code: 241. "
    "DB::Exception: (total) memory limit exceeded: would use 4.01 GiB (attempt to allocate "
    "chunk of 2.00 MiB), current RSS: 4.01 GiB, maximum: 4.00 GiB. (MEMORY_LIMIT_EXCEEDED) "
    "(version 26.10.3.7 (official build)) (for url http://localhost:18701)"
)
_USER = "Code: 241. DB::Exception: Memory limit (for user) exceeded: would use 12 GiB"
# captured from ClickHouse 26.5.1.882 with max_memory_usage_for_user=5000000
_USER_NOW = (
    "Code: 241. DB::Exception: User memory limit exceeded: would use 6.59 MiB (attempt to "
    "allocate chunk of 6.00 MiB), maximum: 4.77 MiB. OvercommitTracker decision: Query was "
    "selected to stop by OvercommitTracker: While executing AggregatingTransform. "
    "(MEMORY_LIMIT_EXCEEDED) (version 26.5.1.882 (official build))"
)
_QUERY = "Code: 241. DB::Exception: Memory limit (for query) exceeded: would use 2 GiB"


def _mutation_failed(reason: str) -> str:
    """An `ALTER TABLE … UPDATE … SETTINGS mutations_sync = 2` whose part failed with
    `reason`, as ClickHouse 26.12 answers it, its stack trace cut."""
    return (
        "Received ClickHouse exception, code: 341, server response: Code: 341. "
        "DB::Exception: Exception happened during execution of mutation 'mutation_2.txt' "
        f"with part 'all_1_1_0' reason: '{reason} (version 26.12.2.9 (official build))'. "
        "This error maybe retryable or not. In case of unretryable error, mutation can be "
        "killed with KILL MUTATION query \n\n. (UNFINISHED) (for url http://localhost:19010)"
    )


# captured with max_server_memory_usage at 1 GiB
_MUTATION_TOTAL = _mutation_failed(
    "Code: 241. DB::Exception: (total) memory limit exceeded: would use 3.45 GiB (attempt "
    "to allocate chunk of 2.98 GiB), current RSS: 309.99 MiB, maximum: 1.00 GiB. "
    "(MEMORY_LIMIT_EXCEEDED)"
)
_MUTATION_QUERY = _mutation_failed(f"{_QUERY}. (MEMORY_LIMIT_EXCEEDED)")
# A part refused for its own values, by a message that names the server's memory.
_MUTATION_THROW = _mutation_failed(
    "Code: 395. DB::Exception: (total) memory limit exceeded. (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"
)
_INACTIVE = (
    "Code: 341. DB::Exception: Mutation is not finished because some replicas are inactive "
    "right now: r2. (UNFINISHED)"
)


def _client() -> Any:
    c = ch_mod.CHClient.__new__(ch_mod.CHClient)
    c._client = None
    c.reconnects = 0

    async def _reconnect(seen: int | None = None) -> None:
        c.reconnects += 1

    c._reconnect = _reconnect  # type: ignore[method-assign]
    return c


def _raising(message: str):
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        raise DatabaseError(message)

    return fn, calls


@pytest.mark.parametrize("message", [_TOTAL, _USER, _USER_NOW, _MUTATION_TOTAL])
@pytest.mark.parametrize(
    ("op", "cls"), [("query_all", "read"), ("insert", "write"), ("execute", "ddl")]
)
async def test_the_servers_or_users_memory_running_short_is_a_503(
    message: str, op: str, cls: str
) -> None:
    fn, calls = _raising(message)
    with pytest.raises(OverloadedError) as caught:
        c = _client()
        await c._with_retry(op, fn, cls=cls)
    assert calls["n"] == 1 and c.reconnects == 0  # answered at once, not retried here
    assert caught.value.status_code == 503 and caught.value.extra.get("retry_after_s") == 5
    # the answer carries no ClickHouse text, and a rows' writer still reads it as passing
    assert "DB::Exception" not in str(caught.value)
    assert isinstance(caught.value.__cause__, DatabaseError)
    assert is_passing_state(caught.value)


async def test_a_statements_own_memory_cap_stays_its_error() -> None:
    fn, _ = _raising(_QUERY)
    with pytest.raises(DatabaseError):
        await _client()._with_retry("query_all", fn)


@pytest.mark.parametrize(
    ("message", "shared"),
    [
        (_MUTATION_TOTAL, True),
        # The code the part failed with decides, not the words its message holds.
        (_MUTATION_QUERY, False),
        (_MUTATION_THROW, False),
        (_INACTIVE, False),
    ],
)
def test_a_mutation_reads_as_the_error_its_part_failed_with(message: str, shared: bool) -> None:
    assert is_shared_memory_limit(DatabaseError(message)) is shared


@pytest.mark.parametrize("message", [_MUTATION_QUERY, _MUTATION_THROW])
async def test_a_mutation_that_failed_on_a_part_for_another_cause_stays_its_error(
    message: str,
) -> None:
    fn, calls = _raising(message)
    with pytest.raises(DatabaseError):
        await _client()._with_retry("execute", fn, cls="ddl")
    assert calls["n"] == 1


async def test_the_503s_cause_is_logged_once_per_interval_and_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(ch_mod, "_SHORT_OF_MEMORY", ch_mod._Refusals())
    monkeypatch.setattr(ch_mod.time, "monotonic", lambda: 1000.0)
    c = _client()
    with caplog.at_level("WARNING", logger=ch_mod.log.name):
        for _ in range(3):
            fn, _calls = _raising(_TOTAL)
            with pytest.raises(OverloadedError):
                await c._with_retry("query_all", fn)
    lines = [r.getMessage() for r in caplog.records if "short of memory" in r.getMessage()]
    assert len(lines) == 1  # the next two fall inside the interval
    assert "(total) memory limit exceeded" in lines[0] and "localhost" not in lines[0]
    assert ch_mod._SHORT_OF_MEMORY.total == 3 and ch_mod._SHORT_OF_MEMORY.since_log == 2


async def test_a_short_of_memory_503_counts_on_the_request() -> None:
    from server.core import request_work

    bag = request_work.RequestWork()
    fn, _calls = _raising(_TOTAL)
    with request_work.bind(bag), pytest.raises(OverloadedError):
        await _client()._with_retry("query_all", fn)
    assert bag.ch_refused == 1


@pytest.mark.parametrize(
    "first",
    [
        ConnectionResetError("Connection reset by peer"),
        DatabaseError("Code: 242. DB::Exception: Table is in readonly mode"),
    ],
)
async def test_a_retried_attempt_that_finds_clickhouse_short_of_memory_is_a_503(
    first: Exception,
) -> None:
    # A ClickHouse near its memory limit drops connections and loses Keeper sessions
    # too: the retry's answer is mapped as the first attempt's would be.
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise first
        raise DatabaseError(_TOTAL)

    c = _client()
    with pytest.raises(OverloadedError):
        await c._with_retry("query_all", fn)
    assert calls["n"] == 2 and c.reconnects == 1


class _StreamDriver:
    """A driver whose stream open meets ClickHouse short of the user's memory."""

    def __init__(self) -> None:
        self.opens = 0

    async def raw_stream(self, *_a: Any, **_k: Any) -> Any:
        self.opens += 1
        raise DatabaseError(_USER_NOW)


async def test_a_stream_open_that_finds_clickhouse_short_of_memory_is_a_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_pending(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ch_mod, "guard_pending_schema", no_pending)
    c = _client()
    c._client = driver = _StreamDriver()
    c._ensure_state()
    free = c._stream_slots._value
    with pytest.raises(OverloadedError):
        async with c.raw_stream("SELECT 1"):
            pass
    assert driver.opens == 1 and c._stream_slots._value == free  # its slot is released
