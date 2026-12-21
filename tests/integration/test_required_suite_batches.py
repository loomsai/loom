"""Where a regression suite is required, a batch write stores its other entries and
reports each entry the suite refused, against a running server: `memory.bulk_set`,
`memory.import`, `memory.set_from_messages` and `memory.import_curated`. An entry is
written once the suite holds passing results for the hash the report names. A namespace
rollback and a snapshot restore write several batches: one with a held key writes
nothing, and the rollback's plan names the held keys.

Every call carries a token. The runner is scripted: every case passes. The extraction
runs on the server's fake model provider; no model is called.

Skips without LOOM_BASE_URL (tests/integration/conftest.py). The server may enforce auth
or not, and run under either storage authority; the in-process cases run under the
authority this process is configured for.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.core import pg
from server.core.ch import get_client, set_query_tag
from server.core.errors import ChecksRequiredError
from server.core.hashing import sha256_value
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app.namespace_rollback import handle_namespace_rollback
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.app import suite_holds
from server.memory.app.bulk_set import handle_memory_bulk_set
from server.memory.app.curation import _slugify_for_memory_key
from server.memory.domain.import_keys import import_key
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from tests.integration._eventually import wait_until
from tests.integration._suite_reads import SuiteReads
from tests.integration.test_proposal_checks_requirement import (
    KEY,
    NS,
    PREFIX,
    SUITE,
    TEXT,
    _Queue,
)

AGENT = "release-bot"
SCOPE_KEY = PREFIX + "scope"
SCOPE_TEXT = "Net revenue is reported per calendar month."


@pytest.fixture
def queue(control_plane_url: str) -> Iterator[_Queue]:
    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        yield _Queue(http)


@pytest.fixture
async def connected() -> AsyncIterator[Any]:
    ch = get_client()
    await ch.connect()
    if pg.enabled():
        await pg.open_pool()
    try:
        yield ch
    finally:
        if pg.enabled():
            await pg.close_pool()
        await ch.disconnect()


def _held_entry(key: str, value: Any, *, revision: int = 1) -> dict[str, Any]:
    """What a batch lists for an entry the suite holds with no results recorded."""
    return {
        "memory_key": key,
        "suite": SUITE,
        "revision": revision,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": sha256_value(value),
    }


def _read(queue: _Queue, key: str, **identity: Any) -> dict[str, Any]:
    body = {"agent": AGENT, "memory_key": key, **identity}
    return queue.call("memory.get", body, "reviewer")


def _serves(queue: _Queue, key: str, value: Any, **identity: Any) -> dict[str, Any]:
    """The read of `key` once it serves `value`: under the Postgres authority a write
    reaches the read after it answers."""

    def _got() -> dict[str, Any] | None:
        got = _read(queue, key, **identity)
        return got if got["found"] and got["value"] == value else None

    return wait_until(_got, max_wait=15, description=f"{key} to serve the written value")


def _bulk(queue: _Queue, values: dict[str, Any]) -> dict[str, Any]:
    entries = [
        {"memory_key": key, "value": value, "memory_type": "semantic"}
        for key, value in values.items()
    ]
    return queue.call("memory.bulk_set", {"agent": AGENT, "entries": entries}, "writer")


def test_bulk_set_writes_the_rest_and_lists_the_held_entries_with_their_hashes(
    queue: _Queue,
) -> None:
    """Fails when one held entry stops the other entries of a bulk write, when a held
    entry is stored or goes unlisted, when a written row differs from what was sent, or
    when the same entry is still left out after results were recorded under the hash
    the list named."""
    queue.publish(required=True)
    values: dict[str, Any] = {
        "notes/owner": "The finance team owns the revenue metrics.",
        KEY: TEXT,
        "notes/rounding": {"decimals": 2, "mode": "half-even"},
        SCOPE_KEY: SCOPE_TEXT,
    }
    held, free = (KEY, SCOPE_KEY), ("notes/owner", "notes/rounding")

    out = _bulk(queue, values)

    results = {w["memory_key"]: w for w in out["written"]}
    assert [w["memory_key"] for w in out["written"]] == list(values)
    for key in held:
        assert (results[key]["version"], results[key]["conflict_verdict"]) == (
            0,
            "checks_required",
        ), results[key]
    assert out["skipped_checks_required"] == [_held_entry(key, values[key]) for key in held]
    for key in free:
        got = _serves(queue, key, values[key])
        assert (got["version"], got["memory_id"]) == (
            results[key]["version"],
            results[key]["memory_id"],
        )
        assert (got["memory_type"], got["status"], got["agent"]) == ("semantic", "active", AGENT)
        assert (got["user_id"], got["session_id"]) == ("-", "-")
        assert (got["source_class"], got["pinned"]) == ("asserted", False)
        assert got["content_sha256"] == sha256_value(values[key])
    # Read after the written rows are served: the held entries left nothing behind.
    assert [_read(queue, key)["found"] for key in held] == [False, False]

    # Results under one listed hash let that entry land; the other stays held.
    queue.record(out["skipped_checks_required"][0]["content_sha256"])
    again = _bulk(queue, values)
    landed = {w["memory_key"]: w for w in again["written"]}
    assert landed[KEY]["version"] > 0 and landed[KEY]["conflict_verdict"] != "checks_required"
    assert again["skipped_checks_required"] == [_held_entry(SCOPE_KEY, SCOPE_TEXT)]
    assert _serves(queue, KEY, TEXT)["content_sha256"] == sha256_value(TEXT)
    assert _read(queue, SCOPE_KEY)["found"] is False
    # The entries written by the first call are restatements now.
    assert [landed[key]["version"] for key in free] == [0, 0]


def test_an_import_reports_refused_entries_and_a_dry_run_agrees(queue: _Queue) -> None:
    """Fails when an import ends on the item a required suite holds, stores it, reports
    it as held by another memory, or leaves out the hash to record results under; and
    when a dry run answers differently from the write."""
    kept = "The fiscal year starts in February."
    queue.publish(required=True, keys=(import_key(TEXT),), prefixes=())
    body = {"agent": AGENT, "entries": [{"value": TEXT}, {"value": kept}]}

    dry = queue.call("memory.import", {**body, "dry_run": True}, "writer")
    out = queue.call("memory.import", body, "writer")

    def _shape(answer: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [
            (r["key"], r["outcome"], r["reason"], r["content_sha256"]) for r in answer["results"]
        ]

    assert (
        _shape(out)
        == _shape(dry)
        == [
            (import_key(TEXT), "refused", "checks_required", sha256_value(TEXT)),
            (import_key(kept), "written", "", ""),
        ]
    )
    assert out["totals"] == dry["totals"] == {"written": 1, "held": 0, "skipped": 0, "refused": 1}
    got = _serves(queue, import_key(kept), kept)
    assert (got["source_class"], got["content_sha256"]) == ("imported", sha256_value(kept))
    assert _read(queue, import_key(TEXT))["found"] is False

    queue.record(sha256_value(TEXT), key=import_key(TEXT))
    rerun = queue.call("memory.import", body, "writer")
    assert [(r["outcome"], r["reason"]) for r in rerun["results"]] == [
        ("written", ""),
        ("skipped", "unchanged"),
    ]
    _serves(queue, import_key(TEXT), TEXT)


def test_set_from_messages_lists_the_refused_fact(queue: _Queue, control_plane_url: str) -> None:
    """Fails when a fact extracted under a key a required suite covers is stored, or is
    dropped without a `refused` entry, or when the entry carries a hash: the text is the
    model's and is not kept."""
    messages = [{"role": "user", "content": "I moved to Lisbon in 2021 and I still live there."}]
    body = {"agent": AGENT, "messages": messages, "observation_date": "2026-01-15"}
    # The fake provider names its fact after the prompt, so a second organization with
    # no memory extracts the same key from the same messages.
    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        other = _Queue(http)
        free = other.call("memory.set_from_messages", body, "writer")
        assert free["refused"] == [] and len(free["written"]) == 1, free
        key = free["written"][0]["memory_key"]

        queue.publish(required=True, keys=(key,), prefixes=())
        out = queue.call("memory.set_from_messages", body, "writer")

        assert out["refused"] == [{"memory_key": key, "verdict": "checks_required"}]
        assert [w["memory_key"] for w in out["written"]] == []
        # Read after the same fact is served where no suite covers it.
        wait_until(lambda: _read(other, key)["found"], max_wait=15, description="the free fact")
        assert _read(queue, key)["found"] is False


