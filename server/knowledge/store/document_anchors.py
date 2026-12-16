"""`loom.document_anchors`: one row per anchor a document declares.

Keyed by the repository's trunk code namespace and the code's place, so "which anchors
are on these paths" is a point range. A per-document read goes through the `source_uri`
bloom index and is always bounded by code namespaces (`for_documents`): the probe then
touches the granules of the named repositories, never every anchor of the org.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, cast

from server.core import ch_params
from server.core.final_reads import keyed_by_index
from server.core.key_range import after_key_params, after_key_sql
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.anchor_rows import KEY, AnchorRow
from server.knowledge.domain.check_rules import NOT_BROKEN_REASONS

TABLE = "loom.document_anchors"
_KEY = ", ".join(KEY)
# not a setting: bounds one read; a document holds at most a few thousand rows
_ROWS_PER_DOCUMENT = 4_096


async def for_documents(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    code_namespaces: Sequence[str],
    with_tombstones: bool = True,
    ch: _CHClient | None = None,
) -> dict[str, list[AnchorRow]]:
    """source_uri -> the anchor rows of each of `uris` in `code_namespaces` (pass ''
    too: rows that never found a repository), tombstones included unless
    `with_tombstones` is off. The write path reads tombstones, so a re-declared key
    versions past them. Live rows come first, so the bound only ever drops tombstones."""
    wanted = sorted(set(uris))
    if not wanted or not code_namespaces:
        return {}
    ch = ch or _default_client()
    filters = (
        "org = {org:String} AND code_namespace IN {cns:Array(String)}"
        " AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}"
    )
    live = "" if with_tombstones else " AND tombstoned_at IS NULL"
    rows = await ch.query_all(
        f"SELECT * FROM {TABLE} FINAL WHERE 1{keyed_by_index(TABLE, _KEY, filters)}{live}"
        " ORDER BY tombstoned_at IS NOT NULL LIMIT {limit:UInt32}",
        {
            "org": org,
            "cns": sorted(set(code_namespaces)),
            "ns": namespace,
            "uris": wanted,
            "limit": _ROWS_PER_DOCUMENT * len(wanted),
        },
    )
    out: dict[str, list[AnchorRow]] = defaultdict(list)
    for r in rows:
        out[str(r["source_uri"])].append(cast(AnchorRow, r))
    return dict(out)


async def insert(rows: Sequence[AnchorRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows` (new rows, versions and tombstones) in one insert, visible to the next
    FINAL read."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], list(rows)), settings={"async_insert": 0})


# the rows the follow engine follows: live, resolved once, not a glob
FOLLOW = "tombstoned_at IS NULL AND kind != 'glob' AND qualified_name != '*' AND resolvable = 1"
_KEY_TYPES = ("String",) * len(KEY)
_AFTER_COLUMNS = KEY[2:]  # the key below (org, code_namespace)
_REPO = "org = {org:String} AND code_namespace = {cns:String}"


def key_of(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The row's key below its (org, code_namespace): a page cursor and a row's identity
    within one repository."""
    return tuple(str(row[k]) for k in _AFTER_COLUMNS)


def _rows(found: Sequence[Mapping[str, Any]]) -> list[AnchorRow]:
    return [cast(AnchorRow, dict(r)) for r in found]


async def _follow_read(
    org: str, cns: str, where: str, params: dict[str, Any], ch: _CHClient | None
) -> list[AnchorRow]:
    return _rows(
        await (ch or _default_client()).query_all(
            f"SELECT * FROM {TABLE} FINAL WHERE {_REPO} AND {FOLLOW}{where}",
            {"org": org, "cns": cns, **params},
        )
    )


async def _follow_read_sliced(
    org: str, cns: str, column: str, values: Sequence[str], ch: _CHClient | None
) -> list[AnchorRow]:
    """The followed rows whose `column` is one of `values`, a range's long list (its
    paths or its commits), bound a slice at a time."""
    return _rows(
        await query_all_sliced(
            ch or _default_client(),
            f"SELECT * FROM {TABLE} FINAL WHERE {_REPO}"
            f" AND {column} IN {{values:Array(String)}} AND {FOLLOW}",
            {"org": org, "cns": cns, "values": sorted(set(values))},
            "values",
        )
    )


async def follow_rows_for_paths(
    org: str, cns: str, paths: Sequence[str], *, ch: _CHClient | None = None
) -> list[AnchorRow]:
    """The followed rows on `paths`: a point range of the key a path."""
    return await _follow_read_sliced(org, cns, "path", paths, ch)


async def follow_rows_in_namespace(
    org: str, cns: str, *, ch: _CHClient | None = None
) -> list[AnchorRow]:
    """Every followed row of the repository: one key-prefix range."""
    return await _follow_read(org, cns, "", {}, ch)


