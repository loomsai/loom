"""The retry policy as one validated object with a per-call
override, timeouts retried only under idempotency, Retry-After honoured on a
retried status, and logging through the `loom` logger with one redaction
point. Server-free: httpx.MockTransport."""

from __future__ import annotations

import logging
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import loom
import pytest
from loom import Agent, SyncAgent
from loom._logging import (
    SensitiveHeadersFilter,
    logger,
    parse_log_level,
    redact_header_value,
    redact_headers,
    redact_text,
)
from loom.errors import BackendUnavailable, LoomError, NotFound, Overloaded
from loom.retry import DEFAULT_RETRY_POLICY, RetryPolicy, coerce_policy
from loom.transport import Transport

KEY = "sk-loom-very-secret-1234"


def _mock(t: Transport, handler: Any) -> None:
    t._client = httpx.AsyncClient(
        base_url=t.base_url,
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {KEY}"},
    )


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import loom.transport as tmod

    out: list[float] = []

    async def _sleep(s: float) -> None:
        out.append(s)

    monkeypatch.setattr(tmod.asyncio, "sleep", _sleep)
    return out


# ---- the policy object ---------------------------------------------------


def test_defaults_and_validation_name_the_field() -> None:
    p = DEFAULT_RETRY_POLICY
    assert p.max_attempts == 3 and 408 in p.statuses and 503 in p.statuses and 429 not in p.statuses
    assert p.retry_timeouts == "idempotent" and p.max_retry_after_s == 60.0
    assert math.isinf(p.total_backoff_budget_s)
    with pytest.raises(ValueError, match="retry.max_attempts must be an integer >= 1, got 0"):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError, match="retry.backoff_s must be a non-negative number"):
        RetryPolicy(backoff_s=-1)
    with pytest.raises(ValueError, match="retry.backoff_jitter must be within 0..1"):
        RetryPolicy(backoff_jitter=2)
    with pytest.raises(ValueError, match="retry_timeouts must be never"):
        RetryPolicy(retry_timeouts="sometimes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-HTTP status 42"):
        RetryPolicy(statuses=frozenset({42}))
    with pytest.raises(ValueError, match="retry has no field \\['max_retries'\\]"):
        p.replace(max_retries=5)
    q = p.replace(max_attempts=5, statuses=[502, 503])
    assert (
        q.max_attempts == 5 and q.statuses == frozenset({502, 503}) and q.backoff_s == p.backoff_s
    )
    assert coerce_policy({"max_attempts": 1}, p).max_attempts == 1
    assert coerce_policy(None, p) is p and coerce_policy(q, p) is q
    with pytest.raises(TypeError, match="retry must be a RetryPolicy or a dict"):
        coerce_policy(3, p)  # type: ignore[arg-type]
    assert p.as_dict()["statuses"][:2] == [408, 500]


def test_backoff_doubles_is_capped_and_jittered_inside_the_band() -> None:
    p = RetryPolicy(backoff_s=0.1, backoff_max_s=0.35, backoff_jitter=0.5)
    assert p.backoff_for(1, lambda: 0.5) == pytest.approx(0.1)
    assert p.backoff_for(2, lambda: 0.5) == pytest.approx(0.2)
    assert p.backoff_for(3, lambda: 0.5) == pytest.approx(0.35)
    assert p.backoff_for(1, lambda: 0.0) == pytest.approx(0.075)
    assert p.backoff_for(1, lambda: 1.0) == pytest.approx(0.125)


def test_agent_and_sync_agent_take_a_policy_and_repr_shows_attempts() -> None:
    a = Agent(org="o", namespace="n", agent="a", api_key="k", retry={"max_attempts": 5})
    assert a.transport.retry.max_attempts == 5 and "retry=5 attempts" in repr(a.transport)
    with pytest.raises(ValueError, match="retry.max_attempts"):
        Agent(org="o", namespace="n", agent="a", api_key="k", retry={"max_attempts": 0})
    with SyncAgent(
        org="o", namespace="n", agent="a", api_key="k", retry=RetryPolicy(max_attempts=1)
    ) as sa:
        assert sa.transport.retry.max_attempts == 1
    assert loom.RetryPolicy is RetryPolicy and loom.DEFAULT_RETRY_POLICY is DEFAULT_RETRY_POLICY


# ---- the transport under a policy ---------------------------------------


