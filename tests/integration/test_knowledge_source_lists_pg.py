"""The document sources' retirement queue and exclusion lists under the Postgres authority,
against Postgres on a database of the test's own (LOOM_PG_DSN) and the ClickHouse the run
names: an entry and a list read back field for field from Postgres and land nothing in
ClickHouse; a finished entry is gone; the worker's walk crosses orgs in the ClickHouse
walk's order over its index and resumes from its cursor; a switch's entry still pending
under its namespace reads back by the namespace; a removal's entry and row commit
together or not at all; a pending entry keeps its home in use; every store function runs
its Postgres statement; the first boot's steps copy the pending entries and each list's
newest row, leaving every ClickHouse row in place; and the namespace's erasure deletes
both, the entries by their home, as a restore's replay counts them
(server/knowledge/store/pg_source_retirements.py, pg_source_exclusions.py,
server/knowledge/app/sources_boot.py)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import mode_steps, pg, pg_code_repos
from server.core.errors import ValidationError
from server.erasure.store import org_deletions, steps_pg
from server.knowledge.app import sources as source_ops
from server.knowledge.app import sources_boot
from server.knowledge.domain.source_exclusions import STATE_KEY_PREFIX as EXCLUSIONS_PREFIX
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import (
    mirrors,
    pg_sources,
    source_exclusions,
    source_retirements,
    sources,
)
from server.knowledge.store import source_state_copies as state_copies
from server.knowledge.store.source_retirements import ACCESS_CHANGED, PREFIX, Retirement
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit import test_knowledge_source_lists_ch_path as ch_path

pytestmark = pytest.mark.asyncio

NS = "team"
MIRROR = "acl-" + "5" * 24
SOURCE_ID = "00000000-0000-4000-8000-0000000000c1"
OTHER_ID = "00000000-0000-4000-8000-0000000000d2"
QUEUED = "2026-01-02T03:04:05+00:00"


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        # The repository registry's head was copied, as a boot leaves it: the in-use
        # check reads it.
        monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def ch(dsn: str) -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _entry(org: str, **changes: Any) -> Retirement:
    item = Retirement(org, NS, "docs", SOURCE_ID, "gdrive", MIRROR, queued_at=QUEUED)
    return dataclasses.replace(item, **changes)


def _source(org: str, **changes: Any) -> KnowledgeSource:
    src = KnowledgeSource(
        org=org,
        namespace=NS,
        name="docs",
        kind="gdrive",
        source_id=SOURCE_ID,
        items=[{"type": "folder", "id": "f1"}],
        credential_enc="sealed-credential",
        access=MIRRORED_ACCESS,
        created_by="ana",
        created_at=datetime(2026, 1, 1, 12, 0, 0),
    )
    return dataclasses.replace(src, **changes)


async def _ch_keys(ch: Any, org: str, prefix: str) -> int:
    """The org's `code_index_state` keys under `prefix`, each its newest row."""
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND startsWith(state_key, {prefix:String})",
        params={"org": org, "prefix": prefix},
    )
    return int(row["n"])


async def test_an_entry_reads_back_field_for_field_and_is_gone_once_finished(ch: Any) -> None:
    org = unique_org("lists-pg")
    item = _entry(org)
    await source_retirements.write(item, pending=True)
    assert await source_retirements.pending(item)

    rows = await source_retirements.page(("", ""))
    assert len(rows) == 1
    assert source_retirements.from_row(rows[0]) == item
    assert rows[0]["org_cursor"] == hashlib.sha256(org.encode()).hexdigest().upper()

    # Queued again, the entry is rewritten in place.
    again = dataclasses.replace(item, reason=source_retirements.EXPIRED)
    await source_retirements.write(again, pending=True)
    assert [source_retirements.from_row(r) for r in await source_retirements.page(("", ""))] == [
        again
    ]

    await source_retirements.write(item, pending=False)
    assert not await source_retirements.pending(item)
    assert await source_retirements.page(("", "")) == []
    assert await _ch_keys(ch, org, PREFIX) == 0


