"""The repair walks over loom.memory on a real ClickHouse: the embedding worker's orphan
scan and the entity extractor's backlog read reach every org's old memories one slice at
a time, and each slice statement reads a small part of the granules its org holds."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.hashing import sha256_value  # noqa: E402
from server.memory import store as M  # noqa: E402
from server.memory.domain.repair_walk import KeySlice  # noqa: E402
from server.memory.store import key_slices  # noqa: E402
from server.memory.workers import embedding, entity_extractor, repair_walk  # noqa: E402
from server.settings import settings  # noqa: E402
from server.workers import pass_context  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORGS = [unique_org("walk"), unique_org("walk"), unique_org("walk")]


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


async def _seed(model: str) -> None:
    """In each org one old semantic memory with no embedding row and no entities (an orphan
    and an unentitied key), among episodic rows that are neither. In the first org, filler
    that sorts after its keys: memories in a later namespace, and embedding rows in the same
    namespace, agent, user and session with later memory keys, so a read bounded by the org
    alone, or a read of the embedding table bounded by its first four key columns, takes
    many more granules than one slice."""
    from server.core.ch import get_client

    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    version = M.next_version() - 3 * 3600 * 1_000_000_000  # older than the grace
    rows = []
    for org in ORGS:
        for i in range(6):
            memory_type = "semantic" if i == 3 else "episodic"
            value = f"{org} fact {i}"
            rows.append(
                M.build_first_version_row(
                    {
                        "org": org,
                        "namespace": "n",
                        "agent": "a",
                        "user_id": "-",
                        "session_id": "-",
                        "memory_key": f"k{i}",
                        "memory_type": memory_type,
                        "value": json.dumps(value),
                        "value_json": "{}",
                        "content_sha256": sha256_value(value),
                        "confidence": 1.0,
                        "actor": "process:itest",
                        "source_class": "asserted",
                        "version": version + i,
                    },
                    now=old,
                )
            )
    ch = get_client()
    await M.insert_memory_versions(rows, ch=ch)
    await ch.execute(
        """
        INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                                 memory_type, value, version, created_at)
        SELECT {org:String}, 'z-fill', 'a', '-', '-', leftPad(toString(number), 6, '0'),
               'episodic', 'x', 1, now() - INTERVAL 1 DAY
        FROM numbers(40000)
        """,
        {"org": ORGS[0]},
    )
    await ch.execute(
        """
        INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,
            scope, embedding_model, memory_key, memory_type, version, created_at,
            embedding_dim, embedding, memory_key_embedding)
        SELECT {org:String}, 'n', 'a', '-', '-', 'private', {model:String},
               concat('z', leftPad(toString(number), 6, '0')), 'semantic', 1,
               now() - INTERVAL 1 DAY, {dim:UInt16},
               arrayWithConstant({dim:UInt16}, toBFloat16(0)) AS zero, zero
        FROM numbers(4000)
        """,
        {"org": ORGS[0], "model": model, "dim": embedding.get_embedder().dim},
    )


def _record_slices(monkeypatch: pytest.MonkeyPatch, module: Any, worker: str) -> list[KeySlice]:
    """A fresh walk for `module`'s worker, recording the slice of each step."""
    walk = repair_walk.Walk(worker)
    monkeypatch.setattr(module, "_walk", walk)
    slices: list[KeySlice] = []
    next_slice = walk.next_slice

    async def recorded(**kw: Any) -> Any:
        step = await next_slice(**kw)
        if step is not None:
            slices.append(step.key_slice)
        return step

    monkeypatch.setattr(walk, "next_slice", recorded)
    return slices


async def _passes(body: Any, limit: int = 200) -> None:
    """Supervised passes of `body` until it says the walk ended, each resuming from
    the cursor the last one left."""
    cursor = ""
    for _ in range(limit):
        ctx = pass_context.begin("itest", resume_cursor=cursor)
        try:
            ended = await body()
        finally:
            cursor = ctx.cursor or cursor
            pass_context.clear()
        if ended:
            return
    raise AssertionError("the walk did not end")


