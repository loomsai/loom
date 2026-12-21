"""loom.document_blobs: the uploaded originals behind `loom.documents.blob_path`.

A document's `blob_path` is the sha256 of its original's bytes; one catalog row
per (org, namespace, sha256) says where the bytes are, so re-uploading the same
file writes a new version of that key's row (with `s3`, naming a new object) and
two documents with the same bytes share it. With
`document_object_store=clickhouse` the bytes are the row's `data`; with `s3`
they are an object in the bucket that the row's `location` names
(`server/core/object_store.py`), and `data` is empty. A row is read from
wherever it says, whatever the setting is now.

`created_at` is the row's version, so a re-upload restamps it; the move's switching
row does not (it is one millisecond after the row it replaces), so a moved original
keeps its age. Outside erasure only the sweep (`server/knowledge/workers/blob_gc.py`)
deletes an original, and only one unwritten for `document_blob_min_age_seconds`: a
write stores its original before the document row that names it, so a check that
finds no document naming a fresh original may be racing that write.

Every S3 write is a new object, written before the row that names it; an object
no row names (a replaced row's, a write whose row never landed) is the sweep's
once it is older than the same age. An end user's write records the object's
location (`loom.blob_uploads`) before it stores the object, so another user's
erasure, which deletes the objects of that user's originals, keeps it.

The move of originals to the bucket (`server/knowledge/app/originals.py`) deletes
only what it wrote: an object of its own that no row names, at once, and, after an
erasure took the original as its switch landed, its switching row by the location
only that row names (`unwrite`).

Under the Postgres authority the catalog and the upload records are Postgres rows
(`pg_blobs`, which every function below branches to): this table keeps only the bytes
rows of the originals held in ClickHouse (`location` ''), and the rows the first boot
copied, which no request reads after (docs/architecture/storage-layout.md). The catalog
row goes in after the bytes, as here. A switch to the bucket writes ClickHouse nothing,
and the sweep frees the bytes rows no catalog row holds them by (`unnamed_bytes`).
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import object_store as objects
from server.core import pg
from server.core.ch import sequential_reads
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store import pg_blobs
from server.knowledge.store.archive_imports import ARCHIVE_HELD_SQL
from server.knowledge.store.documents import LIVE_ORIGINAL_SQL
from server.knowledge.store.ingestions import HELD_SQL
from server.settings import DOCUMENT_UPLOAD_BUDGET_S, settings

log = logging.getLogger(__name__)

TABLE = "loom.document_blobs"
UPLOADS = "loom.blob_uploads"
_NS = "org = {org:String} AND namespace = {ns:String}"
_KEY = f"{_NS} AND sha256 = {{sha:String}}"
_IN_KEYS = "(org, namespace, sha256) IN {keys:Array(Tuple(String, String, String))}"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Rows written before a cutoff read from the ClickHouse clock and bound: a replicated
# table refuses now64() in a mutation.
_OLDER_THAN_CUTOFF = "created_at < fromUnixTimestamp64Milli({cutoff_ms:Int64})"


async def ch_now_s(*, ch: _CHClient | None = None) -> int:
    """Now on the ClickHouse clock, in whole seconds: what the erasure ledger's times are
    read against."""
    return await _cutoff_ms(0, ch or _default_client()) // 1000


async def _cutoff_ms(min_age_s: int, ch: _CHClient) -> int:
    """Now on the ClickHouse clock, less `min_age_s`, in epoch milliseconds."""
    row = await ch.query_one(
        "SELECT toUnixTimestamp64Milli(now64(3)) - {age:UInt32} * 1000 AS cutoff_ms",
        params={"age": int(min_age_s)},
    )
    if row is None:
        raise RuntimeError("SELECT without FROM returned no row")
    return int(row["cutoff_ms"])


async def put(
    org: str, namespace: str, data: bytes, *, uploader: str = "-", ch: _CHClient | None = None
) -> str:
    """Store `data` and return its sha256, the document's `blob_path`. Committed
    before it returns: the document row that names it is written next. An end
    user's upload is recorded first (`loom.blob_uploads`), with the object it is
    about to store, so their erasure finds every original they stored and another
    user's erasure keeps that object; a write the store then fails keeps that
    record (no content), which a concurrent upload of the same bytes may need. With
    the S3 store the object is written before its catalog row, so a row never names
    an object that is not there, under a transfer slot held for the object alone;
    one slower than DOCUMENT_UPLOAD_BUDGET_S is refused and its object, which no
    row names, left to the bucket walk."""
    sha = hashlib.sha256(data).hexdigest()
    ch = ch or _default_client()
    if pg.enabled():
        pg_blobs.refuse_unstorable(org=org, namespace=namespace, user_id=uploader)
    row: dict[str, Any] = {"org": org, "namespace": namespace, "sha256": sha, "size": len(data)}
    # Before anything is written: a key too long for the sweep's cursor
    # (`objects.MAX_KEY`) refuses the upload.
    loc = (
        objects.new_location(org, namespace, sha)
        if settings.document_object_store == "s3"
        else None
    )
    await _record_upload(org, namespace, sha, uploader, "" if loc is None else loc.uri(), ch)
    if loc is None:
        row.update(data=data, location="")
    else:
        async with objects.transfer() as lease:
            started = time.monotonic()
            await objects.put(loc, data, sha, lease)
            took = time.monotonic() - started
        if took > DOCUMENT_UPLOAD_BUDGET_S:
            log.warning("blobs: an upload took longer than its budget; %s is left", loc.uri())
            raise objects.ObjectStoreError(
                f"object store write took longer than {DOCUMENT_UPLOAD_BUDGET_S} s",
                operation="write",
            )
        row.update(data=b"", location=loc.uri())
    if not pg.enabled():
        await ch.insert(TABLE, [row], settings={"async_insert": 0})
        return sha
    if loc is None:
        await ch.insert(TABLE, [row], settings={"async_insert": 0})
    await pg_blobs.put(org, namespace, sha, len(data), row["location"])
    return sha


async def _record_upload(
    org: str, namespace: str, sha: str, uploader: str, location: str, ch: _CHClient
) -> None:
    """Who uploaded the original, for their erasure, and the object the upload stores
    ('' for bytes held in ClickHouse); none for a service's write."""
    if uploader in ("", "-"):
        return
    if pg.enabled():
        await pg_blobs.record_upload(org, namespace, sha, uploader, location)
        return
    row = {
        "org": org,
        "namespace": namespace,
        "sha256": sha,
        "user_id": uploader,
        "location": location,
    }
    await ch.insert(UPLOADS, [row], settings={"async_insert": 0})


