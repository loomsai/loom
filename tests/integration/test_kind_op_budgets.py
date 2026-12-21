"""The latency budgets of the kind record ops, memory.set_aside, and the memory.link and
memory.delete shapes that set a hypothesis's status, against a live server.

Each case times 200 sequential calls after 20 warm-ups (`_op_timing`) and asserts their
p99 within the op's budget. On ClickHouse it also counts the statements each call ran
from `system.query_log`, leaving out the flushes of queued inserts and the reads that
refresh a process's registries: a case with a base asserts the median count over the
base's median, a case without one the median itself, and no call may run more than the
median and the namespace's cached reads (more is a retry or a path the case did not
mean). A repeated call is not the priced path, since a status already set writes
nothing, so every call changes its rationale, a hypothesis call alternates its stated
status, and a set-aside call sets aside a hypothesis of its own, since only a row not set
aside yet reads the notes it settles. Under the Postgres authority
only p99 is asserted: the Postgres commit is not in `query_log`. Needs LOOM_BASE_URL
(skips otherwise).
"""

from __future__ import annotations

import asyncio
import statistics
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS
from tests.integration._op_timing import (
    MEASURED,
    WARM_UP,
    Statement,
    Timing,
    statements_by_call,
    time_op,
)
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.slow]

AGENT = "a"
BASE_CALLS = 5
FACT, SOURCE = "deploy-window", "traffic-peak"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
# A recompute that writes, on ClickHouse. Each of its two passes reads the evidence edges
# into the key, the kind heads of the key and of the evidence's sources, and the key's
# active hypothesis records (6). Between them the version write (20): the ids' writers,
# the head re-read, the namespace's review rule and knowledge suites, the Keeper insert
# fence's read, claim and release, the head under the fence, the two refusal checks and
# the version insert; the vector rows' status mirror with a fence, head read, refusal
# checks and insert of its own; the sensitivity read.
RECOMPUTE = 26
ADDED = {
    ("hypothesis.record", "status"): RECOMPUTE,
    # The tests' one edge insert (the old outcome's removal with the new edge).
    ("experiment.record", "outcome"): 1 + RECOMPUTE,
    # The kinds gate's fleet read, the planned check's read of the experiment's rows and
    # the read of the stored edge, whose declaration a re-link keeps.
    ("memory.link", "evidence"): 3 + RECOMPUTE,
    # The liveness hook's gate read and its read of the experiment's evidence edges; the
    # status mirror's refusal check also reads the anchors of the refusal rows the earlier
    # deletes left in the namespace.
    ("memory.delete", "kinds"): 3 + RECOMPUTE,
    ("memory.delete", "webhook_kinds"): 3 + RECOMPUTE,
}
SEEDED = WARM_UP + MEASURED  # one key a timed call
# requirement.record with one depends_on and one derived_from, on ClickHouse: the kinds
# gate's fleet read (1); the writer's head (1); the edge check's reads of the edges out
# of the key and of the upstream keys' history and live rows (3), and of the state of the
# requirement versions that history holds (1); the kind schema check (1); the memory
# write, as memory.set's (31); the record write: the schema and its fields, the writer's
# active record, the record, its fields and conflicts, and the supersede (8); the two edge
# inserts (2); the read-back (1); the audit row (1).
# memory.set_aside of a hypothesis resting on a fact, on ClickHouse: the kinds gate's fleet
# read (1); the key's kind heads (1); the upstream notes it settles: the watched edges out
# of the key, the history of the key and the fact (the ladder), and the state of the
# hypothesis versions it read (3); the version write of the set-aside tags and its
# vector-row mirror, as in a writing recompute (20); the audit row (1).
STATEMENTS = {("requirement.record", ""): 50, ("memory.set_aside", ""): 26}
# Registries a process reads again once its copy is older than a period, by whichever
# request comes first after it: no statement of the op.
REFRESH_READS = (
    "SELECT count() AS n, sum(version) AS s FROM loom.blacklist_version",
    "SELECT pattern_id, org, namespace, pattern, pattern_type, scope, reason FROM loom.blacklist",
    "SELECT org FROM loom.org_model_calls",
    "SELECT org, namespace, webhook_id",
    "SELECT filename FROM loom._migrations",
    # The grant cache's refresh (server/core/grant_cache.py).
    "WITH (SELECT (arrayFlatten(groupArrayIf(pair, own AND live AND verified))",
)
# The namespace settings a process caches for a period (its classification, retention,
# calibration and capture settings, its entity name keys): the first call after each
# period reads them again. Fewer than a retried version write runs (20).
CACHED_READS = 8


