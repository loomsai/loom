"""The document catalog under the Postgres authority, against Postgres on a database of the
test's own (LOOM_PG_DSN) and the ClickHouse the run names: a write lands its bytes in
ClickHouse and its catalog row and upload record in Postgres, and every read answers from
them; a switch lands only on the version its walk read; the sweep deletes catalog rows
with their bytes and frees the bytes rows no catalog row holds; the first boot's steps copy
each original's newest row and each upload record's newest time, in pages from a cursor,
leaving what Postgres cannot store and every ClickHouse row in place; a user's erasure
deletes the catalog row of each original it erases; the Postgres delete of the rows naming
an object the user step deleted deletes only those; and the erasure's Postgres step deletes
the rows but those another user's write needs or a hold keeps
(server/knowledge/store/pg_blobs.py, server/knowledge/app/blobs_boot.py)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import mode_steps, pg, pg_cursors
from server.core import object_store as objects
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import steps_pg
from server.knowledge.app import blobs_boot
from server.knowledge.domain.sweep_cursors import SWEEP_POSITIONS
from server.knowledge.store import blobs, pg_blobs
from server.knowledge.workers import blob_gc
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        # A pool an earlier test opened is on the shared database, where a pooled write
        # would land while a dedicated session reads this one.
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "document_s3_bucket", "")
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


async def _bytes_rows(ch: Any, org: str) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT namespace, toString(sha256) AS sha, size, location FROM loom.document_blobs "
        "WHERE org = {org:String} ORDER BY namespace, sha, created_at",
        params={"org": org},
    )


async def _catalog(org: str) -> list[tuple[str, str, int, str]]:
    rows = await pg.fetch(
        "SELECT namespace, sha256, size, location FROM loom.document_catalog WHERE org = $1 "
        "ORDER BY namespace, sha256",
        org,
    )
    return [(r["namespace"], r["sha256"], r["size"], r["location"]) for r in rows]


async def _uploaders(org: str) -> list[tuple[str, str, str, str]]:
    rows = await pg.fetch(
        "SELECT user_id, namespace, sha256, location FROM loom.document_uploaders "
        "WHERE org = $1 ORDER BY user_id, namespace, sha256, location",
        org,
    )
    return [(r["user_id"], r["namespace"], r["sha256"], r["location"]) for r in rows]


async def test_a_write_lands_its_bytes_in_clickhouse_and_its_rows_in_postgres(ch: Any) -> None:
    org = unique_org("catalog-pg")
    data = b"\x00\xffbytes"
    sha = await blobs.put(org, NS, data, uploader="ana", ch=ch)

    assert await _catalog(org) == [(NS, sha, len(data), "")]
    assert await _uploaders(org) == [("ana", NS, sha, "")]
    assert await _bytes_rows(ch, org) == [
        {"namespace": NS, "sha": sha, "size": len(data), "location": ""}
    ]
    uploads = await ch.query_all(
        "SELECT 1 FROM loom.blob_uploads WHERE org = {org:String}", params={"org": org}
    )
    assert uploads == []

    stored = await blobs.locate(org, NS, sha, ch=ch)
    assert stored == blobs.Stored(len(data), "")
    assert await blobs.read(org, NS, sha, stored=stored, ch=ch) == data
    page = await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)
    assert [h.sha for h in page.held] == [sha] and page.after == ""
    written = await pg.fetchval(
        "SELECT written_at FROM loom.document_catalog WHERE org = $1 AND sha256 = $2", org, sha
    )
    assert pg_blobs.at_ms(page.held[0].version_ms) == written
    assert await blobs.latest(page.held[0], ch=ch) == blobs.Latest("", page.held[0].version_ms)

    assert await blobs.copy_held(org, NS, sha, "other", size=len(data), uploader="bo", ch=ch)
    assert await blobs.locate(org, "other", sha, ch=ch) == blobs.Stored(len(data), "")
    assert await blobs.namespaces(("", ""), 10, org=org, ch=ch) == [(org, "other"), (org, NS)]
    assert await blobs.namespaces((org, "other"), 10, org=org, ch=ch) == [(org, NS)]
    assert await _uploaders(org) == [("ana", NS, sha, ""), ("bo", "other", sha, "")]


async def test_a_switch_lands_only_on_the_version_its_walk_read(ch: Any) -> None:
    org = unique_org("catalog-pg")
    sha = await blobs.put(org, NS, b"abc", ch=ch)
    (read,) = (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held
    await asyncio.sleep(0.01)
    await blobs.put(org, NS, b"abc", ch=ch)  # a re-upload restamps the row
    loc = objects.Location("b", "k1")

    assert not await pg_blobs.switch_to((org, NS, sha), read.version_ms, loc.uri())
    (again,) = (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held
    assert again.version_ms > read.version_ms
    await blobs.switch_to(again, loc, ch=ch)

    assert await blobs.locate(org, NS, sha, ch=ch) == blobs.Stored(3, loc.uri())
    assert await blobs.locate_many(org, NS, [sha, "c" * 64, "\x00"], ch=ch) == {
        sha: blobs.Stored(3, loc.uri())
    }
    assert await blobs.row_names(again, loc, ch=ch)
    assert (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held == []
    # ClickHouse was sent no switching row: its bytes rows stay for the sweep. Both puts
    # wrote one, which a merge may fold into one.
    assert {r["location"] for r in await _bytes_rows(ch, org)} == {""}
    await blobs.unwrite(again, objects.Location("b", "k2"), ch=ch)
    assert await blobs.locate(org, NS, sha, ch=ch) is not None
    await blobs.unwrite(again, loc, ch=ch)
    assert await blobs.locate(org, NS, sha, ch=ch) is None


async def test_the_sweep_deletes_rows_with_their_bytes_and_frees_the_bytes_no_row_holds(
    ch: Any,
) -> None:
    """A delete takes the catalog row, its bytes row and its upload records; the bytes walk
    frees the bytes of a switched original and of a write whose catalog row never landed,
    and keeps those of an original still held in ClickHouse."""
    org = unique_org("catalog-pg")
    moved = await blobs.put(org, NS, b"moved", uploader="ana", ch=ch)
    gone = await blobs.put(org, NS, b"gone", uploader="ana", ch=ch)
    still = await blobs.put(org, NS, b"still", ch=ch)

    result = await blobs.delete(org, NS, [gone], min_age_s=0, ch=ch)
    assert (result.gone, result.kept, result.error) == (1, 0, None)
    assert {sha for _, sha, _, _ in await _catalog(org)} == {moved, still}
    assert {r["sha"] for r in await _bytes_rows(ch, org)} == {moved, still}
    assert await _uploaders(org) == [("ana", NS, moved, "")]

    held = {h.sha: h for h in (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held}
    assert await pg_blobs.switch_to((org, NS, moved), held[moved].version_ms, "s3://b/k")
    stray = hashlib.sha256(b"stray").hexdigest()
    row = {"org": org, "namespace": NS, "sha256": stray, "size": 5, "data": b"stray"}
    await ch.insert("loom.document_blobs", [{**row, "location": ""}], settings={"async_insert": 0})
    await asyncio.sleep(0.01)

    assert set((await blobs.unreferenced(org, NS, 0, 10, ch=ch)).shas) == {moved, still}
    page = await blobs.unnamed_bytes((org, "", ""), 1000, 0, ch=ch)
    mine = sorted(k for k in page.unnamed if k[0] == org)
    assert mine == sorted([(org, NS, moved), (org, NS, stray)])
    young = await blobs.unnamed_bytes((org, "", ""), 1000, 3600, ch=ch)
    assert [k for k in young.unnamed if k[0] == org] == []
    await blobs.free_bytes(mine, 0, ch=ch)
    assert [r["sha"] for r in await _bytes_rows(ch, org)] == [still]
    assert await blobs.locate(org, NS, moved, ch=ch) == blobs.Stored(5, "s3://b/k")


async def test_a_namespace_walk_stops_at_its_page_cap_and_the_next_goes_on_from_there(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sha a walk stopped after is the namespace's position in loom.cursors, and the
    walk that reaches the namespace's end clears it."""
    org = unique_org("catalog-pg")
    shas = sorted([await blobs.put(org, NS, bytes([i]), ch=ch) for i in range(3)])
    await asyncio.sleep(0.01)
    monkeypatch.setattr(blob_gc, "_BATCH", 1)
    monkeypatch.setattr(blob_gc, "_MAX_BATCHES", 2)

    async def position() -> str:
        heads = await pg_cursors.get_many(SWEEP_POSITIONS, [(org, NS, "", "")])
        return heads[0].value

    assert await blob_gc.sweep_namespace(org, NS, 0) == 2
    assert await position() == shas[1]
    assert await blob_gc.sweep_namespace(org, NS, 0, after=shas[1]) == 1
    assert await position() == "" and await _catalog(org) == []


