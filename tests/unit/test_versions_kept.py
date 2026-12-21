"""The erasure integration tests' merge pause resumes every table it paused, on the
table's own pending delete or when its poll fails, and a failed poll fails the test."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tests.integration import _versions_kept
from tests.integration._versions_kept import versions_kept

ORG = "acme"
FIRST, SECOND = "loom.first", "loom.second"
Rows = list[dict[str, str]]


def _start(table: str) -> str:
    return f"SYSTEM START MERGES {table}"


class _Client:
    """The pause's two calls. `execute` records each statement, and the first START
    MERGES awaits `first_start` when one is given; `query_all` records the tables each
    poll names and answers it with the next of `polls`, raising one that is an error,
    and sets `drained` once it has answered the last."""

    def __init__(
        self, *polls: Rows | Exception, first_start: Callable[[], Awaitable[Any]] | None = None
    ) -> None:
        self.polls, self.first_start = list(polls), first_start
        self.statements: list[str] = []
        self.polled: list[list[str]] = []
        self.drained = asyncio.Event()

    async def execute(self, sql: str) -> None:
        self.statements.append(sql)
        if sql.startswith("SYSTEM START") and (hook := self.first_start):
            self.first_start = None
            await hook()

    async def query_all(self, sql: str, params: dict[str, Any]) -> Rows:
        self.polled.append(params["tables"])
        answer = self.polls.pop(0) if self.polls else []
        if not self.polls:
            self.drained.set()
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Client], _Client]:
    def installed(ch: _Client) -> _Client:
        monkeypatch.setattr(_versions_kept, "get_client", lambda: ch)
        return ch

    return installed


async def _settled() -> None:
    """Loop turns enough for the poller to do what it can without a sleep."""
    for _ in range(10):
        await asyncio.sleep(0)


async def test_each_table_resumes_on_its_own_pending_delete(
    install: Callable[[_Client], _Client],
) -> None:
    ch = install(_Client([{"t": FIRST}], [{"t": SECOND}]))
    async with versions_kept(ORG, FIRST, SECOND):
        await _settled()
        assert ch.statements[-1] == _start(FIRST)
        await asyncio.wait_for(ch.drained.wait(), 5)
        await _settled()
    # A poll names only the tables still paused, and nothing is started twice.
    assert ch.polled == [[FIRST, SECOND], [SECOND]]
    stops = [f"SYSTEM STOP MERGES {t}" for t in (FIRST, SECOND)]
    assert ch.statements == [*stops, _start(FIRST), _start(SECOND)]


async def test_a_failed_poll_resumes_merges_in_the_block_and_fails_at_exit(
    install: Callable[[_Client], _Client],
) -> None:
    """The step in the block would otherwise wait on a mutation the paused tables never
    apply."""
    ch = install(_Client(RuntimeError("poll failed")))
    with pytest.raises(RuntimeError, match="poll failed"):
        async with versions_kept(ORG, FIRST, SECOND):
            await _settled()
            assert ch.statements[2:] == [_start(FIRST), _start(SECOND)]


async def test_merges_resume_at_exit_when_the_pollers_resume_fails(
    install: Callable[[_Client], _Client],
) -> None:
    async def refuse() -> None:
        raise RuntimeError("start failed")

    ch = install(_Client(first_start=refuse))
    with pytest.raises(RuntimeError, match="start failed"):
        async with versions_kept(ORG, FIRST):
            await _settled()
    assert ch.statements.count(_start(FIRST)) == 2


async def test_a_cancelled_test_stays_cancelled_while_the_poller_winds_down(
    install: Callable[[_Client], _Client],
) -> None:
    """Cancelling the test while its exit waits on the poller's resume ends the test
    cancelled, with merges started again."""
    held = asyncio.Event()

    async def hold() -> None:
        held.set()
        await asyncio.Event().wait()

    ch = install(_Client(first_start=hold))

    async def case() -> None:
        async with versions_kept(ORG, FIRST):
            await _settled()

    task = asyncio.create_task(case())
    await held.wait()  # the exit cancelled the poller and waits on its resume
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ch.statements.count(_start(FIRST)) == 2