async def follow_rows_for_commits(
    org: str, cns: str, commits: Sequence[str], *, ch: _CHClient | None = None
) -> list[AnchorRow]:
    """The followed rows checked at `commits` (a write anchored them inside a range)."""
    return await _follow_read_sliced(org, cns, "checked_commit", commits, ch)


async def lost_rows(
    org: str, cns: str, *, days: int, ch: _CHClient | None = None
) -> list[AnchorRow]:
    """The followed rows lost (unresolved or missing) and checked in the last `days`."""
    return await _follow_read(
        org,
        cns,
        " AND state IN ('unresolved', 'missing')"
        " AND checked_at > now64(3) - INTERVAL {days:UInt32} DAY",
        {"days": int(days)},
        ch,
    )


async def _keyed_page(
    org: str,
    cns: str,
    predicate: str,
    params: dict[str, Any],
    *,
    after: tuple[str, ...] | None,
    limit: int,
    ch: _CHClient | None,
) -> tuple[list[AnchorRow], tuple[str, ...] | None]:
    """Up to `limit` followed rows matching `predicate` in key order after `after`, and
    the next page's start (None at the end): the keys first without FINAL, stopping at
    the limit, then FINAL on those keys only. The keys decide the next page: a key whose
    newest version no longer matches is read and left out, never mistaken for the end."""
    ch = ch or _default_client()
    since = f" AND {after_key_sql(_AFTER_COLUMNS, _KEY_TYPES[2:])}" if after else ""
    where = f"{_REPO} AND {FOLLOW} AND {predicate}"
    bound = {"org": org, "cns": cns, **params}
    keys = await ch.query_all(
        f"SELECT {_KEY} FROM {TABLE} WHERE {where}{since} ORDER BY {_KEY} LIMIT {{lim:UInt32}}",
        {**bound, "lim": int(limit), **after_key_params(after or ())},
    )
    if not keys:
        return [], None
    found = await query_all_sliced(
        ch,
        f"SELECT * FROM {TABLE} FINAL WHERE {where}"
        f" AND ({_KEY}) IN {{keys:Array(Tuple({', '.join(_KEY_TYPES)}))}} ORDER BY {_KEY}",
        {**bound, "keys": [tuple(str(k[c]) for c in KEY) for k in keys]},
        "keys",
    )
    return _rows(found), key_of(keys[-1]) if len(keys) >= int(limit) else None