async def copy_held(
    org: str,
    namespace: str,
    sha: str,
    to_namespace: str,
    *,
    size: int,
    uploader: str = "-",
    ch: _CHClient | None = None,
) -> bool:
    """Store again in `to_namespace` an original whose bytes are a ClickHouse row of
    `namespace` (`Stored.location` empty), copied inside ClickHouse, as a fresh upload
    there (`put`). Whether a whole copy landed. Under the Postgres authority the copy's
    bytes row is read back from ClickHouse, then its catalog row written."""
    ch = ch or _default_client()
    if pg.enabled():
        pg_blobs.refuse_unstorable(org=org, namespace=to_namespace, user_id=uploader)
    await _record_upload(org, to_namespace, sha, uploader, "", ch)
    params = {"org": org, "ns": namespace, "sha": sha, "to_ns": to_namespace}
    # Picked in an inner query: an outer WHERE would read the replaced `namespace`.
    await ch.execute(
        f"INSERT INTO {TABLE} SELECT * REPLACE ({{to_ns:String}} AS namespace,"
        f" now64(3) AS created_at) FROM (SELECT * FROM {TABLE} WHERE {_KEY}"
        " AND location = '' LIMIT 1)",
        params=params,
        settings={"async_insert": 0},
    )
    if pg.enabled():
        row = await ch.query_one(
            f"SELECT size FROM {TABLE} WHERE {_KEY} AND location = '' LIMIT 1",
            params={"org": org, "ns": to_namespace, "sha": sha},
        )
        if row is None or int(row["size"]) != size:
            return False
        await pg_blobs.put(org, to_namespace, sha, size, "")
        return True
    copied = await locate(org, to_namespace, sha, ch=ch)
    return copied is not None and not copied.location and copied.size == size


@dataclass(frozen=True)
class Stored:
    """Where the latest row of an original says its bytes are."""

    size: int
    location: str  # '' for the row's `data`, else the object's `s3://` location


async def locate(
    org: str, namespace: str, sha: str, *, ch: _CHClient | None = None
) -> Stored | None:
    """The original's size and location, or None when no row holds it. Reads no data."""
    if pg.enabled():
        entry = await pg_blobs.locate(org, namespace, sha)
        return Stored(entry.size, entry.location) if entry else None
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT size, location FROM {TABLE} WHERE {_KEY} ORDER BY created_at DESC LIMIT 1",
        params={"org": org, "ns": namespace, "sha": sha},
    )
    return Stored(int(row["size"]), str(row["location"])) if row else None


async def locate_many(
    org: str, namespace: str, shas: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Stored]:
    """`locate` of each of `shas` in one read (one per chunk of keys on ClickHouse): the
    originals a row holds, by sha. Reads no data."""
    if pg.enabled():
        entries = await pg_blobs.locate_many(org, namespace, shas)
        return {e.sha: Stored(e.size, e.location) for e in entries}
    ch = ch or _default_client()
    # A value that is no sha256 keys no row, and the FixedString key refuses a longer one.
    keys = [s for s in dict.fromkeys(shas) if _SHA256.fullmatch(s)]
    found: dict[str, Stored] = {}
    for part in chunks(keys):
        rows = await ch.query_all(
            f"SELECT toString(sha256) AS sha, argMax(size, created_at) AS size, "
            f"argMax(location, created_at) AS location FROM {TABLE} "
            f"WHERE {_NS} AND sha256 IN {{shas:Array(String)}} GROUP BY sha256",
            params={"org": org, "ns": namespace, "shas": part},
        )
        found |= {str(r["sha"]): Stored(int(r["size"]), str(r["location"])) for r in rows}
    return found


@dataclass(frozen=True)
class Latest:
    location: str  # '' when the row holds the bytes in ClickHouse
    version_ms: int  # its created_at in epoch milliseconds


