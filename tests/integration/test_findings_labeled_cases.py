"""Labeled namespaces through namespace.audit and namespace.validate, scored for
precision and recall, against a live Loom + ClickHouse.

Each case is a namespace built through the API (and, for the two states an agent cannot
cause, an insert or a delete on the store the test owns) and labeled with the findings
it must raise. Every other rule must stay quiet on it. A finding is raised when its
count is above zero at warning severity or worse, or, for the system-state and
intentional-read rules, when its count is above zero. The run prints the per-rule table
and asserts precision and recall of 1.0 over every rule that ran.

namespace.validate runs with a conflict age of zero. Its default of seven days hides a
conflict the test wrote a moment ago, so only at zero does the conflict rule fire on the
case that holds a conflicting pair and prove that no other case holds one.

Run: LOOM_BASE_URL=... LOOM_CH_HOST=... pytest -s tests/integration/test_findings_labeled_cases.py
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.identity.app.namespace_audit import EMBED_HOLDS
from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ORG = unique_org("labeled")

# Rules raised on count > 0 at any severity: their healthy reading is a count, not a grade.
_COUNT_RULES = {"telemetry_unavailable", "intentional_exact_key_reads", "index_backlog"}

Case = Callable[["_Ns"], Awaitable[None]]

# A procedure body memory.set keeps as procedural: a situation and at least two steps.
_PROCEDURE = {"situation": "a node is stuck draining", "steps": ["drain", "restart", "verify"]}

# The background every case writes. The texts of a case share no template: two rows that
# read alike are a conflict to memory.set, which only the conflicting case may hold. None
# holds a word the validation reads as a time cue ("recently", a month, a year).
_CLAIMS = (
    "The deploy window for the billing service is Tuesday.",
    "Rollbacks need a second approver from the platform team.",
    "Staging data is refreshed from a masked snapshot every night.",
    "Incident notes are kept in the shared operations handbook.",
)

_ENCODED_CONFIGS = {
    "cfg/billing": {"service": "billing", "owner": "payments"},
    "cfg/search": {"index": "catalog", "shards": 12, "replicas": 2},
    "cfg/mail": {"sender": "outbound-mail", "retry_limit": 5, "backoff": "exponential"},
    "cfg/cache": {"ttl_seconds": 300, "eviction": "lru"},
    "cfg/gateway": {"timeout_ms": 1500, "regions": ["east", "west"]},
    "cfg/reports": {"schedule": "hourly", "format": "parquet", "bucket": "analytics"},
}

_TYPED_RECORDS = {
    "svc/api/limits": {"cpu": 2, "memory_gb": 8},
    "svc/worker/retries": {"attempts": 5, "backoff_seconds": 30},
    "svc/search/shards": {"primary": 12, "replicas": 2},
    "svc/mail/quota": {"per_hour": 400, "burst": 50},
}


class _Ns:
    def __init__(self, c: httpx.AsyncClient, ch: Any, name: str, admin_token: str) -> None:
        self.c, self.ch, self.name, self.admin_token = c, ch, name, admin_token

    async def op(self, op: str, body: dict[str, Any], *, as_admin: bool = False) -> dict[str, Any]:
        # The admin token replaces the client's writer token for this one request.
        headers = {"Authorization": f"Bearer {self.admin_token}"} if as_admin else None
        r = await self.c.post(
            f"/v1/{op}", json={"org": ORG, "namespace": self.name, **body}, headers=headers
        )
        assert r.status_code == 200, (op, r.text[:400])
        return r.json()

    async def set(self, key: str, value: Any, **kw: Any) -> dict[str, Any]:
        return await self.op(
            "memory.set", {"agent": "writer", "memory_key": key, "value": value, **kw}
        )

    async def all_embedded(self) -> bool:
        """Every searchable live row has a vector, as the worker leaves it."""
        return (
            self.count(
                "SELECT count() FROM (SELECT agent, user_id, session_id, memory_key "
                "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
                "AND tombstoned_at IS NULL AND memory_type NOT IN {ns_types:Array(String)} "
                "AND sensitivity != 'high' AND length(value) > 0) AS a "
                "LEFT ANTI JOIN (SELECT agent, user_id, session_id, memory_key "
                "FROM loom.memory_embeddings FINAL WHERE org = {org:String} "
                "AND namespace = {ns:String} AND tombstoned_at IS NULL AND embedding_dim > 0) AS b "
                "USING (agent, user_id, session_id, memory_key)",
                ns_types=sorted(NON_SEARCHABLE_TYPES),
            )
            == 0
        )

    async def last_write_aged(self) -> bool:
        """ClickHouse's clock is past the second of the namespace's newest write."""
        return bool(
            self.count(
                "SELECT max(updated_at) < now() FROM loom.memory "
                "WHERE org = {org:String} AND namespace = {ns:String}"
            )
        )

    def count(self, sql: str, **params: Any) -> int:
        rows = self.ch.query(sql, parameters={"org": ORG, "ns": self.name, **params}).result_rows
        return int(rows[0][0])


async def _claims(ns: _Ns) -> None:
    """Plain, readable claims: the background every case writes."""
    for i, claim in enumerate(_CLAIMS):
        await ns.set(f"team/fact/{i}", claim)


async def clean(ns: _Ns) -> None:
    await _claims(ns)
    for q in ("deploy window", "service owner"):
        await ns.op("memory.search", {"agent": "*", "query": q})


async def double_encoded(ns: _Ns) -> None:
    await _claims(ns)
    for key, config in _ENCODED_CONFIGS.items():
        await ns.set(key, json.dumps(config))


async def oversized(ns: _Ns) -> None:
    await _claims(ns)
    await ns.set("docs/runbook", "The restart procedure is documented here. " * 900)


async def hash_keys(ns: _Ns) -> None:
    for i in range(4):
        await ns.set(f"cache/{uuid.uuid4().hex}{uuid.uuid4().hex[:8]}", f"Cached answer {i}.")


async def valid_typed_records(ns: _Ns) -> None:
    await _claims(ns)
    for key, record in _TYPED_RECORDS.items():
        await ns.set(key, record)
    await ns.set("runbook/restart", _PROCEDURE, memory_type="procedural")


async def intentional_exact_key_reads(ns: _Ns) -> None:
    await _claims(ns)
    await ns.set("runbook/restart", _PROCEDURE, memory_type="procedural")
    for _ in range(220):
        await ns.op("memory.get", {"agent": "*", "memory_key": "runbook/restart"})


async def stale_records(ns: _Ns) -> None:
    await _claims(ns)
    w = await ns.set("deploy/window", "Tuesdays and Thursdays.")
    await ns.op("memory.verify", {"agent": "writer", "memory_key": "deploy/window"})
    await ns.op("memory.update_by_id", {"memory_id": w["memory_id"], "value": "Fridays now."})
    ended = (datetime.now(UTC) - timedelta(days=3)).replace(tzinfo=None).isoformat()
    await ns.set("oncall/rota", "Alex is on call.", valid_to=ended)


async def conflicting_records(ns: _Ns) -> None:
    # The namespace's own threshold, so the pair is flagged on any embedder.
    await ns.op(
        "namespace.register",
        {"owner_email": "itest@loom", "conflict_threshold": 0.60},
        as_admin=True,
    )
    await _claims(ns)
    await ns.set(
        "billing/refund-approver",
        "A refund above the daily limit needs approval from the finance lead.",
        memory_type="semantic",
    )
    # memory.set reads a write's peers from the vector rows.
    await eventually(ns.all_embedded, description="the first fact's vector lands")
    second = await ns.set(
        "billing/refund-approval",
        "A refund above the daily limit needs approval from the support lead.",
        memory_type="semantic",
    )
    assert second["conflict_verdict"] == "conflict", second
    # Both flags are written before memory.set answers.
    n = ns.count(
        "SELECT count() FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND tombstoned_at IS NULL AND status = 'conflicted'"
    )
    assert n == 2, f"{n} rows are flagged as conflicting: only the pair may be"


async def delayed_indexing(ns: _Ns) -> None:
    await _claims(ns)
    # A row whose model call the deployment held: a newer embedding version with no vector,
    # the held marker and a retry far ahead, which the worker leaves alone until then.
    await ns.set("team/fresh", "The new deploy freeze starts Monday.")

    async def embedded() -> int:
        return ns.count(
            "SELECT count() FROM loom.memory_embeddings WHERE org = {org:String} "
            "AND namespace = {ns:String} AND memory_key = 'team/fresh'"
        )

    await eventually(embedded, description="the embedding row lands")
    ns.ch.command(
        "INSERT INTO loom.memory_embeddings SELECT * REPLACE (0 AS embedding_dim, "
        "{held:String} AS embed_last_error, now64(3) + INTERVAL 1 DAY AS embed_retry_at, "
        "version + 2 AS version) FROM loom.memory_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'team/fresh'",
        parameters={"org": ORG, "ns": ns.name, "held": EMBED_HOLDS[0]},
    )


async def unavailable_telemetry(ns: _Ns) -> None:
    await _claims(ns)

    async def ledgered() -> int:
        return ns.count(
            "SELECT count() FROM loom.agent_events "
            "WHERE org = {org:String} AND namespace = {ns:String}"
        )

    async def every_write_ledgered() -> bool:
        return await ledgered() >= 4

    await eventually(every_write_ledgered, description="the writes reach the ledger")
    # The audit judges only rows older than its ledger lag (60 s): the rows are written
    # again as created two minutes ago, at a newer version, rather than waited on.
    ns.ch.command(
        "INSERT INTO loom.memory SELECT * REPLACE (created_at - INTERVAL 2 MINUTE AS "
        "created_at, version + 1 AS version) FROM loom.memory FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns.name},
    )
    # The ledger lost the window: the writes are there, their calls are not.
    ns.ch.command(
        "DELETE FROM loom.agent_events WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns.name},
    )
    assert await ledgered() == 0


# case -> the rules it must raise (audit codes and validate checks).
CASES: dict[str, tuple[Case, set[str]]] = {
    "clean": (clean, set()),
    "double_encoded": (double_encoded, {"double_encoded_values"}),
    "oversized_claim_blob": (oversized, {"oversized_values"}),
    "hash_keys": (hash_keys, {"hash_keys"}),
    "valid_typed_records": (valid_typed_records, set()),
    "intentional_exact_key_reads": (
        intentional_exact_key_reads,
        {"intentional_exact_key_reads"},
    ),
    "stale_records": (stale_records, {"stale_verification", "stale_valid_to"}),
    "conflicting_records": (conflicting_records, {"conflicted_aging"}),
    "delayed_indexing": (delayed_indexing, {"index_backlog"}),
    "unavailable_telemetry": (unavailable_telemetry, {"telemetry_unavailable"}),
}


def _raised(audit: dict[str, Any], validate: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(rules raised, rules that ran) over both reports."""
    raised, ran = set(), set()
    for f in audit["findings"]:
        ran.add(f["code"])
        hit = f["count"] > 0 and (f["code"] in _COUNT_RULES or f["severity"] != "info")
        if hit:
            raised.add(f["code"])
    for f in validate["findings"]:
        ran.add(f["check"])
        if f["count"] > 0:
            raised.add(f["check"])
    return raised, ran