async def owed_baselines(
    org: str,
    cns: str,
    version: str,
    *,
    after: tuple[str, ...] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[list[AnchorRow], tuple[str, ...] | None]:
    """A page of the rows whose baseline is owed (a write's, `fingerprint_version` '')
    or was taken under other fingerprint rules than `version`; the next page's start."""
    return await _keyed_page(
        org,
        cns,
        "fingerprint_version != {v:String}",
        {"v": version},
        after=after,
        limit=limit,
        ch=ch,
    )


async def uncovered_rows(
    org: str,
    cns: str,
    head: str,
    *,
    after: tuple[str, ...] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[list[AnchorRow], tuple[str, ...] | None]:
    """A page of the baselined rows no pass has covered and not checked at `head`."""
    return await _keyed_page(
        org,
        cns,
        "NOT covered AND checked_commit != {head:String} AND state != 'pending'"
        " AND fingerprint_version != ''",
        {"head": head},
        after=after,
        limit=limit,
        ch=ch,
    )


async def holds_live(org: str, cns: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the repository holds a live anchor: one key-prefix range, stopped at the
    first."""
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM (SELECT 1 FROM {TABLE} FINAL WHERE {_REPO}"
        " AND tombstoned_at IS NULL LIMIT 1)",
        {"org": org, "cns": cns},
    )
    return bool(row and int(row["n"]))


# not a setting: bounds one read; far above the namespaces one repository's documents fill
NAMESPACES_OF_MAX = 10_000


async def namespaces_of(org: str, cns: str, *, ch: _CHClient | None = None) -> list[str] | None:
    """The namespaces holding a live anchor in the repository whose trunk code namespace is
    `cns`: one key-prefix range of two narrow columns; None when more than
    NAMESPACES_OF_MAX do, which one read does not list, or when their names do not fit
    one bound parameter, which the reads judging them bind whole. Read without FINAL: an
    unmerged live version only adds a namespace, which a refusal reads as holding one."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace FROM {TABLE} WHERE {_REPO} AND tombstoned_at IS NULL"
        " ORDER BY namespace LIMIT {n:UInt32}",
        {"org": org, "cns": cns, "n": NAMESPACES_OF_MAX + 1},
    )
    names = [str(r["namespace"]) for r in rows]
    return names if len(names) <= NAMESPACES_OF_MAX and ch_params.fits(names) else None


def followed(row: Mapping[str, Any]) -> bool:
    """`FOLLOW` for a row read back."""
    return (
        row["tombstoned_at"] is None
        and row["kind"] != "glob"
        and row["qualified_name"] != "*"
        and bool(row["resolvable"])
    )


async def unresolved_names(org: str, cns: str, *, ch: _CHClient | None = None) -> list[AnchorRow]:
    """The live never-resolved names of the repository (`path` '', `qualified_name` '*'):
    one point range of the key."""
    return _rows(
        await (ch or _default_client()).query_all(
            f"SELECT * FROM {TABLE} FINAL WHERE {_REPO}"
            " AND path = '' AND qualified_name = '*' AND tombstoned_at IS NULL AND resolvable = 1",
            {"org": org, "cns": cns},
        )
    )


async def glob_rows(
    org: str, cns: str, buckets: Sequence[tuple[str, str]] | None, *, ch: _CHClient | None = None
) -> list[AnchorRow]:
    """The live glob rows under `buckets` ((prefix, '#<class>:<key>') pairs, bound a
    slice at a time: a range's touched paths give many), or every glob row of the
    repository when `buckets` is None (no range to narrow it)."""
    ch = ch or _default_client()
    sql = (
        f"SELECT * FROM {TABLE} FINAL WHERE {_REPO}"
        " AND kind = 'glob' AND tombstoned_at IS NULL AND resolvable = 1"
    )
    params = {"org": org, "cns": cns}
    if buckets is None:
        return _rows(await ch.query_all(f"{sql} AND startsWith(qualified_name, '#')", params))
    narrow = " AND (path, qualified_name) IN {buckets:Array(Tuple(String, String))}"
    return _rows(
        await query_all_sliced(
            ch, sql + narrow, params | {"buckets": sorted(set(buckets))}, "buckets"
        )
    )


async def for_documents_many(
    org: str,
    keys: Sequence[tuple[str, str]],
    *,
    code_namespaces: Sequence[str],
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[AnchorRow]]:
    """(namespace, source_uri) -> the live rows of each of `keys` in `code_namespaces`,
    over the documents of any namespaces, the keys bound a slice at a time."""
    wanted = sorted(set(keys))
    if not code_namespaces:
        return {}
    filters = (
        "org = {org:String} AND code_namespace IN {cns:Array(String)}"
        " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
    )
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT * FROM {TABLE} FINAL WHERE 1{keyed_by_index(TABLE, _KEY, filters)}"
        " AND tombstoned_at IS NULL LIMIT {limit:UInt32}",
        {
            "org": org,
            "cns": sorted(set(code_namespaces)),
            "docs": wanted,
            "limit": _ROWS_PER_DOCUMENT * len(wanted),
        },
        "docs",
    )
    out: dict[tuple[str, str], list[AnchorRow]] = defaultdict(list)
    for r in rows:
        out[(str(r["namespace"]), str(r["source_uri"]))].append(cast(AnchorRow, r))
    return dict(out)


# not a setting: one row per tracking section of a page of hits (40 documents x 100 sections)
_TRACKING_MAX = 5_000


async def tracking_of(
    org: str,
    code_namespaces: Sequence[str],
    docs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """(namespace, source_uri) -> one row per section of each of `docs` that holds a
    tracking anchor in `code_namespaces`: `section_key`, `section_path`, and the
    repositories (`repo_ids`, `code_namespaces`) of its tracking anchors. A tracking anchor
    is live, resolved by a reader, follows code, was resolved at least once and is not
    muted. Aggregated in ClickHouse after FINAL, so a tombstoned newest version hides its
    older live ones; a form field's worth of documents a statement."""
    wanted = sorted(set(docs))
    cns = sorted(set(code_namespaces))
    if not wanted or not cns:
        return {}
    filters = (
        "org = {org:String} AND code_namespace IN {cns:Array(String)}"
        " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
    )
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, section_key, any(section_path) AS section_path,
               groupUniqArray(repo_id) AS repo_ids,
               groupUniqArray(code_namespace) AS code_namespaces
        FROM (
            SELECT namespace, source_uri, section_key, section_path, code_namespace, repo_id
            FROM {TABLE} FINAL
            WHERE 1{keyed_by_index(TABLE, _KEY, filters)}
              AND tombstoned_at IS NULL AND resolvable = 1 AND tracks = 1
              AND qualified_name != '*' AND muted_at IS NULL
        )
        GROUP BY namespace, source_uri, section_key
        LIMIT {{limit:UInt32}}
        """,
        {"org": org, "cns": cns, "docs": wanted, "limit": _TRACKING_MAX},
        "docs",
    )
    out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        out[(str(r["namespace"]), str(r["source_uri"]))].append(dict(r))
    return dict(out)


async def covering_candidates(
    org: str,
    cns: str,
    *,
    paths: Sequence[str],
    points: Sequence[tuple[str, str]],
    files: Sequence[str],
    scope: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Live, resolvable anchors of repository `cns` that cover `files`: rows on `paths`
    (symbol and file anchors of a path lookup) or at one of `points` ((path,
    qualified_name): symbol targets, file anchors and glob buckets), of the documents in
    `scope`, nearest kinds first, at most `limit`. A `#regex:` bucket row is kept only
    when its glob matches one of `files`.

    Each path and each point is one range of the sort key after `(org, code_namespace)`.
    `namespace` follows `qualified_name` in the key, so `namespace IN scope` narrows the
    point ranges; on every range it keeps the LIMIT off rows outside `scope`. The filters
    on columns outside the key run after FINAL, so a tombstoned newest version hides its
    older live ones."""
    if not scope or not (paths or points):
        return []
    return list(
        await (ch or _default_client()).query_all(
            f"""
            SELECT namespace, source_uri, section_key, section_path, section_sha256,
                   anchor_key, channel, kind, declared, path, qualified_name, start_line,
                   end_line, state, glob_class, glob_rank, tracks, cited_names
            FROM {TABLE} FINAL
            WHERE org = {{org:String}}
              AND code_namespace = {{cns:String}}
              AND (path IN {{paths:Array(String)}}
                   OR (path, qualified_name) IN {{points:Array(Tuple(String, String))}})
              AND namespace IN {{scope:Array(String)}}
              AND tombstoned_at IS NULL
              AND resolvable = 1
              AND (glob_class != 'regex'
                   OR arrayExists(f -> match(f, glob_re2), {{files:Array(String)}}))
            ORDER BY kind, glob_rank DESC
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "cns": cns,
                "paths": sorted(set(paths)),
                "points": sorted(set(points)),
                "scope": sorted(set(scope)),
                "files": sorted(set(files)),
                "limit": limit,
            },
        )
    )


async def totals(
    org: str, namespace: str, code_namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live anchors of the namespace's documents in `code_namespaces` ('' for those
    that found no repository) by state and channel, with how many track code and how many
    documents hold them, and one row more (`rolled` = 1) over all of them."""
    if not code_namespaces:
        return []
    return await (ch or _default_client()).query_all(
        f"""
        SELECT toString(state) AS state, toString(channel) AS channel,
               count() AS anchors, countIf(tracks = 1) AS tracking,
               uniqExact(source_uri) AS documents, grouping(state, channel) AS rolled
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND code_namespace IN {{cns:Array(String)}}
          AND namespace = {{ns:String}} AND tombstoned_at IS NULL
        GROUP BY GROUPING SETS ((state, channel), ())
        LIMIT 64
        """,
        {"org": org, "ns": namespace, "cns": sorted(set(code_namespaces))},
    )


# `check_rules.broken` of a live row, in SQL.
_BROKEN = (
    "state IN ('missing', 'unresolved') AND reason NOT IN {not_broken:Array(String)}"
    " AND muted_at IS NULL AND tombstoned_at IS NULL"
)


async def broken(
    org: str,
    namespace: str,
    *,
    code_namespaces: Sequence[str],
    after: tuple[str, str] | None,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live, unmuted anchors of the namespace's documents that resolve to nothing at
    the indexed head (missing, or unresolved by a name with no definition or several, or by
    a target several repositories hold: repo_id ''), after `after` (source_uri, anchor_key)
    in that order, at most `limit`. Read by repository (`code_namespaces`, '' for rows that
    found none), one key-prefix range each; with `source_uri`, the one document's rows
    through the `source_uri` bloom index."""
    if source_uri:
        filters = "org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        where = f"1{keyed_by_index(TABLE, _KEY, filters)}"
    elif code_namespaces:
        where = (
            "org = {org:String} AND code_namespace IN {cns:Array(String)}"
            " AND namespace = {ns:String}"
        )
    else:
        return []
    since = f" AND {after_key_sql(('source_uri', 'anchor_key'), ('String',) * 2)}" if after else ""
    return await (ch or _default_client()).query_all(
        "SELECT source_uri, anchor_key, section_key, section_path, channel, kind, declared,"
        f" state, reason, repo_id FROM {TABLE} FINAL WHERE {where} AND {_BROKEN}"
        f"{since} ORDER BY source_uri, anchor_key LIMIT {{limit:UInt32}}",
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "cns": sorted(set(code_namespaces)),
            "not_broken": list(NOT_BROKEN_REASONS),
            "limit": int(limit),
            **after_key_params(after or ()),
        },
    )