async def test_retry_after_is_honoured_on_a_retried_503_and_capped(sleeps: list[float]) -> None:
    n = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal n
        n += 1
        if n == 1:
            return httpx.Response(
                503,
                json={"detail": {"code": "OVERLOADED", "message": "busy"}},
                headers={"Retry-After": "2"},
            )
        if n == 2:
            return httpx.Response(
                503,
                json={"detail": {"code": "OVERLOADED", "message": "busy"}},
                headers={"Retry-After": "3600"},
            )
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", retry=RetryPolicy(backoff_s=0.1, backoff_jitter=0))
    _mock(t, handler)
    assert await t.post("/v1/memory.get", {}) == {"ok": True}
    assert sleeps == [pytest.approx(2.0), pytest.approx(0.2)]
    await t.close()


@pytest.mark.parametrize("headers", [{"Retry-After": "3"}, {}], ids=["header", "body-only"])
async def test_an_overloaded_503_waits_the_servers_hint(
    sleeps: list[float], headers: dict[str, str]
) -> None:
    """The server sends `retry_after_s` in the body and as `Retry-After`; a
    server that sends only the body field is honoured too."""
    n = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal n
        n += 1
        if n == 1:
            detail = {"code": "OVERLOADED", "message": "busy", "retry_after_s": 3}
            return httpx.Response(503, json={"detail": detail}, headers=headers)
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", retry=RetryPolicy(backoff_s=0.1, backoff_jitter=0))
    _mock(t, handler)
    assert await t.post("/v1/memory.get", {}) == {"ok": True}
    assert sleeps == [pytest.approx(3.0)]
    await t.close()


async def test_a_key_still_running_is_retried_with_the_same_key(sleeps: list[float]) -> None:
    """A write that timed out client-side and is retried while the first
    request runs waits for its answer; a read sends no key at all."""
    keys: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        keys.append(req.headers.get("Idempotency-Key"))
        if req.url.path == "/v1/memory.set" and len(keys) == 1:
            detail = {"code": "IDEMPOTENT_IN_PROGRESS", "message": "m", "in_progress": True}
            return httpx.Response(503, json={"detail": detail}, headers={"Retry-After": "1"})
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", retry=RetryPolicy(backoff_s=0.1, backoff_jitter=0))
    _mock(t, handler)
    assert await t.post("/v1/memory.set", {}) == {"ok": True}
    assert sleeps == [pytest.approx(1.0)]
    assert keys[0] is not None and keys[0] == keys[1]
    assert await t.post("/v1/memory.get", {}) == {"ok": True}
    assert keys[2] is None
    await t.close()


async def test_per_call_override_disables_retries_and_the_transport_policy_stays(
    sleeps: list[float],
) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return (
            httpx.Response(502, text="bad gateway") if calls < 3 else httpx.Response(200, json={})
        )

    t = Transport("http://x")
    _mock(t, handler)
    with pytest.raises(BackendUnavailable):
        await t.post("/v1/memory.get", {}, retry={"max_attempts": 1})
    assert calls == 1
    await t.post("/v1/memory.get", {})
    assert calls == 3 and len(sleeps) == 1
    await t.close()


@pytest.mark.parametrize(
    ("status", "code", "posts"),
    [(502, "", 1), (503, "OVERLOADED", 1), (500, "INTERNAL", 1), (503, "AUTH_UNAVAILABLE", 2)],
)
async def test_a_5xx_is_retried_for_a_non_idempotent_op_only_when_it_never_ran(
    sleeps: list[float], status: int, code: str, posts: int
) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status, json={"detail": {"code": code, "message": "x"}})
        return httpx.Response(200, json={})

    t = Transport("http://x")
    _mock(t, handler)
    if posts == 1:
        with pytest.raises(BackendUnavailable):
            await t.post("/v1/memory.set_from_messages", {})
    else:
        await t.post("/v1/memory.set_from_messages", {})
    assert calls == posts
    calls = 0
    await t.post("/v1/memory.get", {})  # idempotent: every retried status retries
    assert calls == 2
    await t.close()


@pytest.mark.parametrize(("reason", "posts"), [("idempotency_unavailable", 2), ("", 1)])
async def test_a_keyed_write_the_replay_gate_refused_is_resent_with_its_key(
    sleeps: list[float], reason: str, posts: int
) -> None:
    """The server refuses a keyed call whose idempotency store did not answer before
    running it: an op that is not idempotent is resent too, under the same key."""
    keys: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        keys.append(req.headers.get("Idempotency-Key"))
        if len(keys) == 1:
            detail = {"code": "BACKEND_UNAVAILABLE", "message": "x", "retryable": True}
            return httpx.Response(503, json={"detail": {**detail, "reason": reason}})
        return httpx.Response(200, json={})

    t = Transport("http://x")
    _mock(t, handler)
    if posts == 1:
        with pytest.raises(BackendUnavailable):
            await t.post("/v1/memory.set_from_messages", {})
    else:
        await t.post("/v1/memory.set_from_messages", {})
    assert len(keys) == posts and keys[0] and set(keys) == {keys[0]}
    await t.close()