async def latest(held: Held, *, ch: _CHClient | None = None) -> Latest | None:
    """The original's latest row, read with sequential consistency for a decision on it;
    None when no row holds it. Reads no data. Under the Postgres authority, its catalog
    row."""
    if pg.enabled():
        entry = await pg_blobs.locate(held.org, held.namespace, held.sha)
        return Latest(entry.location, entry.version_ms) if entry else None
    ch = ch or _default_client()
    with sequential_reads():
        row = await ch.query_one(
            f"SELECT location, toUnixTimestamp64Milli(created_at) AS version_ms FROM {TABLE} "
            f"WHERE {_KEY} ORDER BY created_at DESC LIMIT 1",
            params={"org": held.org, "ns": held.namespace, "sha": held.sha},
        )
    return Latest(str(row["location"]), int(row["version_ms"])) if row else None


async def read(
    org: str, namespace: str, sha: str, *, stored: Stored, ch: Any = None
) -> bytes | None:
    """The original's bytes, buffered; None when no row or object holds them
    whole (an object deleted after `stored` was read included), so a missing
    original is not a 0-byte one. On the ClickHouse store a 0-byte original whose
    row went after `stored` was read reads as empty. `stored` is what `locate`
    answered."""
    ch = ch or _default_client()
    if stored.location:
        found = await objects.read(objects.Location.parse(stored.location))
        return found if found is not None and len(found) == stored.size else None
    # Any row of the ClickHouse store: every version of a sha holds the same bytes,
    # so no sort reads each unmerged version's data to pick one.
    data: bytes = await ch.raw_bytes(
        f"SELECT data FROM {TABLE} WHERE {_KEY} AND location = '' LIMIT 1 FORMAT RawBLOB",
        {"org": org, "ns": namespace, "sha": sha},
    )
    return data if len(data) == stored.size else None


@asynccontextmanager
async def stream(
    org: str, namespace: str, sha: str, *, stored: Stored, ch: Any = None
) -> AsyncIterator[AsyncIterator[bytes]]:
    """The original's bytes as chunks, straight off the HTTP response; empty
    when no row or object holds it. `stored` is what `locate` answered."""
    ch = ch or _default_client()
    if stored.location:
        parts = objects.stream(objects.Location.parse(stored.location))
        try:
            yield parts
        finally:
            await parts.aclose()
        return
    async with ch.raw_stream(
        f"SELECT data FROM {TABLE} WHERE {_KEY} AND location = '' LIMIT 1 FORMAT RawBLOB",
        {"org": org, "ns": namespace, "sha": sha},
    ) as raw:
        yield raw


@dataclass(frozen=True)
class Held:
    """An original whose latest catalog row holds its bytes in ClickHouse."""

    org: str
    namespace: str
    sha: str
    size: int
    # The latest row's created_at in epoch milliseconds: the switching row is one later,
    # so a write after the walk's read outranks it.
    version_ms: int


@dataclass(frozen=True)
class HeldPage:
    held: list[Held]  # of the page's keys, those whose latest row is the ClickHouse store's
    after: str  # the sha the next page starts after; '' when it reached the namespace's last key


async def held_in_clickhouse(
    org: str, namespace: str, after: str, limit: int, *, ch: _CHClient | None = None
) -> HeldPage:
    """One page of the namespace's originals: the keys of the next `limit` rows after
    the sha `after` (a key with versions not yet merged takes a row for each), and of
    them those whose latest row holds its bytes in ClickHouse, the ones a move to the
    bucket has left. Each page ends past `after`, so a walk always moves on. Reads no
    data.

    The page's last key is read first, in key order on one thread, so a page reads
    about its own rows however many the namespace holds (an aggregate over the rest of
    the namespace with a LIMIT reads all of it); the held ones are then aggregated
    within that key range. Under the Postgres authority, `limit` catalog rows after
    `after`, of them those holding their bytes in ClickHouse."""
    if pg.enabled():
        entries = await pg_blobs.page(org, namespace, after, limit)
        held_rows = [
            Held(org, namespace, e.sha, e.size, e.version_ms) for e in entries if not e.location
        ]
        return HeldPage(held_rows, entries[-1].sha if len(entries) == limit else "")
    ch = ch or _default_client()
    scope = {"org": org, "ns": namespace, "after": after}
    last = await ch.query_one(
        f"SELECT count() AS n, toString(max(sha256)) AS last FROM ("
        f"SELECT sha256 FROM {TABLE} WHERE {_NS} AND sha256 > {{after:String}} "
        "ORDER BY sha256 LIMIT {lim:UInt32}) "
        "SETTINGS max_threads = 1",
        params={**scope, "lim": int(limit)},
    )
    if not last or not int(last["n"]):
        return HeldPage([], "")
    upper = str(last["last"])
    rows = await ch.query_all(
        f"SELECT toString(sha256) AS sha, argMax(size, created_at) AS size, "
        f"toUnixTimestamp64Milli(max(created_at)) AS version_ms FROM {TABLE} "
        f"WHERE {_NS} AND sha256 > {{after:String}} AND sha256 <= {{upper:String}} "
        "GROUP BY sha256 HAVING argMax(location, created_at) = '' ORDER BY sha256",
        params={**scope, "upper": upper},
    )
    held = [Held(org, namespace, str(r["sha"]), int(r["size"]), int(r["version_ms"])) for r in rows]
    # A short page reached the namespace's last key: no page follows.
    return HeldPage(held, upper if int(last["n"]) == limit else "")


