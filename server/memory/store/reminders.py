"""The reminder worker's selection, the namespaces that named a reminder inbox, and one
namespace's inbox as `curator.status` reads it. Under the Postgres authority both read
the registry's head."""

from __future__ import annotations

from server.core import pg, pg_registry
from server.core.repo_base import _CHClient, _default_client

# Keyset pages over the table's sort key, one row a namespace.
_NAMED_INBOXES_SQL = """
    SELECT org, namespace, reminder_inbox
    FROM loom.namespaces FINAL
    WHERE active AND reminder_inbox != ''
      AND (org, namespace) > ({o:String}, {n:String})
    ORDER BY org, namespace
    LIMIT {lim:UInt32}
"""


async def named_inboxes(
    after: tuple[str, str], limit: int, *, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """Up to `limit` active namespaces that named a reminder inbox, in every org, after
    the pair `after`, by org and name: each as (org, namespace, inbox). It is the
    worker's selection, the one statement of a pass that names no org."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("org", "namespace", "reminder_inbox"),
            "active AND reminder_inbox <> '' AND (org, namespace) > ($1, $2)",
            after[0],
            after[1],
            order=("org", "namespace"),
            limit=limit,
        )
    else:
        rows = await (ch or _default_client()).query_all(
            _NAMED_INBOXES_SQL, params={"o": after[0], "n": after[1], "lim": limit}
        )
    return [(str(r["org"]), str(r["namespace"]), str(r["reminder_inbox"])) for r in rows]


# One row by the table's sort key.
_INBOX_SQL = """
    SELECT reminder_inbox
    FROM loom.namespaces FINAL
    WHERE org = {org:String} AND namespace = {ns:String}
    LIMIT 1
"""


async def reminder_inbox(org: str, namespace: str, *, ch: _CHClient | None = None) -> str:
    """The reminder inbox the namespace's registry row holds; '' when it names none or
    has no row."""
    if pg.enabled():
        row = await pg_registry.row(org, namespace, ("reminder_inbox",))
    else:
        row = await (ch or _default_client()).query_one(
            _INBOX_SQL, params={"org": org, "ns": namespace}
        )
    return str(row["reminder_inbox"]) if row else ""