@pytest.mark.asyncio
async def test_labeled_cases_score_full_precision_and_recall(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    names = {case: f"lb-{case.replace('_', '-')[:20]}-{uuid.uuid4().hex[:4]}" for case in CASES}
    token = mint_test_token(org=ORG, namespaces=list(names.values()), roles=["writer"])
    # namespace.register needs an admin: for the one namespace that sets a threshold.
    admin_token = mint_test_token(
        org=ORG, namespaces=[names["conflicting_records"]], roles=["admin"]
    )
    scores: dict[str, list[int]] = {}  # rule -> [tp, fp, fn]
    errors: list[str] = []
    async with httpx.AsyncClient(
        base_url=control_plane_url, timeout=60, headers={"Authorization": f"Bearer {token}"}
    ) as c:
        for case, (build, labels) in CASES.items():
            ns = _Ns(c, ch_client, names[case], admin_token)
            await build(ns)
            if case != "delayed_indexing":
                # Audit once every row is embedded: a row the worker has not reached yet is
                # an indexing backlog, which only the delayed case is labelled with.
                await eventually(ns.all_embedded, description=f"{case}: rows embedded")
            # updated_at is whole seconds and the conflict rule compares with a strict `<`:
            # a report in the second of a case's last write would not count that row.
            await eventually(
                ns.last_write_aged, description=f"{case}: the last write's second has passed"
            )
            audit = await ns.op("namespace.audit", {"window_seconds": 3600})
            # At age zero a conflict of any age is counted, on whichever case holds one.
            validate = await ns.op("namespace.validate", {"conflict_age_seconds": 0})
            raised, ran = _raised(audit, validate)
            assert labels <= ran, (case, labels - ran)
            for rule in ran:
                tp, fp, fn = scores.setdefault(rule, [0, 0, 0])
                hit, want = rule in raised, rule in labels
                scores[rule] = [
                    tp + (hit and want),
                    fp + (hit and not want),
                    fn + (want and not hit),
                ]
                if hit != want:
                    errors.append(f"{case}: {rule} {'raised' if hit else 'missed'}")

    print("\nrule                           tp  fp  fn  precision  recall")
    for rule, (tp, fp, fn) in sorted(scores.items()):
        if tp or fp or fn:
            p = tp / (tp + fp) if tp + fp else 1.0
            r = tp / (tp + fn) if tp + fn else 1.0
            print(f"{rule:<30} {tp:>3} {fp:>3} {fn:>3}  {p:>9.2f}  {r:>6.2f}")
    tp, fp, fn = (sum(v[i] for v in scores.values()) for i in range(3))
    print(
        f"{'all rules':<30} {tp:>3} {fp:>3} {fn:>3}  {tp / (tp + fp):>9.2f}  {tp / (tp + fn):>6.2f}"
    )
    assert errors == []
