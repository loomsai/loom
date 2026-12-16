"""The integration suite's resend of a contended write sends again only a 503
`ADMISSION_CONTENDED`, after the wait the refusal names, a bounded number of times."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.integration import _resources
from tests.integration._resources import past_admission_contention


def _refused(status: int, code: str, **more: Any) -> httpx.Response:
    return httpx.Response(status, json={"detail": {"code": code, "message": "m", **more}})


def _contended(**more: Any) -> httpx.Response:
    # As a contended `memory.amend` is answered: the op is not idempotent, so the
    # answer's `retryable` is false although the refused write stored nothing.
    return _refused(503, "ADMISSION_CONTENDED", retryable=False, **more)


class _Server:
    """Answers each send with the next of `answers`, the last one from then on."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.sends = 0

    async def __call__(self) -> httpx.Response:
        self.sends += 1
        return self.answers[min(self.sends, len(self.answers)) - 1]


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits the helper made, none of them slept."""
    made: list[float] = []

    async def wait(seconds: float) -> None:
        made.append(seconds)

    monkeypatch.setattr(_resources.asyncio, "sleep", wait)
    return made


async def test_a_contended_write_is_sent_again_after_the_wait_it_names(waits: list[float]) -> None:
    # Fails when the refusal is returned to the caller, or when the resend does not wait
    # the refusal's `retry_after_s`, one second when it names none.
    done = httpx.Response(200, json={"amended": True})
    server = _Server(_contended(retry_after_s=2), _contended(), done)

    assert await past_admission_contention(server) is done
    assert (server.sends, waits) == (3, [2.0, 1.0])


@pytest.mark.parametrize(
    "answer",
    [
        _refused(503, "OVERLOADED", retry_after_s=1, retryable=True),
        _refused(503, "PROJECTION_BEHIND", retry_after_s=1, retryable=True),
        _refused(503, "PUBLICATION_PENDING"),
        _refused(500, "INTERNAL_ERROR"),
        _refused(409, "ADMISSION_CONTENDED"),
        httpx.Response(503, json={"detail": "starting"}),
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(502, text="Bad Gateway"),
        httpx.Response(200, json={"amended": True}),
    ],
    ids=[
        "overloaded",
        "projection-behind",
        "publication-pending",
        "internal-error",
        "the-code-under-409",
        "a-503-whose-detail-is-text",
        "a-503-with-no-json",
        "a-502-with-no-json",
        "a-200",
    ],
)
async def test_any_other_answer_is_returned_after_one_send(
    answer: httpx.Response, waits: list[float]
) -> None:
    # Fails when another 5xx, another code under 503 or a body that is no error
    # envelope is sent again: such a call may have stored its write.
    server = _Server(answer)

    assert await past_admission_contention(server) is answer
    assert (server.sends, waits) == (1, [])


async def test_a_write_contended_at_every_send_is_returned_after_ten(waits: list[float]) -> None:
    # Fails when the helper sends without a bound, or hides the last refusal.
    refusal = _contended(retry_after_s=1)
    server = _Server(refusal)

    assert await past_admission_contention(server) is refusal
    assert (server.sends, waits) == (10, [1.0] * 9)
