"""The one-time steps `heads_copied:document_catalog` and `heads_copied:document_uploaders`
of the first boot under the Postgres authority (`boot.MODE_STEPS`,
`server/core/mode_steps.py`).

Under the Postgres authority an original's catalog row and its upload records are
Postgres rows (`server/knowledge/store/pg_blobs.py`), and ClickHouse keeps only the bytes
of the originals held there. The first step walks loom.document_blobs in key order and
writes each key's newest size, location and time to loom.document_catalog; the second
walks loom.blob_uploads and writes one row per user, original and location, with its
newest time, to loom.document_uploaders. A row holding text Postgres cannot store is left
in ClickHouse and counted in the log.

Neither clears anything. Under the Postgres authority no request reads the copied rows
again; the erasure steps still delete them there, and a Postgres restore to before a step
passed copies them again at the next boot. The bytes rows of the keys whose newest row
names an object (a move no merge had folded yet) are the sweep's (`blobs.unnamed_bytes`).

Both copy the rows of an unfinished erasure's scope too, an abandoned one's included: the
resumed saga deletes them in Postgres, and a user's erasure finds the originals they
uploaded by their Postgres upload records, so a copy that left those out would leave the
originals to the sweep's age instead.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from server.core import mode_steps
from server.core.datetimes import as_aware_utc
from server.erasure.domain.scopes import Unfinished
from server.knowledge.store import blobs, pg_blobs

log = logging.getLogger("loom.knowledge.blobs_boot")

# Rows per page: a page is two ClickHouse reads and one Postgres transaction.
_PAGE = 1000  # not a setting: a one-time copy's page


def _key(after: Any, width: int) -> tuple[str, ...]:
    """The cursor a page left: JSON text inside the jsonb cursor, since jsonb refuses the
    escape of a NUL a key may hold."""
    return tuple(json.loads(after)) if after else ("",) * width


def _cursor(last: tuple[str, ...] | None) -> str | None:
    return None if last is None else json.dumps(list(last))


def catalog_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:document_catalog`: each key of loom.document_blobs, its newest row."""
    del unfinished  # copied too: see the module's docstring

    async def page(after: Any) -> mode_steps.Page:
        start = _key(after, 3)
        read = await blobs.catalog_page((start[0], start[1], start[2]), _PAGE, ch=ch)
        rows = [
            (
                str(r["org"]),
                str(r["namespace"]),
                str(r["sha"]),
                int(r["size"]),
                str(r["location"]),
                as_aware_utc(r["written_at"]),
            )
            for r in read.rows
        ]
        kept = [r for r in rows if pg_blobs.storable(r[0], r[1], r[2], r[4])]
        if len(kept) < len(rows):
            log.warning(
                "document catalog copy: %d original(s) Postgres cannot store left in ClickHouse",
                len(rows) - len(kept),
            )

        async def insert(conn: Any) -> int:
            return await pg_blobs.copy_catalog(conn, kept)

        return mode_steps.Page(insert, _cursor(read.last))

    return mode_steps.Step(page)


def uploaders_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:document_uploaders`: each user, original and location of
    loom.blob_uploads, its newest record."""
    del unfinished  # copied too: see the module's docstring

    async def page(after: Any) -> mode_steps.Page:
        start = _key(after, 4)
        read = await blobs.uploads_page((start[0], start[1], start[2], start[3]), _PAGE, ch=ch)
        rows = [
            (
                str(r["org"]),
                str(r["user_id"]),
                str(r["namespace"]),
                str(r["sha"]),
                str(r["location"]),
                as_aware_utc(r["created_at"]),
            )
            for r in read.rows
        ]
        kept = [r for r in rows if pg_blobs.storable(*r[:5])]
        if len(kept) < len(rows):
            log.warning(
                "upload records copy: %d record(s) Postgres cannot store left in ClickHouse",
                len(rows) - len(kept),
            )

        async def insert(conn: Any) -> int:
            return await pg_blobs.copy_uploaders(conn, kept)

        return mode_steps.Page(insert, _cursor(read.last))

    return mode_steps.Step(page)
