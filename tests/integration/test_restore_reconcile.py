"""Restore drills: a store restored to an earlier point, then `loom reconcile`.

Each drill writes, takes a copy of one org's rows of the store it restores (the backup),
writes more (a redaction and a user's erasure among it), puts the copy back in place of
the org's rows (the restore), and reconciles. Then search serves what it served before
the restore, and nothing erased or redacted after the copy is back.

The Postgres authority job runs this file with no background workers, so the reconcile is
the only publisher; it runs in this process. After a Postgres restore it runs with
`--allow-live` (the server under test is up), which leaves out and fails the steps that need
every server stopped: the context offload step, the conversation thread projection's rebuild,
the `transfers` step and, once the shared copies are in Postgres, the `shared_heads` step
(`reconciled_live`).
After a ClickHouse restore, which refuses it, it runs as with every worker stopped, then one
embedding pass gives the search documents it sent their vectors, as the embedding worker
does once the deployment starts.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._authority_reports import (
    REPORTS,
    answered,
    differing,
    sets_ledgered,
    timeless,
)
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org, worker_history_orgs

pytestmark = pytest.mark.asyncio

_SEQUENTIAL = {"select_sequential_consistency": 1}
# The ClickHouse tables one org's memory lives in, the copy a drill restores.
_CH_TABLES = ("memory", "memory_versions", "memory_embeddings", "erasure_requests")
# The Postgres tables that hold an org's rows. The journal holds the revisions.
_PG_TABLES = (
    "scope_generations",
    "memory_current",
    "memory_deliveries",
    "memory_journal",
    "memory_journal_floor",
    "memory_redactions",
    "idempotency",
    "erased_memories",
    "audit_outbox",
    "knowledge_heads",
    "knowledge_deliveries",
    "erased_documents",
    "erasure_ledger",
    "memory_refusals",
    "corrections",
)
_SECRET = "the vault code is 4417"


@pytest.fixture
async def stores(control_plane_url: str) -> Any:
    """This process's ClickHouse client and Postgres pool, under the Postgres authority."""
    from server.core import pg
    from server.core.ch import get_client

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        if (await c.get("/v1/health")).json().get("storage_authority") != "postgres":
            pytest.skip("the server under test is not of the Postgres authority")
    assert pg.enabled(), "the pytest process needs LOOM_STORAGE_AUTHORITY=postgres too"
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        await ch.disconnect()
        await pg.close_pool()


class _Org:
    def __init__(self, url: str, mint: Any) -> None:
        self.org, self.ns = unique_org("restore"), f"rs-{uuid.uuid4().hex[:8]}"
        self.url = url
        self.headers = {
            "Authorization": "Bearer "
            + mint(org=self.org, namespaces=["*"], roles=["writer", "admin", "org_admin"])
        }

    async def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        # An erasure's mutations run as long as ClickHouse takes.
        async with httpx.AsyncClient(base_url=self.url, timeout=600) as c:
            return await c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=self.headers)

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(op, body)
        assert r.status_code == 200, (op, r.text)
        return r.json()

    async def set(self, user: str, key: str, value: str) -> dict[str, Any]:
        return await self.call(
            "memory.set",
            {
                "namespace": self.ns,
                "agent": "a",
                "user_id": user,
                "memory_key": key,
                "memory_type": "semantic",
                "value": value,
            },
        )

    async def search(self, query: str) -> list[tuple[str, float]]:
        out = await self.call(
            "memory.search",
            {"namespace": self.ns, "agent": "*", "user_id": "*", "query": query, "top_k": 10},
        )
        return [(h["memory_key"], round(float(h.get("score") or 0), 4)) for h in out["results"]]


async def _settled(org: str) -> None:
    """Every memory row and search document of the org published, and no sender left that
    can land an insert. A delivery a lane claimed again stays, settled, until the retention
    worker sweeps it once the sender it replaced is waited out, which this waits out too;
    its audit row may wait in the outbox. This job runs no background workers."""
    from server.core import pg

    async def none_owed() -> bool:
        n = await pg.fetchval(
            "SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 AND NOT settled", org
        )
        return int(n) == 0

    await eventually(none_owed, description="the org's deliveries published")
    left = await pg.fetchval(
        f"SELECT max({pg.LEASE_LEFT_S}) FROM loom.memory_deliveries d"
        " WHERE d.org = $1 AND d.settled",
        org,
    )
    if left is not None:
        await pg.wait_out([float(left)])


async def _reconcile_clickhouse(point: datetime, ch: Any, org: str) -> int:
    """`loom reconcile --restored clickhouse` without `--allow-live`, then the embedding
    pass that fills the org's stub search documents."""
    from server.cli import restore as cli_restore
    from server.memory.workers.embedding import EmbeddingWorkerConfig, run_pass

    rc = await cli_restore.reconcile("clickhouse", point, apply=True, ch=ch, steps=[])
    if rc == 0:
        await run_pass(EmbeddingWorkerConfig(org_filter=org))
    return rc


def _ch_text(ch_sync: Any, org: str, text: str) -> int:
    """Rows of the org's memory tables in ClickHouse whose value holds `text`."""
    n = 0
    for table, col in (("memory", "value"), ("memory_versions", "value")):
        n += int(
            ch_sync.query(
                f"SELECT count() FROM loom.{table} WHERE org = {{o:String}} "
                f"AND position({col}, {{t:String}}) > 0",
                settings=_SEQUENTIAL,
                parameters={"o": org, "t": text},
            ).result_rows[0][0]
        )
    return n


async def _writes_after_the_backup(o: _Org) -> None:
    """A new memory, an update then a redaction of the first version of k2, and the
    erasure of user u1 (whose memory holds the secret)."""
    await o.set("u2", "k3", "the gamma ray burst was detected at dawn")
    first = await o.set("u2", "k2", f"beta note: {_SECRET}")
    await o.set("u2", "k2", "beta note, the code removed")
    await o.call(
        "memory.redact",
        {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"},
    )
    await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )


async def _copy_authority_rows(org: str, *, tables: tuple[str, ...] = _PG_TABLES) -> str:
    """The backup of a Postgres drill: a copy of the org's rows of every authority
    table, or of `tables`. Returns the tag `_put_back` finds the copy by."""
    from server.core import pg

    tag = uuid.uuid4().hex[:8]
    async with pg.dedicated() as conn:
        for t in tables:
            await conn.execute(
                f"CREATE TABLE public.drill_{tag}_{t} AS SELECT * FROM loom.{t} WHERE org = $1",
                org,
            )
    return tag


async def _put_back(org: str, tag: str, *, tables: tuple[str, ...] = _PG_TABLES) -> None:
    """The point-in-time restore of a Postgres drill: the org's rows of every authority
    table, or of the `tables` the copy `tag` took, as it holds them, in one transaction;
    the copy is then dropped."""
    from server.core import pg

    async with pg.dedicated() as conn, conn.transaction():
        for t in reversed(tables):
            await conn.execute(f"DELETE FROM loom.{t} WHERE org = $1", org)
        for t in tables:
            cols = ", ".join(
                r["column_name"]
                for r in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                    "'loom' AND table_name = $1 AND is_generated = 'NEVER' ORDER BY ordinal_position",
                    t,
                )
            )
            await conn.execute(
                f"INSERT INTO loom.{t} ({cols}) SELECT {cols} FROM public.drill_{tag}_{t}"
            )
    async with pg.dedicated() as conn:
        for t in tables:
            await conn.execute(f"DROP TABLE public.drill_{tag}_{t}")


async def reconciled_live(restored: str, point: datetime, *, apply: bool, ch: Any) -> int:
    """`loom reconcile --allow-live` in this process: its exit code, as 0 when its only
    failures are the steps the flag leaves out under the Postgres authority. Its error
    lines still reach the caller's capture."""
    from server.cli import restore as cli_restore

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = await cli_restore.reconcile(restored, point, apply=apply, live=True, ch=ch, steps=[])
    sys.stderr.write(err.getvalue())
    failures = [line for line in err.getvalue().splitlines() if line.startswith("loom reconcile:")]
    left_out = {
        cli_restore.THREADS_NOT_REBUILT_LIVE,
        cli_restore.SHARED_NOT_FOLLOWED_LIVE,
        cli_restore.TRANSFERS_NOT_ENDED_LIVE,
        cli_restore.OFFLOADS_NOT_RECONCILED_LIVE,
    }
    if failures and set(failures) <= left_out:
        assert rc == 1
        return 0
    return rc


async def test_a_clickhouse_restore_is_reconciled(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "k1", f"alpha: {_SECRET}")
    await o.set("u2", "k2", "beta note")
    await _settled(o.org)
    backup = {
        t: ch_client.query(
            f"SELECT * FROM loom.{t} WHERE org = {{o:String}}",
            settings=_SEQUENTIAL,
            parameters={"o": o.org},
        )
        for t in _CH_TABLES
    }
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before everything below, at a second's grain
    await _writes_after_the_backup(o)
    await o.set("u1", "k4", "the delta observatory opens at nine")  # after the erasure
    await _settled(o.org)
    queries = ["gamma ray burst", "beta note", "vault code", "alpha"]
    control = {q: await o.search(q) for q in queries}
    assert _ch_text(ch_client, o.org, _SECRET) == 0

    # The restore: the org's rows as the backup held them.
    for t, rows in backup.items():
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": o.org})
        if rows.result_rows:
            ch_client.insert(f"loom.{t}", rows.result_rows, column_names=rows.column_names)
    assert _ch_text(ch_client, o.org, _SECRET) > 0  # the erased memory came back

    rc = await _reconcile_clickhouse(point, stores, o.org)
    # After a ClickHouse restore `loom reconcile` refuses a worker row that names no
    # owner or no worker account, and removes a registration whose account Postgres
    # does not hold: the orgs name the test that left a worker row.
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _ch_text(ch_client, o.org, _SECRET) == 0
    # The replayed erasure reads completed in the restored ledger: nothing for the
    # recovery worker to resume.
    states = ch_client.query(
        "SELECT status FROM loom.erasure_requests FINAL WHERE org = {o:String}",
        settings=_SEQUENTIAL,
        parameters={"o": o.org},
    ).result_rows
    assert states and {s for (s,) in states} == {"completed"}, states
    assert {q: await o.search(q) for q in queries} == control
    # What the erased user wrote after the erasure stays: the replay deletes no later
    # write, and the republish brings its row and search document back.
    for table in ("memory", "memory_embeddings"):
        rows = ch_client.query(
            f"SELECT count() FROM loom.{table} FINAL WHERE org = {{o:String}} "
            "AND memory_key = 'k4' AND tombstoned_at IS NULL",
            settings=_SEQUENTIAL,
            parameters={"o": o.org},
        ).result_rows
        assert rows[0][0] == 1, table


