"""A namespace's regression suites read from and written to the store that holds them.

Under the ClickHouse authority every read and write is ClickHouse's, as the stores in
`server/knowledge/store/suites.py`, `suite_results.py` and `suite_drafts.py` have them.
Under the Postgres authority every read and write is Postgres's alone
(`server/knowledge/store/pg_suites.py`). A write runs one Postgres transaction holding
the namespace's lock (`writing`): exclusive for a publish, shared for a result set, a
draft or a dismissal, which do not wait for each other. An erasure takes the lock
exclusive, so no write commits beside it (docs/architecture/rolling-upgrades.md, "The
regression suites in Postgres").
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient
from server.knowledge.domain.suites import PG_TABLES, Case, parse_case
from server.knowledge.store import pg_suites, suite_drafts, suite_results
from server.knowledge.store import suites as suites_repo

_HEAD = ("memory_keys", "memory_key_prefixes", "case_kinds", "written_by", "written_at")
_SELECTION = ("memory_keys", "memory_key_prefixes")


def _plain(row: Any) -> dict[str, Any]:
    """A Postgres row as ClickHouse answers it: every time naive UTC, every array a list."""
    out = dict(row)
    for k, v in out.items():
        if isinstance(v, datetime):
            out[k] = to_naive_utc(v)
        elif isinstance(v, tuple):
            out[k] = list(v)
    return out


async def _pg_heads(
    org: str,
    namespace: str,
    columns: tuple[str, ...],
    *,
    suite: str = "",
    revision: int = 0,
    conn: Any | None,
) -> list[dict[str, Any]]:
    rows = await pg_suites.heads(org, namespace, columns, suite=suite, revision=revision, conn=conn)
    return [_plain(r) for r in rows]


async def heads(org: str, namespace: str, *, conn: Any | None = None) -> list[dict[str, Any]]:
    """`suites.heads` in the store that holds the suites."""
    if not pg.enabled():
        return await suites_repo.heads(org, namespace)
    return await _pg_heads(org, namespace, _HEAD, conn=conn)


async def selections(
    org: str, namespace: str, *, conn: Any | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`suites.selections` in the store that holds the suites."""
    if not pg.enabled():
        return await suites_repo.selections(org, namespace, ch=ch)
    return await _pg_heads(org, namespace, _SELECTION, conn=conn)


async def heads_with_ids(
    org: str, namespace: str, suite: str = "", *, conn: Any | None = None
) -> list[dict[str, Any]]:
    """`suites.heads_with_ids` in the store that holds the suites."""
    if not pg.enabled():
        return await suites_repo.heads_with_ids(org, namespace, suite)
    return await _pg_heads(org, namespace, (*_HEAD, "case_ids"), suite=suite, conn=conn)


async def head(
    org: str, namespace: str, suite: str, revision: int = 0, *, conn: Any | None = None
) -> dict[str, Any] | None:
    """`suites.head` in the store that holds the suites."""
    if not pg.enabled():
        return await suites_repo.head(org, namespace, suite, revision)
    rows = await _pg_heads(
        org, namespace, (*_HEAD, "cases"), suite=suite, revision=revision, conn=conn
    )
    if not rows or (revision and int(rows[0]["revision"]) != revision):
        return None
    return rows[0]


async def pinned_cases(
    org: str, namespace: str, revisions: dict[str, int], *, ch: _CHClient | None = None
) -> dict[str, list[Case]]:
    """`suites.pinned_cases` in the store that holds the suites, each case parsed: its
    `case_id` and `pins` alone. No read when no revision is named."""
    if not revisions:
        return {}
    if pg.enabled():
        held = await pg_suites.pinned_cases(org, namespace, revisions)
    else:
        held = await suites_repo.pinned_cases(org, namespace, revisions, ch=ch)
    return {suite: [parse_case(c) for c in cases] for suite, cases in held.items()}


# --- result sets ----------------------------------------------------------------------


