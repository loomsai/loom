"""Reads of `loom.namespace_visits`: which namespaces a subject visited.

`ORDER BY (org, subject, namespace)`, so a read by subjects and namespaces is a point
range each. Visits are written by `namespace.mark_seen` under the exact subject spelling
of the token that sent it.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from server.core.repo_base import _CHClient, _default_client, query_all_sliced


async def visited(
    org: str, subjects: Sequence[str], namespaces: Collection[str], *, ch: _CHClient | None = None
) -> set[str]:
    """Those of `namespaces` that any of `subjects` (exact spellings, as visits are
    written) visited at least once, a form field's worth of namespaces a statement. No
    FINAL: every version of a row is a visit, and only whether one exists is read."""
    wanted = sorted(set(namespaces))
    subs = sorted(set(subjects))
    if not wanted or not subs:
        return set()
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT DISTINCT namespace FROM loom.namespace_visits "
        "WHERE org = {org:String} AND subject IN {subjects:Array(String)} "
        "AND namespace IN {namespaces:Array(String)} LIMIT {n:UInt32}",
        {"org": org, "subjects": subs, "namespaces": wanted, "n": len(wanted)},
        "namespaces",
    )
    return {str(r["namespace"]) for r in rows}