def _blob(org: str, ns: str, sha: str, second: int, location: str = "") -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "sha256": sha,
        "size": 1,
        "data": b"" if location else b"x",
        "location": location,
        "created_at": T0 + timedelta(seconds=second),
    }


def _upload(org: str, user: str, sha: str, second: int, location: str = "") -> dict[str, Any]:
    return {
        "org": org,
        "user_id": user,
        "namespace": NS,
        "sha256": sha,
        "location": location,
        "created_at": T0 + timedelta(seconds=second),
    }


async def test_the_first_boot_copies_each_original_s_newest_row_and_upload_record(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In pages of two from the org's start: a moved original whose switch no merge
    folded yet, a re-uploaded one, and a namespace and a user id Postgres cannot store,
    which stay in ClickHouse alone with every copied key."""
    org = unique_org("catalog-pg")
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    blob_rows = [
        _blob(org, NS, a, 0),
        _blob(org, NS, a, 5, "s3://b/documents/a"),
        _blob(org, NS, b, 0),
        _blob(org, NS, b, 9),
        _blob(org, NS, c, 1),
        _blob(org, "t\x00", a, 0),
    ]
    upload_rows = [
        _upload(org, "ana", a, 0),
        _upload(org, "ana", a, 3),
        _upload(org, "ana", a, 4, "s3://b/documents/a"),
        _upload(org, "bo", b, 2),
        _upload(org, "bo\x00", c, 1),
    ]
    for row in blob_rows:  # one insert each, so no insert folds two versions of a key
        await ch.insert("loom.document_blobs", [row], settings={"async_insert": 0})
    await ch.insert("loom.blob_uploads", upload_rows, settings={"async_insert": 0})
    monkeypatch.setattr(blobs_boot, "_PAGE", 2)

    async def walk(step: mode_steps.Step, width: int) -> None:
        after: Any = json.dumps([org, *[""] * (width - 1)])
        while after is not None and json.loads(after)[0] == org:
            page = await step.page(after)
            async with pg.transaction() as conn:
                await page.insert(conn)
            after = page.last

    await walk(blobs_boot.catalog_step(ch, Unfinished()), 3)
    await walk(blobs_boot.uploaders_step(ch, Unfinished()), 4)

    catalog = await pg.fetch(
        "SELECT namespace, sha256, size, location, written_at FROM loom.document_catalog "
        "WHERE org = $1 ORDER BY namespace, sha256",
        org,
    )
    assert [tuple(r.values()) for r in catalog] == [
        (NS, a, 1, "s3://b/documents/a", T0 + timedelta(seconds=5)),
        (NS, b, 1, "", T0 + timedelta(seconds=9)),
        (NS, c, 1, "", T0 + timedelta(seconds=1)),
    ]
    uploaders = await pg.fetch(
        "SELECT user_id, namespace, sha256, location, created_at FROM loom.document_uploaders "
        "WHERE org = $1 ORDER BY user_id, namespace, sha256, location",
        org,
    )
    assert [tuple(r.values()) for r in uploaders] == [
        ("ana", NS, a, "", T0 + timedelta(seconds=3)),
        ("ana", NS, a, "s3://b/documents/a", T0 + timedelta(seconds=4)),
        ("bo", NS, b, "", T0 + timedelta(seconds=2)),
    ]
    left = await ch.query_one(
        "SELECT (SELECT uniqExact(namespace, sha256) FROM loom.document_blobs "
        "WHERE org = {org:String}) AS blobs, "
        "(SELECT count() FROM loom.blob_uploads WHERE org = {org:String}) AS uploads",
        params={"org": org},
    )
    assert left == {"blobs": 4, "uploads": len(upload_rows)}

    # The whole step, as a boot runs it: rows already copied are kept, and it passes once.
    monkeypatch.setattr(blobs_boot, "_PAGE", 1000)
    for name, make in (
        ("heads_copied:document_catalog", blobs_boot.catalog_step),
        ("heads_copied:document_uploaders", blobs_boot.uploaders_step),
    ):
        await mode_steps.run_once(name, make(ch, Unfinished()))
        assert await mode_steps.open_steps([name]) == []
    assert len(await _catalog(org)) == 3 and len(await _uploaders(org)) == 3


async def test_the_erasure_step_deletes_the_rows_but_another_user_s_write_or_a_hold(
    ch: Any,
) -> None:
    """The user step finds the user's own originals from their Postgres upload records,
    less one another writer's live document names, and deletes their catalog rows but one
    naming an object another user's upload record locates, then the user's upload records;
    the residue counts what each scope holds, less a held namespace's; the namespace step
    deletes the rest."""
    from server.erasure.app.saga_steps import USER_STEPS

    org = unique_org("catalog-pg")
    own = await blobs.put(org, NS, b"own", uploader="ana", ch=ch)
    shared = await blobs.put(org, NS, b"shared", uploader="ana", ch=ch)
    named = await blobs.put(org, NS, b"named", uploader="ana", ch=ch)
    loc = f"s3://b/documents/{org}/{NS}/{shared}/w"
    await pg.execute(
        "UPDATE loom.document_catalog SET location = $3 WHERE org = $1 AND sha256 = $2",
        org,
        shared,
        loc,
    )
    await pg_blobs.record_upload(org, NS, shared, "ana", loc)
    await pg_blobs.record_upload(org, NS, shared, "bo", loc)
    document = {
        "org": org,
        "namespace": NS,
        "source_uri": "repo://named",
        "doc_id": "0" * 32,
        "user_id": "bo",
        "blob_path": named,
        "version": 1,
        "ingested_at": datetime.now(UTC),
    }
    await ch.insert("loom.documents", [document], settings={"async_insert": 0})
    pairs = [(NS, own), (NS, shared)]

    assert await steps_pg.uploaded_by(org, "ana") == sorted([*pairs, (NS, named)])
    assert await steps_pg.others_uploads(org, "ana", pairs, 3600) == [((NS, shared), loc, True)]
    assert await steps_pg.catalog_named(org, pairs) == {((NS, shared), loc)}
    assert await steps_pg.catalog_scope_counts(org, "s3://b/documents/", namespaces=[NS]) == (1, 0)
    assert await steps_pg.catalog_scope_counts(org, "s3://other/", pairs=pairs) == (1, 1)

    await dict(USER_STEPS)["pg_document_catalog.delete"](org, "ana")
    assert {sha for _, sha, _, _ in await _catalog(org)} == {shared, named}
    assert await _uploaders(org) == [("bo", NS, shared, loc)]
    user = await steps_pg.pg_residue(org, "user_id", "ana")
    assert user["pg:loom.document_uploaders"] == 0 and "pg:loom.document_catalog" not in user
    namespace = await steps_pg.pg_residue(org, "namespace", NS)
    assert namespace["pg:loom.document_catalog"] == 2
    assert namespace["pg:loom.document_uploaders"] == 1
    held = await steps_pg.pg_residue(org, "namespace", NS, held_namespaces=[NS])
    assert held["pg:loom.document_catalog"] == held["pg:loom.document_uploaders"] == 0

    await pg_cursors.put(org, SWEEP_POSITIONS, NS, "", pg_cursors.Row(value=shared))
    await steps_pg.delete_pg_document_catalog_by_namespace(org, NS)
    assert await _catalog(org) == [] and await _uploaders(org) == []
    assert await pg_cursors.get_many(SWEEP_POSITIONS, [(org, NS, "", "")]) == []


async def test_the_postgres_delete_of_rows_naming_a_deleted_object_deletes_only_those(
    ch: Any,
) -> None:
    """`steps_pg.delete_catalog_rows_naming` deletes the catalog rows of the given originals
    that name one of the given locations; a row of theirs naming another location stays, as
    does another original's row naming that location, and a location Postgres cannot store
    is left out of the statement."""
    org = unique_org("catalog-pg")
    late, kept, other = [
        await blobs.put(org, NS, data, uploader="ana", ch=ch) for data in (b"l", b"k", b"o")
    ]
    gone = f"s3://b/documents/{org}/{NS}/{late}/w1"
    for sha, location in ((late, gone), (kept, gone + "-kept"), (other, gone)):
        await pg.execute(
            "UPDATE loom.document_catalog SET location = $3 WHERE org = $1 AND sha256 = $2",
            org,
            sha,
            location,
        )
    pairs = [(NS, late), (NS, kept)]

    # A location Postgres cannot store is left out of the statement.
    assert await steps_pg.delete_catalog_rows_naming(org, pairs, [gone, "s3://b/\x00"]) == 1
    assert {sha for _, sha, _, _ in await _catalog(org)} == {kept, other}


async def test_a_user_erasure_deletes_the_catalog_row_of_each_original_it_erases(
    ch: Any,
) -> None:
    """`documents.tombstone`'s blob step deletes each batch's catalog rows where it deletes
    the bytes rows, so an original it finds only through the user's documents (a service
    write records no upload; another uploader's record is not the user's) loses its catalog
    row too; and a loom.blob_uploads row (one from before the first boot's copy, or after a
    ClickHouse restore) still finds an original no Postgres record of the user's names."""
    from server.erasure.store import steps_memory

    org = unique_org("catalog-pg")
    service = await blobs.put(org, NS, b"service", ch=ch)
    theirs = await blobs.put(org, NS, b"theirs", uploader="bo", ch=ch)
    restored = await blobs.put(org, NS, b"restored", ch=ch)
    now = datetime.now(UTC)
    documents = [
        {
            "org": org,
            "namespace": NS,
            "source_uri": f"repo://{sha[:8]}",
            "doc_id": f"{i:032x}",
            "user_id": "ana",
            "blob_path": sha,
            "version": 1,
            "ingested_at": now,
        }
        for i, sha in enumerate((service, theirs))
    ]
    await ch.insert("loom.documents", documents, settings={"async_insert": 0})
    upload = {"org": org, "namespace": NS, "sha256": restored, "user_id": "ana", "location": ""}
    await ch.insert("loom.blob_uploads", [upload], settings={"async_insert": 0})

    await steps_memory.erase_blobs_by_user(org, "ana", ch=ch)

    assert await _catalog(org) == []
    assert await _bytes_rows(ch, org) == []
    for sha in (service, theirs, restored):
        assert await blobs.locate(org, NS, sha, ch=ch) is None
    assert await _uploaders(org) == [("bo", NS, theirs, "")], "the step after it deletes ana's"