class _Writer:
    """A writer of one fresh namespace, calling ops over HTTP; `on_ch` when the server
    stores memory in ClickHouse."""

    def __init__(self, c: httpx.AsyncClient, token: str, org: str, namespace: str, on_ch: bool):
        self.c, self.token, self.on_ch = c, token, on_ch
        self.ident = {"org": org, "namespace": namespace, "agent": AGENT}

    async def call(self, op: str, **body: Any) -> httpx.Response:
        sent = {**self.ident, **body}
        r = await past_rate_limit(
            lambda: self.c.post(
                f"/v1/{op}", json=sent, headers={"Authorization": f"Bearer {self.token}"}
            )
        )
        assert r.status_code == 200, (op, r.status_code, r.text[:400])
        return r

    async def timed(self, op: str, body: Callable[[int], dict[str, Any]]) -> Timing:
        return await time_op(self.c, self.token, op, lambda n: {**self.ident, **body(n)})


@pytest.fixture
async def writer(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Writer]:
    org, namespace = unique_org("kind-budget"), f"kinds-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        on_ch = (await c.get("/v1/health")).json().get("storage_authority") != "postgres"
        yield _Writer(c, token, org, namespace, on_ch)


def _counts(by_call: dict[str, list[Statement]]) -> list[int]:
    """Each call's statements, without the flushes of queued inserts (a flush holds the
    rows of whichever requests queued before it, under the tag of one of them) and the
    registry refreshes."""
    return [
        sum(
            1
            for s in stmts
            if s.kind != "AsyncInsertFlush" and not s.query.lstrip().startswith(REFRESH_READS)
        )
        for stmts in by_call.values()
    ]


def _checked(
    w: _Writer, ch_client: Any, op: str, shape: str, timing: Timing, base: list[str] | None
) -> None:
    """Print the case's row for the PR body, then assert its p99 and, on ClickHouse, its
    statements per call."""
    shaped = OP_SHAPE_BUDGETS_P99_MS.get(op, {}).get(shape)
    budget = (shaped or OP_BUDGETS_P99_MS[op]) * settings.latency_budget_multiplier
    if not w.on_ch:
        print(f"\n{op} {shape or '-'} p50 {timing.p50_ms:.1f} ms p99 {timing.p99_ms:.1f} ms")
        assert timing.p99_ms <= budget, (timing.p99_ms, budget)
        return
    by_call = statements_by_call(ch_client, op, timing.request_ids)
    counts = _counts(by_call)
    median = int(statistics.median(counts))
    took = [s.duration_ms for stmts in by_call.values() for s in stmts]
    per_statement = statistics.quantiles(took, n=100, method="inclusive")[98]
    print(
        f"\n{op} {shape or '-'} p50 {timing.p50_ms:.1f} ms p99 {timing.p99_ms:.1f} ms"
        f" statements {median} per-statement p99 {per_statement:.0f} ms"
    )
    assert timing.p99_ms <= budget, (timing.p99_ms, budget)
    assert max(counts) <= median + CACHED_READS, sorted(counts)[-5:]
    if base is None:
        assert median == STATEMENTS[(op, shape)], median
        return
    base_median = int(statistics.median(_counts(statements_by_call(ch_client, op, base))))
    assert median - base_median == ADDED[(op, shape)], (median, base_median)


async def test_hypothesis_record_with_status_meets_its_budget(
    writer: _Writer, ch_client: Any
) -> None:
    op = "hypothesis.record"
    await writer.call("memory.set", memory_key=FACT, value="Deploys go out before noon.")
    fields = {"name": "warm cache", "claim": CLAIM, "depends_on": [FACT]}
    # A live row with a stated status holds kind-status-by:writer, so a call without a
    # status runs no recompute: the base.
    await writer.call(op, **fields, status="refuted")
    base = [
        (await writer.call(op, **fields, rationale=f"base {i}")).headers["X-Request-Id"]
        for i in range(BASE_CALLS)
    ]
    timing = await writer.timed(
        op,
        lambda n: {
            **fields,
            "rationale": f"measured on run {n}",
            "status": "supported" if n % 2 else "refuted",
        },
    )
    # The timed run's last call stated `supported`; this one states `refuted`, so its
    # recompute writes the status.
    last = (await writer.call(op, **fields, rationale="the last run", status="refuted")).json()
    assert [s["status"] for s in last["status_set"]] == ["refuted"]
    _checked(writer, ch_client, op, "status", timing, base)


