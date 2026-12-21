"""Erasure statements of `loom.knowledge_source_archive_imports`: a chat source's archive
import jobs (ids, counts, channel ids and names, part hashes) and the decisions people
made on them (the deciding principal). A namespace's rows go with it. A user's name is
blanked on the decisions they made; the decision itself stays, so a confirmed job still
reads confirmed. Job rows name no person."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.ch import own_write_reads
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ, label_actors
from server.erasure.store.steps_principals import NEW_VERSION, rewrite_live_rows

TABLE = "loom.knowledge_source_archive_imports"
# `decided_by` is stored case-folded, as `label_actors` spells the user's principals.
_NAMED = "row_kind != 'job' AND decided_by IN {actors:Array(String)}"
_KEY = "namespace, source_name, job_id, row_kind"
# A version naming the user below its own key's live version.
_REPLACED = (
    f"{_NAMED} AND arrayExists(k -> (k.1, k.2, k.3, k.4) = ({_KEY}) AND version < k.5, "
    "{live:Array(Tuple(String, String, String, String, UInt64))})"
)


async def delete_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Delete every row of the namespace (or namespaces). The rows deleted."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


async def blank_by_user(org: str, spellings: Sequence[str], *, ch: _CHClient | None = None) -> int:
    """Rewrite the live decision rows naming the user with no name (`created_at` kept, so
    no job's state moves), then delete each version that still names them below its key's
    live version, read after the rewrite: one not merged away yet would otherwise keep the
    name. A decision the user makes after the rewrite is its key's live version and stays
    whole. Each bound is read from its key's rows, so a re-run binds the same values and
    finds its own pending mutation. The rows rewritten and deleted."""
    client = ch or _default_client()
    actors = label_actors(spellings)
    params = {"org": org, "actors": actors}
    n = await rewrite_live_rows(
        TABLE,
        f"org = {{org:String}} AND {_NAMED}",
        f"'' AS decided_by, {NEW_VERSION} AS version",
        params,
        client,
    )
    with own_write_reads():
        rows = await client.query_all(
            f"SELECT {_KEY}, max(version) AS version FROM {TABLE} "
            "WHERE org = {org:String} AND row_kind != 'job' "
            f"GROUP BY {_KEY} HAVING countIf(decided_by IN {{actors:Array(String)}}) > 0",
            params=params,
        )
    live = sorted(
        (
            str(r["namespace"]),
            str(r["source_name"]),
            str(r["job_id"]),
            str(r["row_kind"]),
            int(r["version"]),
        )
        for r in rows
    )
    for part in chunks(live):
        n += await delete_scoped(
            TABLE,
            org=org,
            scope_where=_REPLACED,
            params={"actors": actors, "live": part},
            ch=client,
        )
    return n