@pytest.mark.asyncio
async def test_one_walk_reaches_every_org_old_orphan_and_unentitied_key(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = embedding.get_embedder().model_name
    await _seed(model)
    monkeypatch.setattr(settings, "repair_slice_rows", 4)
    monkeypatch.setattr(settings, "embedding_worker_orphan_recent_seconds", 0)
    # The filler memories sit in another namespace: the walks read namespace `n` alone.
    cfg = embedding.EmbeddingWorkerConfig(namespace_filter="n")
    slices = _record_slices(monkeypatch, embedding, "embedding_worker")

    async def orphan_step() -> bool:
        before = len(slices)
        await embedding._queue_orphans(cfg, model, [])
        return len(slices) == before  # no slice: the walk ended

    await _passes(orphan_step)
    stubs = ch_client.query(
        "SELECT org, memory_key FROM loom.memory_embeddings FINAL "
        "WHERE org IN {orgs:Array(String)} AND embedding_dim = 0 AND tombstoned_at IS NULL",
        parameters={"orgs": ORGS},
    ).result_rows
    assert sorted(stubs) == sorted((org, "k3") for org in ORGS)
    # six rows an org: a slice of four rows, then one of the other two
    assert [s.org for s in slices] == [org for org in sorted(ORGS) for _ in range(2)]

    queued: list[tuple[str, str]] = []
    entity_slices = _record_slices(monkeypatch, entity_extractor, "entity_extractor")

    async def entity_step() -> bool:
        before = len(entity_slices)
        cfg = entity_extractor.EntityExtractorConfig(namespace_filter="n")
        await entity_extractor._fill_backlog(cfg, frozenset())
        queued.extend((k["org"], k["memory_key"]) for k in entity_extractor._backlog_keys)
        entity_extractor._backlog_keys.clear()  # the passes drain it
        return len(entity_slices) == before

    await _passes(entity_step)
    assert sorted(k for k in queued if k[0] in ORGS) == sorted((org, "k3") for org in ORGS)

    # Each slice statement reads a small part of the granules the first org holds in each
    # table, though the filler sorts after the slice within that org.
    in_org = {}
    for table in ("loom.memory", "loom.memory_embeddings"):
        sql = f"SELECT 1 FROM {table} WHERE org = {{o:String}}"
        ((_, in_org[table]),) = _granules(ch_client, sql, {"o": ORGS[0]})
    assert in_org["loom.memory"] >= 300 and in_org["loom.memory_embeddings"] >= 15
    recorder = _Recorder()
    key_slice = KeySlice(ORGS[0], ("n", "a", "-", "-", "k1"), ("n", "a", "-", "-", "k4"))
    await M.find_orphans_in_slice(batch_size=10, key_slice=key_slice, ch=recorder)
    await M.find_unentitied_keys(
        batch_size=10, key_slice=key_slice, ch=recorder, exclude_orgs=frozenset()
    )
    await key_slices.agent_keys_through(ORGS[0], key_slice.after, key_slice.upto, ch=recorder)
    assert len(recorder.calls) == 3
    # The orphan scan's embedding side on its own as well: in the join, ClickHouse can carry
    # the memory side's key range across the equality conditions, which would hide a loose
    # bound on this side.
    orphan_sql, orphan_params = recorder.calls[0]
    inner = orphan_sql.split("LEFT ANTI JOIN (", 1)[1].split(") AS e", 1)[0]
    assert "FROM loom.memory_embeddings" in inner
    for sql, params in [*recorder.calls, (inner, orphan_params)]:
        read = _granules(ch_client, sql, params)
        assert read, sql
        for table, selected in read:
            assert selected < in_org[table] / 3, (table, selected, sql)
    # A slice's end has no upper bound: it reads in key order and stops at its row.
    await M.slice_end(ORGS[0], key_slice.after, rows=4, ch=recorder)
    sql, params = recorder.calls[-1]
    tag = f"repair-walk-{ORGS[0]}"
    ch_client.query(sql, parameters=params, settings={"log_comment": tag})
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    (read_rows,) = ch_client.query(
        "SELECT read_rows FROM system.query_log WHERE log_comment = {tag:String} "
        "AND type = 'QueryFinish'",
        parameters={"tag": tag},
    ).result_rows[0]
    assert read_rows < 40_000 / 3


def _granules(ch_client: Any, sql: str, params: dict[str, Any]) -> list[tuple[str, int]]:
    """Each table a statement reads and the granules its primary key selects there."""
    plan = ch_client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params).result_rows
    found: list[tuple[str, int]] = []
    table = ""
    lines = [str(r[0]) for r in plan]
    for i, line in enumerate(lines):
        if m := re.search(r"ReadFromMergeTree \(([\w.]+)\)", line):
            table = m.group(1)
        if line.strip(" │├└─") != "PrimaryKey":
            continue
        for later in lines[i + 1 : i + 20]:
            if m := re.search(r"Granules: (\d+)/(\d+)", later):
                found.append((table, int(m.group(1))))
                break
    return found


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((sql, dict(params or {})))
        return None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []
