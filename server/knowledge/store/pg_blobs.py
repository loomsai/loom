"""The document catalog under the Postgres authority: loom.document_catalog, one row per
original (org, namespace, sha256) saying where its bytes are, and loom.document_uploaders,
one row per end user and object they uploaded (`server/knowledge/store/blobs.py` branches
here). The bytes stay where they were: an object in the bucket, or with no bucket a row of
the ClickHouse table loom.document_blobs whose `location` is ''.

A row's `written_at` is its version: a re-upload restamps it, and the move to the bucket
switches `location` only while `written_at` is still the one its walk read
(`switch_to`), so a re-upload after that read wins. Every time is the Postgres clock but
the rows the first boot copied, which keep their ClickHouse times.

A read binding text Postgres cannot store answers as for no row, since no row holds it;
a write refuses it with 422 before any statement (`refuse_unstorable`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.core import pg
from server.core.errors import ValidationError

CATALOG = "loom.document_catalog"
UPLOADERS = "loom.document_uploaders"

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_VERSION_MS = "(extract(epoch FROM written_at) * 1000)::bigint"
_KEY = "org = $1 AND namespace = $2 AND sha256 = $3"
# Older than `$n` seconds on the Postgres clock.
_OLDER = "{col} < now() - make_interval(secs => ${n})"

Key = tuple[str, str, str]  # (org, namespace, sha256)


class Entry(NamedTuple):
    sha: str
    size: int
    location: str
    version_ms: int


def refuse_unstorable(**columns: str) -> None:
    """ValidationError (422) when a key column holds text Postgres cannot store."""
    for col, val in columns.items():
        if pg.unstorable(val):
            raise ValidationError(
                f"{col} holds a NUL character or a lone surrogate, which Postgres cannot store"
            )


def storable(*values: str) -> bool:
    return not pg.unstorable(list(values))


def at_ms(version_ms: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=version_ms)


async def record_upload(org: str, namespace: str, sha: str, user_id: str, location: str) -> None:
    """The user's upload of the object at `location`: a second upload of it restamps the
    row, so its age is the newest upload's."""
    await pg.execute(
        f"INSERT INTO {UPLOADERS} (org, user_id, namespace, sha256, location, created_at) "
        "VALUES ($1, $2, $3, $4, $5, now()) "
        "ON CONFLICT (org, user_id, namespace, sha256, location) "
        "DO UPDATE SET created_at = EXCLUDED.created_at",
        org,
        user_id,
        namespace,
        sha,
        location,
    )


async def put(org: str, namespace: str, sha: str, size: int, location: str) -> None:
    """The original's catalog row, written now: a re-upload restamps it."""
    await pg.execute(
        f"INSERT INTO {CATALOG} (org, namespace, sha256, size, location, written_at) "
        "VALUES ($1, $2, $3, $4, $5, now()) "
        "ON CONFLICT (org, namespace, sha256) DO UPDATE SET size = EXCLUDED.size, "
        "location = EXCLUDED.location, written_at = EXCLUDED.written_at",
        org,
        namespace,
        sha,
        size,
        location,
    )


async def locate(org: str, namespace: str, sha: str) -> Entry | None:
    """The original's catalog row, or None."""
    if not storable(org, namespace, sha):
        return None
    row = await pg.fetchrow(
        f"SELECT size, location, {_VERSION_MS} AS version_ms FROM {CATALOG} WHERE {_KEY}",
        org,
        namespace,
        sha,
    )
    if row is None:
        return None
    return Entry(sha, int(row["size"]), str(row["location"]), int(row["version_ms"]))


async def locate_many(org: str, namespace: str, shas: Sequence[str]) -> list[Entry]:
    """The catalog rows of `shas` in the namespace, in one statement."""
    held = [s for s in shas if storable(s)]
    if not held or not storable(org, namespace):
        return []
    rows = await pg.fetch(
        f"SELECT sha256, size, location, {_VERSION_MS} AS version_ms FROM {CATALOG} "
        "WHERE org = $1 AND namespace = $2 AND sha256 = ANY($3)",
        org,
        namespace,
        held,
    )
    return [
        Entry(str(r["sha256"]), int(r["size"]), str(r["location"]), int(r["version_ms"]))
        for r in rows
    ]


async def page(org: str, namespace: str, after: str, limit: int) -> list[Entry]:
    """Up to `limit` of the namespace's catalog rows after the sha `after`, in key order."""
    if not storable(org, namespace, after):
        return []
    rows = await pg.fetch(
        f"SELECT sha256, size, location, {_VERSION_MS} AS version_ms FROM {CATALOG} "
        "WHERE org = $1 AND namespace = $2 AND sha256 > $3 ORDER BY sha256 LIMIT $4",
        org,
        namespace,
        after,
        limit,
    )
    return [
        Entry(str(r["sha256"]), int(r["size"]), str(r["location"]), int(r["version_ms"]))
        for r in rows
    ]