async def test_a_switch_s_pending_entry_reads_back_under_its_namespace(ch: Any) -> None:
    """The read copy freshness makes of the switches still retiring copies a namespace
    holds: a pending `access_changed` entry filed under the namespace itself is answered,
    an entry for another reason, under another home or of another org is not, and a
    finished one is gone."""
    org = unique_org("lists-pg")
    switched = _entry(org, name="notes", kind="mcp", home=NS, reason=ACCESS_CHANGED)
    removed = _entry(org, source_id=OTHER_ID, home=NS)
    widened = _entry(org, name="notes", kind="mcp", reason=ACCESS_CHANGED)
    for item in (switched, removed, widened):
        await source_retirements.write(item, pending=True)
    assert await source_retirements.switched_in(org, [NS, "wiki"], limit=5) == {(NS, SOURCE_ID)}
    assert await source_retirements.switched_in(unique_org("lists-pg"), [NS], limit=5) == set()
    await source_retirements.write(switched, pending=False)
    assert await source_retirements.switched_in(org, [NS], limit=5) == set()


async def test_a_list_reads_back_and_text_postgres_cannot_store_is_refused(ch: Any) -> None:
    org = unique_org("lists-pg")
    detail = json.dumps([{"source_uri": "gdrive://f/1", "document_id": "1", "title": "Plan"}])
    await source_exclusions.write(org, NS, "docs", source_id=SOURCE_ID, detail=detail)
    await source_exclusions.write(org, NS, "wiki", source_id=OTHER_ID, detail="")
    got = await source_exclusions.read(org, NS, ["docs", "wiki", "none"])
    assert got == {
        "docs": source_exclusions.StoredList(SOURCE_ID, detail),
        "wiki": source_exclusions.StoredList(OTHER_ID, ""),
    }
    # A removed source leaves its row empty.
    await source_exclusions.write(org, NS, "docs", source_id="", detail="")
    assert (await source_exclusions.read(org, NS, ["docs"]))["docs"] == ("", "")

    with pytest.raises(ValidationError):
        await source_exclusions.write(org, NS, "a\x00b", source_id=SOURCE_ID, detail="[]")
    with pytest.raises(ValidationError):
        await source_retirements.write(_entry(org, name="a\ud800"), pending=True)
    assert await source_exclusions.read(org, NS, ["a\x00b"]) == {}
    assert not await source_retirements.pending(_entry(org, home="acl-\x00"))
    assert await _ch_keys(ch, org, EXCLUSIONS_PREFIX) == 0