async def test_requirement_record_meets_its_budget(writer: _Writer, ch_client: Any) -> None:
    op = "requirement.record"
    await writer.call("memory.set", memory_key=FACT, value="Deploys go out before noon.")
    await writer.call("memory.set", memory_key=SOURCE, value="Traffic peaks at noon.")
    fields = {
        "name": "warm before traffic",
        "statement": "The cache must be warm before the noon traffic peak",
        "depends_on": [FACT],
        "derived_from": [SOURCE],
    }
    timing = await writer.timed(op, lambda n: {**fields, "rationale": f"measured on run {n}"})
    _checked(writer, ch_client, op, "", timing, None)


async def test_set_aside_meets_its_budget(writer: _Writer, ch_client: Any) -> None:
    op = "memory.set_aside"
    await writer.call("memory.set", memory_key=FACT, value="Deploys go out before noon.")
    # Each call sets aside a hypothesis of its own resting on the fact, so the notes read
    # takes the ladder.
    for i in range(SEEDED + 1):
        await writer.call(
            "hypothesis.record",
            memory_key=f"hyp:h-{i}",
            name=f"warm cache {i}",
            claim=CLAIM,
            depends_on=[FACT],
        )
    timing = await writer.timed(op, lambda n: {"memory_key": f"hyp:h-{n}", "reason": "priority"})
    last = (await writer.call(op, memory_key=f"hyp:h-{SEEDED}", reason="priority")).json()
    assert [r["changed"] for r in last["rows"]] == [True], last
    _checked(writer, ch_client, op, "", timing, None)


async def _experiments_refuting(w: _Writer, prefix: str, n: int) -> None:
    """`n` hypotheses, each refuted by an experiment of its own: `<prefix>:hyp-i` and
    `<prefix>:exp-i`."""
    for i in range(n):
        await w.call(
            "hypothesis.record", memory_key=f"{prefix}:hyp-{i}", name=f"h {i}", claim=CLAIM
        )
        await w.call(
            "experiment.record",
            memory_key=f"{prefix}:exp-{i}",
            name=f"run {i}",
            tried="Deployed with the cache warmed",
            status="done",
            tests=[{"key": f"{prefix}:hyp-{i}", "outcome": "refutes"}],
        )


async def _decisions(w: _Writer, n: int) -> list[str]:
    """`n` recorded decisions' keys."""
    keys = []
    for i in range(n):
        out = (
            await w.call(
                "decision.record",
                category="cache",
                scenario=f"when to warm the cache {i}",
                reasoning="the first minute is the slowest",
                outcome=f"warm before deploy {i}",
            )
        ).json()
        keys.append(out["memory_key"])
    return keys


async def test_experiment_record_meets_its_budget(writer: _Writer, ch_client: Any) -> None:
    op = "experiment.record"
    hyp = "hyp:warm-cache"
    await writer.call("hypothesis.record", memory_key=hyp, name="warm cache", claim=CLAIM)
    fields = {"name": "warm cache run", "tried": "Deployed with the cache warmed", "status": "done"}
    await writer.call(
        op, **fields, result="p50 down 8%", tests=[{"key": hyp, "outcome": "refutes"}]
    )
    # The same outcome and result: the row and record are written, no edge, no recompute.
    base = [
        (
            await writer.call(
                op,
                **fields,
                result="p50 down 8%",
                conditions=f"staging run {i}",
                tests=[{"key": hyp, "outcome": "refutes"}],
            )
        ).headers["X-Request-Id"]
        for i in range(BASE_CALLS)
    ]

    def body(n: int) -> dict[str, Any]:
        # A new result reruns it, and the outcome alternates: each call replaces the edge
        # and writes the status.
        outcome = "supports" if n % 2 == 0 else "refutes"
        return {**fields, "result": f"run {n}", "tests": [{"key": hyp, "outcome": outcome}]}

    timing = await writer.timed(op, body)
    last = (await writer.call(op, **body(WARM_UP + MEASURED))).json()
    assert last["edges_written"] == 1 and last["status_set"], last
    _checked(writer, ch_client, op, "outcome", timing, base)