@pytest.mark.parametrize(
    "code",
    [
        "ANALYSIS_UNAVAILABLE",
        "CODED_WIDTH_MISMATCH",
        "EGRESS_REFUSED",
        "GATEWAY_REQUIRED",
        "MODEL_CALL_UNATTRIBUTED",
        "TENANCY_REFUSED",
    ],
)
async def test_a_configuration_error_is_not_retried(sleeps: list[float], code: str) -> None:
    """A 503 an operator must fix: a retry gets the same answer."""
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"detail": {"code": code, "message": "x"}})

    t = Transport("http://x")
    _mock(t, handler)
    with pytest.raises(BackendUnavailable):
        await t.post("/v1/memory.get", {})  # idempotent, yet not retried
    assert calls == 1 and sleeps == []
    await t.close()


async def test_a_provider_past_the_retry_share_is_not_resent(sleeps: list[float]) -> None:
    """A resend adds to the load the server's retry share sheds: the caller gets the
    error, retryable after its wait, and decides."""
    calls = 0
    detail = {
        "code": "RETRY_BUDGET_EXHAUSTED",
        "message": "x",
        "category": "dependency",
        "retryable": True,
        "retry_after_s": 57,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"detail": detail}, headers={"Retry-After": "57"})

    t = Transport("http://x")
    _mock(t, handler)
    with pytest.raises(BackendUnavailable) as raised:
        await t.post("/v1/memory.set", {})  # idempotent, yet not resent
    assert calls == 1 and sleeps == []
    assert raised.value.retryable and raised.value.detail["retry_after_s"] == 57
    await t.close()


async def test_timeouts_retry_only_for_ops_the_server_dedups_unless_told(
    sleeps: list[float],
) -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if len([c for c in calls if c == req.url.path]) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x")
    _mock(t, handler)
    assert await t.post("/v1/memory.set", {}) == {"ok": True}  # its key is deduplicated
    assert calls.count("/v1/memory.set") == 2
    # Read-only: no replay, so a retry would run a second `memory.ask` beside the first.
    with pytest.raises(BackendUnavailable, match="ReadTimeout"):
        await t.post("/v1/memory.ask", {})
    assert calls.count("/v1/memory.ask") == 1
    # Not idempotent: surfaces at once — as the typed error naming the server,
    # the httpx exception as its cause.
    with pytest.raises(BackendUnavailable, match="no response from http://x: ReadTimeout") as exc:
        await t.post("/v1/memory.set_from_messages", {})
    assert isinstance(exc.value.__cause__, httpx.ReadTimeout)
    assert calls.count("/v1/memory.set_from_messages") == 1
    calls.clear()
    assert await t.post("/v1/memory.set_from_messages", {}, retry={"retry_timeouts": "always"}) == {
        "ok": True
    }
    assert len(calls) == 2
    calls.clear()
    with pytest.raises(BackendUnavailable, match="no response from http://x"):
        await t.post("/v1/memory.get", {}, retry={"retry_timeouts": "never"})
    assert len(calls) == 1
    await t.close()


async def test_connection_errors_retry_by_default_and_not_when_told(sleeps: list[float]) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={})

    t = Transport("http://x")
    _mock(t, handler)
    await t.post("/v1/memory.get", {})
    assert calls == 2
    calls = 0
    with pytest.raises(BackendUnavailable, match="cannot reach http://x: ConnectError") as exc:
        await t.post("/v1/memory.get", {}, retry={"retry_connection_errors": False})
    assert exc.value.code == "NETWORK" and isinstance(exc.value.__cause__, httpx.ConnectError)
    assert calls == 1
    await t.close()


async def test_total_backoff_budget_stops_before_the_attempt_count(sleeps: list[float]) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="boom")

    t = Transport(
        "http://x",
        retry=RetryPolicy(
            max_attempts=4, backoff_s=1.0, backoff_jitter=0, total_backoff_budget_s=3.5
        ),
    )
    _mock(t, handler)
    with pytest.raises(BackendUnavailable):
        await t.post("/v1/memory.get", {})
    assert sleeps == [pytest.approx(1.0), pytest.approx(2.0)] and calls == 3
    await t.close()


