"""The request markers of document sources: one row per source a sync request waits on
that no turn has started for, in the erased sync-state table under the source's own
`(org, namespace)`. A marker holds no content: its key names the source, its value is
`pending` or empty, its detail is always empty. The request itself is `requested_at` in
the source's sync state; a lost marker costs latency, never a sync.
"""

from __future__ import annotations

from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.code_index_state"
PREFIX = "knowledge_source_request:"
PAGE_SIZE = 1000  # not a setting: a bound on one scan
PENDING = "pending"


def key(name: str) -> str:
    return PREFIX + name


async def read(org: str, namespace: str, name: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the source's marker reads `pending`."""
    row = await (ch or _default_client()).query_one(
        f"SELECT state_value FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND state_key = {key:String} LIMIT 1",
        params={"org": org, "ns": namespace, "key": key(name)},
    )
    return bool(row and row["state_value"] == PENDING)


async def write(
    org: str, namespace: str, name: str, *, pending: bool, ch: _CHClient | None = None
) -> None:
    """A full version row; the namespace's sources lease serializes its writers."""
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": key(name),
                "state_value": PENDING if pending else "",
                "detail": "",
            }
        ],
    )


async def page(
    after: tuple[str, str, str], *, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """The pending markers of every org past `after`, in key order, each as (org,
    namespace, source name) like `after`: the request worker's discovery, keys only."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, state_key FROM {TABLE} FINAL "
        "PREWHERE startsWith(state_key, {prefix:String}) "
        f"WHERE state_value = '{PENDING}' "
        "AND (org, namespace, state_key) > ({org:String}, {ns:String}, {key:String}) "
        f"ORDER BY org, namespace, state_key LIMIT {PAGE_SIZE}",
        params={
            "prefix": PREFIX,
            "org": after[0],
            "ns": after[1],
            "key": key(after[2]) if after[2] else "",
        },
    )
    return [
        (str(r["org"]), str(r["namespace"]), str(r["state_key"]).removeprefix(PREFIX)) for r in rows
    ]
