"""The erasure steps over the lineage edges of mined decisions (`loom.decision_sources`,
docs/architecture/decision-lineage.md).

An edge quotes the document its decision was mined from. A namespace erasure deletes the
edges of the namespace's decisions, and stamps the edges of other namespaces' decisions
that quote its documents; a user erasure stamps the edges quoting the documents the user
wrote. A stamped edge holds no quote, flag or section and carries cause `erasure`, which
no extractor write or backfill replaces. The steps change no decision row.

A stamp rewrites each head as stored, its state and `changed_at` carried (a scrub is no
state change), at a version above every version its round read, then deletes the older
versions. Keys are chosen from every version, not the FINAL head, so a head stamped over
older text-bearing versions (a step stopped between its insert and its delete, or a
stale rewrite that landed under the stamp) is chosen again, and a resumed step finishes
it. The sort-key columns are written out here: the erasure store imports no memory
store.

A repair after an erasure completed by a build with no step for the table (`before`)
reaches only the versions numbered below its census time. A version is its writer's
clock in nanoseconds, except a rewrite's, which is the version it read + 1: a rewrite
made since the census of an edge first written before it counts as before, and is
stamped or deleted as the saga's own step would have done. Of an edge whose head is
numbered after the census, only the versions below the census are deleted.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from server.core import ch_params
from server.core.ch import own_write_reads
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped, namespaces_of, ns_list_predicate
from server.erasure.store.predicates import (
    EDGE_NS_EQ,
    EDGE_TEXT,
    NS_IN,
    PROPOSAL_NS_EQ,
    USER_DOC_EDGE_MATCH,
    USER_DOC_EDGES,
)
from server.erasure.store.scope_reads import slices_or_one_empty, user_doc_hashes

TABLE: Final = "loom.decision_sources"
PROPOSALS: Final = "loom.decision_proposals"
# not a setting: a scrubbed head is written this far above the newest version its round
# read: above any rewrite of a read head (written at read + 1) and any clock skew between
# the writers' hosts, so no stale rewrite outranks the stamp
SCRUB_MARGIN: Final = 1_000_000_000  # 1 s in ns
# not a setting: the keys one round selects; the next round takes the rest
ROUND_KEYS: Final = 100_000
# A key selected by this many rounds in a row did not take its stamp: the step fails and
# the saga runs it again.
ROUNDS_MAX: Final = 3  # not a setting: a failure bound

_KEY_COLUMNS: Final = "namespace, agent, user_id, session_id, memory_key, doc_namespace, source_uri"
_KEY: Final = f"({_KEY_COLUMNS})"
_KEYS: Final = "{keys:Array(Tuple(String, String, String, String, String, String, String))}"
_CROSS: Final = "doc_namespace IN {ns:Array(String)} AND namespace NOT IN {ns:Array(String)}"
# `USER_DOC_EDGE_MATCH` over a proposal, with the documents bound by hash.
_QUOTING_USER_DOCS: Final = (
    "(doc_user_id = {uid:String} OR cityHash64(doc_namespace, source_uri) IN {docs:Array(UInt64)})"
)
# No expression reads a column, so REPLACE shadows nothing (`steps_principals`' form). The
# speaker of an edge's outcome quote and its person keys go with the quotes.
_STAMP: Final = (
    "'[]' AS quotes, '[]' AS check_flags, '' AS section, '' AS speaker, [] AS speaker_keys,"
    " 'erasure' AS cause, {v:UInt64} AS version"
)

# The versions written before a repair's census.
_BEFORE: Final = "version < {cut:UInt64}"

Key = tuple[str, str, str, str, str, str, str]


def version_at(at: datetime) -> int:
    """The edge version of a time: its nanoseconds since the epoch. A naive time is UTC."""
    aware = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return int(aware.timestamp()) * 1_000_000_000 + aware.microsecond * 1_000


def _select(where: str) -> str:
    return f"""SELECT {_KEY_COLUMNS}, max(version) AS top FROM loom.decision_sources
    WHERE org = {{org:String}} AND state != 'deleted' AND {where}
      AND ({EDGE_TEXT} OR cause != 'erasure')
    GROUP BY {_KEY_COLUMNS}
    LIMIT {ROUND_KEYS}"""


def _insert(extra: str, *, bounded: bool) -> str:
    """The stamp of each chosen head; a repair's stamps only a head written before its
    census. That filter reads the head in its own subquery: beside the REPLACE it would
    read the stamp's version."""
    heads = f"""SELECT * FROM loom.decision_sources FINAL
          WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}"""
    if bounded:
        heads = f"SELECT * FROM ({heads}) WHERE {_BEFORE}"
    return f"""INSERT INTO loom.decision_sources
    SELECT * REPLACE ({_STAMP}{extra})
    FROM ({heads})"""


# Under the stamp, or for a repair under its census: every version a stamped head
# replaced, and of a head written since only the versions before the census.
_DELETE: Final = f"""DELETE FROM loom.decision_sources
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS} AND version < {{below:UInt64}}
    SETTINGS lightweight_deletes_sync = 2"""


def _key(r: Mapping[str, Any]) -> Key:
    return (
        str(r["namespace"]),
        str(r["agent"]),
        str(r["user_id"]),
        str(r["session_id"]),
        str(r["memory_key"]),
        str(r["doc_namespace"]),
        str(r["source_uri"]),
    )