async def test_statuses_are_the_policys_and_4xx_never_retry(sleeps: list[float]) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if req.url.path.endswith("408"):
            return httpx.Response(408) if calls == 1 else httpx.Response(200, json={})
        return httpx.Response(404, json={"detail": "Not Found"})

    t = Transport("http://x")
    _mock(t, handler)
    await t.post("/v1/op.408", {})
    assert calls == 2
    calls = 0
    with pytest.raises(NotFound):
        await t.post("/v1/op.404", {})
    assert calls == 1
    t2 = Transport("http://x", retry={"statuses": [502]})
    _mock(t2, lambda req: httpx.Response(500, text="boom"))
    with pytest.raises(BackendUnavailable):
        await t2.post("/v1/memory.get", {})
    await t.close()
    await t2.close()


async def test_the_pacing_loop_is_unchanged_a_429_is_not_a_retry(sleeps: list[float]) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return (
            httpx.Response(429, headers={"Retry-After": "1"})
            if calls == 1
            else httpx.Response(200, json={})
        )

    t = Transport(
        "http://x", retry={"max_attempts": 1}
    )  # retries off; pacing still handles the 429
    _mock(t, handler)
    await t.post("/v1/memory.set", {})
    assert calls == 2 and sleeps == [1.0]
    await t.close()


# ---- logging -------------------------------------------------------------


def test_redaction_and_levels() -> None:
    assert redact_header_value("Authorization", f"Bearer {KEY}") == "Bearer …1234"
    assert redact_header_value("authorization", "Bearer short") == "Bearer …"
    assert redact_header_value("X-Api-Key", KEY) == "…1234"
    assert redact_header_value("X-Request-Id", "rid") == "rid"
    assert redact_headers({"Authorization": f"Bearer {KEY}", "Accept": "a"}) == {
        "Authorization": "Bearer …1234",
        "Accept": "a",
    }
    assert (
        redact_text(f"headers={{'Authorization': 'Bearer {KEY}'}}")
        == "headers={'Authorization': 'Bearer …1234'}"
    )
    assert (
        parse_log_level(" INFO ", "x") == logging.INFO
        and parse_log_level("off", "x") > logging.CRITICAL
    )
    with pytest.raises(ValueError, match="LOOM_LOG_LEVEL: invalid log level 'loud'"):
        parse_log_level("loud", "LOOM_LOG_LEVEL")
    assert any(isinstance(f, SensitiveHeadersFilter) for f in logger.filters)
    assert any(isinstance(h, logging.NullHandler) for h in logger.handlers)