def test_a_curated_import_reports_the_refused_section(queue: _Queue) -> None:
    """Fails when the section a required suite refuses ends a curated import after the
    sections before it were written, or when its row does not say what to record."""
    doc = (
        "## Review cadence\n\nRevenue metrics are reviewed every quarter.\n\n"
        "## Net revenue\n\n" + TEXT + "\n\n"
        "## Rounding\n\nAmounts are rounded to two decimals.\n"
    )
    held_key = _slugify_for_memory_key("Net revenue")
    queue.publish(required=True, keys=(held_key,), prefixes=())

    out = queue.call(
        "memory.import_curated", {"content": doc, "source_uri": "FINANCE.md"}, "author"
    )

    assert [(r["section_heading"], r["verdict"]) for r in out["rows"]] == [
        ("Review cadence", "written"),
        ("Net revenue", "rejected_checks_required"),
        ("Rounding", "written"),
    ]
    assert (out["written"], out["rejected"], out["skipped"]) == (2, 1, 0)
    refused = out["rows"][1]
    assert refused["memory_key"] == held_key and refused["bytes_written"] == 0
    assert (
        f"'{held_key}' is held by required regression suite '{SUITE}'"
        in (refused["rejection_reason"])
    )
    assert f"content hash {sha256_value(TEXT)} " in refused["rejection_reason"]
    for heading, text in (
        ("Review cadence", "Revenue metrics are reviewed every quarter."),
        ("Rounding", "Amounts are rounded to two decimals."),
    ):
        key = _slugify_for_memory_key(heading)
        got = wait_until(
            lambda key=key: (r := _read(queue, key, agent="-"))["found"] and r,
            max_wait=15,
            description=f"{key} to be served",
        )
        assert got["value"] == text and got["content_sha256"] == sha256_value(text)
    assert _read(queue, held_key, agent="-")["found"] is False


