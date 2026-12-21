"""The six reports of a namespace, as the Postgres authority's failover tests read them.

`REPORTS` names each report with the arguments it is called with, `CLOCK_FIELDS` the
fields of its answer that hold a clock reading, `UNSTABLE` the counters that move with
no write to the namespace, and `answered` reads a report until it answers 200, waiting
out the two refusals an authority that is behind or away answers, and the grant map's
refusal of grants it could not read from it. `sets_ledgered` waits for the event ledger
to hold the writes the audit's summary counts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit

REPORTS: dict[str, dict[str, Any]] = {
    "namespace.audit": {"sample_limit": 5},
    "namespace.validate": {},
    "namespace.worklist": {},
    "namespace.inventory": {},
    "namespace.tune": {},
    "curator.status": {},
}
# Per report, the top-level fields that hold the time of the call. Two answers over
# unchanged rows are equal without them; any other field that differs is a defect.
CLOCK_FIELDS: dict[str, tuple[str, ...]] = {
    "namespace.audit": ("computed_at",),
    "namespace.validate": ("checked_at",),
    "namespace.worklist": ("computed_at",),
    "namespace.inventory": ("computed_at",),
    "namespace.tune": ("computed_at",),
    "curator.status": (),
}
# The audit's summary fields that move with no write to the namespace: the ledger's
# calls, among them the `curator.status` calls a test of the six reports makes itself,
# and the rows written over a minute ago, which a row joins as it ages.
UNSTABLE: dict[str, tuple[str, tuple[str, ...]]] = {
    "namespace.audit": ("summary", ("ledger_calls", "written_in_window"))
}
# The refusals of an authority that is behind or does not answer: sent again.
RETRYABLE = frozenset({"POSTGRES_UNAVAILABLE", "PROJECTION_BEHIND"})
# How long a report may keep refusing before the test fails.
ANSWER_WITHIN_S = 30.0

Call = Callable[[str, dict[str, Any]], Awaitable[httpx.Response]]


def timeless(op: str, answer: dict[str, Any]) -> dict[str, Any]:
    """`answer` without the clock fields of `op` and its counters that move with no
    write, each of which it must hold."""
    missing = [f for f in CLOCK_FIELDS[op] if f not in answer]
    assert not missing, (op, missing)
    out = {k: v for k, v in answer.items() if k not in CLOCK_FIELDS[op]}
    if op in UNSTABLE:
        section, counters = UNSTABLE[op]
        missing = [c for c in counters if c not in out[section]]
        assert not missing, (op, section, missing)
        out[section] = {k: v for k, v in out[section].items() if k not in counters}
    return out


def differing(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """The top-level fields two answers differ in, each with both values."""
    return {k: (a.get(k), b.get(k)) for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)}


def refusal(r: httpx.Response) -> str:
    """The code of a 503 that is sent again; fails on any other status or code."""
    detail = r.json().get("detail") if r.status_code == 503 else None
    code = detail.get("code") if isinstance(detail, dict) else None
    # The caller's grants are read from the authority too, and the grant map refuses an
    # unread one with its own retryable code (`grant_cache._load`).
    grants = code == "BACKEND_UNAVAILABLE" and detail.get("operation") == "grant_map"
    assert code in RETRYABLE or grants, (r.status_code, r.text[:500])
    return str(code)


async def answered(call: Call, op: str, namespace: str) -> dict[str, Any]:
    """The 200 answer of the report `op` for `namespace`: a retryable 503 is sent again
    for up to `ANSWER_WITHIN_S`, and any other status fails naming the op."""
    body = {"namespace": namespace, **REPORTS[op]}
    loop = asyncio.get_running_loop()
    end = loop.time() + ANSWER_WITHIN_S
    while True:
        r = await past_rate_limit(lambda: call(op, body))
        if r.status_code == 200:
            return dict(r.json())
        assert r.status_code == 503, (op, r.status_code, r.text[:500])
        code = refusal(r)
        assert loop.time() < end, f"{op} still answers {code} after {ANSWER_WITHIN_S:.0f} s"
        await asyncio.sleep(0.2)


async def sets_ledgered(ch_sync: Any, org: str, sets: int) -> None:
    """Wait until the event ledger holds the org's `sets` `memory.set` calls, which
    the audit's summary counts."""

    async def landed() -> bool:
        n = ch_sync.query(
            "SELECT count() FROM loom.agent_events WHERE org = {o:String} "
            "AND operation = 'memory.set'",
            settings={"select_sequential_consistency": 1},
            parameters={"o": org},
        ).result_rows[0][0]
        return int(n) == sets

    await eventually(landed, description=f"the event ledger holds the org's {sets} writes")