# A header, its value and the text a log line shows for it. The TypeScript and Ruby
# clients' suites hold the same rows (`sdk/typescript/src/logging.test.ts`,
# `sdk/ruby/test/logging_test.rb`).
SHOWN = [
    ("Authorization", "Bearer made-up-token-0001", "Bearer …0001"),
    ("Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"),
    ("Proxy-Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"),
    ("Proxy-Authorization", "basic bWFkZTp1cC1wYXNzd29yZA==", "basic …"),
    ("AUTHORIZATION", "Bearer made-up-token-0001", "Bearer …0001"),
    ("Authorization", "bearer made-up-token-0001", "bearer …0001"),
    ("Authorization", "Token made-up-token-0001", "Token …0001"),
    ("Authorization", "Digest made-up-digest-0001", "…0001"),
    ("Authorization", "Bearer made up token", "Bearer …"),
    ("Authorization", "Bearer made up tok", "Bearer …"),
    ("Authorization", "Bearer\tmade-up-token-0001", "Bearer …0001"),
    ("Authorization", "Bearer  made-up-token-0001", "Bearer …0001"),
    ("Authorization", "Bearer made-up\ntoken-0001", "Bearer …0001"),
    ("Authorization", "made-up-token-0001", "…0001"),
    ("Authorization", "Bearer", "…"),
    ("Proxy-Authorization", "made-up-token-0001", "…0001"),
    ("Proxy-Authorization", "made-up-secret-0001 x", "…"),
    ("Proxy-Authorization", "made-up-first made-up-second made-up-third", "…hird"),
    ("X-Api-Key", "made-up-key-0001", "…0001"),
    ("X-Api-Key ", "made-up-key-0001", "…0001"),
    ("X-Api-Key", "  made-up-key-0001\n", "…0001"),
    ("X-Api-Key", "12345678 ", "…"),
    ("X-Api-Key", "", "…"),
    ("X-Api-Key", "made-up-first made-up-second", "…cond"),
    ("X-Api-Key", "made-up-first\nmade-up-second", "…cond"),
    ("X-Api-Key", "made-up-first\tmade-up-second", "…cond"),
    ("X-Api-Key", "made-up-first made-up-second made-up-third", "…hird"),
    ("x-api-key", "made-up-first made-up-second", "…cond"),
    ("X-API-KEY", "made-up-first made-up-second", "…cond"),
    ("X-Api-Key", "a b", "…"),
    ("X-Api-Key", "k1 abcd5678", "…"),
    ("X-Api-Key", "Basic bWFkZTp1cC1wYXNzd29yZA==", "…"),
    ("X-Api-Key", "basic bWFkZTp1cC1wYXNzd29yZA==", "…"),
    ("Cookie", "sid=made-up-1", "…up-1"),
    ("Cookie", "sid=ab=cd=made-up-0001", "…0001"),
    ("Cookie", "sid=made-up-1; t=made-up-2", "…up-2"),
    ("Cookie", "sid=made-up-1; t=made-up-2; u=made-up-3", "…up-3"),
    ("COOKIE", "sid=made-up-1; t=made-up-2", "…up-2"),
    ("Cookie", "theme=dark; sid=wxyz", "…"),
    ("Cookie", "sid=made-up-1; t=1", "…"),
    ("Set-Cookie", "sid=made-up-1; HttpOnly", "…"),
    ("Set-Cookie", "sid=made-up-1; Path=/; HttpOnly", "…"),
    ("X-Loom-On-Behalf-Of", "made-up-subject", "made-up-subject"),
    ("Idempotency-Key", "made-up-idem-0001", "made-up-idem-0001"),
    ("X-Auth-Token", "made-up-token-0001", "…0001"),
    ("X-Session-Token", "made-up-first made-up-second", "…cond"),
    ("ACCESS-TOKEN", "short", "…"),
    ("X-AccessToken", "made-up-token-0001", "…0001"),
    ("X-Gateway-Secret", "made-up-secret-0001", "…0001"),
    ("X-Subscription-Key", "made-up-key-0001", "…0001"),
    ("apikey", "made-up-key-0001", "…0001"),
    ("X-Auth-Token ", "made-up-token-0001", "…0001"),
    ("X-Forwarded-Authorization", "Bearer made-up-token-0001", "Bearer …0001"),
    ("X-Forwarded-Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"),
    ("X-Upstream-Cookie", "sid=made-up-1; t=made-up-2", "…up-2"),
    ("X-Idempotency-Key", "made-up-idem-0001", "…0001"),
    ("IDEMPOTENCY-KEY", "made-up-idem-0001", "made-up-idem-0001"),
    ("X-Token-Count", "made-up-count", "made-up-count"),
    ("Keep-Alive", "timeout=5", "timeout=5"),
    ("X-Team", "made-up-team", "made-up-team"),
]


@pytest.mark.parametrize(("name", "value", "shown"), SHOWN)
def test_a_log_line_shows_a_header_as_its_row_says(name: str, value: str, shown: str) -> None:
    assert redact_header_value(name, value) == shown


# A header name at its edges: the case's label, the name, its value and the text a log
# line shows for it. The TypeScript and Ruby clients' suites hold the same rows. A name is
# written with escapes, and the label is the case's id: a name can hold a character that
# does not print.
NAME_ROWS = [
    ("a colon at its end", "X-Api-Key:", "made-up-key-0001", "…0001"),
    ("a space inside, before another word", "X-Api-Key x", "made-up-key-0001", "…0001"),
    ("a no-break space at its end", "X-Api-Key\u00a0", "made-up-key-0001", "…0001"),
    ("an em space at its end", "X-Api-Key\u2003", "made-up-key-0001", "…0001"),
    ("a zero width space at its end", "X-Api-Key\u200b", "made-up-key-0001", "…0001"),
    ("a byte order mark at its end", "X-Api-Key\ufeff", "made-up-key-0001", "…0001"),
    ("a next line character at its end", "X-Api-Key\u0085", "made-up-key-0001", "…0001"),
    ("a unit separator at its end", "X-Api-Key\u001f", "made-up-key-0001", "…0001"),
    ("a null character at its end", "X-Api-Key\u0000", "made-up-key-0001", "…0001"),
    ("a control character at its end", "X-Api-Key\u0001", "made-up-key-0001", "…0001"),
    ("the empty name", "", "made-up-key-0001", "…0001"),
    ("another name with a space at its end", "X-Team ", "made-up-team", "…team"),
    ("another name with a line break at its end", "X-Team\n", "made-up-team", "…team"),
    ("another name with a colon", "X-Team:", "made-up-team", "…team"),
    ("another name with a space inside", "X Team", "made-up-team", "…team"),
    ("another name with a letter outside ASCII", "X-Cl\u00e9", "made-up-team", "…team"),
    ("a cookie name with a dotted capital I", "COOK\u0130E", "sid=made-up-1", "…up-1"),
    (
        "the replay label with a space before it",
        " Idempotency-Key",
        "made-up-idem-0001",
        "…0001",
    ),
    (
        "the replay label with a no-break space",
        "Idempotency-Key\u00a0",
        "made-up-idem-0001",
        "…0001",
    ),
    (
        "an authorization name with a colon",
        "Authorization:",
        "Bearer made-up-token-0001",
        "…0001",
    ),
    (
        "an authorization name with a space at its end",
        "Authorization ",
        "Bearer made-up-token-0001",
        "…0001",
    ),
    (
        "an authorization name with a space inside",
        "Proxy Authorization",
        "Bearer made-up-token-0001",
        "Bearer …0001",
    ),
    (
        "a Basic credential under Authorization and a space",
        "Authorization ",
        "Basic bWFkZTp1cC1wYXNzd29yZA==",
        "…",
    ),
    ("a Kelvin sign for the K", "X-Api-\u212aey", "made-up-key-0001", "…0001"),
    ("an underscore name", "x_api_key", "made-up-key-0001", "…0001"),
    ("every token character", "!#$%&'*+-.^_`|~0aZ", "made-up-team", "made-up-team"),
]


