"""Which rows of loom.chunks are live: the predicate every chunk reader shares."""

from __future__ import annotations

SUPERSESSIONS_TABLE = "loom.chunk_supersessions"
# The key of a retired ingestion, in the side table's sort order.
_INGESTION = ("org", "namespace", "embedding_model", "source_uri", "doc_version")


def _live_chunk_sql(scope: str, alias: str = "", fixed: tuple[str, ...] = ()) -> str:
    """`fixed` names the key columns that `scope` and the statement's own WHERE both
    hold to one bound value. Equal on both sides, they are left out of the tuple, which
    ClickHouse hashes for every chunk the statement reads."""
    p = f"{alias}." if alias else ""
    where = f" WHERE {scope}" if scope else ""
    columns = [column for column in _INGESTION if column not in fixed]
    return (
        f"{p}doc_superseded_at IS NULL"
        f" AND ({', '.join(p + column for column in columns)})"
        f" NOT IN (SELECT {', '.join(columns)}"
        f" FROM {SUPERSESSIONS_TABLE}{where})"
    )


def live_chunk_sql(
    *,
    namespace: str = "",
    namespaces: str = "",
    namespace_set: str = "",
    model: str = "",
    alias: str = "",
    addresses: str = "",
) -> str:
    """The predicate a reader of loom.chunks in one scope uses for "not superseded".

    A chunk is live when `doc_superseded_at IS NULL` and its ingestion (model,
    uri, doc_version) is not listed in loom.chunk_supersessions. A plain WHERE
    term, so the codes-first vector scan still applies; the side table holds one
    row per retired ingestion.

    The subquery reads the retired ingestions of the statement's own scope: the org
    bound as `{org:String}`, and the namespace bound under the name `namespace`
    (a String), the namespaces bound under the name `namespaces` (an
    Array(String)) or the namespaces of the array the statement computes as
    `namespace_set` (a WITH name), which must cover every namespace the statement
    reads chunks of. `model` names the bound embedding model of a statement that
    reads one model. The three are a prefix of the side table's sort key, so another
    namespace's retired ingestions are not read.

    The statement reads chunks under the same terms: `org = {org:String}`, with
    `namespace` the one namespace, and with `model` the one model. The tuple compares
    the columns those terms leave free: the address and the version, the namespace of
    a statement that reads several, and the model of one that reads several.

    `addresses` is a fixed condition on `source_uri` (never a caller's value) that every
    chunk the statement reads meets: the subquery then reads those addresses' retired
    ingestions, a range of the side table's key, not the whole scope's."""
    if sum(map(bool, (namespace, namespaces, namespace_set))) != 1:
        raise ValueError("live_chunk_sql takes one of namespace, namespaces and namespace_set")
    fixed = ["org"]
    if namespace:
        scope = f"org = {{org:String}} AND namespace = {{{namespace}:String}}"
        fixed.append("namespace")
    elif namespaces:
        scope = f"org = {{org:String}} AND namespace IN {{{namespaces}:Array(String)}}"
    else:
        # has(), not IN: the primary key prunes by a computed array only through has()
        scope = f"org = {{org:String}} AND has({namespace_set}, namespace)"
    if model:
        scope += f" AND embedding_model = {{{model}:String}}"
        fixed.append("embedding_model")
    if addresses:
        scope += f" AND {addresses}"
    return _live_chunk_sql(scope, alias, tuple(fixed))


def live_chunk_at_sql(
    *,
    namespace: str,
    model: str = "",
    not_model: str = "",
    source_uri: str = "",
    source_uris: str = "",
) -> str:
    """`live_chunk_sql` read at a record time: the chunks of the ingestions written by
    the stamp bound as `{k:UInt64}` and not retired by the second bound as
    `{k_s:DateTime}`, which holds that stamp.

    A chunk counts by `doc_version`, the stamp drawn just before its insert.
    `doc_superseded_at IS NULL` holds at every time: an erasure is its only writer, and
    what an erasure stamped is never read back. A retirement is recorded to the second,
    so one stamped in the second asked counts as retired. `namespace` and `model` name
    the statement's bound scope, as for `live_chunk_sql`, and the tuple leaves them out
    as there; `not_model` names the bound embedding model of a statement that reads
    every model but that one. A statement that reads the chunks of named documents alone
    says so, and the subquery then reads those documents' retirements, not the
    namespace's: `source_uri` names the bound address (a String) and `source_uris` the
    bound addresses (an Array(String)). The tuple compares the address either way."""
    if model and not_model:
        raise ValueError("live_chunk_at_sql takes at most one of model and not_model")
    if source_uri and source_uris:
        raise ValueError("live_chunk_at_sql takes at most one of source_uri and source_uris")
    scope = f"org = {{org:String}} AND namespace = {{{namespace}:String}}"
    fixed = ["org", "namespace"]
    if model:
        scope += f" AND embedding_model = {{{model}:String}}"
        fixed.append("embedding_model")
    if not_model:
        scope += f" AND embedding_model != {{{not_model}:String}}"
    if source_uri:
        scope += f" AND source_uri = {{{source_uri}:String}}"
    if source_uris:
        scope += f" AND source_uri IN {{{source_uris}:Array(String)}}"
    return "doc_version <= {k:UInt64} AND " + _live_chunk_sql(
        f"{scope} AND superseded_at <= {{k_s:DateTime}}", fixed=tuple(fixed)
    )


# Every namespace's retired ingestions: for the erasure health count, which reads every
# namespace in one statement. Every other statement names its scope through
# `live_chunk_sql`.
LIVE_CHUNK_SQL_ALL = _live_chunk_sql("")


def live_chunk_keys_sql(chunks_where: str, live: str) -> str:
    """The keys of the live chunks `chunks_where` selects, one row per `source_uri` and
    `key`: each chunk's `('version', doc_version)`, and `('revision', n)` when the chunk
    recorded its document revision. `live` is the liveness predicate of that scope
    (`live_chunk_sql`)."""
    return (
        "SELECT source_uri, arrayJoin(if(JSONHas(chunk_metadata, 'revision'), "
        "[('version', doc_version), ('revision', JSONExtractUInt(chunk_metadata, 'revision'))], "
        f"[('version', doc_version)])) AS key FROM loom.chunks WHERE {chunks_where} AND {live}"
    )


def has_live_chunks_sql(chunks_where: str, live: str) -> str:
    """Whether a `loom.documents` row has live chunks of its version or of its revision,
    so a row-only rewrite (a new list, a metadata edit) keeps its chunks. `chunks_where`
    narrows the chunks read and `live` is the liveness predicate of that scope
    (`live_chunk_sql`). Unlike `OF_REVISION_SQL`, a chunk written before chunks recorded
    their revision counts for its version alone: a copy the sync cannot tie to its
    revision is fetched again. One set of (address, kind, value) serves both tests, so
    ClickHouse reads the chunks once."""
    live_chunks = live_chunk_keys_sql(chunks_where, live)
    return (
        f"((source_uri, ('version', version)) IN ({live_chunks}) "
        f"OR (source_uri, ('revision', revision)) IN ({live_chunks}))"
    )


def of_revision_sql(revision: str) -> str:
    """A chunk of the document revision `revision` (an SQL expression), or one written
    before chunks recorded their revision (`has_live_chunks_sql` counts those
    differently, and says why)."""
    return (
        f"(JSONExtractUInt(chunk_metadata, 'revision') = {revision}"
        " OR NOT JSONHas(chunk_metadata, 'revision'))"
    )


# A chunk of the document revision `{rev:UInt64}` (`of_revision_sql`).
OF_REVISION_SQL = of_revision_sql("{rev:UInt64}")