def _widths(item: tuple[Key, int]) -> tuple[int]:
    return (ch_params.rendered_width(item[0]),)


async def _stamp_slice(
    ch: _CHClient, org: str, part: Sequence[tuple[Key, int]], extra: str, cut: int | None
) -> None:
    """Stamp one slice's heads above the slice's newest version read, then delete the
    versions under the stamp (with `cut`, under the census: the stamp is above it)."""
    v = max(time.time_ns(), max(top for _, top in part) + SCRUB_MARGIN, (cut or 0) + 1)
    keys = [k for k, _ in part]
    bounded = {} if cut is None else {"cut": cut}
    await ch.execute(
        _insert(extra, bounded=cut is not None), {"org": org, "keys": keys, "v": v, **bounded}
    )
    await ch.execute(_DELETE, {"org": org, "keys": keys, "below": v if cut is None else cut})


async def _scrub(
    org: str,
    where: str,
    params: Mapping[str, Any],
    extra: str,
    ch: _CHClient | None,
    before: datetime | None,
) -> int:
    """Rounds of select, stamp and delete until a round selects nothing; answers the
    distinct edges stamped. With `before`, only the versions written before it are
    chosen and deleted."""
    client = ch or _default_client()
    cut = None if before is None else version_at(before)
    if cut is not None:
        where, params = f"{where} AND {_BEFORE}", {**params, "cut": cut}
    stamped: set[Key] = set()
    streak: dict[Key, int] = {}
    while True:
        with own_write_reads():
            rows = await client.query_all(_select(where), {"org": org, **params})
        if not rows:
            return len(stamped)
        chosen = [(_key(r), int(r["top"])) for r in rows]
        streak = {k: streak.get(k, 0) + 1 for k, _ in chosen}
        if any(n >= ROUNDS_MAX for n in streak.values()):
            raise RuntimeError(f"{TABLE}: an edge kept its text through {ROUNDS_MAX} stamps")
        for part in ch_params.chunks_multi(chosen, widths=_widths):
            with own_write_reads():
                await _stamp_slice(client, org, part, extra, cut)
        stamped.update(k for k, _ in chosen)


async def scrub_cross_edges(
    org: str,
    namespace: str | Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """The edges whose decision is outside the scope and document inside: stamped, their
    uploader kept, older versions deleted."""
    return await _scrub(org, _CROSS, {"ns": namespaces_of(namespace)}, "", ch, before)


async def scrub_user_edges(
    org: str, user_id: str, *, before: datetime | None = None, ch: _CHClient | None = None
) -> int:
    """Every edge quoting a document the user wrote, text or not (a backfilled edge has
    none, and still names the user's document): stamped with no uploader, older
    versions deleted. Nothing reads the id on a stamped head, and the older versions
    under it still carry it, so a resumed round finds them."""
    return await _scrub(
        org, USER_DOC_EDGE_MATCH, {"uid": user_id}, ", '' AS doc_user_id", ch, before
    )


async def delete_edges_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Every edge of the namespace's decisions, every version; with `before`, the
    versions written before it."""
    params: dict[str, Any] = {"ns": namespaces_of(namespace)}
    where = NS_IN
    if before is not None:
        where, params["cut"] = f"{NS_IN} AND {_BEFORE}", version_at(before)
    return await delete_scoped(TABLE, org=org, scope_where=where, params=params, ch=ch)


async def count_before(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    verified_at: datetime,
    ch: _CHClient | None = None,
) -> int:
    """The versions the scope's census counts that were written before `verified_at`:
    what an erasure completed by a build with no step for the table left. A namespace's
    edges, and other namespaces' edges holding text of its documents; a user's, the edges
    holding text of the documents they wrote."""
    params: dict[str, Any] = {"org": org, "cut": version_at(verified_at)}
    if scope_type == "namespace":
        pred = ns_list_predicate(EDGE_NS_EQ)
        params["ns"] = namespaces_of(scope)
    else:
        pred = USER_DOC_EDGES
        params["uid"] = str(scope)
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM loom.decision_sources WHERE org = {{org:String}} AND {pred}"
        f" AND {_BEFORE}",
        params,
    )
    return int((row or {}).get("n") or 0)


async def delete_proposals_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every version of the proposals of the namespace's decisions, and of every proposal
    quoting its documents."""
    return await delete_scoped(
        PROPOSALS,
        org=org,
        scope_where=PROPOSAL_NS_EQ,
        params={"ns": namespaces_of(namespace)},
        ch=ch,
    )


async def delete_proposals_by_user(org: str, user_id: str, *, ch: _CHClient | None = None) -> int:
    """Every version of the proposals quoting a document the user wrote: a proposal is
    mined text, and its reviewer's act lives in the reviews. The user's documents are
    read first and bound by hash, since a mutation of a replicated table reads no
    subquery; the proposals are counted and, where any match, deleted a slice of
    documents at a time. With no document left, one count still runs, for the proposals
    that name the user as their document's writer."""
    client = ch or _default_client()
    total = 0
    for part in slices_or_one_empty(await user_doc_hashes(org, user_id, ch=client)):
        total += await delete_scoped(
            PROPOSALS,
            org=org,
            scope_where=_QUOTING_USER_DOCS,
            params={"uid": user_id, "docs": part},
            ch=client,
        )
    return total
