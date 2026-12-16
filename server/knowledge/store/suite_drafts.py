"""Repository for loom.knowledge_suite_drafts: one row per draft case a writer filed for
a regression suite, and one more per dismissal (docs/architecture/regression-suites.md).

A row is only inserted. A draft is pending while no row of its id is a dismissal (a row
whose `content` is empty) and no revision of its suite holds its id: each read derives
that from the draft's rows and the `case_ids` of `loom.knowledge_suites`, so a publish
that takes a draft writes no row here. No stamp decides the state: a draft and its
dismissal may be written through replicas whose clocks differ. Only `pending` selects
`content`, the column that holds the draft's text; `pending_counts`, `pending_suites`
and `pending_ids` test whether it is empty, which reads the column's sizes and not its
text.

Under the Postgres authority the drafts live in Postgres alone
(`server/knowledge/app/suite_stores.py`)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.suites import MAX_PENDING_DRAFTS

_SCOPE = "org = {org:String} AND namespace = {ns:String}"
_ONE_SUITE = _SCOPE + " AND suite = {suite:String}"
# Pending drafts one read serves: the ceiling, and the drafts filed at once that passed
# it. A suite never holds more pending drafts than a few above the ceiling.
MAX_SERVED = 2 * MAX_PENDING_DRAFTS  # not a setting: follows the ceiling


def _pending(where: str, *, columns: str = "", text: str = "", narrowed: str = "") -> str:
    """The pending drafts of the suites under `where`, as `suite, case_id` and
    `columns`: each draft none of whose rows is a dismissal, less the ids any revision
    of its suite holds. `text` adds aggregates over the draft's rows, and `narrowed` a
    filter on them."""
    return (
        f"SELECT suite, case_id{columns} FROM ("
        f"SELECT suite, case_id, max(empty(content)) AS dismissed{text} "
        f"FROM loom.knowledge_suite_drafts WHERE {where}{narrowed} GROUP BY suite, case_id) "
        "WHERE NOT dismissed AND (suite, case_id) NOT IN ("
        f"SELECT suite, arrayJoin(case_ids) FROM loom.knowledge_suites WHERE {where})"
    )


async def insert_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write drafts or dismissals, committed before it returns (the next read must see
    them)."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.knowledge_suite_drafts",
        rows,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def pending(
    org: str,
    namespace: str,
    suite: str,
    case_ids: Sequence[str] | None = None,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The suite's pending drafts, oldest first, or those of them `case_ids` names: each
    with its id, its case as stored (`content`), who filed it and when."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "suite": suite, "lim": MAX_SERVED}
    narrowed = ""
    if case_ids is not None:
        narrowed = " AND case_id IN {ids:Array(String)}"
        params["ids"] = list(case_ids)
    rows: list[dict[str, Any]] = await ch.query_all(
        _pending(
            _ONE_SUITE,
            columns=", draft.1 AS content, draft.2 AS drafted_by, draft.3 AS drafted_at",
            # The draft's own row: the one row of its id that holds content.
            text=", argMin((content, drafted_by, drafted_at), empty(content)) AS draft",
            narrowed=narrowed,
        )
        + " ORDER BY drafted_at, case_id LIMIT {lim:UInt32}",
        params=params,
    )
    return rows


async def pending_counts(
    org: str, namespace: str, suite: str = "", *, ch: _CHClient | None = None
) -> dict[str, int]:
    """How many pending drafts each suite of the namespace holds, or `suite` alone; a
    suite with none has no entry. One statement, and no draft text."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if suite:
        params["suite"] = suite
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT suite, count() AS pending FROM ("
        + _pending(_ONE_SUITE if suite else _SCOPE)
        + ") GROUP BY suite",
        params=params,
    )
    return {str(r["suite"]): int(r["pending"]) for r in rows}


async def pending_suites(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The suites of the namespace that hold a pending draft, at most `limit`: the suite
    whose oldest pending draft was filed first leads, then by name. Each row holds the
    suite's name (`suite`), how many pending drafts it holds (`pending`), when the oldest
    of them was filed (`oldest_at`) and how many such suites the namespace has (`total`).
    One statement, and no draft text."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT suite, pending, oldest_at, count() OVER () AS total FROM ("
        "SELECT suite, count() AS pending, min(filed_at) AS oldest_at FROM ("
        # Not `drafted_at`: an aggregate under its column's name would shadow the column.
        + _pending(_SCOPE, columns=", filed_at", text=", min(drafted_at) AS filed_at")
        + ") GROUP BY suite) ORDER BY oldest_at, suite LIMIT {lim:UInt32}",
        params={"org": org, "ns": namespace, "lim": limit},
    )
    return rows


async def pending_ids(
    org: str, namespace: str, suite: str, case_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The ids of `case_ids` that are pending drafts of the suite, sorted. No draft
    text."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        _pending(_ONE_SUITE, narrowed=" AND case_id IN {ids:Array(String)}") + " ORDER BY case_id",
        params={"org": org, "ns": namespace, "suite": suite, "ids": list(case_ids)},
    )
    return [str(r["case_id"]) for r in rows]