# One namespace after another along the primary key, each found by one index probe past
# the last, so a page reads `limit` probes however many originals each namespace holds.
_NAMESPACES = """
WITH RECURSIVE ns AS (
    (SELECT org, namespace FROM {table}
     WHERE (org, namespace) > ($1, $2){only}
     ORDER BY org, namespace LIMIT 1)
    UNION ALL
    SELECT n.org, n.namespace FROM ns, LATERAL (
        SELECT org, namespace FROM {table} c
        WHERE (c.org, c.namespace) > (ns.org, ns.namespace){only}
        ORDER BY c.org, c.namespace LIMIT 1
    ) n
)
SELECT org, namespace FROM ns LIMIT $3
"""


async def namespaces(after: tuple[str, str], limit: int, org: str = "") -> list[tuple[str, str]]:
    """Up to `limit` (org, namespace) pairs holding catalog rows after `after`, of `org`
    alone when named."""
    if not storable(*after, org):
        return []
    if org:
        sql = _NAMESPACES.format(table=CATALOG, only=" AND org = $4")
        rows = await pg.fetch(sql, after[0], after[1], limit, org)
    else:
        rows = await pg.fetch(_NAMESPACES.format(table=CATALOG, only=""), after[0], after[1], limit)
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def switch_to(key: Key, version_ms: int, location: str) -> bool:
    """Switch the original to the object at `location` while its row still holds the bytes
    in ClickHouse at the version the walk read; whether it did. A re-upload since then
    restamped the row, and the switch writes nothing."""
    status = await pg.execute(
        f"UPDATE {CATALOG} SET location = $4 WHERE {_KEY} AND location = '' AND written_at = $5",
        *key,
        location,
        at_ms(version_ms),
    )
    return status.split()[-1] != "0"


async def row_names(key: Key, location: str) -> bool:
    """Whether the original's row names the object at `location`."""
    if not storable(*key):
        return False
    row = await pg.fetchrow(
        f"SELECT 1 FROM {CATALOG} WHERE {_KEY} AND location = $4", *key, location
    )
    return row is not None


async def unwrite(key: Key, location: str) -> None:
    """Delete the original's row while it names the object at `location`."""
    if storable(*key):
        await pg.execute(f"DELETE FROM {CATALOG} WHERE {_KEY} AND location = $4", *key, location)


class Deleted(NamedTuple):
    gone: list[tuple[str, str]]  # (sha, location) of the rows deleted
    kept: int  # rows naming an object it may not delete


async def delete(
    org: str, namespace: str, shas: Sequence[str], min_age_s: int, mine: str
) -> Deleted:
    """Delete in one transaction the catalog rows of `shas` written at least `min_age_s`
    ago that hold their bytes in ClickHouse or name an object under `mine` (the configured
    bucket's `s3://<bucket>/`, '' for none), and count those under the age bound naming
    any other object, which stay."""
    if not storable(org, namespace):
        return Deleted([], 0)
    shas = [s for s in shas if storable(s)]
    aged = f" AND {_OLDER.format(col='written_at', n=5)}" if min_age_s > 0 else ""
    reachable = "(location = '' OR ($4 <> '' AND starts_with(location, $4)))"
    args: list[Any] = [org, namespace, shas, mine]
    if min_age_s > 0:
        args.append(float(min_age_s))
    async with pg.transaction() as conn:
        rows = await conn.fetch(
            f"DELETE FROM {CATALOG} WHERE org = $1 AND namespace = $2 AND sha256 = ANY($3)"
            f"{aged} AND {reachable} RETURNING sha256, location",
            *args,
        )
        kept = await conn.fetchval(
            f"SELECT count(*) FROM {CATALOG} WHERE org = $1 AND namespace = $2 "
            f"AND sha256 = ANY($3){aged} AND NOT {reachable}",
            *args,
        )
    return Deleted([(str(r["sha256"]), str(r["location"])) for r in rows], int(kept or 0))


async def delete_uploads(org: str, namespace: str, shas: Sequence[str], min_age_s: int) -> None:
    """The upload records of `shas`, those at least `min_age_s` old: a younger one may be a
    re-upload's, written just before its bytes."""
    if not storable(org, namespace):
        return
    aged = f" AND {_OLDER.format(col='created_at', n=4)}" if min_age_s > 0 else ""
    args: list[Any] = [org, namespace, [s for s in shas if storable(s)]]
    if min_age_s > 0:
        args.append(float(min_age_s))
    await pg.execute(
        f"DELETE FROM {UPLOADERS} WHERE org = $1 AND namespace = $2 AND sha256 = ANY($3){aged}",
        *args,
    )