def _ch_rows(ch_sync: Any, sql: str, org: str) -> set[tuple[Any, ...]]:
    return set(
        ch_sync.query(sql, settings=_SEQUENTIAL, parameters={"o": org}).result_rows  # type: ignore[arg-type]
    )


async def test_a_clickhouse_restore_gets_the_journals_window_back_in_one_copy_and_bulk_inserts(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse holds none of the org's memory rows, as after a restore to a point
    before them: the reconcile reads the journal's window in one `COPY` and sends each
    table one insert, the search documents three (the copies of a document ClickHouse holds
    at an older version, the stubs, the tombstones under a head that serves none). Every
    revision committed after the point is back in `loom.memory_versions`, each head in
    `loom.memory` with its search document, and each revision's audit row once; a revision
    committed before the point and stamped delivered after it is back by its stamp, and one
    committed before it with no stamp is not sent. The margin and LATE_DELIVERY_S are none
    here, so the window starts at the point."""
    from datetime import timedelta

    from server.cli import restore as cli_restore
    from server.core import pg
    from server.memory.store import pg_memory, restore_backlog

    monkeypatch.setattr(cli_restore, "margin", lambda: timedelta(0))
    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "kept", "the restored copy holds this one")
    await o.set("u1", "late", "delivered after the point")
    await _settled(o.org)
    await asyncio.sleep(1)  # the point is after the two above, at a second's grain
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # and before everything below
    await o.set("u1", "k1", "the first words")
    await o.set("u1", "k1", "the second words")
    await o.set("u2", "k2", "a note the user then deletes")
    await o.call(
        "memory.delete", {"namespace": o.ns, "agent": "a", "user_id": "u2", "memory_key": "k2"}
    )
    await _settled(o.org)
    # As a delivery after LATE_DELIVERY_S stamps it.
    await pg.execute(
        "UPDATE loom.memory_journal SET delivered_at = now() "
        "WHERE org = $1 AND memory_key = 'late'",
        o.org,
    )
    journal = {
        (r["memory_key"], int(r["version"]), r["payload"]["audit"]["row_hash"])
        for r in await pg.fetch(
            "SELECT memory_key, version, payload FROM loom.memory_journal WHERE org = $1 "
            "AND memory_key <> 'kept'",
            o.org,
        )
    }
    assert {k for k, _, _ in journal} == {"late", "k1", "k2"} and len(journal) == 5
    heads = {
        (r["memory_key"], int(r["version"]))
        for r in await pg.fetch(
            "SELECT memory_key, version FROM loom.memory_current WHERE org = $1", o.org
        )
    }

    # The restore: none of the org's memory rows.
    for t in ("memory", "memory_versions", "memory_embeddings"):
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": o.org})
    ch_client.command(
        "ALTER TABLE loom.audit_log DELETE WHERE org = {o:String} "
        "AND event_type = 'memory.revision' SETTINGS mutations_sync = 2",
        parameters={"o": o.org},
    )

    copies: list[str] = []
    stream = restore_backlog._stream

    async def counted(sql: str, args: Any, insert: Any) -> int:
        copies.append(sql)
        return await stream(sql, args, insert)

    inserts: list[str] = []
    execute = type(stores).execute

    async def seen(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.startswith("INSERT INTO loom.") and restore_backlog.TABLE in sql:
            inserts.append(sql.split(" ", 3)[2])
        return await execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(restore_backlog, "_stream", counted)
    monkeypatch.setattr(type(stores), "execute", seen)
    # With the server under test serving: --allow-live is refused before anything is sent.
    refused = await cli_restore.reconcile(
        "clickhouse", point, apply=True, live=True, ch=stores, steps=[]
    )
    assert refused == 2 and copies == inserts == []
    assert await _reconcile_clickhouse(point, stores, o.org) == 0
    monkeypatch.undo()

    assert copies == [restore_backlog._WINDOW]
    documents = ["loom.memory_embeddings"] * 3
    assert sorted(inserts) == sorted(
        [restore_backlog.TABLE, "loom.memory", *documents, "loom.audit_log"]
    )
    versions = _ch_rows(
        ch_client,
        "SELECT memory_key, version FROM loom.memory_versions WHERE org = {o:String}",
        o.org,
    )
    assert versions == {(k, v) for k, v, _ in journal}  # `kept` is not sent
    assert _ch_rows(
        ch_client,
        "SELECT memory_key, version FROM loom.memory FINAL WHERE org = {o:String}",
        o.org,
    ) == heads - {h for h in heads if h[0] == "kept"}
    # The live heads' documents, embedded by the pass after the reconcile (which writes each
    # above its stub's version).
    assert _ch_rows(
        ch_client,
        "SELECT memory_key FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND tombstoned_at IS NULL AND embedding_dim > 0",
        o.org,
    ) == {("late",), ("k1",)}
    audit = ch_client.query(
        "SELECT toString(row_hash), count() FROM loom.audit_log WHERE org = {o:String} "
        "AND event_type = 'memory.revision' GROUP BY row_hash",
        settings=_SEQUENTIAL,
        parameters={"o": o.org},
    ).result_rows
    assert dict(audit) == {h: 1 for _, _, h in journal}


async def test_a_republished_row_holds_every_column_its_delivery_wrote(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision republished from the journal's window is the row its delivery wrote,
    column for column, in `loom.memory` and `loom.memory_versions`: those the stored row
    leaves at their defaults too, of which `run_id`, `evidence_count` and
    `reinforcement_count` differ from their type's zero."""
    from server.embedding import get_embedder
    from server.memory.store import pg_memory, restore_backlog

    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    o = _Org(control_plane_url, mint_test_token)
    point = datetime.now(UTC)
    await o.set("u1", "k1", "a row left at its defaults")
    await _settled(o.org)

    def rows(table: str) -> list[dict[str, Any]]:
        return list(
            ch_client.query(
                f"SELECT * FROM loom.{table} FINAL WHERE org = {{o:String}} ORDER BY version",
                settings=_SEQUENTIAL,
                parameters={"o": o.org},
            ).named_results()
        )

    tables = ("memory", "memory_versions")
    delivered = {t: rows(t) for t in tables}
    [head] = delivered["memory"]
    assert (head["run_id"], head["evidence_count"], head["reinforcement_count"]) == ("-", 1, 1)
    for t in tables:
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": o.org})
    assert not any(rows(t) for t in tables)

    model = get_embedder().model_name
    await restore_backlog.republish(stores, point, every_head=False, model=model)
    assert {t: rows(t) for t in tables} == delivered


async def test_a_point_the_journal_does_not_cover_republishes_every_head(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the journal may lack part of the window (a point older than its horizon), the
    reconcile streams every head after the window: each is back in `loom.memory`, a
    deleted one included, and a stub is written only where ClickHouse holds no live
    search document of the head's content, so a restored embedded one keeps its vector."""
    from datetime import timedelta

    from server.cli import restore as cli_restore
    from server.core import pg
    from server.memory.app import restore_reconcile
    from server.memory.store import pg_memory, restore_backlog

    async def lacking(after: datetime) -> bool:
        return False

    monkeypatch.setattr(cli_restore, "margin", lambda: timedelta(0))
    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    monkeypatch.setattr(restore_reconcile, "covers", lacking)
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "kept", "the restored copy holds this one")
    await o.set("u1", "lost", "the restored copy lost this one")
    await o.set("u2", "gone", "a note the user then deletes")
    await o.call(
        "memory.delete", {"namespace": o.ns, "agent": "a", "user_id": "u2", "memory_key": "gone"}
    )
    await _settled(o.org)
    heads = {
        (r["memory_key"], int(r["version"]))
        for r in await pg.fetch(
            "SELECT memory_key, version FROM loom.memory_current WHERE org = $1", o.org
        )
    }
    documents = (
        "SELECT memory_key, embedding_dim > 0 FROM loom.memory_embeddings FINAL "
        "WHERE org = {o:String} AND tombstoned_at IS NULL"
    )
    assert _ch_rows(ch_client, documents, o.org) == {("kept", True), ("lost", True)}
    # The restore lost one key's rows, and the point is after every write above.
    for t in ("memory", "memory_versions", "memory_embeddings"):
        ch_client.command(
            f"DELETE FROM loom.{t} WHERE org = {{o:String}} AND memory_key = 'lost'",
            parameters={"o": o.org},
        )
    await asyncio.sleep(1)
    point = datetime.now(UTC)

    copies: list[str] = []
    stream = restore_backlog._stream

    async def counted(sql: str, args: Any, insert: Any) -> int:
        copies.append(sql)
        return await stream(sql, args, insert)

    monkeypatch.setattr(restore_backlog, "_stream", counted)
    rc = await cli_restore.reconcile("clickhouse", point, apply=True, ch=stores, steps=[])
    monkeypatch.undo()

    assert rc == 0
    assert copies == [restore_backlog._WINDOW, restore_backlog._HEADS]
    assert (
        _ch_rows(
            ch_client,
            "SELECT memory_key, version FROM loom.memory FINAL WHERE org = {o:String}",
            o.org,
        )
        == heads
    )
    # The lost key's stub waits for the embedding worker; the restored document stays.
    assert _ch_rows(ch_client, documents, o.org) == {("kept", True), ("lost", False)}


async def test_every_head_copies_the_document_of_its_content_and_leaves_a_parked_one_out(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write after the point that keeps the content (a touch, which sets the expiry)
    owes its search document, and ClickHouse restored to before it holds the document at
    the older version: every head republished copies that document at the head's version
    with the head's expiry and keeps its vector, so nothing is embedded again. A revision
    whose delivery is parked owing its memory row, which ClickHouse refused, is not sent:
    it stays parked for `loom deliveries release`."""
    from datetime import timedelta

    from server.cli import restore as cli_restore
    from server.core import pg
    from server.memory.app import restore_reconcile
    from server.memory.store import pg_memory

    async def lacking(after: datetime) -> bool:
        return False

    monkeypatch.setattr(cli_restore, "margin", lambda: timedelta(0))
    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    monkeypatch.setattr(restore_reconcile, "covers", lacking)
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "touched", "a note the user touches after the point")
    await o.set("u1", "parked", "a note ClickHouse refused")
    await _settled(o.org)
    document = (
        "SELECT * FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = 'touched' AND tombstoned_at IS NULL"
    )
    restored = ch_client.query(document, settings=_SEQUENTIAL, parameters={"o": o.org})
    [old] = restored.named_results()
    assert old["embedding_dim"] > 0
    await o.call(
        "memory.touch",
        {
            "namespace": o.ns,
            "agent": "a",
            "user_id": "u1",
            "memory_key": "touched",
            "ttl_seconds": 3600,
        },
    )
    await _settled(o.org)
    head = await pg.fetchrow(
        "SELECT version, row->>'expires_at' AS expires_at FROM loom.memory_current "
        "WHERE org = $1 AND memory_key = 'touched'",
        o.org,
    )
    assert head["version"] > old["version"] and head["expires_at"] is not None
    seq = await pg.fetchval(
        "SELECT seq FROM loom.memory_current WHERE org = $1 AND memory_key = 'parked'", o.org
    )
    # The restore: the touched key's document as it was before the touch, and none of the
    # parked key's rows, whose delivery ClickHouse kept refusing.
    ch_client.command(
        "DELETE FROM loom.memory_embeddings WHERE org = {o:String} AND memory_key = 'touched'",
        parameters={"o": o.org},
    )
    ch_client.insert(
        "loom.memory_embeddings", restored.result_rows, column_names=restored.column_names
    )
    for t in ("memory", "memory_versions", "memory_embeddings"):
        ch_client.command(
            f"DELETE FROM loom.{t} WHERE org = {{o:String}} AND memory_key = 'parked'",
            parameters={"o": o.org},
        )
    await pg.execute(
        "INSERT INTO loom.memory_deliveries AS d (org, namespace, seq, targets, lease_until, "
        "fenced_until, attempts, last_error, committed_at) "
        "SELECT org, namespace, seq, $4, 'infinity', now(), 9, 'ClickHouse refused', "
        "committed_at FROM loom.memory_journal WHERE org = $1 AND namespace = $2 AND seq = $3 "
        "ORDER BY committed_at DESC LIMIT 1 "
        # Over its own delivery, which stays settled when a lane claimed it again: a token
        # past every holder's, as a claim takes, so no earlier holder's completion clears it.
        "ON CONFLICT (org, namespace, seq) DO UPDATE SET targets = EXCLUDED.targets, "
        "lease_token = d.lease_token + 1, lease_until = EXCLUDED.lease_until, "
        "fenced_until = GREATEST(d.fenced_until, EXCLUDED.fenced_until), "
        "attempts = EXCLUDED.attempts, last_error = EXCLUDED.last_error, held = false",
        o.org,
        o.ns,
        seq,
        pg_memory.MEMORY_ROW,
    )
    await asyncio.sleep(1)
    point = datetime.now(UTC)
    try:
        rc = await cli_restore.reconcile("clickhouse", point, apply=True, ch=stores, steps=[])
        assert rc == 0
        [copied] = ch_client.query(
            document, settings=_SEQUENTIAL, parameters={"o": o.org}
        ).named_results()
        assert copied["version"] == head["version"]
        assert copied["expires_at"] is not None and copied["expires_at"] != old["expires_at"]
        assert copied["embedding_dim"] == old["embedding_dim"]
        assert copied["embedding"] == old["embedding"]
        keys = _ch_rows(
            ch_client, "SELECT memory_key FROM loom.memory FINAL WHERE org = {o:String}", o.org
        )
        assert keys == {("touched",)}
        assert await pg.fetchval(
            "SELECT lease_until = 'infinity' FROM loom.memory_deliveries "
            "WHERE org = $1 AND namespace = $2 AND seq = $3",
            o.org,
            o.ns,
            seq,
        )
    finally:
        await pg.execute(
            "DELETE FROM loom.memory_deliveries WHERE org = $1 AND namespace = $2 AND seq = $3",
            o.org,
            o.ns,
            seq,
        )


async def _published(o: _Org, mint: Any, value: str) -> tuple[dict[str, Any], str]:
    """A fact at k3 that a correction revised to `value`: the version the accept published,
    as memory.get serves it, and the correction's id. Ana writes the fact, files a report
    on it and opens and closes the correction; Rita, another person, accepts the plan."""
    scope = {"namespace": o.ns, "agent": "a", "user_id": "-", "memory_key": "k3"}

    def person(subject: str) -> dict[str, str]:
        token = mint(
            org=o.org,
            namespaces=["*"],
            roles=["writer", "admin"],
            subject=subject,
            is_service_account=False,
        )
        return {"Authorization": f"Bearer {token}"}

    async def call(headers: dict[str, str], op: str, body: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=o.url, timeout=60) as c:
            r = await c.post(f"/v1/{op}", json={"org": o.org, **body}, headers=headers)
        assert r.status_code == 200, (op, r.text)
        return dict(r.json())

    ana, rita = person("ana"), person("rita")
    await call(ana, "memory.set", {**scope, "memory_type": "semantic", "value": "gamma note"})
    fact = await call(ana, "memory.get", scope)
    filed = await call(
        ana,
        "knowledge.reports.submit",
        {
            "namespace": o.ns,
            "agent": "a",
            "kind": "incorrect",
            "target_kind": "memory",
            "target_key": "k3",
            "problem": "The note is out of date.",
        },
    )
    report = f"report:{filed['report_id']}"
    opened = await call(
        ana,
        "knowledge.corrections.open",
        {"namespace": o.ns, "agent": "a", "inputs": [f"memory:{fact['memory_id']}", report]},
    )
    cid = opened["correction"]["correction_id"]
    target = {
        "memory_id": fact["memory_id"],
        "version": fact["version_text"],
        "content_sha256": fact["content_sha256"],
    }
    item = {"item": "note", "action": "revise", "target": target, "value": value}
    closed = await call(
        ana,
        "knowledge.corrections.close",
        {
            "namespace": o.ns,
            "correction_id": cid,
            "result": "awaiting_review",
            "reason": "The note changed.",
            "plan": [{**item, "supports": [report]}],
        },
    )
    sha = closed["correction"]["plan_sha256"]
    await call(
        rita,
        "knowledge.corrections.apply",
        {"namespace": o.ns, "correction_id": cid, "approved_sha256": sha},
    )
    return await call(ana, "memory.get", scope), cid


async def test_a_postgres_restore_is_reconciled(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    from server.core import pg
    from server.knowledge.domain import correction_plan as plan_rules
    from server.knowledge.store import pg_corrections

    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "k1", f"alpha: {_SECRET}")
    leaked = await o.set("u2", "k2", f"beta note: {_SECRET}")
    published, cid = await _published(o, mint_test_token, f"gamma note: {_SECRET}")
    await _settled(o.org)
    tag = await _copy_authority_rows(o.org)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    # After the point: k2 rewritten and its leaked version redacted, u1 erased. The
    # restore loses the rewrite, so the redacted version is the restored copy's head.
    await o.set("u2", "k2", "beta note, the code removed")
    await o.set("-", "k3", "gamma note, the code removed")
    for version in (leaked, published):
        await o.call(
            "memory.redact",
            {
                "memory_id": version["memory_id"],
                "version": str(version["version"]),
                "reason": "leak",
            },
        )
    await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )
    later = "the delta observatory opens at nine"
    await o.set("u1", "k4", later)  # after the erasure, so the restore loses its head
    await _settled(o.org)
    # Each Postgres step is recorded in the ledger row in the transaction it committed
    # in, which the restore below undoes with the rest.
    marked = await pg.fetchval("SELECT pg_steps FROM loom.erasure_ledger WHERE org = $1", o.org)
    steps = {"pg_memory.delete", "pg_knowledge.delete", "pg_reports.delete"}
    assert {*steps, "pg_corrections.delete"} <= set(marked)

    await _put_back(o.org, tag)
    heads = await pg.fetchval(
        "SELECT count(*) FROM loom.memory_current WHERE org = $1 AND user_id = 'u1'", o.org
    )
    assert heads == 1  # the erased memory is a live head again
    # The restored correction's plan quotes the published version again.
    restored = await pg_corrections.latest(o.org, o.ns, cid)
    assert restored is not None and _SECRET in restored["plan"]

    rc = await reconciled_live("postgres", point, apply=True, ch=stores)
    assert rc == 0
    assert not await pg.fetchval(
        "SELECT count(*) FROM loom.memory_current WHERE org = $1 AND user_id = 'u1'", o.org
    )
    # The search finds neither the erased memory nor the redacted text, and the head the
    # restore brought back serves no secret.
    for q in ("vault code", "alpha"):
        assert all(key != "k1" for key, _ in await o.search(q))
    got = await o.call(
        "memory.get",
        {"namespace": o.ns, "agent": "a", "user_id": "u2", "memory_key": "k2"},
    )
    assert _SECRET not in str(got)
    # The replay of the published version's redaction scrubbed the plan item of the
    # correction that published it, which the restore brought back.
    scrubbed = await pg_corrections.latest(o.org, o.ns, cid)
    assert scrubbed is not None and _SECRET not in json.dumps(scrubbed, default=str)
    note = plan_rules.item_named(scrubbed["plan"], "note")
    assert note is not None and (note["value"], note["redacted"]) == (None, True)
    # The replay refused nothing the erased user wrote after the erasure: ClickHouse,
    # which was not restored, still holds it, and it can be written again.
    assert (await o.set("u1", "k4", later))["memory_id"]


def _twin_rows(ch_sync: Any, org: str) -> set[tuple[Any, ...]]:
    """The org's refusal rows in ClickHouse's twin, each by its Postgres key."""
    rows = ch_sync.query(
        "SELECT scope_kind, scope_value, user_id, kind, units, toString(digest) "
        "FROM loom.memory_refusals WHERE org = {o:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org},
    ).result_rows
    return {tuple(r) for r in rows}


async def _pg_refusals(org: str) -> set[tuple[Any, ...]]:
    from server.core import pg

    rows = await pg.fetch(
        "SELECT scope_kind, scope_value, user_id, kind, units, digest "
        "FROM loom.memory_refusals WHERE org = $1 AND kind <> 'unmarked'",
        org,
    )
    return {tuple(r.values()) for r in rows}


@pytest.mark.parametrize("delivered", [True, False])
async def test_a_postgres_restore_takes_an_erasures_refusals_back_from_the_twin(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any, delivered: bool
) -> None:
    """After a user erasure ClickHouse's `loom.memory_refusals` holds the refusal rows its
    captures recorded in Postgres. A Postgres restore to a point before the erasure loses
    them with the memory written after the point, and no step run again can record them:
    the erasure removed their sources. The reconcile copies them back before it runs the
    erasure again, so the erased value written again is refused. A memory whose delivery
    was not sent when the erasure ran is in no ClickHouse table, so only
    `pg_memory.delete` records its refusals, and its page writes them to the twin."""

    o = _Org(control_plane_url, mint_test_token)
    await o.set("u2", "k0", "the harbour office opens at nine")
    await _settled(o.org)
    tag = await _copy_authority_rows(o.org)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    erased = f"alpha: {_SECRET}"
    await o.set("u1", "k1", erased)  # after the point: the restore loses it
    await _settled(o.org)
    if not delivered:
        for table in _CH_TABLES[:3]:
            ch_client.command(
                f"ALTER TABLE loom.{table} DELETE WHERE org = {{o:String}} AND user_id = 'u1'",
                parameters={"o": o.org},
                settings={"mutations_sync": 2},
            )
        assert _ch_text(ch_client, o.org, _SECRET) == 0
    done = await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )
    assert done["status"] == "completed", done
    twin = _twin_rows(ch_client, o.org)
    assert ("user_id", "u1") in {(kind, value) for kind, value, *_ in twin}
    assert twin <= await _pg_refusals(o.org)

    await _put_back(o.org, tag)
    assert not await _pg_refusals(o.org)

    rc = await reconciled_live("postgres", point, apply=True, ch=stores)
    assert rc == 0
    assert twin <= await _pg_refusals(o.org)
    again = await o.post(
        "memory.set",
        {
            "namespace": o.ns,
            "agent": "a",
            "user_id": "u1",
            "memory_key": "k1",
            "memory_type": "semantic",
            "value": erased,
        },
    )
    assert again.status_code == 422, again.text
    assert again.json()["detail"]["reason"] == "forgotten"


async def _transfer(kind: str, status: str, index: list[str], **fields: Any) -> str:
    """An instance transfer as its handler and its run leave it: the job, then the index
    rows of the orgs it names. A stored bundle or a finished import is a job that ended an
    hour ago, so no erasure waits out a run of it; any other is due in an hour."""
    from server.core import pg
    from server.identity.domain import transfer_jobs
    from server.identity.store import instance_transfers, pg_transfers

    row = instance_transfers.new_row(kind, status, "user:drill-admin", 24, **fields)
    job = await pg_transfers.add(row, delay_s=3600)
    if status in ("ready", "done"):
        await pg.execute(
            "UPDATE loom.jobs SET state = 'done', lease_until = now() - interval '1 hour', "
            "finished_at = now() - interval '1 hour' WHERE org = $1 AND kind = $2 AND id = $3",
            transfer_jobs.ORG,
            transfer_jobs.KIND,
            uuid.UUID(job["id"]),
        )
    if index:
        await instance_transfers.index_orgs(job["id"], index, job["expires_at"])
    return str(job["id"])


def _indexed(ch_sync: Any, transfer_id: str) -> set[str]:
    """The orgs the org index names for the transfer."""
    rows = ch_sync.query(
        "SELECT DISTINCT org FROM loom.instance_transfer_orgs WHERE transfer_id = {t:String}",
        settings=_SEQUENTIAL,
        parameters={"t": transfer_id},
    ).result_rows
    return {r[0] for r in rows}


async def _copy_transfer_jobs(ids: list[str]) -> str:
    """The backup of the transfer jobs `ids`. A transfer's job is under no org, so the copy
    of an org's rows leaves it out: these are copied by id. Returns the copy's tag."""
    from server.core import pg
    from server.identity.domain import transfer_jobs

    tag = uuid.uuid4().hex[:8]
    async with pg.dedicated() as conn:
        await conn.execute(
            f"CREATE TABLE public.drill_{tag}_jobs AS SELECT * FROM loom.jobs "
            "WHERE org = $1 AND kind = $2 AND id = ANY($3::uuid[])",
            transfer_jobs.ORG,
            transfer_jobs.KIND,
            [uuid.UUID(i) for i in ids],
        )
    return tag


async def _put_transfer_jobs_back(tag: str, ids: list[str]) -> None:
    """The restore of the transfer jobs `ids`: each as the copy `tag` holds it, and none
    where the copy holds none; the copy is then dropped."""
    from server.core import pg
    from server.identity.domain import transfer_jobs

    async with pg.dedicated() as conn, conn.transaction():
        await conn.execute(
            "DELETE FROM loom.jobs WHERE org = $1 AND kind = $2 AND id = ANY($3::uuid[])",
            transfer_jobs.ORG,
            transfer_jobs.KIND,
            [uuid.UUID(i) for i in ids],
        )
        await conn.execute(f"INSERT INTO loom.jobs SELECT * FROM public.drill_{tag}_jobs")
    async with pg.dedicated() as conn:
        await conn.execute(f"DROP TABLE public.drill_{tag}_jobs")


async def test_a_postgres_reconcile_ends_each_transfer_the_org_index_does_not_name_for_an_org(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """Under the Postgres authority an instance transfer is a job, which an erasure finds
    through ClickHouse's org index: it ends each transfer the index names for its org and
    deletes that org's index rows. After a Postgres restore the reconcile ends each job that
    names an org the index holds no row of it for: a finished import whose map names the
    erased user's org, and an export of two orgs, whose other org keeps its index row. A
    stored bundle that names an org and has no index row is ended with the part it holds. A
    transfer the index names for each of its orgs and an upload that names no org yet are
    left as they are. `--allow-live` leaves the step out, so the drill runs it as a run
    with every server and worker stopped does: no transfer is queued while it runs."""
    from server.cli import restore as cli_restore
    from server.core import jobs
    from server.core.ch import get_client
    from server.identity.domain import transfer_jobs
    from server.identity.store import instance_transfers, pg_transfers

    o = _Org(control_plane_url, mint_test_token)
    source, other = unique_org("restore-source"), unique_org("restore-other")
    await o.set("u1", "k1", "the harbour office opens at nine")
    await _settled(o.org)
    mapped = json.dumps({"orgs": {source: o.org}, "subjects": {f"{source}/u1@example.com": "keep"}})
    plan = json.dumps({"plan": ["subject u1@example.com: keep"], "digest": "d1" * 8})
    imported = await _transfer(
        "import",
        "done",
        sorted({source, o.org}),
        orgs=[source],
        bundle_id=str(uuid.uuid4()),
        map_yaml=mapped,
        result=plan,
    )
    both = sorted({o.org, other})
    exported = await _transfer("export", "ready", both, orgs=both, result='{"orgs": 2}')
    elsewhere = await _transfer("export", "ready", [other], orgs=[other])
    receiving = await _transfer("upload", "receiving", [])
    # A stored bundle of an org the index holds no row of it for, with one part: no erasure
    # finds it, so the reconcile's own ending deletes the part.
    unnamed = await _transfer("export", "ready", [], orgs=[other], parts=1)
    stored = await pg_transfers.get(unnamed)
    assert stored is not None
    made = [imported, exported, elsewhere, receiving, unnamed]
    try:
        await instance_transfers.put_part(unnamed, 0, b"one stored part", stored["expires_at"])
        tag = await _copy_authority_rows(o.org)
        jobs_tag = await _copy_transfer_jobs(made)
        point = datetime.now(UTC)
        await asyncio.sleep(1)
        done = await o.call(
            "erasure.request",
            {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
        )
        assert done["status"] == "completed", done
        # The erasure ended the two transfers that name its org, and left the other org's
        # index row of the export.
        assert await pg_transfers.get(imported) is None
        assert await pg_transfers.get(exported) is None
        assert _indexed(ch_client, imported) == {source}
        assert _indexed(ch_client, exported) == {other}

        await _put_back(o.org, tag)
        await _put_transfer_jobs_back(jobs_tag, made)
        back = await pg_transfers.get(imported)
        assert back is not None and (back["map_yaml"], back["result"]) == (mapped, plan)
        assert await pg_transfers.get(exported) is not None

        rc = await reconciled_live("postgres", point, apply=True, ch=stores)
        assert rc == 0
        # A dry run counts the three and ends none.
        steps: list[Any] = []
        assert (
            await cli_restore._transfers(stores, "postgres", apply=False, live=True, steps=steps)
            == 0
        )
        assert steps[0].rows >= 3
        assert await pg_transfers.get(imported) is not None
        assert await pg_transfers.get(exported) is not None
        assert await pg_transfers.get(unnamed) is not None
        assert await instance_transfers.held_parts(unnamed) == [0]
        assert (
            await cli_restore._transfers(stores, "postgres", apply=True, live=False, steps=steps)
            == 0
        )
        assert [step.step for step in steps] == ["transfers", "transfers"] and steps[1].rows >= 3
        assert await pg_transfers.get(imported) is None
        assert await pg_transfers.get(exported) is None
        # The stored part is deleted, then the job.
        assert await instance_transfers.held_parts(unnamed) == []
        assert await pg_transfers.get(unnamed) is None
        # No index row is deleted: the other org's erasure finds nothing to end twice.
        assert _indexed(ch_client, imported) == {source}
        assert _indexed(ch_client, exported) == {other}
        kept = await pg_transfers.get(elsewhere)
        assert kept is not None and kept["status"] == "ready" and kept["orgs"] == [other]
        upload = await pg_transfers.get(receiving)
        assert upload is not None and upload["status"] == "receiving"
        assert _indexed(ch_client, elsewhere) == {other}
    finally:
        await jobs.delete_ids(transfer_jobs.ORG, transfer_jobs.KIND, [uuid.UUID(i) for i in made])
        await instance_transfers.drop_parts(unnamed)
        await get_client().execute(
            "DELETE FROM loom.instance_transfer_orgs WHERE transfer_id IN {ids:Array(String)}",
            params={"ids": made},
        )


@dataclass(frozen=True)
class _Loss:
    """A drill org whose authority is about to lose two revisions ClickHouse holds: a
    rewrite of `kept` (at version `lost`, over `first`) and the proposal `gone` (at
    version `born`), each with `nonce` in its value."""

    o: _Org
    tag: str
    point: datetime
    nonce: str
    kept: str
    gone: str
    first: int
    lost: int
    born: int

    def named_in(self, answer: Any, at: str = "") -> list[str]:
        """Where `answer` names a lost revision: the path of each field that holds the
        nonce, the lost key or a lost version number, as a name or as a value."""
        marks = (self.nonce, self.gone, str(self.lost), str(self.born))
        if isinstance(answer, dict):
            found = [f"{at}.{k}" for k in answer if any(m in str(k) for m in marks)]
            return found + [p for k, v in answer.items() for p in self.named_in(v, f"{at}.{k}")]
        if isinstance(answer, list):
            return [p for i, v in enumerate(answer) for p in self.named_in(v, f"{at}[{i}]")]
        return [at] if any(m in str(answer) for m in marks) else []

    async def lose(self) -> None:
        """The failover that lost the commits after the copy: the org's authority rows
        as the copy held them. ClickHouse keeps both lost revisions."""
        from server.core import pg

        await _put_back(self.o.org, self.tag)
        heads = await pg.fetch(
            "SELECT memory_key, version FROM loom.memory_current WHERE org = $1", self.o.org
        )
        assert [(h["memory_key"], int(h["version"])) for h in heads] == [(self.kept, self.first)]


async def _revisions_to_lose(url: str, mint: Any, ch_sync: Any) -> _Loss:
    """Write `kept`, copy the org's authority rows, then write what the put-back loses:
    `kept` again as a JSON object (the audit's double-encoded finding cites it) and the
    proposal `gone`. Returns once ClickHouse holds both and the event ledger holds the
    three writes, so no later report counts one it had not counted before."""
    o = _Org(url, mint)
    nonce = f"nonce{uuid.uuid4().hex[:12]}"
    kept, gone = f"drill/kept-{uuid.uuid4().hex[:8]}", f"drill/gone-{uuid.uuid4().hex[:8]}"
    first = await o.set("-", kept, "the harbour office opens at nine")
    await _settled(o.org)
    tag = await _copy_authority_rows(o.org)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before everything below, at a second's grain
    blob = json.dumps({"office": "harbour", "opens": f"at ten {nonce}"})
    lost = await o.set("-", kept, blob)
    born = await o.call(
        "memory.set",
        {
            "namespace": o.ns,
            "agent": "a",
            "memory_key": gone,
            "memory_type": "semantic",
            "value": f"the harbour office closes at four {nonce}",
            "proposed": True,
        },
    )
    await _settled(o.org)
    await sets_ledgered(ch_sync, o.org, 3)
    return _Loss(
        o=o,
        tag=tag,
        point=point,
        nonce=nonce,
        kept=kept,
        gone=gone,
        first=int(first["version"]),
        lost=int(lost["version"]),
        born=int(born["version"]),
    )


async def _reports(loss: _Loss) -> dict[str, dict[str, Any]]:
    """Each report's answer without its clock fields, none naming a lost revision, in a
    sample of the audit or anywhere else."""
    out = {op: await answered(loss.o.post, op, loss.o.ns) for op in REPORTS}
    named = {op: loss.named_in(answer) for op, answer in out.items()}
    assert not any(named.values()), {op: paths for op, paths in named.items() if paths}
    out = {op: timeless(op, answer) for op, answer in out.items()}
    finding = _double_encoded(out["namespace.audit"])
    assert finding["evidence"] == [], finding["evidence"]
    # The version history is ClickHouse's, so the count keeps the three versions it
    # holds; the sample of the key the authority no longer holds is left out, and the
    # finding says its samples do not list every match.
    churn = _finding(out["namespace.audit"], "version_churn")
    assert churn["count"] == 3, churn
    assert [s["memory_key"] for s in churn["samples"]] == [loss.kept], churn["samples"]
    assert churn["samples_complete"] is False, churn
    return out


def _finding(audit: dict[str, Any], code: str) -> dict[str, Any]:
    return next(f for f in audit["findings"] if f["code"] == code)


def _double_encoded(audit: dict[str, Any]) -> dict[str, Any]:
    return _finding(audit, "double_encoded_values")


async def test_no_report_names_a_revision_the_authority_lost_before_or_after_the_reconcile(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """After a failover lost commits ClickHouse holds, no report holds their text or
    their version numbers in any field, lists the proposal, cites the rewrite or names
    the lost key, before the reconcile or after it, and the reconcile changes no
    report."""

    loss = await _revisions_to_lose(control_plane_url, mint_test_token, ch_client)
    o = loss.o
    # The control, while the authority holds both: the audit cites the rewrite and
    # samples both keys' version history, and the worklist lists the proposal. Without
    # it an empty answer below would prove nothing.
    audit = await answered(o.post, "namespace.audit", o.ns)
    assert [e["version"] for e in _double_encoded(audit)["evidence"]] == [loss.lost]
    churn = _finding(audit, "version_churn")
    assert {s["memory_key"] for s in churn["samples"]} == {loss.kept, loss.gone}, churn
    assert (churn["count"], churn["samples_complete"]) == (3, True), churn
    worklist = await answered(o.post, "namespace.worklist", o.ns)
    assert [(i["kind"], i["memory_key"]) for i in worklist["items"]] == [("proposal", loss.gone)]

    await loss.lose()
    before = await _reports(loss)
    rc = await reconciled_live("postgres", loss.point, apply=True, ch=stores)
    assert rc == 0
    after = await _reports(loss)
    for op in REPORTS:
        assert after[op] == before[op], (op, differing(after[op], before[op]))


async def _citable_reads(loss: _Loss) -> dict[str, Any]:
    """The answers of the reads an assistant's answer can cite a memory from, over both
    keys: every agent's rows, proposals included."""
    o = loss.o
    row = {"namespace": o.ns, "agent": "a", "user_id": "-"}
    search = {
        "namespace": o.ns,
        "agent": "*",
        "query": f"when does the harbour office open {loss.nonce}",
        "top_k": 10,
        "include_proposed": True,
    }
    return {
        "memory.get kept": await o.call("memory.get", {**row, "memory_key": loss.kept}),
        "memory.get gone": await o.call("memory.get", {**row, "memory_key": loss.gone}),
        "memory.search": await o.call("memory.search", search),
        "memory.search_trace": await o.call("memory.search_trace", search),
        "memory.list": await o.call("memory.list", {**row, "include_proposed": True}),
        "memory.inspect": await o.call(
            "memory.inspect", {"namespace": o.ns, "subject": "agent", "id": "a"}
        ),
        "memory.history kept": await o.call("memory.history", {**row, "memory_key": loss.kept}),
        "memory.history gone": await o.call("memory.history", {**row, "memory_key": loss.gone}),
    }


async def test_a_point_read_a_search_a_listing_a_history_and_an_inspection_return_no_revision_the_authority_lost(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """After a failover lost commits ClickHouse holds, before the reconcile and after
    it: `memory.get` serves the head the authority holds and finds nothing under the
    lost key, `memory.list` and `memory.inspect` return no row of a lost revision,
    `memory.history` lists the one version the authority holds of the kept key, as its
    newest, and none of the lost key, and `memory.search` and `memory.search_trace`
    return no hit of the key the authority no longer holds and none showing the lost
    rewrite of the key it still holds: ClickHouse's document of that rewrite does not
    hold the head's text, so the hit is dropped and counted."""

    loss = await _revisions_to_lose(control_plane_url, mint_test_token, ch_client)
    # The control, while the authority holds both: each read returns a lost revision.
    control = await _citable_reads(loss)
    assert control["memory.get kept"]["version"] == loss.lost
    assert control["memory.get gone"]["version"] == loss.born
    for op in ("memory.search", "memory.search_trace"):
        assert {h["memory_key"] for h in control[op]["results"]} == {loss.kept, loss.gone}, op
    history = [int(r["version"]) for r in control["memory.history kept"]["rows"]]
    assert history == [loss.lost, loss.first], history
    # The first version's period ended at the rewrite.
    assert control["memory.history kept"]["rows"][1]["held_for"]["end"] is not None
    unnamed = [read for read, answer in control.items() if not loss.named_in(answer)]
    assert not unnamed, f"reads that returned neither revision before the loss: {unnamed}"

    await loss.lose()

    async def served() -> None:
        reads = await _citable_reads(loss)
        got = reads["memory.get kept"]
        assert (got["found"], got["version"]) == (True, loss.first), got
        assert reads["memory.get gone"]["found"] is False, reads["memory.get gone"]
        # The namespace's change marker is ClickHouse's newest version, a row's or not.
        listed = {k: v for k, v in reads["memory.list"].items() if k != "namespace_version"}
        whole = (
            "memory.get kept",
            "memory.get gone",
            "memory.inspect",
            "memory.history kept",
            "memory.history gone",
        )
        named = {read: loss.named_in(reads[read]) for read in whole}
        named["memory.list"] = loss.named_in(listed)
        assert not any(named.values()), {r: n for r, n in named.items() if n}
        for op in ("memory.search", "memory.search_trace"):
            found = reads[op]
            assert not loss.named_in(found["results"]), (op, found["results"])
            # ClickHouse holds one document of the kept key, the lost rewrite's.
            assert loss.kept not in [h["memory_key"] for h in found["results"]], (op, found)
            assert found["stale_dropped"] >= 2, (op, found)  # the lost key's hit and the kept key's
        # The history is read around the lost rewrite: the version the authority holds
        # is the newest, and nothing ended its period.
        (row,) = reads["memory.history kept"]["rows"]
        assert (int(row["version"]), row["held_for"]["end"]) == (loss.first, None), row
        assert reads["memory.history kept"]["next_cursor"] is None
        assert reads["memory.history gone"]["rows"] == [], reads["memory.history gone"]

    await served()
    rc = await reconciled_live("postgres", loss.point, apply=True, ch=stores)
    assert rc == 0
    await served()


async def _page(o: _Org, search: dict[str, Any], handle: str) -> dict[str, Any]:
    """The page of `search` that `handle` names, read once the insert that parked it
    has landed."""

    async def read() -> dict[str, Any] | None:
        page = await o.call("memory.search", {**search, "page": handle})
        return None if page.get("abstain_code") == "page_expired" else page

    return await eventually(read, description=f"the page {handle} to be readable")


async def test_a_later_page_of_a_search_serves_no_document_of_a_rewrite_the_authority_lost(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A later page of `memory.search` drops ClickHouse's document of a rewrite the
    authority lost and counts it, as the first page does: a page parked while the
    authority held the rewrite and read after the failover, and, before the reconcile
    and after it, a page parked after the failover from the ranked rows the first page
    did not check."""

    loss = await _revisions_to_lose(control_plane_url, mint_test_token, ch_client)
    o = loss.o
    scope = {"namespace": o.ns, "agent": "*", "top_k": 1, "include_proposed": True}
    # The lost proposal's own text ranks it first, so the rewrite is the page's tail.
    early = {**scope, "query": f"the harbour office closes at four {loss.nonce}"}
    first = await o.call("memory.search", {**early, "paging": True})
    assert [h["memory_key"] for h in first["results"]] == [loss.gone], first
    # The control, while the authority holds the rewrite: the later page serves it.
    held = await _page(o, early, first["next_page"])
    assert [h["memory_key"] for h in held["results"]] == [loss.kept], held
    assert loss.named_in(held["results"]), held

    await loss.lose()
    after = await _page(o, early, first["next_page"])
    assert (after["results"], after["stale_dropped"]) == ([], 1), after

    # Two memories written after the failover hold the query's text, so they are the two
    # rows a first page of one hit checks. The deep pool of five rows holds both lost
    # documents behind them, unchecked.
    late = {**scope, "query": "the tide table of the harbour office", "retrieval_budget": "deep"}
    notes = {f"drill/note-{i}": f"{late['query']}, sheet {i}" for i in (1, 2)}
    for key, value in notes.items():
        await o.set("-", key, value)
    await _settled(o.org)

    async def walked() -> None:
        page = await o.call("memory.search", {**late, "paging": True})
        assert (len(page["results"]), page["stale_dropped"]) == (1, 0), page
        served = [h["memory_key"] for h in page["results"]]
        dropped = 0
        while page["next_page"]:
            page = await _page(o, late, page["next_page"])
            assert not loss.named_in(page["results"]), page
            served += [h["memory_key"] for h in page["results"]]
            dropped += page["stale_dropped"]
        # The lost key has no head, so no page holds its hit; the rewrite's is dropped.
        assert (sorted(served), dropped) == (sorted(notes), 1), (served, dropped)

    await walked()
    rc = await reconciled_live("postgres", loss.point, apply=True, ch=stores)
    assert rc == 0
    await walked()


async def test_the_ledger_copy_fills_in_what_postgres_missed_and_keeps_what_it_ended(
    stores: Any,
) -> None:
    """`pg_ledger.backfill` against this Postgres, from a ClickHouse ledger it is handed:
    a row only ClickHouse records is copied in, a completion this ledger missed is copied
    over its open row, a row it already ended is left alone, and the walk pages on to the
    end of ClickHouse's rows and starts over; `sweep` removes a row past the ledger's days."""
    from datetime import timedelta

    from server.core import pg
    from server.erasure.store import pg_ledger
    from server.settings import settings

    org = unique_org("ledger")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    old = now - timedelta(hours=1)  # past the open-row check's wait
    ids = {k: str(uuid.uuid4()) for k in ("only_ch", "missed", "ended", "swept")}

    def ch_row(
        key: str, *, at: datetime, completed: datetime | None, abandoned: datetime | None
    ) -> dict[str, Any]:
        return {
            "org": org, "id": ids[key], "scope_type": "user_id", "scope_value": key, "purge": True,
            "requester": "drill", "urgency": "normal", "requested_at": at,
            "completed_at": completed, "abandoned_at": abandoned, "mirror_marked": False,
        }  # fmt: skip

    ch_rows = [
        ch_row("only_ch", at=old, completed=old + timedelta(minutes=1), abandoned=None),
        ch_row("missed", at=old + timedelta(seconds=1), completed=old + timedelta(minutes=2), abandoned=None),
        ch_row("ended", at=old + timedelta(seconds=2), completed=None, abandoned=old + timedelta(minutes=3)),
    ]  # fmt: skip
    for key, completed in (("missed", None), ("ended", old + timedelta(minutes=4))):
        row = next(r for r in ch_rows if r["id"] == ids[key])
        await pg_ledger.record(row)
        if completed:
            await pg_ledger.complete(org, ids[key], completed)

    class _Ledger:
        """ClickHouse's ledger as `backfill` reads it: this org's rows, by its cursor."""

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "id IN" in sql:
                wanted = {str(i) for i in params["ids"]}
                return [
                    r
                    for r in ch_rows
                    if r["id"] in wanted and (r["completed_at"] or r["abandoned_at"])
                ]
            # The walk has passed the missed row: only the open-row check finds it.
            after = (params["at"], params["id"])
            walked = [r for r in ch_rows if r["id"] != ids["missed"]]
            page = [r for r in walked if (r["requested_at"], r["id"]) > after]
            return page[: params["limit"]]  # fmt: skip

    pg_ledger._cursor = None
    await pg_ledger.backfill(2, ch=_Ledger())  # type: ignore[arg-type]
    assert pg_ledger._cursor is not None  # a full page: the walk goes on from its last row
    await pg_ledger.backfill(2, ch=_Ledger())  # type: ignore[arg-type]
    assert pg_ledger._cursor is None  # a short page: the next walk starts over

    got = {
        str(r["id"]): r
        for r in await pg.fetch(
            "SELECT id, completed_at, abandoned_at FROM loom.erasure_ledger WHERE org = $1", org
        )
    }
    assert got[ids["only_ch"]]["completed_at"] is not None  # copied in
    # Open here past `_OPEN_CHECK_AFTER`: its completion copied over by the check.
    assert got[ids["missed"]]["completed_at"] is not None
    # Already ended here: ClickHouse's abandonment does not replace the completion.
    assert got[ids["ended"]]["completed_at"] is not None
    assert got[ids["ended"]]["abandoned_at"] is None

    gone = now - timedelta(days=settings.erasure_ledger_days + 1)
    await pg_ledger.record(ch_row("swept", at=gone, completed=None, abandoned=None))
    while await pg_ledger.sweep(1000):
        pass
    assert not await pg.fetchval(
        "SELECT count(*) FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
        org,
        uuid.UUID(ids["swept"]),
    )
    await pg.execute("DELETE FROM loom.erasure_ledger WHERE org = $1", org)


async def test_held_knowledge_deliveries_count_their_attempts_from_none(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    """A knowledge delivery parked out of attempts before the restore would be parked
    again at its claim: held, its attempts count from none."""
    from datetime import timedelta

    from server.core import pg, pg_lease
    from server.knowledge.store import pg_documents

    o = _Org(control_plane_url, mint_test_token)
    await o.call(
        "knowledge.add",
        {"namespace": o.ns, "source_uri": "kb://parked", "content": "a parked document"},
    )
    head = await pg.fetchrow(
        "SELECT version, committed_at FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = 'kb://parked'",
        o.org,
        o.ns,
    )

    async def park() -> None:
        # The head's delivery, parked out of attempts (written again if it was published).
        await pg.execute(
            "INSERT INTO loom.knowledge_deliveries AS d (org, namespace, source_uri, version, "
            "user_id, row, targets, lease_until, fenced_until, attempts, last_error) "
            "SELECT org, namespace, source_uri, version, user_id, row, 1, 'infinity', now(), 99, "
            "'ClickHouse refused' FROM loom.knowledge_heads "
            "WHERE org = $1 AND namespace = $2 AND source_uri = 'kb://parked' "
            "ON CONFLICT (org, namespace, source_uri, version) DO UPDATE SET attempts = 99, "
            "lease_until = 'infinity', fenced_until = now(), last_error = 'ClickHouse refused'",
            o.org,
            o.ns,
        )

    async def read() -> Any:
        return await pg.fetchrow(
            "SELECT attempts, last_error, lease_until = 'infinity' AS parked "
            "FROM loom.knowledge_deliveries WHERE org = $1 AND namespace = $2 "
            "AND source_uri = 'kb://parked' AND version = $3",
            o.org,
            o.ns,
            head["version"],
        )

    try:
        for hold in (
            lambda: pg_documents.hold_for_republish(head["committed_at"] - timedelta(seconds=1)),
            lambda: pg_documents.hold_heads([(o.org, o.ns, "kb://parked")]),
        ):
            await park()
            await hold()
            got = await read()
            assert got["attempts"] == 0
            assert got["last_error"] == pg_lease.HELD_BY_RECONCILE and got["parked"]
            # A text document: re-chunked, not ingested again.
            assert [
                (h["source_uri"], h["uploaded"], h["original_filename"])
                for h in await pg_documents.held_sources()
                if (h["org"], h["namespace"]) == (o.org, o.ns)
            ] == [("kb://parked", False, "")]
    finally:
        await pg_documents.release_held()


async def test_forget_deletes_only_an_open_ledger_row(stores: Any) -> None:
    """A request whose first checkpoint failed leaves no open row; one that ended is kept."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    org = unique_org("forget")
    now = datetime.now(UTC).replace(tzinfo=None)
    ids = [str(uuid.uuid4()) for _ in range(2)]
    for i in ids:
        await pg_ledger.record(
            {"org": org, "id": i, "scope_type": "user_id", "scope_value": "u", "requested_at": now}
        )
    await pg_ledger.complete(org, ids[1], now)
    for i in ids:
        await pg_ledger.forget(org, i)
    left = {
        str(r["id"])
        for r in await pg.fetch("SELECT id FROM loom.erasure_ledger WHERE org = $1", org)
    }
    assert left == {ids[1]}
    await pg.execute("DELETE FROM loom.erasure_ledger WHERE org = $1", org)


async def test_a_postgres_restore_takes_an_erased_user_off_their_invitations_again(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    """Under the Postgres authority a user erasure takes the user off the invitations they
    made in a Postgres step that marks itself in the ledger row. A Postgres restore to a
    point before the erasure brings the invitations back as they were, with no mark, and
    the reconcile runs the step again: the open one is closed and names no maker, the
    accepted one keeps its state and names no maker, another maker's is as it was, and a
    second run changes nothing."""
    import time
    from datetime import timedelta

    from server.core import pg
    from server.identity.domain.invites import Invite
    from server.identity.store import invites

    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "k1", "the harbour office opens at nine")
    await _settled(o.org)

    def invitation(invite_id: str, maker: str) -> Invite:
        return Invite(
            org=o.org,
            namespace=o.ns,
            invite_id=invite_id,
            email="m@example.com",
            role="writer",
            created_by=maker,
            created_at=datetime.now(UTC).replace(microsecond=123000) - timedelta(days=1),
            expires_at=int(time.time()) + 86400,
        )

    opened = invitation("a" * 64, "user:u1")
    accepted = invitation("b" * 64, "user:u1").accepted("user:lee")
    other = invitation("c" * 64, "user:bea")
    for invite in (opened, accepted, other):
        await invites.put(invite)

    async def stored() -> list[Invite | None]:
        return [await invites.get(o.org, o.ns, i.invite_id) for i in (opened, accepted, other)]

    tables = (*_PG_TABLES, "namespace_invites")
    tag = await _copy_authority_rows(o.org, tables=tables)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    done = await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )
    assert done["status"] == "completed", done
    marked = await pg.fetchval("SELECT pg_steps FROM loom.erasure_ledger WHERE org = $1", o.org)
    assert "pg_invites.forget_maker" in set(marked)
    erased = [opened.forgotten(), accepted.forgotten(), other]
    assert await stored() == erased

    await _put_back(o.org, tag, tables=tables)
    assert await stored() == [opened, accepted, other]  # the user's name is back on two

    for _ in range(2):
        rc = await reconciled_live("postgres", point, apply=True, ch=stores)
        assert rc == 0
        assert await stored() == erased


# -- The admin who added an attribution opt-out entry ------------------------------------


async def _opt_out(o: _Org, mint: Any, admin: str, person: str) -> None:
    """`person` added to the namespace's attribution opt-out list by the person `admin`:
    the dry run, then the confirm with its hash."""
    token = mint(
        org=o.org, namespaces=[o.ns], roles=["admin"], subject=admin, is_service_account=False
    )
    headers = {"Authorization": f"Bearer {token}"}
    change = {
        "org": o.org,
        "namespace": o.ns,
        "owner_email": "owner@example.com",
        "attribution_opt_out_add": [person],
    }
    async with httpx.AsyncClient(base_url=o.url, timeout=90, headers=headers) as c:
        dry = await c.post("/v1/namespace.register", json={**change, "dry_run": True})
        assert dry.status_code == 200, dry.text
        sha = dry.json()["attribution_preview"]["preview_sha256"]
        done = await c.post("/v1/namespace.register", json={**change, "preview_sha256": sha})
        assert done.status_code == 200, done.text


def _adders(stored: object) -> list[tuple[str, str]]:
    """Each entry of a stored attribution opt-out list: its person's hash and its adder."""
    from server.knowledge.domain.attribution_optout import decode

    return [(e.sha256, e.added_by) for e in decode(stored)]


@contextlib.asynccontextmanager
async def _no_registry_sender(monkeypatch: pytest.MonkeyPatch, org: str) -> AsyncIterator[None]:
    """Inside the block no sender lands `org`'s registry mirror rows. A reconcile runs with
    every process stopped, and the server under test runs a sender: each registry delivery
    this process owes for the org is parked in the transaction that owes it, which a
    mirror read counts as owed and no sender claims. A parked delivery stays, so the org's
    are deleted when the block ends."""
    from server.core import pg, pg_mirrors, pg_registry

    owe = pg_mirrors.owe

    async def parked(conn: Any, owing: str, table: str, key: Any) -> int:
        seq = await owe(conn, owing, table, key)
        if owing == org and table == pg_registry.TABLE:
            await conn.execute(
                "UPDATE loom.mirror_deliveries SET lease_until = 'infinity', fenced_until = now()"
                " WHERE org = $1 AND seq = $2",
                owing,
                seq,
            )
        return seq

    monkeypatch.setattr(pg_mirrors, "owe", parked)
    try:
        yield
    finally:
        await pg.execute("DELETE FROM loom.mirror_deliveries WHERE org = $1", org)


async def test_a_postgres_restore_takes_an_erased_user_off_the_opt_out_entries_they_added_again(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a namespace's attribution opt-out list is a column of
    its registry head. A user erasure blanks the user as the admin who added an entry and
    keeps the entry. A Postgres restore to a point before the erasure puts the head back
    as it was, and the reconcile runs the step again: the head and its mirror row name no
    adder on the user's entry, every entry stays, another admin's keeps its adder, no
    registry delivery of the org is owed, and a second run changes nothing. An entry the
    same user adds in a second after the erasure completed is a new write: it keeps its
    adder through both runs. The reconcile runs beside no sender of the org's registry
    mirror, as with every process stopped (`_no_registry_sender`)."""
    from datetime import timedelta

    from server.core import pg

    o = _Org(control_plane_url, mint_test_token)
    user, other = f"ada-{uuid.uuid4().hex[:8]}", f"bea-{uuid.uuid4().hex[:8]}"
    await o.set(user, "k1", "the harbour office opens at nine")
    await _opt_out(o, mint_test_token, user, "Cy Moss <cy.moss@example.com>")
    await _opt_out(o, mint_test_token, other, "Di Vale <di.vale@example.com>")

    async def head() -> list[tuple[str, str]]:
        return _adders(
            await pg.fetchval(
                "SELECT attribution_opt_out FROM loom.namespaces WHERE org = $1 AND namespace = $2",
                o.org,
                o.ns,
            )
        )

    def mirror() -> list[tuple[str, str]]:
        [(stored,)] = ch_client.query(
            "SELECT attribution_opt_out FROM loom.namespaces FINAL"
            " WHERE org = {o:String} AND namespace = {n:String}",
            settings=_SEQUENTIAL,
            parameters={"o": o.org, "n": o.ns},
        ).result_rows
        return _adders(stored)

    await _settled(o.org)
    await _registry_landed(o.org)
    added = await head()
    assert [adder for _, adder in added] == [f"human:{user}", f"human:{other}"]
    assert mirror() == added
    tables = (*_PG_TABLES, "namespaces")
    tag = await _copy_authority_rows(o.org, tables=tables)
    point = datetime.now(UTC)
    done = await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": user, "purge": True, "requester": "drill"},
    )
    assert done["status"] == "completed", done
    erased = [(added[0][0], ""), added[1]]
    assert await head() == erased
    await _settled(o.org)
    await _registry_landed(o.org)
    assert mirror() == erased

    await _put_back(o.org, tag, tables=tables)
    assert await head() == added  # the user is the adder of the first entry again

    # The ledger keeps the completion's whole second: an entry of a later second is a
    # write made after the erasure.
    completed = datetime.fromisoformat(done["completed_at"]).replace(tzinfo=UTC)

    async def a_later_second() -> bool:
        return datetime.now(UTC) >= completed.replace(microsecond=0) + timedelta(seconds=1)

    await eventually(a_later_second, description="the second after the erasure completed")
    await _opt_out(o, mint_test_token, user, "Eli Park <eli.park@example.com>")
    await _registry_landed(o.org)
    [*_, later] = await head()
    assert await head() == [*added, later] and later[1] == f"human:{user}"

    async with _no_registry_sender(monkeypatch, o.org):
        for _ in range(2):
            rc = await reconciled_live("postgres", point, apply=True, ch=stores)
            assert rc == 0
            assert await head() == [*erased, later]
            assert mirror() == [*erased, later]
            owed = await pg.fetchval(
                "SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1", o.org
            )
            assert owed == 0


# What a user erasure's access steps rewrite, beside the tables a memory drill restores; a
# group before its members (the put-back deletes in reverse order and inserts in order).
_ACCESS_TABLES = (
    *_PG_TABLES,
    "namespaces",
    "namespace_grants",
    "principal_groups",
    "principal_group_members",
    "collections",
)
_USERS = ("u1", "u2")
_PRINCIPALS = [f"user:{u}" for u in _USERS]
# The rows of an org's access heads that name one of `$2`, as an owner, a member, a
# grantee, a granter or the admin who added an attribution opt-out entry, or are the live
# personal collection `$3` names.
_NAMED = """
SELECT (SELECT count(*) FROM loom.namespaces WHERE org = $1
          AND (owner_email = ANY($2::text[]) OR (namespace = ANY($3::text[]) AND active)))
     + (SELECT count(*) FROM loom.namespaces n WHERE org = $1 AND EXISTS (
          SELECT 1 FROM jsonb_array_elements(NULLIF(n.attribution_opt_out, '')::jsonb) e
          WHERE e->>'added_by' = ANY($2::text[])))
     + (SELECT count(*) FROM loom.collections WHERE org = $1 AND owner = ANY($2::text[]))
     + (SELECT count(*) FROM loom.principal_group_members
          WHERE org = $1 AND member = ANY($2::text[]))
     + (SELECT count(*) FROM loom.namespace_grants WHERE org = $1
          AND (subject = ANY($2::text[]) OR granted_by = ANY($2::text[])))
"""


@dataclass
class _Erased:
    """Two users of one org erased after `point`, and Postgres put back to it; `ids` holds
    each user's erasure and `completed` when it completed."""

    o: _Org
    point: datetime
    ids: dict[str, str]
    completed: dict[str, datetime]

    async def named(self) -> int:
        """The registry, tree, group and grant rows of the org that name either user."""
        from server.core import pg
        from server.core.principals import personal_name

        personal = [personal_name(self.o.org, p) for p in _PRINCIPALS]
        return int(await pg.fetchval(_NAMED, self.o.org, _PRINCIPALS, personal))


async def _registry_landed(org: str) -> None:
    """No mirror delivery of the org is owed: the server's sender landed each."""
    from server.core import pg

    async def none_owed() -> bool:
        n = await pg.fetchval("SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1", org)
        return int(n) == 0

    await eventually(none_owed, description="the org's mirror deliveries landed")


async def _two_erased_users(url: str, mint: Any) -> _Erased:
    """Two users of one org, each with a memory, a personal collection, a collection they
    made and a grant, one group listing both, a grant the first gave the second and an
    attribution opt-out entry the first added to the collection the second made; both
    erased after the copy; then the org's rows put back as the copy holds them."""
    from server.core import pg_grants, pg_groups, pg_registry
    from server.core.principals import personal_name
    from server.knowledge.domain.attribution_optout import COLUMN, encode, entry_of

    o = _Org(url, mint)
    listed = [entry_of(o.org, "cy.moss@example.com", actor=_PRINCIPALS[0], at=datetime.now(UTC))]
    for user, principal in zip(_USERS, _PRINCIPALS, strict=True):
        await o.set(user, f"k-{user}", f"{user} keeps the tide tables")
        made = f"col-{user}-{o.ns}"
        registry = [
            {"org": o.org, "namespace": name, "kind": "collection", "owner_email": principal}
            for name in (personal_name(o.org, principal), made)
        ]
        if user == _USERS[1]:
            registry[1][COLUMN] = encode(listed)
        await pg_registry.write(registry)
        await pg_groups.write_collections([{"org": o.org, "namespace": made, "owner": principal}])
    await pg_groups.write_group({"org": o.org, "group_id": "crew", "members": _PRINCIPALS})
    grant = {"org": o.org, "namespace": o.ns, "role": "viewer"}
    await pg_grants.write(
        [
            {**grant, "subject": "user:u1", "granted_by": "drill-admin"},
            {**grant, "subject": "user:u2", "granted_by": "user:u1"},
        ]
    )
    await _settled(o.org)
    await _registry_landed(o.org)
    tag = await _copy_authority_rows(o.org, tables=_ACCESS_TABLES)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    ids, completed = {}, {}
    for user in _USERS:
        done = await o.call(
            "erasure.request",
            {"scope_type": "user_id", "scope_value": user, "purge": True, "requester": "drill"},
        )
        assert done["status"] == "completed", done
        ids[user] = str(done["erasure_id"])
        completed[user] = datetime.fromisoformat(done["completed_at"]).replace(tzinfo=UTC)
    drill = _Erased(o, point, ids, completed)
    assert await drill.named() == 0
    await _settled(o.org)
    await _registry_landed(o.org)
    await _put_back(o.org, tag, tables=_ACCESS_TABLES)
    assert await drill.named() == 11  # both users' names are back
    return drill


@pytest.fixture
async def erased(
    control_plane_url: str, mint_test_token: Any, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """`_two_erased_users`, with no sender for the org's registry mirror
    (`_no_registry_sender`), as with every process stopped."""
    drill = await _two_erased_users(control_plane_url, mint_test_token)
    async with _no_registry_sender(monkeypatch, drill.o.org):
        yield drill


async def _ran(point: datetime, ch: Any, *, apply: bool = True) -> tuple[int, str]:
    """`reconciled_live` after a Postgres restore: its exit code and what it printed, which
    a failed test still shows."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            rc = await reconciled_live("postgres", point, apply=apply, ch=ch)
    finally:
        sys.stdout.write(said.getvalue())
    return rc, said.getvalue()


def _completed(drill: _Erased, said: str) -> bool:
    """Whether the run printed each of the drill's erasures as completed."""
    return all(f"erasure {i} (user_id): completed" in said for i in drill.ids.values())


def _stops_once(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, user: str, at: int
) -> None:
    """`module.name` raises the first time its argument `at` names `user`: a step cut off
    before its mark."""
    step = getattr(module, name)
    stopped: list[bool] = []

    async def cut(*args: Any, **kwargs: Any) -> Any:
        if not stopped and args[at] == f"user:{user}":
            stopped.append(True)
            raise RuntimeError("the drill stops this step once")
        return await step(*args, **kwargs)

    monkeypatch.setattr(module, name, cut)


async def test_a_postgres_restore_runs_two_user_erasures_of_one_org_again_in_one_run(
    erased: _Erased, stores: Any, ch_client: Any
) -> None:
    """Each replayed user erasure rewrites registry rows, whose mirror rows only a sender
    lands, and reads the user's spellings. One `--apply` run completes both, and ends with
    no registry delivery of the org owed and no mirror row naming either user; a dry run
    and a second `--apply` run after it complete too."""
    from server.core import pg

    o = erased.o
    rc, said = await _ran(erased.point, stores)
    assert rc == 0 and _completed(erased, said)
    assert await erased.named() == 0
    owed = await pg.fetchval(
        "SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1 AND tbl = 'loom.namespaces'",
        o.org,
    )
    assert owed == 0
    mirrored = ch_client.query(
        "SELECT count() FROM loom.namespaces FINAL WHERE org = {o:String}"
        " AND owner_email IN {p:Array(String)}",
        settings=_SEQUENTIAL,
        parameters={"o": o.org, "p": _PRINCIPALS},
    ).result_rows[0][0]
    assert mirrored == 0
    for apply in (False, True):
        rc, said = await _ran(erased.point, stores, apply=apply)
        assert rc == 0
    assert _completed(erased, said)


async def test_a_reconcile_cut_off_at_a_group_removal_is_run_again(
    erased: _Erased, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first user's erasure takes them out of the group both users are in and off the
    opt-out entry they added to the collection the second user made, and the second user's
    group removal is cut off, before the step that takes them off that collection. The
    group's version and the collection's registry row keep the date of their last writer,
    so the next runs count no write after the second erasure and complete it."""
    from server.core import pg_groups

    _stops_once(monkeypatch, pg_groups, "remove_member", "u2", at=2)
    rc, said = await _ran(erased.point, stores)
    assert rc == 1 and f"erasure {erased.ids['u1']} (user_id): completed" in said
    assert f"erasure {erased.ids['u2']} (user_id): failed" in said
    rc, said = await _ran(erased.point, stores, apply=False)
    assert rc == 0, said
    rc, said = await _ran(erased.point, stores)
    assert rc == 0 and _completed(erased, said)
    assert await erased.named() == 0


async def test_a_reconcile_cut_off_between_a_users_revokes_and_their_given_grants_is_run_again(
    erased: _Erased, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first user's grant step revokes their grant and is cut off before it reaches the
    grants they gave, so the revoked row still names them and its step has no mark. A
    revoke by an erasure keeps the row's date, so the next runs count no write after that
    erasure and complete it."""
    from server.identity.app import grants

    _stops_once(monkeypatch, grants, "forget_granter", "u1", at=1)
    rc, said = await _ran(erased.point, stores)
    assert rc == 1 and f"erasure {erased.ids['u1']} (user_id): failed" in said
    assert f"erasure {erased.ids['u2']} (user_id): completed" in said
    rc, said = await _ran(erased.point, stores, apply=False)
    assert rc == 0, said
    rc, said = await _ran(erased.point, stores)
    assert rc == 0 and _completed(erased, said)
    assert await erased.named() == 0


@pytest.mark.parametrize("rewritten", [False, True])
async def test_a_writers_group_and_grant_after_an_erasure_still_refuse_the_reconcile(
    erased: _Erased, stores: Any, monkeypatch: pytest.MonkeyPatch, rewritten: bool
) -> None:
    """A writer adds the second user to a group and gives them a grant after their erasure
    completed: running that erasure again would undo both, so the reconcile refuses and
    names it, and not the first user's, on a dry run and on an `--apply` run, which
    changes no row naming either user. With `rewritten`, a first run already took the
    first user out of the group both were in and was cut off at the second user's
    removal: the writer's group still counts."""
    from datetime import timedelta

    from server.core import pg, pg_grants, pg_groups

    o = erased.o
    if rewritten:
        _stops_once(monkeypatch, pg_groups, "remove_member", "u2", at=2)
        rc, _ = await _ran(erased.point, stores)
        assert rc == 1
    # The check counts a write from the second after the erasure's completion, as the
    # ledger keeps whole seconds: the writer writes once Postgres's clock is past it.
    bound = erased.completed["u2"] + timedelta(seconds=1)

    async def past_the_bound() -> bool:
        return bool(await pg.fetchval("SELECT clock_timestamp() > $1::timestamptz", bound))

    await eventually(past_the_bound, description="the second after the erasure completed")
    await pg_groups.write_group({"org": o.org, "group_id": "late", "members": ["user:u2"]})
    await pg_grants.write(
        [
            {
                "org": o.org,
                "namespace": f"late-{o.ns}",
                "subject": "user:u2",
                "role": "viewer",
                "granted_by": "drill-admin",
            }
        ]
    )
    rc, said = await _ran(erased.point, stores, apply=False)
    assert rc == 2
    assert f"{erased.ids['u2']} (user_id, " in said
    assert f"{erased.ids['u1']} (user_id, " not in said
    if not rewritten:
        # The writer's group and grant; the rows the restore put back are dated before it.
        assert f"{erased.ids['u2']} (user_id, 2 rows)" in said
    # An `--apply` run refuses the same way, before it writes.
    named = await erased.named()
    rc, said = await _ran(erased.point, stores)
    assert rc == 2 and f"{erased.ids['u2']} (user_id, " in said
    assert await erased.named() == named