@pytest.mark.parametrize(
    ("name", "value", "shown"),
    [row[1:] for row in NAME_ROWS],
    ids=[row[0] for row in NAME_ROWS],
)
def test_a_log_line_reads_a_header_name_as_given(name: str, value: str, shown: str) -> None:
    """Fails when a name is trimmed before it is read, when a header whose name is not an
    HTTP token shows more than a credential header does, or when the rule lacks a token
    character."""
    assert redact_header_value(name, value) == shown


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("X-Api-Key", 12345678901),
        ("X-Api-Key", None),
        ("X-Api-Key", ["made-up-key-0001"]),
        ("X-Api-Key", True),
        ("X-Api-Key", b"made-up-key-0001"),
        ("Authorization", 12345678901),
        ("Authorization", None),
        ("Authorization", ["made-up-key-0001"]),
        ("Authorization", True),
        ("Authorization", b"Basic bWFkZTp1cC1wYXNzd29yZA=="),
        (5, "made-up-key-0001"),
        (None, "made-up-key-0001"),
        (b"X-Api-Key", "made-up-key-0001"),
        (b"X-Team", "made-up-team"),
    ],
    ids=["a number", "None", "a list", "a boolean", "bytes"]
    + ["a number as Authorization", "None as Authorization", "a list as Authorization"]
    + ["a boolean as Authorization", "a Basic credential as bytes"]
    + ["a number as the name", "None as the name"]
    + ["a bytes name", "a bytes name outside the rule"],
)
def test_a_log_line_shows_a_credential_header_that_is_not_text_as_an_ellipsis_alone(
    name: Any, value: Any
) -> None:
    """Fails when the redactor raises for, or shows a character of, a credential header
    whose value is not `str`, or a header whose name is not `str`."""
    assert redact_header_value(name, value) == "…"


def test_a_log_line_shows_any_other_header_as_given_whatever_its_value() -> None:
    """Fails when a header outside the rule is converted, redacted or refused for the
    type of its value."""
    team: Any = 5
    assert redact_header_value("X-Team", team) == 5
    assert redact_header_value("X-Team:", team) == "…"
    assert redact_headers({"X-Team": team, "X-Api-Key": team}) == {"X-Team": 5, "X-Api-Key": "…"}