async def test_the_walk_crosses_orgs_in_the_clickhouse_order_over_its_index(ch: Any) -> None:
    run = unique_org("lists-pg")
    ids = [f"00000000-0000-4000-8000-{n:012x}" for n in range(50)]
    # 100 orgs, two of each source id, so pages split ties of one id across orgs.
    queued = [
        _entry(f"{run}-{n}", source_id=ids[n // 2], name=f"s{n}", home=MIRROR) for n in range(100)
    ]
    for item in queued:
        await source_retirements.write(item, pending=True)

    def position(item: Retirement) -> tuple[str, str]:
        return item.key, hashlib.sha256(item.org.encode()).hexdigest().upper()

    walked: list[Retirement] = []
    after = ("", "")
    while rows := await source_retirements.page(after):
        assert len(rows) <= source_retirements.PAGE_SIZE
        walked += [source_retirements.from_row(r) for r in rows]
        after = (rows[-1]["state_key"], rows[-1]["org_cursor"])
    assert walked == sorted(queued, key=position)
    # A cursor past the queue's keys reads nothing; one before them reads from the start.
    assert await source_retirements.page(("knowledge_source_retire;", "")) == []
    first = await source_retirements.page(("knowledge_source_a", "F" * 64))
    assert source_retirements.from_row(first[0]) == walked[0]

    await pg.execute("ANALYZE loom.knowledge_source_retirements")
    async with pg.transaction() as conn:
        await conn.execute("SET LOCAL enable_seqscan = off")
        plan = await conn.fetch(
            "EXPLAIN SELECT org FROM loom.knowledge_source_retirements "
            "WHERE (source_id, org_cursor) > ($1, $2) ORDER BY source_id, org_cursor LIMIT 40",
            ids[10],
            "",
        )
    text = "\n".join(r[0] for r in plan)
    assert "knowledge_source_retirements_walk" in text and "Sort" not in text, text


async def test_a_removal_writes_its_entry_and_row_in_one_transaction(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("lists-pg")
    await mirrors.add_mirror(org, NS, MIRROR, ch=ch)
    await sources.insert_source(_source(org), ch=ch)

    # A fault after the entry's statement and before the row's leaves neither.
    async def fails(row: Any, *, conn: Any = None) -> None:
        raise RuntimeError("the row's write failed")

    with monkeypatch.context() as patched:
        patched.setattr(pg_sources, "upsert", fails)
        with pytest.raises(RuntimeError):
            await source_ops.deactivate_namespace_sources(org, NS)
    assert not await source_retirements.pending(_entry(org))
    assert (await sources.get_source(org, NS, "docs", ch=ch)) is not None

    assert await source_ops.deactivate_namespace_sources(org, NS) == ["docs"]
    [row] = await source_retirements.page(("", ""))
    assert dataclasses.replace(source_retirements.from_row(row), queued_at=QUEUED) == _entry(org)
    got = await sources.latest_source(org, NS, "docs", ch=ch)
    assert got is not None and not got.active and got.pending_delete
    assert await steps_pg.pg_holds_namespace(org, MIRROR)
    assert await _ch_keys(ch, org, PREFIX) == 0

    # An add over an active source refuses the row, so its entry is not queued either.
    await sources.insert_source(_source(org, name="wiki", source_id=OTHER_ID), ch=ch)
    retired = _source(org, name="wiki", active=False, credential_enc="")
    with pytest.raises(ValidationError):
        await sources.insert_retired(retired, _entry(org, name="wiki"))
    assert await source_retirements.page(("", "")) == [row]


async def test_every_store_function_runs_its_postgres_statement(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The calls the ClickHouse path pins, run against Postgres for an org of the test's
    own: each statement parses and runs."""
    org = unique_org("lists-pg")
    monkeypatch.setattr(ch_path, "ORG", org)
    monkeypatch.setattr(ch_path, "ENTRY", dataclasses.replace(ch_path.ENTRY, org=org))
    for call in ch_path.CALLS.values():
        await call(ch)


async def test_the_first_boot_copies_the_pending_entries_and_each_list(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("lists-pg")

    def entry_row(item: Retirement, state: str, version: int) -> dict[str, Any]:
        detail = {
            "namespace": item.namespace,
            "name": item.name,
            "source_id": item.source_id,
            "kind": item.kind,
            "reason": item.reason,
            "queued_at": item.queued_at,
        }
        return {
            "org": org,
            "namespace": item.home,
            "state_key": item.key,
            "state_value": state,
            "detail": json.dumps(detail) if state else "",
            "version": version,
        }

    def list_row(name: str, detail: str, version: int) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": NS,
            "state_key": EXCLUSIONS_PREFIX + name,
            "state_value": SOURCE_ID,
            "detail": detail,
            "version": version,
        }

    finished = _entry(org, source_id=OTHER_ID)
    kept = _entry(org)
    assigned = _entry(org, name="mine", source_id=SOURCE_ID[:-1] + "3", home=NS)
    unreadable = _entry(org, name="a\x00b", source_id=SOURCE_ID[:-1] + "4")
    await ch.insert(
        "loom.code_index_state",
        [
            entry_row(finished, "pending", 1),
            entry_row(finished, "", 2),
            entry_row(kept, "pending", 1),
            entry_row(assigned, "pending", 1),
            entry_row(unreadable, "pending", 1),
            list_row("docs", "[1]", 1),
            list_row("docs", "[2]", 2),
            list_row("wiki", "", 1),
            list_row("c\x00", "[3]", 1),
            # A sync-state row of the same table is no row of either copy.
            {**list_row("x", "{}", 1), "state_key": "knowledge_source:docs"},
        ],
        settings={"async_insert": 0},
    )

    # Each copy pages over its own prefix alone.
    keys = [
        k for k in await state_copies.page_keys((org, "", ""), prefix=PREFIX, ch=ch) if k.org == org
    ]
    order = [kept, unreadable, finished, assigned]  # by namespace, then key
    assert [k.state_key for k in keys] == [e.key for e in order]
    rows = await state_copies.page_rows(keys[0], keys[-1], prefix=PREFIX, ch=ch)
    assert [(r["state_key"], r["state_value"]) for r in rows] == [
        (e.key, "" if e is finished else "pending") for e in order
    ]
    keys = await state_copies.page_keys((org, "", ""), prefix=EXCLUSIONS_PREFIX, ch=ch)
    assert [(k.state_key, k.size) for k in keys] == [
        (EXCLUSIONS_PREFIX + "c\x00", 3),
        (EXCLUSIONS_PREFIX + "docs", 3),
        (EXCLUSIONS_PREFIX + "wiki", 0),
    ]
    rows = await state_copies.page_rows(keys[1], keys[2], prefix=EXCLUSIONS_PREFIX, ch=ch)
    assert [(r["state_key"], r["detail"]) for r in rows] == [
        (EXCLUSIONS_PREFIX + "docs", "[2]"),
        (EXCLUSIONS_PREFIX + "wiki", ""),
    ]

    monkeypatch.setattr(state_copies, "PAGE_ROWS", 2)
    for name, make in (
        ("heads_copied:knowledge_source_retirements", sources_boot.retirements_step),
        ("heads_copied:knowledge_source_exclusions", sources_boot.exclusions_step),
    ):
        await mode_steps.run_once(name, make(ch, org_deletions.past_batches))
        assert await mode_steps.open_steps([name]) == []

    walked = [source_retirements.from_row(r) for r in await source_retirements.page(("", ""))]
    assert sorted(walked, key=lambda i: i.key) == sorted([kept, assigned], key=lambda i: i.key)
    assert await source_exclusions.read(org, NS, ["docs", "wiki", "c\x00"]) == {
        "docs": source_exclusions.StoredList(SOURCE_ID, "[2]"),
        "wiki": source_exclusions.StoredList(SOURCE_ID, ""),
    }
    # Every ClickHouse row stays where the copy found it.
    assert await _ch_keys(ch, org, PREFIX) == 4
    assert await _ch_keys(ch, org, EXCLUSIONS_PREFIX) == 3


async def test_the_erasure_deletes_the_queue_and_the_lists(ch: Any) -> None:
    org = unique_org("lists-pg")
    other = unique_org("lists-pg")
    # The time an entry is queued is when it was written.
    now = datetime.now(UTC).isoformat()
    await source_retirements.write(_entry(org, queued_at=now), pending=True)
    assigned = _entry(org, name="mine", source_id=OTHER_ID, home=NS, queued_at=now)
    await source_retirements.write(assigned, pending=True)
    await source_retirements.write(_entry(other), pending=True)
    await source_exclusions.write(org, NS, "docs", source_id=SOURCE_ID, detail="[]")
    assert await steps_pg.pg_holds_namespace(org, MIRROR)
    assert await steps_pg.pg_holds_namespace(org, NS)

    # The saga's scope holds the namespace's mirrors beside it (`erased_scope`).
    since = datetime.now(UTC) - timedelta(minutes=1)
    steps = {"pg_knowledge_sources.retire"}
    assert await steps_pg.pg_written_after(org, "namespace", [NS, MIRROR], since, steps) == 3

    assert await steps_pg.retire_pg_sources_by_namespace(org, [NS, MIRROR]) == 3
    assert not await steps_pg.pg_holds_namespace(org, MIRROR)
    assert not await steps_pg.pg_holds_namespace(org, NS)
    assert await source_exclusions.read(org, NS, ["docs"]) == {}
    assert [r["org"] for r in await source_retirements.page(("", ""))] == [other]
    # Nothing written since the step: a replay would change nothing.
    assert await steps_pg.retire_pg_sources_by_namespace(org, [NS, MIRROR]) == 0


async def test_a_mirror_scope_counts_the_entries_it_deletes(ch: Any) -> None:
    """A scope may name a mirror alone: the entries filed under it, for a source of any
    namespace, are what a restore's replay counts and what the step deletes."""
    org = unique_org("lists-pg")
    now = datetime.now(UTC).isoformat()
    await source_retirements.write(_entry(org, namespace="elsewhere", queued_at=now), pending=True)
    since = datetime.now(UTC) - timedelta(minutes=1)
    steps = {"pg_knowledge_sources.retire"}
    assert await steps_pg.pg_written_after(org, "namespace", [MIRROR], since, steps) == 1
    assert await steps_pg.retire_pg_sources_by_namespace(org, [MIRROR]) == 1
    assert await source_retirements.page(("", "")) == []