async def test_a_restore_reads_the_rows_holding_bytes_and_the_bytes_still_held(ch: Any) -> None:
    """`loom reconcile --restored postgres` pages the catalog rows holding their bytes in
    ClickHouse across namespaces, and asks ClickHouse which of them still hold bytes."""
    org = unique_org("catalog-pg")
    kept = await blobs.put(org, NS, b"kept", ch=ch)
    freed = await blobs.put(org, "other", b"freed", ch=ch)
    moved = await blobs.put(org, NS, b"moved", ch=ch)
    await pg.execute(
        "UPDATE loom.document_catalog SET location = 's3://b/k' WHERE org = $1 AND sha256 = $2",
        org,
        moved,
    )
    await ch.execute(
        "DELETE FROM loom.document_blobs WHERE org = {org:String} AND namespace = 'other'",
        params={"org": org},
    )

    first = await pg_blobs.held_page((org, "", ""), 1)
    assert [(o, ns, e.sha) for o, ns, e in first] == [(org, "other", freed)]
    rest = await pg_blobs.held_page((org, "other", freed), 10)
    assert [(o, ns, e.sha) for o, ns, e in rest if o == org] == [(org, NS, kept)]
    keys = [(org, "other", freed), (org, NS, kept)]
    assert await blobs.bytes_held(keys, ch=ch) == {(org, NS, kept)}