async def test_the_debug_line_shows_a_header_under_a_bytes_name_as_an_ellipsis_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a header whose name is `bytes` is not sent, or when a record holds a
    part of its value."""
    seen: list[httpx.Headers] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers)
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", api_key=KEY)
    _mock(t, handler)
    extra: Any = {b"X-Api-Key": "made-up-key-0001"}
    with caplog.at_level(logging.DEBUG, logger="loom"):
        await t.post_with_meta("/v1/memory.get", {}, extra_headers=extra)
    await t.close()
    assert seen[0]["x-api-key"] == "made-up-key-0001"
    debug = [r for r in caplog.records if r.name == "loom" and r.levelno == logging.DEBUG]
    assert len(debug) == 1 and isinstance(debug[0].args, tuple)
    headers = debug[0].args[-1]
    assert isinstance(headers, dict) and headers[b"X-Api-Key"] == "…"
    for r in caplog.records:
        assert "made-up-key" not in r.getMessage() and "made-up-key" not in repr(r.args)


async def test_the_header_copy_of_the_debug_line_is_built_only_for_a_line_that_is_written(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """Fails when a call above DEBUG runs the redactor, so that a raise there fails the
    call, or when a call at DEBUG builds another number of copies than its attempts."""
    import loom.transport as tmod

    def refuses(headers: Any) -> dict[str, str]:
        raise AssertionError("no debug line is written at WARNING")

    answers = [503, 200]

    def handler(req: httpx.Request) -> httpx.Response:
        status = answers.pop(0)
        return httpx.Response(status, json={"detail": {"code": "OVERLOADED", "message": "busy"}})

    t = Transport("http://x", api_key=KEY, retry={"backoff_s": 0.001})
    _mock(t, handler)
    monkeypatch.setattr(tmod, "redact_headers", refuses)
    with caplog.at_level(logging.WARNING, logger="loom"):
        out = await t.post_with_meta("/v1/memory.get", {})
    assert (out.status, out.attempts, answers) == (200, 2, [])

    copies: list[dict[str, str]] = []

    def counts(headers: Any) -> dict[str, str]:
        copies.append(redact_headers(headers))
        return copies[-1]

    answers += [503, 200]
    monkeypatch.setattr(tmod, "redact_headers", counts)
    with caplog.at_level(logging.DEBUG, logger="loom"):
        out = await t.post_with_meta("/v1/memory.get", {})
    await t.close()
    assert (out.attempts, len(copies)) == (2, 2)
    assert [c["X-Loom-Retry-Count"] for c in copies] == ["0", "1"]


async def test_a_header_value_that_is_not_text_is_refused_alike_for_a_credential_header_and_another() -> (
    None
):
    """Fails when a value that is not text is refused in another class or text for a
    credential header than for another."""
    t = Transport("http://x", api_key=KEY)
    _mock(t, lambda req: httpx.Response(200, json={}))
    for name in ("X-Api-Key", "X-Team"):
        extra: Any = {name: 12345678901}
        with pytest.raises(LoomError) as refused:
            await t.post_with_meta("/v1/memory.get", {}, extra_headers=extra)
        assert type(refused.value) is LoomError
        assert str(refused.value) == (
            "/v1/memory.get: not sent: a header value of extra_headers must be printable "
            "ASCII text with no space at either end"
        )
    await t.close()


def test_a_basic_credential_in_free_text_shows_no_character_of_its_value() -> None:
    assert (
        redact_text("retrying with Authorization: Basic bWFkZTp1cC1wYXNzd29yZA==")
        == "retrying with Authorization: Basic …"
    )


async def test_the_debug_line_shows_a_key_or_cookie_header_by_its_last_four_characters(
    caplog: pytest.LogCaptureFixture,
) -> None:
    t = Transport("http://x", api_key=KEY)
    _mock(t, lambda req: httpx.Response(200, json={"ok": True}))
    with caplog.at_level(logging.DEBUG, logger="loom"):
        await t.post_with_meta(
            "/v1/memory.get",
            {},
            extra_headers={
                "X-Api-Key": "made-up-first made-up-second",
                "Cookie": "sid=made-up-1; t=made-up-2",
                "Proxy-Authorization": "Basic bWFkZTp1cC1wYXNzd29yZA==",
            },
        )
    await t.close()
    debug = [r for r in caplog.records if r.name == "loom" and r.levelno == logging.DEBUG]
    assert len(debug) == 1 and isinstance(debug[0].args, tuple)
    # The mapping the line was handed: a scheme word for the two authorization headers alone.
    headers = debug[0].args[-1]
    assert isinstance(headers, dict)
    assert headers["X-Api-Key"] == "…cond"
    assert headers["Cookie"] == "…up-2"
    assert headers["Proxy-Authorization"] == "Basic …"
    assert headers["authorization"] == "Bearer …1234"
    for r in caplog.records:
        for part in ("made-up-first", "sid=made-up-1"):
            assert part not in r.getMessage() and part not in repr(r.args)


@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR])
async def test_the_key_never_reaches_a_record_at_any_level(
    level: int, caplog: pytest.LogCaptureFixture, sleeps: list[float]
) -> None:
    n = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal n
        n += 1
        if n == 1:
            return httpx.Response(503, json={"detail": {"code": "OVERLOADED", "message": "busy"}})
        if n == 2:
            return httpx.Response(200, json={"ok": True}, headers={"X-Request-Id": "rid-7"})
        return httpx.Response(404, json={"detail": "Not Found"})

    t = Transport("http://x", api_key=KEY, retry={"backoff_s": 0.001})
    _mock(t, handler)
    with caplog.at_level(level, logger="loom"):
        await t.post("/v1/memory.get", {})
        with pytest.raises(NotFound):
            await t.post("/v1/memory.get", {})
    assert caplog.records, "expected log records"
    for r in caplog.records:
        assert KEY not in r.getMessage()
    if level <= logging.DEBUG:
        debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert debug and "Bearer …1234" in debug[0]
    if level <= logging.INFO:
        info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert (
            len(info) == 1
            and info[0].startswith("/v1/memory.get 200 ")
            and info[0].endswith("attempts=2 rid=rid-7")
        )
    if level <= logging.WARNING:
        warn = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warn and warn[0].startswith(
            "/v1/memory.get attempt 1/3 503 OVERLOADED; retrying in "
        )
    err = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert (
        err
        and err[0].startswith("/v1/memory.get failed after ")
        and "NotFound RESOURCE_NOT_FOUND" in err[0]
    )
    await t.close()


async def test_a_header_dict_logged_by_mistake_is_still_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="loom"):
        logger.debug("oops %s", {"Authorization": f"Bearer {KEY}"})
        logger.debug(f"oops Bearer {KEY}")
    for r in caplog.records:
        assert KEY not in r.getMessage()


def test_loom_log_level_env_sets_the_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    from loom._logging import configure_from_env

    before = logger.level
    try:
        configure_from_env({"LOOM_LOG_LEVEL": "debug"})
        assert logger.level == logging.DEBUG
        configure_from_env({})
        assert logger.level == logging.DEBUG  # unset leaves it alone
        configure_from_env({"LOOM_LOG_LEVEL": "critical"})  # any stdlib name the server takes
        assert logger.level == logging.CRITICAL
        with pytest.warns(RuntimeWarning, match="LOOM_LOG_LEVEL: invalid log level 'loud'"):
            configure_from_env({"LOOM_LOG_LEVEL": "loud"})
        assert logger.level == logging.CRITICAL
    finally:
        logger.setLevel(before)


def test_tenacity_is_no_longer_a_dependency() -> None:
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "sdk" / "python" / "pyproject.toml").read_text()
    assert "tenacity" not in text
    assert "Overloaded" in dir(loom.errors) and Overloaded.code == "OVERLOADED"


def test_import_loom_survives_any_loom_log_level() -> None:
    """The server's own values (`critical`) and garbage alike: `import loom`
    never fails on the environment; garbage is a warning."""
    # The child finds the SDK the way this process did (CI does not install it).
    sdk_root = str(Path(loom.__file__).resolve().parents[1])
    for value, warned in (("critical", False), ("loud", True)):
        out = subprocess.run(
            [sys.executable, "-c", "import loom"],
            env={**os.environ, "LOOM_LOG_LEVEL": value, "PYTHONPATH": sdk_root},
            capture_output=True,
            text=True,
            check=False,
        )
        assert out.returncode == 0, out.stderr
        assert ("invalid log level 'loud'" in out.stderr) is warned


async def test_a_call_whose_token_endpoint_was_away_is_retried_once_sent(
    sleeps: list[float],
) -> None:
    """A bot's token provider raising BackendUnavailable means the op was
    never sent: retried as a connection failure, and the server sees it once."""
    seen: list[str] = []

    class _FlakyTokens(httpx.Auth):
        asked = 0

        def auth_flow(self, request: httpx.Request) -> Any:
            _FlakyTokens.asked += 1
            if _FlakyTokens.asked == 1:
                raise BackendUnavailable("token endpoint: 503; retry shortly")
            request.headers["Authorization"] = "Bearer t"
            yield request

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["X-Loom-Retry-Count"])
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", retry=RetryPolicy(backoff_s=0.1, backoff_jitter=0))
    t._client = httpx.AsyncClient(
        base_url=t.base_url, transport=httpx.MockTransport(handler), auth=_FlakyTokens()
    )
    assert await t.post("/v1/memory.get", {}) == {"ok": True}
    assert (_FlakyTokens.asked, seen, len(sleeps)) == (2, ["0"], 1)
    await t.close()


async def test_a_token_endpoint_that_stays_away_keeps_its_cause(sleeps: list[float]) -> None:
    """Once the retries are spent, the provider's BackendUnavailable is raised
    with the network error it was raised from, for the traceback."""
    cause = httpx.ConnectError("refused")

    class _AwayTokens(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Any:
            raise BackendUnavailable("token endpoint: cannot reach it") from cause
            yield request  # pragma: no cover - a generator, as httpx expects

    t = Transport("http://x", retry=RetryPolicy(max_attempts=2, backoff_s=0.1, backoff_jitter=0))
    t._client = httpx.AsyncClient(
        base_url=t.base_url,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
        auth=_AwayTokens(),
    )
    with pytest.raises(BackendUnavailable) as err:
        await t.post("/v1/memory.get", {})
    assert err.value.__cause__ is cause and len(sleeps) == 1
    await t.close()