async def test_an_evidence_link_meets_its_budget(writer: _Writer, ch_client: Any) -> None:
    op = "memory.link"
    exp = "exp:warm-cache"
    await writer.call(
        "experiment.record", memory_key=exp, name="warm cache run", tried="Warmed", status="done"
    )
    for i in range(SEEDED):
        await writer.call(
            "memory.set", memory_key=f"hyp:h-{i}", memory_type="hypothesis", value=f"{CLAIM} {i}"
        )
    for i in range(BASE_CALLS):
        await writer.call("memory.set", memory_key=f"fact:f-{i}", value=f"Deploys go out at {i}.")
    base = [
        (
            await writer.call(
                "memory.link", from_key=exp, to_key=f"fact:f-{i}", relation="related_to"
            )
        ).headers["X-Request-Id"]
        for i in range(BASE_CALLS)
    ]
    timing = await writer.timed(
        op, lambda n: {"from_key": exp, "to_key": f"hyp:h-{n}", "relation": "refutes"}
    )
    got = (await writer.call("memory.get", memory_key=f"hyp:h-{SEEDED - 1}")).json()
    assert got["kind_state"]["status"] == "refuted", got["kind_state"]
    _checked(writer, ch_client, op, "evidence", timing, base)


async def test_deleting_an_experiment_meets_its_budget(writer: _Writer, ch_client: Any) -> None:
    op = "memory.delete"
    await _experiments_refuting(writer, "d", SEEDED)
    base = [
        (await writer.call(op, memory_key=key)).headers["X-Request-Id"]
        for key in await _decisions(writer, BASE_CALLS)
    ]
    timing = await writer.timed(op, lambda n: {"memory_key": f"d:exp-{n}"})
    for i in (0, SEEDED - 1):
        got = (await writer.call("memory.get", memory_key=f"d:hyp-{i}")).json()
        assert got["kind_state"]["status"] == "open", (i, got["kind_state"])
    _checked(writer, ch_client, op, "kinds", timing, base)


async def test_deleting_an_experiment_with_a_webhook_meets_its_budget(
    writer: _Writer, ch_client: Any, mint_test_token: Any
) -> None:
    from server.core.webhook_secrets import webhook_secret_org_prefix

    op = "memory.delete"
    org, namespace = writer.ident["org"], writer.ident["namespace"]
    admin = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    r = await writer.c.post(
        "/v1/webhook.register",
        json={
            "org": org,
            "namespace": namespace,
            "url": "http://127.0.0.1:9/hooks/loom",
            "secret_ref": webhook_secret_org_prefix(org) + "BUDGET",
            "events": ["memory.tombstoned"],
        },
        headers={"Authorization": f"Bearer {admin}"},
    )
    if r.status_code == 422 and "url refused" in r.text:
        # As test_memory_webhooks.py: a server that refuses the URL prices no announce.
        pytest.skip("the server refuses http to 127.0.0.1 (LOOM_MEMORY_WEBHOOK_ALLOW_HTTP)")
    assert r.status_code == 200, r.text
    await _until_announced(writer, admin)
    await _experiments_refuting(writer, "w", SEEDED)
    base = [
        (await writer.call(op, memory_key=key)).headers["X-Request-Id"]
        for key in await _decisions(writer, BASE_CALLS)
    ]
    timing = await writer.timed(op, lambda n: {"memory_key": f"w:exp-{n}"})
    got = (await writer.call("memory.get", memory_key=f"w:hyp-{SEEDED - 1}")).json()
    assert got["kind_state"]["status"] == "open", got["kind_state"]
    _checked(writer, ch_client, op, "webhook_kinds", timing, base)


async def _until_announced(w: _Writer, admin: str) -> None:
    """Until the server announces a delete in the namespace: every process reads the
    webhook registry within its refresh interval."""
    scope = {"org": w.ident["org"], "namespace": w.ident["namespace"], "limit": 500}
    for i in range(240):
        key = f"probe-{i}"
        await w.call("memory.set", memory_key=key, value=f"probe {i}")
        await w.call("memory.delete", memory_key=key)
        r = await w.c.post(
            "/v1/webhook.deliveries", json=scope, headers={"Authorization": f"Bearer {admin}"}
        )
        assert r.status_code == 200, r.text
        if key in {d["memory_key"] for d in r.json()["deliveries"]}:
            return
        await asyncio.sleep(0.25)
    raise AssertionError("the server never announced a delete")