async def needed(
    org: str, namespace: str, shas: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """Of `shas`, the originals the namespace still needs: named by a live document (as
    its original or its extraction artifact), or held by an unexpired upload, an open
    ingestion, an unpublished commit (`owed_originals`) or an open archive import job
    (`archive_imports.ARCHIVE_HELD_SQL`, released when the job ends or stalls). The rest are
    the sweep's (`unreferenced`). One ClickHouse read for a page of the walk. Under the
    Postgres authority the open jobs and the uploads are Postgres's: their originals are
    read there first (`owed_originals`, `uploads_holding`), and the ClickHouse read leaves
    `HELD_SQL` out; the archive import jobs are ClickHouse's in both modes."""
    ch = ch or _default_client()
    if not shas:
        return set()
    owed = await owed_originals(org, namespace) & set(shas)
    owed |= await uploads_holding(org, namespace, shas)
    return await _held_by_clickhouse(org, namespace, shas, ch) | owed


async def _held_by_clickhouse(org: str, namespace: str, shas: list[str], ch: _CHClient) -> set[str]:
    """Of `shas`, those a live document or an open archive import job names, or under the
    ClickHouse authority an unexpired upload or an open ingestion (`HELD_SQL`), read
    sequentially consistent."""
    held = "" if pg.enabled() else f" UNION DISTINCT SELECT sha FROM ({HELD_SQL})"
    # The archive import jobs are ClickHouse's in both modes.
    held += f" UNION DISTINCT SELECT sha FROM ({ARCHIVE_HELD_SQL})"
    with sequential_reads():
        rows = await ch.query_all(
            "SELECT sha FROM ("
            " SELECT arrayJoin([blob_path, artifact_sha256]) AS sha FROM loom.documents FINAL"
            f" WHERE {_NS} AND {LIVE_ORIGINAL_SQL}"
            "  AND (blob_path IN {shas:Array(String)} OR artifact_sha256 IN {shas:Array(String)})"
            f"{held}"
            ") WHERE sha IN {shas:Array(String)}",
            params={"org": org, "ns": namespace, "shas": shas},
        )
    return {str(r["sha"]) for r in rows}


async def switch_to(held: Held, loc: objects.Location, *, ch: _CHClient | None = None) -> bool:
    """Write the catalog row that switches the original to the object at `loc`: the next
    version of its key after the row the walk read, with no bytes. Stamped one millisecond
    after that row rather than now, so a re-upload that lands after the walk's read
    outranks the switch in every merge, and taking the switch back (`unwrite`) can only
    remove the move's own version. False when the switch wrote nothing: under the Postgres
    authority it is a compare-and-set of the catalog row on the version the walk read, and
    a re-upload since then restamped the row. ClickHouse is sent nothing there: the sweep
    frees the bytes row once no catalog row holds it by (`unnamed_bytes`)."""
    if pg.enabled():
        key = (held.org, held.namespace, held.sha)
        return await pg_blobs.switch_to(key, held.version_ms, loc.uri())
    ch = ch or _default_client()
    await ch.insert(
        TABLE,
        [
            {
                "org": held.org,
                "namespace": held.namespace,
                "sha256": held.sha,
                "size": held.size,
                "data": b"",
                "location": loc.uri(),
                "created_at": _EPOCH + timedelta(milliseconds=held.version_ms + 1),
            }
        ],
        settings={"async_insert": 0},
    )
    return True


async def row_names(held: Held, loc: objects.Location, *, ch: _CHClient | None = None) -> bool:
    """Whether a row of the original still names the object at `loc`."""
    if pg.enabled():
        return await pg_blobs.row_names((held.org, held.namespace, held.sha), loc.uri())
    ch = ch or _default_client()
    with sequential_reads():
        row = await ch.query_one(
            f"SELECT count() AS n FROM {TABLE} WHERE {_KEY} AND location = {{loc:String}}",
            params={"org": held.org, "ns": held.namespace, "sha": held.sha, "loc": loc.uri()},
        )
    return bool(row and int(row["n"]))


async def unwrite(held: Held, loc: objects.Location, *, ch: _CHClient | None = None) -> None:
    """Delete the row that switched the original to `loc`, by the location only it names;
    the object is the caller's to delete."""
    if pg.enabled():
        await pg_blobs.unwrite((held.org, held.namespace, held.sha), loc.uri())
        return
    ch = ch or _default_client()
    await ch.execute(
        f"DELETE FROM {TABLE} WHERE {_KEY} AND location = {{loc:String}}",
        params={"org": held.org, "ns": held.namespace, "sha": held.sha, "loc": loc.uri()},
    )


@dataclass(frozen=True)
class Deleted:
    gone: int  # originals whose rows are gone
    kept: int = 0  # objects outside the configured bucket, or any with it unset: rows kept
    error: objects.ObjectStoreError | None = None  # the bucket refused the objects' delete


async def delete(
    org: str,
    namespace: str,
    shas: list[str],
    *,
    min_age_s: int = 0,
    ch: _CHClient | None = None,
) -> Deleted:
    """Delete the originals `shas` of the namespace: the rows in one statement,
    then the objects no row names any more, then the record of who uploaded
    the ones now gone. With `min_age_s`, only rows written at least that long
    ago (on the ClickHouse clock), so an original a concurrent write just
    stored again survives.

    Each write has its own key, so an object no row names after the delete can
    never be named again (a concurrent write of the same bytes names a new key).
    A row naming an object outside the configured bucket, or any object with no
    bucket configured, is kept: deleting it would leave bytes nothing finds.
    When the bucket refuses the objects' delete, the upload records stay, so a
    user erasure still finds the bytes, and the bucket walk retries them."""
    shas = sorted(set(shas))
    if not shas:
        return Deleted(0)
    ch = ch or _default_client()
    if pg.enabled():
        return await _delete_in_postgres(org, namespace, shas, min_age_s, ch)
    scope = "org = {org:String} AND namespace = {ns:String} AND sha256 IN {shas:Array(String)}"
    where = scope
    params: dict[str, object] = {"org": org, "ns": namespace, "shas": shas}
    if min_age_s > 0:
        where += f" AND {_OLDER_THAN_CUTOFF}"
        params["cutoff_ms"] = await _cutoff_ms(min_age_s, ch)
    # Candidates under the delete's own age bound: a fresh write's object is never
    # one, so a replica that lags behind the delete can only make this keep an object.
    bucket = settings.document_s3_bucket
    candidates = await _locations(where, params, ch)
    unreachable = {u for u in candidates if objects.Location.parse(u).bucket != bucket}
    # The rows it may delete, named by what they are, not by what a read found:
    # a row of the ClickHouse store, or one naming an object in the configured
    # bucket. A replica behind can then only keep a row, never take another's.
    reachable = "location = ''"
    if bucket:
        reachable += " OR startsWith(location, {mine:String})"
        params = {**params, "mine": f"{objects.SCHEME}{bucket}/"}
    await ch.execute(f"DELETE FROM {TABLE} WHERE {where} AND ({reachable})", params=params)
    rows = await ch.query_all(
        f"SELECT DISTINCT toString(sha256) AS sha, location FROM {TABLE} WHERE {scope}",
        params={"org": org, "ns": namespace, "shas": shas},
    )
    gone = sorted(set(shas) - {str(r["sha"]) for r in rows})
    unnamed = candidates - unreachable - {str(r["location"]) for r in rows}
    try:
        await objects.delete(bucket, [objects.Location.parse(u).key for u in sorted(unnamed)])
    except objects.ObjectStoreError as e:
        return Deleted(len(gone), len(unreachable), e)
    if gone:
        # Who uploaded them goes with them; a record younger than `min_age_s`
        # may be a re-upload's, written just before its bytes.
        await ch.execute(f"DELETE FROM {UPLOADS} WHERE {where}", params={**params, "shas": gone})
    return Deleted(len(gone), len(unreachable))


async def _delete_in_postgres(
    org: str, namespace: str, shas: list[str], min_age_s: int, ch: _CHClient
) -> Deleted:
    """`delete` under the Postgres authority: the catalog rows in one transaction, which
    returns the locations they named; then those objects, which no row names any more;
    then the ClickHouse bytes rows of the keys whose row held them there, under the same
    age bound on the ClickHouse clock, so a re-upload's fresh bytes row stays; then the
    upload records of the originals now gone."""
    bucket = settings.document_s3_bucket
    mine = f"{objects.SCHEME}{bucket}/" if bucket else ""
    deleted = await pg_blobs.delete(org, namespace, shas, min_age_s, mine)
    gone = [sha for sha, _ in deleted.gone]
    stored = [objects.Location.parse(loc).key for _, loc in deleted.gone if loc]
    try:
        await objects.delete(bucket, sorted(stored))
    except objects.ObjectStoreError as e:
        return Deleted(len(gone), deleted.kept, e)
    held = [sha for sha, loc in deleted.gone if not loc]
    if held:
        where = "org = {org:String} AND namespace = {ns:String} AND sha256 IN {shas:Array(String)}"
        params: dict[str, object] = {"org": org, "ns": namespace, "shas": held}
        if min_age_s > 0:
            where += f" AND {_OLDER_THAN_CUTOFF}"
            params["cutoff_ms"] = await _cutoff_ms(min_age_s, ch)
        await ch.execute(f"DELETE FROM {TABLE} WHERE {where} AND location = ''", params=params)
    if gone:
        await pg_blobs.delete_uploads(org, namespace, gone, min_age_s)
    return Deleted(len(gone), deleted.kept)


async def forget_uploads(
    keys: list[tuple[str, str, str]], min_age_s: int, *, ch: _CHClient | None = None
) -> None:
    """Delete the upload records of the originals `keys` names, their (org,
    namespace, sha256), once no catalog row holds them and the bucket walk
    deleted their last object: a write whose row never landed, or a sweep that
    kept the records because the bucket refused its delete. A record younger
    than `min_age_s` may be a write in flight. The keys go as many to a statement
    as one parameter carries (`ch_params.chunks`)."""
    if not keys:
        return
    if pg.enabled():
        await pg_blobs.forget_uploads(keys, min_age_s)
        return
    ch = ch or _default_client()
    cutoff_ms = await _cutoff_ms(min_age_s, ch)
    # The keys a row holds are read, then left out by value: a replicated table refuses
    # a subquery in a mutation. An end user's write landing after the read brings an
    # upload record younger than the cutoff, which the delete keeps.
    with sequential_reads():
        _, held = await _named(keys, ch)
    for part in chunks([k for k in keys if k not in held]):
        await ch.execute(
            f"DELETE FROM {UPLOADS} WHERE {_IN_KEYS} AND {_OLDER_THAN_CUTOFF}",
            params={"keys": part, "cutoff_ms": cutoff_ms},
        )


async def _locations(where: str, params: dict[str, object], ch: _CHClient) -> set[str]:
    rows = await ch.query_all(
        f"SELECT DISTINCT location FROM {TABLE} WHERE {where} AND location != ''", params=params
    )
    return {str(r["location"]) for r in rows}


async def namespaces(
    after: tuple[str, str], limit: int, *, org: str = "", ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """Up to `limit` (org, namespace) pairs holding originals, in key order after
    `after`, of `org` alone when named: the sweep and the move to the bucket walk
    them one namespace at a time."""
    if pg.enabled():
        return await pg_blobs.namespaces(after, limit, org)
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT DISTINCT org, namespace FROM {TABLE} "
        "WHERE (org, namespace) > ({org:String}, {ns:String}) "
        + ("AND org = {only:String} " if org else "")
        + "ORDER BY org, namespace LIMIT {lim:UInt32}",
        params={"org": after[0], "ns": after[1], "only": org, "lim": int(limit)},
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


@dataclass(frozen=True)
class Unreferenced:
    shas: list[str]  # the page's originals nothing needs, in key order
    after: str  # the sha the next page starts after; '' once the namespace ended


async def unreferenced(
    org: str,
    namespace: str,
    min_age_s: int,
    limit: int,
    *,
    after: str = "",
    ch: _CHClient | None = None,
) -> Unreferenced:
    """One page of the namespace's originals, in order after `after`, that no live
    document names (as its original or as its extraction artifact), no unexpired upload,
    open ingestion or open archive import job (`archive_imports.ARCHIVE_HELD_SQL`, in both
    modes, released when the job ends or stalls) needs, and nothing has written for
    `min_age_s`: those of deleted and re-uploaded documents, of documents retention
    removed, and of uploads never ingested. Under the Postgres authority the uploads and
    the ingestion jobs are Postgres's, so this reads neither (`HELD_SQL`), and the sweep
    also spares what unpublished commits and open jobs name (`owed_originals`, read before
    this) and what unexpired uploads hold (`uploads_holding`, read after this); the page
    is `limit` catalog candidates, of which those ClickHouse names (read sequentially
    consistent, so a row published since the first read is seen here) are left out: a
    page may hold none, and the next starts after its last candidate."""
    ch = ch or _default_client()
    if pg.enabled():
        page = await pg_blobs.candidates(org, namespace, after, min_age_s, limit)
        named = await _held_by_clickhouse(org, namespace, page, ch) if page else set()
        shas = [sha for sha in page if sha not in named]
        return Unreferenced(shas, page[-1] if len(page) == limit else "")
    rows = await ch.query_all(
        f"""
            SELECT toString(sha256) AS sha
            FROM {TABLE}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND sha256 > {{after:String}}
              AND toString(sha256) NOT IN (
                  SELECT arrayJoin([blob_path, artifact_sha256]) FROM loom.documents FINAL
                  WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {LIVE_ORIGINAL_SQL}
              )
              AND toString(sha256) NOT IN ({HELD_SQL})
              AND toString(sha256) NOT IN ({ARCHIVE_HELD_SQL})
            GROUP BY sha256
            HAVING max(created_at) < now64(3) - INTERVAL {{age:UInt32}} SECOND
            ORDER BY sha256
            LIMIT {{lim:UInt32}}
            """,
        params={
            "org": org,
            "ns": namespace,
            "after": after,
            "age": int(min_age_s),
            "lim": int(limit),
        },
    )
    shas = [str(r["sha"]) for r in rows]
    return Unreferenced(shas, shas[-1] if len(shas) == limit else "")


async def owed_originals(org: str, namespace: str) -> set[str]:
    """Under the Postgres authority, the originals named by live documents of commits
    ClickHouse has not received yet (owed, or parked): needed, though no loom.documents
    row names them yet. Read before the ClickHouse read it amends, so a row published in
    between is read there. Filtered in Python: their number is not bounded."""
    if not pg.enabled():
        return set()
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_originals(org, namespace)


async def uploads_holding(org: str, namespace: str, shas: list[str]) -> set[str]:
    """Under the Postgres authority, which of `shas` the namespace's unexpired uploads hold:
    there `unreferenced` and `needed` leave the uploads out, and a page's shas are bound
    into Postgres, never the uploads' into ClickHouse."""
    if not pg.enabled():
        return set()
    from server.knowledge.store import pg_uploads

    return await pg_uploads.held_among(org, namespace, shas)


async def _named(
    keys: list[tuple[str, str, str]], ch: _CHClient
) -> tuple[set[str], set[tuple[str, str, str]]]:
    """The locations every row of `keys` (their org, namespace and sha256, the
    table's sort key) names, replaced rows not yet merged included, so no object
    a row can still be read from counts as unnamed; and the keys some row holds.
    Under the Postgres authority, their catalog rows'."""
    if pg.enabled():
        located = await pg_blobs.located(keys)
        return set(located.values()), set(located)
    return await named_in_clickhouse(keys, ch)


async def named_in_clickhouse(
    keys: list[tuple[str, str, str]], ch: _CHClient
) -> tuple[set[str], set[tuple[str, str, str]]]:
    """`_named` over this table's rows, in either mode."""
    rows: list[dict[str, Any]] = []
    for part in chunks(keys):
        rows += await ch.query_all(
            f"SELECT DISTINCT location, org, namespace, toString(sha256) AS sha FROM {TABLE} "
            f"WHERE {_IN_KEYS}",
            params={"keys": part},
        )
    held = {(str(r["org"]), str(r["namespace"]), str(r["sha"])) for r in rows}
    return {str(r["location"]) for r in rows}, held


@dataclass(frozen=True)
class Unnamed:
    keys: list[str]  # objects no row names, old enough to delete
    # Among them, the (org, namespace, sha256) no row holds at all: their upload
    # records may go once their prefix lists empty (rare: a write whose row never
    # landed, or a delete the store refused).
    orphans: list[tuple[str, str, str]]
    after: str  # the key the next page starts after; '' at the end of the bucket


async def unnamed_objects(
    start_after: str, limit: int, min_age_s: int, *, ch: _CHClient | None = None
) -> Unnamed:
    """One page of the bucket's originals, the `limit` keys after `start_after`:
    the keys of objects that no row names and that are at least `min_age_s` old
    by the store's own clock (an object is written before its row), and the
    originals among them no row holds at all. A key that is not an original's
    is left out."""
    ch = ch or _default_client()
    bucket = settings.document_s3_bucket
    page = await objects.list_page(
        bucket, objects.root_prefix(), start_after=start_after, max_keys=limit
    )
    # The clock that stamped them. `Date` and `LastModified` are both cut to whole
    # seconds, so an age is right to about a second either way, far inside the
    # min-age floor's margin.
    cutoff = page.at - timedelta(seconds=min_age_s)
    scoped = [(o, objects.scope_of(o.key)) for o in page.objects]
    old = [(o.key, sk) for o, sk in scoped if sk is not None and o.modified < cutoff]
    stale: list[str] = []
    orphans: set[tuple[str, str, str]] = set()
    if old:
        # Sequential: a replica behind a row just written would call its object
        # unnamed, and this read alone decides a delete the age bound does not cover.
        with sequential_reads():
            named, held = await _named(sorted({sk for _, sk in old}), ch)
        for k, sk in old:
            if objects.Location(bucket, k).uri() not in named:
                stale.append(k)
                if sk not in held:
                    orphans.add(sk)
    after = page.objects[-1].key if page.more and page.objects else ""
    return Unnamed(stale, sorted(orphans), after)


@dataclass(frozen=True)
class KeyPage:
    rows: list[dict[str, Any]]
    last: tuple[str, ...] | None  # the page's last key; None once the table ended


# A sort key's columns in order. Each binds `a_<column>` for the key a page starts after
# and `z_<column>` for its last.
_BLOB_KEY = ("org", "namespace", "sha256")
_UPLOAD_KEY = ("org", "user_id", "namespace", "sha256")


def _past(key: Sequence[str], side: str) -> str:
    """The keys after the bound key `a_*` (`side` 'a') or up to and including `z_*` ('z'),
    column by column so ClickHouse's key analysis skips what lies outside them (it does
    not read a tuple comparison)."""
    strict, last = (">", ">") if side == "a" else ("<", "<=")
    *outer, col = key
    sql = f"{col} {last} {{{side}_{col}:String}}"
    for col in reversed(outer):
        bound = f"{{{side}_{col}:String}}"
        sql = f"({col} {strict} {bound} OR ({col} = {bound} AND {sql}))"
    return sql


async def _key_page(
    table: str,
    key: Sequence[str],
    after: Sequence[str],
    limit: int,
    ch: _CHClient,
    *,
    select: str,
    tail: str,
    where: str = "",
    params: dict[str, Any] | None = None,
) -> KeyPage:
    """One page of `table` in its key order after the key `after`, reading no data. The
    keys of the next `limit` rows are read first, in key order on one thread, so a page
    reads about its own rows however many the table holds (an aggregate over the rest of
    the table with a LIMIT reads all of it); then `select` and the clauses `tail` run
    within the key range from `after` to the page's last key."""
    columns = ", ".join(key)
    last_key = ", ".join("toString(sha256)" if col == "sha256" else col for col in key)
    scope = f"{where} AND " if where else ""
    start = {f"a_{col}": v for col, v in zip(key, after, strict=True)}
    last = await ch.query_one(
        f"SELECT count() AS n, max(({last_key})) AS last FROM ("
        f"SELECT {columns} FROM {table} WHERE {scope}{_past(key, 'a')} "
        f"ORDER BY {columns} LIMIT {{lim:UInt32}}) "
        "SETTINGS max_threads = 1",
        params={**start, "lim": int(limit)},
    )
    if not last or not int(last["n"]):
        return KeyPage([], None)
    upper = tuple(str(v) for v in last["last"])
    end = {f"z_{col}": v for col, v in zip(key, upper, strict=True)}
    rows = await ch.query_all(
        f"SELECT {select} FROM {table} "
        f"WHERE {scope}org >= {{a_org:String}} AND org <= {{z_org:String}} "
        f"AND {_past(key, 'a')} AND {_past(key, 'z')} {tail}",
        params={**start, **end, **(params or {})},
    )
    return KeyPage(rows, upper if int(last["n"]) == limit else None)


@dataclass(frozen=True)
class BytesPage:
    # The page's keys whose bytes no catalog row holds them by (none, or one naming an
    # object) and nothing wrote for `min_age_s`: (org, namespace, sha256), in key order.
    unnamed: list[tuple[str, str, str]]
    after: tuple[str, str, str] | None  # the key the next page starts after; None at the end


async def unnamed_bytes(
    after: tuple[str, str, str], limit: int, min_age_s: int, *, ch: _CHClient | None = None
) -> BytesPage:
    """Under the Postgres authority, one page of the ClickHouse bytes rows (`location`
    '') after the key `after`, across namespaces in key order (`_key_page`): the keys of
    the next `limit` rows (a key with versions not yet merged takes a row for each), and
    of them those whose catalog row is gone or names an object, older than `min_age_s` on
    the ClickHouse clock. A move to the bucket leaves them, and so does a write whose
    catalog row never landed."""
    page = await _key_page(
        TABLE,
        _BLOB_KEY,
        after,
        limit,
        ch or _default_client(),
        select="org, namespace, toString(sha256) AS sha",
        tail="GROUP BY org, namespace, sha256 "
        "HAVING max(created_at) < now64(3) - INTERVAL {age:UInt32} SECOND "
        "ORDER BY org, namespace, sha256",
        where="location = ''",
        params={"age": int(min_age_s)},
    )
    old = [(str(r["org"]), str(r["namespace"]), str(r["sha"])) for r in page.rows]
    located = await pg_blobs.located(old)
    # A key Postgres cannot store has no catalog row to tell: the frozen rows' erasure
    # steps reach it.
    unnamed = [k for k in old if pg_blobs.storable(*k) and (k not in located or located[k])]
    nxt = (page.last[0], page.last[1], page.last[2]) if page.last else None
    return BytesPage(unnamed, nxt)


async def free_bytes(
    keys: list[tuple[str, str, str]], min_age_s: int, *, ch: _CHClient | None = None
) -> None:
    """Delete the bytes rows of `keys` written at least `min_age_s` ago on the ClickHouse
    clock, so a re-upload since the walk's read keeps its row: one lightweight delete for
    as many keys as one parameter carries (`ch_params.chunks`), bound by value as a
    replicated table refuses a subquery in a mutation."""
    if not keys:
        return
    ch = ch or _default_client()
    cutoff_ms = await _cutoff_ms(min_age_s, ch)
    for part in chunks(keys):
        await ch.execute(
            f"DELETE FROM {TABLE} WHERE {_IN_KEYS} AND location = '' AND {_OLDER_THAN_CUTOFF}",
            params={"keys": part, "cutoff_ms": cutoff_ms},
        )


# ---- the first boot's copy under the Postgres authority (server/knowledge/app/blobs_boot.py)


async def catalog_page(
    after: tuple[str, str, str], limit: int, *, ch: _CHClient | None = None
) -> KeyPage:
    """One page of this table for the copy into Postgres (`_key_page`): each key of the
    next `limit` rows after the key `after`, with its newest size and location and its
    newest `created_at`."""
    return await _key_page(
        TABLE,
        _BLOB_KEY,
        after,
        limit,
        ch or _default_client(),
        select="org, namespace, toString(sha256) AS sha, argMax(size, created_at) AS size, "
        "argMax(location, created_at) AS location, max(created_at) AS written_at",
        tail="GROUP BY org, namespace, sha256 ORDER BY org, namespace, sha256",
    )


async def uploads_page(
    after: tuple[str, str, str, str], limit: int, *, ch: _CHClient | None = None
) -> KeyPage:
    """One page of `loom.blob_uploads` for the copy into Postgres, in its key order (org,
    user_id, namespace, sha256; `_key_page`): one row per user, original and location of
    the next `limit` rows after `after`, with its newest `created_at`."""
    return await _key_page(
        UPLOADS,
        _UPLOAD_KEY,
        after,
        limit,
        ch or _default_client(),
        select="org, user_id, namespace, toString(sha256) AS sha, location, "
        "max(created_at) AS created_at",
        tail="GROUP BY org, user_id, namespace, sha256, location "
        "ORDER BY org, user_id, namespace, sha256, location",
    )


async def bytes_held(
    keys: list[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str, str]]:
    """Of `keys`, those a bytes row of this table holds (`location` ''), read sequentially
    consistent."""
    ch = ch or _default_client()
    found: set[tuple[str, str, str]] = set()
    with sequential_reads():
        for part in chunks(keys):
            rows = await ch.query_all(
                f"SELECT DISTINCT org, namespace, toString(sha256) AS sha FROM {TABLE} "
                f"WHERE {_IN_KEYS} AND location = ''",
                params={"keys": part},
            )
            found |= {(str(r["org"]), str(r["namespace"]), str(r["sha"])) for r in rows}
    return found