async def newest_counts(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    target_kind: str,
    cases: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`suite_results.newest_counts` in the store that holds the sets."""
    if not pg.enabled():
        return await suite_results.newest_counts(
            org, namespace, keys, target_kind=target_kind, cases=cases, ch=ch
        )

    async def read(part: list[str], lim: int) -> list[dict[str, Any]]:
        rows = await pg_suites.newest_counts(org, namespace, part, target_kind, lim, cases=cases)
        return [_plain(r) for r in rows]

    return await suite_results.in_slices(keys, read)


async def sets_for(
    org: str,
    namespace: str,
    memory_key: str,
    suite: str,
    content_sha256: str,
    revision: int,
    *,
    target_kind: str,
) -> tuple[dict[str, Any] | None, bool]:
    """`suite_results.sets_for` in the store that holds the sets."""
    args = (org, namespace, memory_key, suite, content_sha256, revision)
    if not pg.enabled():
        return await suite_results.sets_for(*args, target_kind=target_kind)
    rows = await pg_suites.sets_for(*args, target_kind)
    return suite_results.split_sets([_plain(r) for r in rows], content_sha256, revision)


# --- drafts ---------------------------------------------------------------------------


async def pending(
    org: str,
    namespace: str,
    suite: str,
    case_ids: Sequence[str] | None = None,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """`suite_drafts.pending` in the store that holds the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending(org, namespace, suite, case_ids)
    lim = suite_drafts.MAX_SERVED
    rows = await pg_suites.pending(org, namespace, suite, lim, case_ids, conn=conn)
    return [_plain(r) for r in rows]


async def pending_counts(
    org: str, namespace: str, suite: str = "", *, conn: Any | None = None
) -> dict[str, int]:
    """`suite_drafts.pending_counts` in the store that holds the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending_counts(org, namespace, suite)
    return await pg_suites.pending_counts(org, namespace, suite, conn=conn)


async def pending_suites(
    org: str, namespace: str, *, limit: int, conn: Any | None = None
) -> list[dict[str, Any]]:
    """`suite_drafts.pending_suites` in the store that holds the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending_suites(org, namespace, limit=limit)
    rows = await pg_suites.pending_suites(org, namespace, limit, conn=conn)
    return [_plain(r) for r in rows]


async def pending_ids(
    org: str, namespace: str, suite: str, case_ids: Sequence[str], *, conn: Any | None = None
) -> list[str]:
    """`suite_drafts.pending_ids` in the store that holds the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending_ids(org, namespace, suite, case_ids)
    return await pg_suites.pending_ids(org, namespace, suite, case_ids, conn=conn)


# --- writes ---------------------------------------------------------------------------


class Writing:
    """A write to one namespace's suites: under the Postgres authority, its transaction
    (`conn`), which every read of the write passes on."""

    def __init__(self, org: str, namespace: str, conn: Any | None) -> None:
        self.org = org
        self.namespace = namespace
        self.conn = conn

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        ch_insert: Callable[[list[dict[str, Any]]], Awaitable[None]],
    ) -> None:
        """Insert `rows` into the ClickHouse `table` with `ch_insert`, or under the
        Postgres authority into its Postgres table in the write's transaction, each with
        a new id."""
        if self.conn is None:
            await ch_insert(rows)
            return
        rows = [{**row, "id": str(uuid.uuid4())} for row in rows]
        await pg_suites.insert(self.conn, PG_TABLES[table], rows)


@asynccontextmanager
async def writing(org: str, namespace: str, *, exclusive: bool = False) -> AsyncIterator[Writing]:
    """The block's suite write to the namespace (`Writing`): under the Postgres
    authority one transaction holding the namespace's lock, `exclusive` for a publish,
    committed when the block ends (`pg_suites.writing`)."""
    if not pg.enabled():
        yield Writing(org, namespace, None)
        return
    async with pg_suites.writing(org, namespace, exclusive=exclusive) as conn:
        yield Writing(org, namespace, conn)