# ---------------------------------------------------------------- in process


def _batch(org: str, values: dict[str, str]) -> MemoryBulkSetInput:
    return MemoryBulkSetInput.model_validate(
        {
            "org": org,
            "namespace": NS,
            "agent": AGENT,
            "entries": [
                {"memory_key": key, "value": value, "memory_type": "episodic"}
                for key, value in values.items()
            ],
        }
    )


async def _keys_stored(ch: Any, org: str) -> set[str]:
    """The keys the organization holds: a write that answered is committed there."""
    if pg.enabled():
        async with pg.transaction() as conn:
            heads = await conn.fetch(
                "SELECT memory_key FROM loom.memory_current WHERE org = $1 AND namespace = $2",
                org,
                NS,
            )
        return {str(h["memory_key"]) for h in heads}
    rows = await ch.query_all(
        "SELECT DISTINCT memory_key FROM loom.memory FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {str(r["memory_key"]) for r in rows}


async def test_a_requirement_published_between_the_skip_read_and_the_commit_refuses_the_batch(
    control_plane_url: str, connected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch whose skip read saw no requirement stores unchecked text under
    a key the suite covers by the time the batch commits, or when the refusal leaves out
    one of the held keys."""
    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        queue = _Queue(http)
        queue.publish(required=False)
        sentinel = f"notes/sentinel/{uuid.uuid4().hex}"
        await handle_memory_bulk_set(_batch(queue.org, {sentinel: "A note written first."}))

        skip_read = suite_holds.held_now
        published: list[int] = []

        async def _then_publish(rows: Any, heads: Any = None, *, ch: Any) -> Any:
            held = await skip_read(rows, heads, ch=ch)
            if not published:
                published.append(len(held))
                await asyncio.to_thread(queue.publish, required=True)
            return held

        monkeypatch.setattr(suite_holds, "held_now", _then_publish)
        values = {
            KEY: TEXT,
            "notes/unchecked": "A note beside the covered keys.",
            SCOPE_KEY: SCOPE_TEXT,
        }
        with pytest.raises(ChecksRequiredError) as refused:
            await handle_memory_bulk_set(_batch(queue.org, values))

    # The skip read ran before the publish and held nothing; the commit refused both.
    assert published == [0]
    assert [h.memory_key for h in refused.value.held] == [KEY, SCOPE_KEY]
    detail = refused.value.to_detail()
    assert detail["held_total"] == 2
    assert [h["content_sha256"] for h in detail["held"]] == [
        sha256_value(TEXT),
        sha256_value(SCOPE_TEXT),
    ]
    assert await _keys_stored(connected, queue.org) == {sentinel}


async def test_bulk_set_of_500_entries_stays_inside_its_budget_with_a_required_suite(
    control_plane_url: str, connected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the skip read of a 500-entry bulk write reads the suites more than
    once, reads result sets where no entry's key is covered, or takes the call past the
    budget of memory.bulk_set, with a required suite in the namespace or with none."""
    entries, covered, rounds = 500, 10, 3
    budget = OP_BUDGETS_P99_MS["memory.bulk_set"] * settings.latency_budget_multiplier
    tag = f"suite-batch-{uuid.uuid4().hex}"
    reads = SuiteReads(monkeypatch)

    def _values(label: str) -> dict[str, str]:
        stamp = uuid.uuid4().hex
        values = {f"notes/{label}/{i}": f"note {i} {stamp}" for i in range(entries - covered)}
        values |= {f"{PREFIX}{label}/{i}": f"window {i} {stamp}" for i in range(covered)}
        return values

    async def _timed(label: str) -> tuple[list[float], Any, dict[str, int]]:
        took: list[float] = []
        out: Any = None
        for n in range(rounds):
            batch = _batch(queue.org, _values(f"{label}-{n}"))
            set_query_tag(f"{tag}-{label}-{n}")
            started = time.perf_counter()
            out = await handle_memory_bulk_set(batch)
            took.append((time.perf_counter() - started) * 1000)
        set_query_tag("")
        return took, out, await reads.of(connected, f"{tag}-{label}-{rounds - 1}")

    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        queue = _Queue(http)
        none_ms, none_out, none_read = await _timed("none")
        queue.publish(required=True)
        held_ms, held_out, held_read = await _timed("required")

    print(
        f"\nmemory.bulk_set of {entries} entries: p50 {statistics.median(none_ms):.0f} ms with "
        f"no suite, {statistics.median(held_ms):.0f} ms with a required suite that holds "
        f"{covered} (budget {budget:.0f} ms)"
    )
    assert sum(1 for w in none_out.written if w.version) == entries
    assert none_out.skipped_checks_required == []
    assert sum(1 for w in held_out.written if w.version) == entries - covered
    assert len(held_out.skipped_checks_required) == covered
    # The skip read and the commit each read the suites once, and the skip read once
    # more for the covering revision's pins. Result sets are read only for a covered
    # key: by the skip read here, and not by the commit, whose rows hold no covered key
    # once the held entries are left out.
    assert (none_read["results"], held_read["results"]) == (0, 1)
    if pg.enabled():  # a pass that starts over reads again
        assert none_read["suites"] >= 2 and held_read["suites"] >= 3
    else:
        assert (none_read["suites"], held_read["suites"]) == (2, 3)
    assert statistics.median(none_ms) < budget, (none_ms, budget)
    assert statistics.median(held_ms) < budget, (held_ms, budget)


# ---------------------------------------------------------------- rollback and restore

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ARCHIVE = "archive/"


def _write(queue: _Queue, values: dict[str, str]) -> int:
    """Store `values` as notes, 500 a call, and answer the newest version stamp."""
    newest, keys = 0, list(values)
    for start in range(0, len(keys), 500):
        entries = [
            {"memory_key": key, "value": values[key], "memory_type": "episodic"}
            for key in keys[start : start + 500]
        ]
        out = queue.call("memory.bulk_set", {"agent": AGENT, "entries": entries}, "writer")
        versions = [int(w["version"]) for w in out["written"]]
        assert len(versions) == len(entries) and all(versions), out["written"][:3]
        newest = max(newest, *versions)
    return newest


def _two_versions(queue: _Queue, keys: list[str]) -> tuple[str, dict[str, str], dict[str, str]]:
    """Write each key twice. Answers the instant between the two writes, the first texts
    and the second ones."""
    stamp = uuid.uuid4().hex
    first = {key: f"{key} as first written {stamp}" for key in keys}
    second = {key: f"{key} as revised {stamp}" for key in keys}
    recorded = _write(queue, first)
    _write(queue, second)
    # Inclusive to the microsecond of the last first version.
    as_of = EPOCH + timedelta(microseconds=recorded // 1_000)
    return as_of.isoformat(), first, second


def _heads(queue: _Queue) -> dict[str, tuple[int, Any]]:
    """The version and the value every live key of the namespace serves."""
    snapshot = queue.call("namespace.snapshot", {"include_audit_tail_n": 0}, "reviewer")
    return {
        m["memory_key"]: (int(m["version"]), json.loads(m["value"])) for m in snapshot["memories"]
    }


def _serving(queue: _Queue, want: dict[str, str]) -> dict[str, tuple[int, Any]]:
    """The heads once every key of `want` serves its text: under the Postgres authority
    a write reaches a read after it answers."""

    def _got() -> dict[str, tuple[int, Any]] | None:
        heads = _heads(queue)
        return heads if all(heads.get(k, (0, None))[1] == v for k, v in want.items()) else None

    return wait_until(_got, max_wait=30, description=f"{len(want)} keys to serve their text")


def _audit_rows(queue: _Queue, event_type: str) -> list[dict[str, Any]]:
    """The subjects of the audit rows the namespace's rollbacks or restores wrote for
    what they stored, oldest first. The row the transport writes for an answered call
    carries the request and neither marker."""
    marker = {"namespace.rollback": "completed", "namespace.restore": "counts"}[event_type]
    out = queue.call("audit.list", {"event_type": event_type, "limit": 100}, "reviewer")
    subjects = [json.loads(r["subject"]) for r in reversed(out["rows"])]
    return [s for s in subjects if marker in s]


def _audited(queue: _Queue, event_type: str, want: int) -> list[dict[str, Any]]:
    """`_audit_rows` once the namespace holds `want` of them."""

    def _rows() -> list[dict[str, Any]] | None:
        rows = _audit_rows(queue, event_type)
        return rows if len(rows) >= want else None

    return wait_until(_rows, max_wait=15, description=f"{want} {event_type} audit rows")


def _rollback(queue: _Queue, as_of: str, **body: Any) -> httpx.Response:
    return queue.post("namespace.rollback", {"as_of": as_of, **body}, "reviewer")


def _plan(queue: _Queue, as_of: str, **body: Any) -> dict[str, Any]:
    r = _rollback(queue, as_of, **body)
    assert r.status_code == 200, r.text[:400]
    plan: dict[str, Any] = r.json()
    return plan


def _refusal(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 409, f"{r.status_code} {r.text[:400]}"
    detail: dict[str, Any] = r.json()["detail"]
    assert detail["code"] == "CHECKS_REQUIRED", detail
    return detail


def test_a_rollback_with_a_held_key_in_the_last_batch_writes_no_row(queue: _Queue) -> None:
    """Fails when a rollback whose second batch holds a key a required suite refuses
    writes its first batch, or leaves an audit row for a rollback that wrote nothing;
    and when the keys that are not held cannot be rolled back on their own."""
    keys = [f"{ARCHIVE}{i:04d}" for i in range(500)] + [KEY]  # the plan is in key order
    as_of, first, second = _two_versions(queue, keys)
    before = _serving(queue, second)
    queue.publish(required=True)
    listed = [_held_entry(KEY, first[KEY])]

    plan = _plan(queue, as_of)
    assert (plan["reinstate"], plan["remove"], plan["dry_run"]) == (501, 0, True), plan
    assert (plan["held"], plan["held_total"]) == (listed, 1)

    detail = _refusal(_rollback(queue, as_of, dry_run=False))
    assert (detail["held"], detail["held_total"]) == (listed, 1)

    # The keys that are not held roll back when the rollback names them; its audit row
    # is the namespace's only one, so the refused rollback left none, and every other
    # head is the row it was.
    free = keys[0]
    applied = _plan(queue, as_of, dry_run=False, memory_keys=[free])
    assert (applied["reinstate"], applied["held"], applied["held_total"]) == (1, [], 0)
    after = _serving(queue, {free: first[free]})
    assert {k: v for k, v in after.items() if k != free} == {
        k: v for k, v in before.items() if k != free
    }
    (audit,) = _audited(queue, "namespace.rollback", 1)
    assert (audit["reinstate"], audit["completed"], audit["memory_keys"]) == (1, True, [free])


def test_a_rollback_is_written_after_results(queue: _Queue) -> None:
    """Fails when a rollback stays refused after passing results were recorded under
    each hash its plan listed, or when the applied heads are not the versions asked
    for."""
    keys = [KEY, SCOPE_KEY, "notes/owner"]
    as_of, first, second = _two_versions(queue, keys)
    _serving(queue, second)
    queue.publish(required=True)

    plan = _plan(queue, as_of)
    assert plan["held"] == [_held_entry(KEY, first[KEY]), _held_entry(SCOPE_KEY, first[SCOPE_KEY])]
    _refusal(_rollback(queue, as_of, dry_run=False))
    for entry in plan["held"]:
        queue.record(entry["content_sha256"], key=entry["memory_key"])

    applied = _plan(queue, as_of, dry_run=False)

    assert (applied["reinstate"], applied["held"], applied["held_total"]) == (3, [], 0)
    heads = _serving(queue, first)
    assert {key: heads[key][1] for key in keys} == first
    (audit,) = _audited(queue, "namespace.rollback", 1)
    assert (audit["reinstate"], audit["completed"]) == (3, True)


def _payload(org: str, values: dict[str, str]) -> dict[str, Any]:
    """A snapshot payload that holds `values`, one memory a key."""
    memories = [
        {
            "memory_id": str(uuid.uuid4()),
            "agent": AGENT,
            "user_id": "-",
            "session_id": "-",
            "run_id": "-",
            "memory_key": key,
            "memory_type": "episodic",
            "value": json.dumps(value),
            "confidence": 1.0,
            "source_trace": "",
            "pinned": False,
        }
        for key, value in values.items()
    ]
    return {
        "snapshot_id": str(uuid.uuid4()),
        "org": org,
        "source_namespace": "archive",
        "created_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "memory_count": len(memories),
        "type_count": 0,
        "grant_count": 0,
        "audit_tail_count": 0,
        "include_embeddings": False,
        "memories": memories,
        "types": [],
        "grants": [],
        "audit_tail": [],
    }


def _restore(queue: _Queue, payload: dict[str, Any], target: str = NS) -> httpx.Response:
    return queue.post("namespace.restore", {"target_namespace": target, "payload": payload}, "all")


@pytest.fixture
def restorer(queue: _Queue) -> _Queue:
    """`queue` with an administrator of every namespace of the organization: a restore
    may create its target."""
    queue.tokens["all"] = mint_token(
        subject="restorer",
        org=queue.org,
        namespaces=["*"],
        roles=["admin"],
        ttl_seconds=600,
        is_service_account=False,
    )
    return queue


def test_a_snapshot_restore_with_a_held_key_in_the_last_batch_writes_no_row(
    restorer: _Queue,
) -> None:
    """Fails when a restore of more than one batch whose last memory a required suite
    refuses writes its earlier batches or records itself as done, or when the same
    payload is still refused after results were recorded under the hash it named."""
    queue = restorer
    sentinel = {"notes/sentinel": f"A note written first {uuid.uuid4().hex}."}
    _write(queue, sentinel)
    queue.publish(required=True)
    stamp = uuid.uuid4().hex
    values = {f"{ARCHIVE}{i:04d}": f"archived note {i} {stamp}" for i in range(1000)}
    values[KEY] = TEXT
    payload = _payload(queue.org, values)

    detail = _refusal(_restore(queue, payload))

    assert (detail["held"], detail["held_total"]) == ([_held_entry(KEY, TEXT)], 1)
    # Read after the sentinel is served: the refused restore left no row.
    assert {k: v[1] for k, v in _serving(queue, sentinel).items()} == sentinel
    assert _audit_rows(queue, "namespace.restore") == []

    queue.record(detail["held"][0]["content_sha256"])
    again = _restore(queue, payload)
    assert again.status_code == 200, again.text[:400]
    assert (again.json()["restored"], again.json()["counts"]["memories"]) == (True, 1001)
    heads = _serving(queue, values)
    assert {k: v[1] for k, v in heads.items()} == {**values, **sentinel}
    (audit,) = _audited(queue, "namespace.restore", 1)
    assert audit["snapshot_id"] == payload["snapshot_id"]


def test_a_restore_into_a_namespace_it_creates_is_not_held(restorer: _Queue) -> None:
    """Fails when the suite of another namespace holds a restore into a namespace the
    restore creates: a new namespace has no suite."""
    queue = restorer
    queue.publish(required=True)
    target = f"restored-{uuid.uuid4().hex[:8]}"

    out = _restore(queue, _payload(queue.org, {KEY: TEXT}), target)

    assert out.status_code == 200, out.text[:400]
    assert (out.json()["restored"], out.json()["target_namespace"]) == (True, target)
    # The same text is held where the suite is required.
    _refusal(_restore(queue, _payload(queue.org, {KEY: TEXT})))


async def test_a_requirement_published_after_the_plan_stops_the_rollback_and_the_next_plan_lists_the_rest(
    control_plane_url: str, connected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback of three batches whose last key a suite covers, with the requirement
    published in each of the two orders. Published after the plan's read: fails when the
    batch that holds the key is written, when an earlier batch is undone, or when the
    audit row differs from what landed. Published before the next plan's read: fails
    when that plan does not list the held key, or its apply writes a row or an audit
    row; and when the same rollback is not written once results exist."""
    with httpx.Client(base_url=control_plane_url, timeout=300) as http:
        queue = _Queue(http)
        queue.publish(required=False)
        keys = [f"{ARCHIVE}{i:04d}" for i in range(1499)] + [KEY]
        as_of, first, second = _two_versions(queue, keys)
        _serving(queue, second)

        plan_read = memory_rollback.held_by_suite
        published: list[int] = []

        async def _then_publish(org: str, namespace: str, plan: Any, *, ch: Any) -> Any:
            held = await plan_read(org, namespace, plan, ch=ch)
            if not published:
                published.append(len(held))
                await asyncio.to_thread(queue.publish, required=True)
            return held

        monkeypatch.setattr(memory_rollback, "held_by_suite", _then_publish)
        asked = NamespaceRollbackInput(
            org=queue.org, namespace=NS, as_of=datetime.fromisoformat(as_of), dry_run=False
        )
        with pytest.raises(ChecksRequiredError) as refused:
            await handle_namespace_rollback(asked)

        # The plan's read ran before the publish and held nothing; the commit of the
        # third batch refused it, and the two batches before it stay.
        assert published == [0]
        assert [h.memory_key for h in refused.value.held] == [KEY]
        landed, left = keys[:1000], keys[1000:]
        heads = _serving(queue, {k: first[k] for k in landed})
        assert {k: heads[k][1] for k in left} == {k: second[k] for k in left}
        (audit,) = _audited(queue, "namespace.rollback", 1)
        assert (audit["reinstate"], audit["remove"], audit["completed"]) == (1000, 0, False)

        # The requirement is in force at the next plan, which lists the held key. The plan
        # compares versions, so it names the keys already rolled back again; they serve
        # the text asked for and are not held. Its apply writes nothing.
        listed = [_held_entry(KEY, first[KEY], revision=2)]
        plan = _plan(queue, as_of)
        assert (plan["reinstate"], plan["held"], plan["held_total"]) == (1500, listed, 1)
        detail = _refusal(_rollback(queue, as_of, dry_run=False))
        assert (detail["held"], detail["held_total"]) == (listed, 1)
        assert _heads(queue) == heads
        assert len(_audit_rows(queue, "namespace.rollback")) == 1

        # With results for the listed hash the same rollback is written to its end.
        queue.record(listed[0]["content_sha256"], revision=2)
        applied = _plan(queue, as_of, dry_run=False)
        assert (applied["reinstate"], applied["held_total"]) == (1500, 0)
        assert {k: v[1] for k, v in _serving(queue, first).items()} == first
        audits = _audited(queue, "namespace.rollback", 2)
        assert [(a["reinstate"], a["completed"]) for a in audits] == [(1000, False), (1500, True)]
