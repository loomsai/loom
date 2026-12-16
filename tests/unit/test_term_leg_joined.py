"""The integration suite's read of an answer the term leg served: an answer whose search
did not wait for the leg is read again, 0.1 s apart, and any other answer is returned as
it came, after one read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom.memory import MemorySearchResult

from server.memory.app.search import term_leg
from server.observability import degradations
from tests.integration import _eventually
from tests.integration._eventually import term_leg_joined


class _Server:
    """Answers each read with the next of `answers`, the last one from then on."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.reads = 0

    async def __call__(self) -> Any:
        self.reads += 1
        return self.answers[min(self.reads, len(self.answers)) - 1]


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits the helper made, none of them slept."""
    made: list[float] = []

    async def wait(seconds: float) -> None:
        made.append(seconds)

    monkeypatch.setattr(_eventually.asyncio, "sleep", wait)
    return made


async def _late_leg_notes() -> list[str]:
    """The notes of a request whose term leg was not done within its wait, as the
    server's own code writes them."""
    never = asyncio.Event()

    async def leg() -> term_leg.TermLeg:
        await never.wait()
        return term_leg.TermLeg("complete")

    degradations.begin()
    late = await term_leg.outcome(asyncio.create_task(leg()), 0.01)
    assert late.status == "timed_out"
    return degradations.current()


async def test_an_answer_that_did_not_wait_for_its_leg_is_read_again(waits: list[float]) -> None:
    # Fails when the helper's note and the server's differ, or when the first answer
    # is returned.
    notes = await _late_leg_notes()
    late = {"results": [], "term_leg": "timed_out", "degraded": notes}
    joined = {"results": [{"memory_key": "definition/arr", "governed": True}]}
    server = _Server(late, dict(late), joined)

    assert await term_leg_joined(server) is joined
    assert (server.reads, waits) == (3, [0.1, 0.1])


async def test_an_answer_with_no_hit_is_returned_and_not_waited_on(waits: list[float]) -> None:
    # Fails when the answer itself is the value the wait tests: a result with no hit is
    # an empty list.
    (note,) = await _late_leg_notes()
    late = MemorySearchResult([], term_leg="timed_out", degraded=(note,))
    empty = MemorySearchResult([], term_leg="empty")
    server = _Server(late, empty)

    assert await term_leg_joined(server, max_wait=1.0) is empty
    assert (server.reads, waits) == (2, [0.1])


@pytest.mark.parametrize(
    "answer",
    [
        {"results": [], "term_leg": "complete"},
        {
            "results": [],
            "term_leg": "complete",
            "degraded": ["rerank: input_order_kept (ReadTimeout)"],
        },
        {
            "results": [],
            "term_leg": "failed",
            "degraded": ["memory.search: term_definitions_withheld (ConnectionError)"],
        },
        MemorySearchResult([], term_leg="failed", degraded=("rerank: input_order_kept (OSError)",)),
    ],
    ids=["no-note", "another-note", "a-failed-leg", "another-note-on-the-sdk-result"],
)
async def test_any_other_answer_is_returned_after_one_read(answer: Any, waits: list[float]) -> None:
    # Fails when another note, or a leg withheld for another reason than its wait, is
    # read again: such an answer must reach the assertions it fails.
    server = _Server(answer)

    assert await term_leg_joined(server) is answer
    assert (server.reads, waits) == (1, [])


async def test_no_joined_answer_within_the_wait_names_the_setting_to_raise(
    waits: list[float],
) -> None:
    # Fails when the last late answer is returned, or when the failure does not say how
    # a machine that cannot finish the leg in its wait runs these cases.
    late = {"results": [], "term_leg": "timed_out", "degraded": await _late_leg_notes()}
    server = _Server(late)

    with pytest.raises(AssertionError, match="LOOM_MEMORY_TERM_LEG_WAIT_MS") as failure:
        await term_leg_joined(server, max_wait=0.05)
    assert "no search waited for its term leg" in str(failure.value)
    assert server.reads > 1