def _columns(keys: Sequence[Key]) -> list[list[str]]:
    held = [k for k in keys if storable(*k)]
    return [[k[0] for k in held], [k[1] for k in held], [k[2] for k in held]]


_IN_KEYS = "(org, namespace, sha256) IN (SELECT * FROM unnest($1::text[], $2::text[], $3::text[]))"


async def forget_uploads(keys: Sequence[Key], min_age_s: int) -> None:
    """The upload records of `keys` at least `min_age_s` old whose original no catalog row
    holds, in one statement: a write landing meanwhile brings a younger record, or a row."""
    columns = _columns(keys)
    if not columns[0]:
        return
    await pg.execute(
        f"DELETE FROM {UPLOADERS} u WHERE {_IN_KEYS} "
        f"AND {_OLDER.format(col='created_at', n=4)} AND NOT EXISTS (SELECT 1 FROM {CATALOG} c "
        "WHERE c.org = u.org AND c.namespace = u.namespace AND c.sha256 = u.sha256)",
        *columns,
        float(min_age_s),
    )


async def located(keys: Sequence[Key]) -> dict[Key, str]:
    """The catalog rows of `keys`, each key's location, in one statement."""
    columns = _columns(keys)
    if not columns[0]:
        return {}
    rows = await pg.fetch(
        f"SELECT org, namespace, sha256, location FROM {CATALOG} WHERE {_IN_KEYS}", *columns
    )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["sha256"])): str(r["location"]) for r in rows
    }


async def candidates(org: str, namespace: str, after: str, min_age_s: int, limit: int) -> list[str]:
    """Up to `limit` shas of the namespace's catalog rows after `after`, in key order, that
    nothing has written for `min_age_s`."""
    if not storable(org, namespace, after):
        return []
    rows = await pg.fetch(
        f"SELECT sha256 FROM {CATALOG} WHERE org = $1 AND namespace = $2 AND sha256 > $3 "
        f"AND {_OLDER.format(col='written_at', n=5)} ORDER BY sha256 LIMIT $4",
        org,
        namespace,
        after,
        limit,
        float(min_age_s),
    )
    return [str(r["sha256"]) for r in rows]


# ---- the first boot's copy (server/knowledge/app/blobs_boot.py)


async def copy_catalog(conn: Any, rows: Sequence[tuple[str, str, str, int, str, datetime]]) -> int:
    """Catalog rows (org, namespace, sha, size, location, written_at) Postgres does not
    hold yet: a row a write made since the copy began is newer, and kept."""
    if not rows:
        return 0
    columns = [list(c) for c in zip(*rows, strict=True)]
    inserted = await conn.fetch(
        f"INSERT INTO {CATALOG} (org, namespace, sha256, size, location, written_at) "
        "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::bigint[], $5::text[], "
        "$6::timestamptz[]) ON CONFLICT (org, namespace, sha256) DO NOTHING RETURNING 1",
        *columns,
    )
    return len(inserted)


async def copy_uploaders(
    conn: Any, rows: Sequence[tuple[str, str, str, str, str, datetime]]
) -> int:
    """Upload records (org, user_id, namespace, sha, location, created_at) Postgres does
    not hold yet."""
    if not rows:
        return 0
    columns = [list(c) for c in zip(*rows, strict=True)]
    inserted = await conn.fetch(
        f"INSERT INTO {UPLOADERS} (org, user_id, namespace, sha256, location, created_at) "
        "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], "
        "$6::timestamptz[]) ON CONFLICT (org, user_id, namespace, sha256, location) "
        "DO NOTHING RETURNING 1",
        *columns,
    )
    return len(inserted)


# ---- `loom reconcile --restored postgres` (server/knowledge/app/originals_restore.py)


async def held_page(after: Key, limit: int) -> list[tuple[str, str, Entry]]:
    """Up to `limit` catalog rows after the key `after` holding their bytes in ClickHouse,
    across namespaces in key order, each as (org, namespace, Entry)."""
    rows = await pg.fetch(
        f"SELECT org, namespace, sha256, size, location, {_VERSION_MS} AS version_ms "
        f"FROM {CATALOG} WHERE (org, namespace, sha256) > ($1, $2, $3) AND location = '' "
        "ORDER BY org, namespace, sha256 LIMIT $4",
        *after,
        limit,
    )
    return [
        (
            str(r["org"]),
            str(r["namespace"]),
            Entry(str(r["sha256"]), int(r["size"]), "", int(r["version_ms"])),
        )
        for r in rows
    ]
