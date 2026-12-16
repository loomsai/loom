"""Which graph facts a read may serve: the ones a row stands behind.

A fact is a co-occurrence pair (`PAIRS`) or a relation (`RELATIONS`). It is supported
while a row links it (`loom.entity_edge_rows`, `loom.entity_triple_rows`) at the value
the row holds now and that row is a holder: for a pair `EDGE_HOLDER_SQL` (live, not
deleted, not expired, its validity not ended), for a relation `GRAPH_HOLDER_SQL` (the
same, and not 'high'). The read decides it, so a delete, an expiry, a rejection, a
supersession and an ended validity stop a row's facts with no write to the graph, and a
restore brings them back.

The test is two reads beside the facts a read reached (`reached`, a relation that names
each fact by the expressions of `Fact.reached`), each gathered once in a statement
(`support_sql`):

- `links`: the links of those facts, by fact through the table's `by_fact` projection.
  Each link carries the sort key of the row it names.
- `backed`: the facts a row that was not withdrawn names, and whether a holder names
  each at its current value (`held`). The rows are read from `loom.memory` by the sort
  keys the links carry, where `memory.get` reads them. For a relation `backed` also
  lists the keys of the rows that hold it now (`held_keys`) and of the rows that named
  it at any value (`stated_keys`).

A past-time read of relations leaves out the links of a redacted version (`redacted`,
the redacted versions of the linked rows, from `loom.memory_versions` by the rows' sort
keys): a relation only a redacted version stated is served at no time.

A link with no key names no row and supports nothing: the relink worker keys the links
written without one (`store.graph_relink.key_links`). All reads are scoped by the
`{org:String}` and `{ns:String}` of the statement they are placed in; a read of several
namespaces names each fact with its namespace and tests it there (`SCOPED_PAIRS`).

A read that keeps `top_k_per_hop` facts of each `src` tests only the facts it can keep:
`reached` is then each `src`'s first `top_k_per_hop * WINDOW` candidates in the read's
rank order (`window_sql`), and the read keeps each `src`'s first supported facts among
them (`kept_sql`). That is the answer of the test before the rank unless a `src` is
`short`: it has candidates past its window and too few supported facts inside it. The
caller then reads again with every candidate tested (`support_sql`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL, GRAPH_HOLDER_SQL
from server.memory.store import graph_relink
from server.memory.store.graph_relink import LinkTables

# A row that was not withdrawn: neither deleted nor rejected, and not a proposal nobody
# accepted. A pair whose interval has a recorded end is read at a past time while such a
# row named it, at any of its values.
NOT_WITHDRAWN_SQL = "tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')"

_KEY = ("agent", "user_id", "session_id", "memory_key")
# What a link says of its row: the row's sort key, its id and the value it held.
_LINK_KEY = (*_KEY, "memory_id", "content_sha256")
# How many keys of the rows behind a relation `backed` lists.
SOURCE_KEYS = 10  # not a setting: the bound `facts.list` documents for `source_keys`


@dataclass(frozen=True)
class Fact:
    """One kind of graph fact, as the support test reads it: its link tables (the one
    that links it to rows and the columns that name it there), the same columns as
    expressions over a row of `reached`, the test of a row that holds it, and the test
    of a row that named it and was not withdrawn. `exempt` is a column of `reached` that
    says a fact is served without a row; `sources` adds the keys of the rows behind each
    fact to `backed`, the first `source_keys` of a fact by key; `own` is one memory key,
    as an expression, of which `backed` says in `held_own` whether a holder under it
    names each fact, which the cut of the keys cannot tell; `unredacted` says a
    past-time read counts no link of a redacted version. `scope` is the namespaces the
    links and the rows are read in, and `row` the columns that find a link's row inside
    them."""

    links: LinkTables
    reached: tuple[str, ...]
    holder: str
    stating: str
    exempt: str = ""
    sources: bool = False
    own: str = ""
    unredacted: bool = False
    source_keys: int = SOURCE_KEYS
    scope: str = "namespace = {ns:String}"
    row: tuple[str, ...] = _KEY


PAIRS = Fact(
    graph_relink.PAIRS,
    ("least(src, dst)", "greatest(src, dst)"),
    EDGE_HOLDER_SQL,
    NOT_WITHDRAWN_SQL,
)
# A pair in a read whose rows name it as it is stored.
STORED_PAIRS = replace(PAIRS, reached=graph_relink.PAIRS.fact)
# A pair in a read of several namespaces, whose rows name the pair's `namespace`: the
# pairs of the namespaces `{tested:Array(String)}` are tested, each against the rows of
# its own namespace.
SCOPED_PAIRS = replace(
    PAIRS,
    links=LinkTables(
        graph_relink.PAIRS.keyed, graph_relink.PAIRS.rowed, ("namespace", *graph_relink.PAIRS.fact)
    ),
    reached=("namespace", *PAIRS.reached),
    scope="namespace IN {tested:Array(String)}",
    row=("namespace", *_KEY),
)
# A relation, in a read whose rows name it as it is stored. A 'high' row holds none, and
# none it stated is served at a past time. A relation stored only as facet edges is the
# agent's and no row is linked to it (`triple_projections.FACET_LINKS_SQL`): `reached`
# says so in `facet_only`, and such a relation is served on its interval alone.
RELATIONS = Fact(
    graph_relink.TRIPLES,
    ("subject", "relation", "object"),
    GRAPH_HOLDER_SQL,
    f"{NOT_WITHDRAWN_SQL} AND sensitivity != 'high'",
    exempt="facet_only",
    sources=True,
    unredacted=True,
)
# A relation a labeled hop reached: `direction` says which end of it `src` is.
WALKED_RELATIONS = replace(
    RELATIONS,
    reached=("if(direction = 'out', src, dst)", "relation", "if(direction = 'out', dst, src)"),
    sources=False,
)


def _links_sql(fact: Fact) -> str:
    """The links of the facts the read reached. Not under FINAL, which reads no
    projection, so every stored copy of a link is returned: a link supports while any
    copy carries its row's key. A link at no value (`graph_relink.NO_VALUE`) is no value
    of the row: the relink pass writes one for a fact the row's key names and the row
    does not hold."""
    columns = ", ".join(fact.links.fact)
    return f"""
        SELECT {columns}, {", ".join(_LINK_KEY)}
        FROM {fact.links.rowed}
        WHERE org = {{org:String}} AND {fact.scope}
          AND ({columns}) IN (SELECT {", ".join(fact.reached)} FROM reached)
          AND content_sha256 != ''"""


# The versions of the linked rows that were redacted, read by the rows' sort keys. A
# redaction rewrites a version in place and keeps its hash.
_REDACTED_SQL = f"""
        SELECT DISTINCT {", ".join(_LINK_KEY)}
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ({", ".join(_KEY)}) IN (
              SELECT {", ".join(_KEY)} FROM links)
          AND redacted_at IS NOT NULL"""


def _backed_sql(fact: Fact, *, unredacted: bool) -> str:
    """The rows the links name, by their whole sort key: the key columns are tested
    before the merge, so each part is cut to the keys' granules, and the id, the hash
    and the row's state after it. The id is compared too: a key can hold two ids in
    turn. `unredacted` leaves out the links of the versions in `redacted`."""
    key = ", ".join(fact.row)
    holds = "h.holds AND h.content_sha256 = l.content_sha256"
    keys = where = ""
    if fact.sources:
        # Cut after the sort: an aggregate that stops at a count keeps the keys it met
        # first, which is not the same set at every read.
        cut = f", 1, {fact.source_keys})"
        keys = f""",
               arraySlice(arraySort(groupUniqArrayIf(l.memory_key, {holds})){cut} AS held_keys,
               arraySlice(arraySort(groupUniqArray(l.memory_key)){cut} AS stated_keys"""
    if fact.own:
        keys += f""",
               max({holds} AND l.memory_key = {fact.own}) AS held_own"""
    if unredacted:
        where = f"""
        WHERE ({", ".join(f"l.{column}" for column in _LINK_KEY)}) NOT IN (
            SELECT {", ".join(_LINK_KEY)} FROM redacted)"""
    return f"""
        SELECT {", ".join(f"l.{column} AS {column}" for column in fact.links.fact)},
               max({holds}) AS held{keys}
        FROM links AS l
        INNER JOIN (
            SELECT {key}, memory_id, content_sha256,
                   ({fact.holder}) AS holds
            FROM loom.memory FINAL
            PREWHERE org = {{org:String}} AND {fact.scope}
              AND ({key}) IN (
                  SELECT {key} FROM links)
            WHERE {fact.stating}
        ) AS h USING ({key}, memory_id){where}
        GROUP BY {", ".join(fact.links.fact)}"""


def read_once_sql(*relations: tuple[str, str, Sequence[str]]) -> str:
    """The `WITH` clause that names the rows of each (name, select, columns) as `name`,
    read once however often the statement reads `name`. A plain `WITH name AS (...)` is
    read again at each place that names it, and the support test names the pairs a read
    reached, their links and the pairs backed more than once. The rows of each are
    gathered into one array by a scalar subquery, which ClickHouse evaluates once in a
    statement, and `name` unfolds that array. A select may read the names before it."""
    parts = []
    for name, select, columns in relations:
        fields = ", ".join(f"r.{at} AS {column}" for at, column in enumerate(columns, 1))
        parts.append(f"""(
        SELECT groupArray(({", ".join(columns)})) FROM ({select}
        )
    ) AS {name}_rows,
    {name} AS (
        SELECT {fields} FROM (SELECT arrayJoin({name}_rows) AS r)
    )""")
    return "\n    WITH " + ",\n    ".join(parts)


def support_sql(
    reached: str,
    columns: Sequence[str],
    *,
    fact: Fact = PAIRS,
    past: bool = False,
    first: Sequence[tuple[str, str, Sequence[str]]] = (),
) -> str:
    """The `WITH` clause of a read that tests support: `reached` (the rows of the
    SELECT `reached`, which returns `columns`, among them the ones `fact.reached`
    reads), the `links` of its facts and the facts `backed`, each read once. `past`,
    for relations: a link of a redacted version backs nothing (`redacted`). `first`:
    the (name, select, columns) of what the read gathers once before `reached`, for
    its SELECT and the statement to read."""
    unredacted = past and fact.unredacted
    named = fact.links.fact
    backed = (
        *named,
        "held",
        *(("held_keys", "stated_keys") if fact.sources else ()),
        *(("held_own",) if fact.own else ()),
    )
    return read_once_sql(
        *first,
        ("reached", reached, columns),
        ("links", _links_sql(fact), (*named, *_LINK_KEY)),
        *([("redacted", _REDACTED_SQL, _LINK_KEY)] if unredacted else []),
        ("backed", _backed_sql(fact, unredacted=unredacted), backed),
    )


# The candidates a read tests of each `src`, in multiples of the pairs it keeps.
WINDOW = 4  # not a setting: a read is exact at any value; it sets how often one is made twice


def window_sql(
    candidates: str,
    columns: Sequence[str],
    *,
    rank: str,
    fact: Fact = PAIRS,
    past: bool = False,
) -> str:
    """`support_sql` over the facts a read can keep: `reached` is the first
    `top_k_per_hop * WINDOW` rows of each `src` of the SELECT `candidates` in the order
    `rank`. Beside `columns` each row of `reached` has `rn`, its place in that order,
    and `more`, whether its `src` has candidates past the window."""
    window = f"{{top_k_per_hop:UInt32}} * {WINDOW}"
    return support_sql(
        f"""
        SELECT {", ".join(columns)}, rn, more
        FROM (
            SELECT *,
                   row_number() OVER (PARTITION BY src ORDER BY {rank}) AS rn,
                   count() OVER (PARTITION BY src) > {window} AS more
            FROM ({candidates}
            )
        )
        WHERE rn <= {window}""",
        [*columns, "rn", "more"],
        fact=fact,
        past=past,
    )


def kept_sql(columns: Sequence[str], *, past: bool, spare: int = 0, fact: Fact = PAIRS) -> str:
    """The SELECT of a read under `window_sql`: `columns` and `short` of each `src`'s
    first `top_k_per_hop` supported facts, in rank order. `columns` may name
    `held_pairs`, the supported facts of the row's `src` inside its window.

    A `src` is `short` when it has candidates past its window and fewer than
    `top_k_per_hop + spare` supported facts inside it, counted over the window and not
    over the rows kept: a supported fact past the window could then be one of its first
    `top_k_per_hop + spare`. A short `src` returns its first candidate with `short` set,
    supported or not, so a result with a short row is no answer."""
    keeps = "{top_k_per_hop:UInt32}"
    needs = f"{keeps} + {spare}" if spare else keeps
    return f"""
    SELECT {", ".join(columns)}, short
    FROM (
        SELECT *,
               countIf(ok) OVER (PARTITION BY src) AS held_pairs,
               more AND held_pairs < {needs} AS short
        FROM (SELECT *, {followed_sql(past=past, fact=fact)} AS ok FROM reached)
    )
    WHERE ok OR (short AND rn = 1)
    ORDER BY src, rn
    LIMIT {keeps} BY src
    """


def followed_sql(*, past: bool, fact: Fact = PAIRS) -> str:
    """The test a read applies to each fact of `reached` under `support_sql` (for a
    `past` read `reached` also has `open_rows` and `ended_rows`: the fact's
    observations in the read's interval with no recorded end, and with one), before it
    ranks them.

    Now: a holder names the fact at its current value. At a past time: an observation
    with no recorded end counts while that is so now, and one with a recorded end while
    a row that named the fact was not withdrawn. Support is judged now, the interval at
    the read's time. A holder is a row that was not withdrawn, so one `backed` serves
    both tests. A fact its `fact.exempt` column marks passes without a row."""
    of = f"({', '.join(fact.reached)})"
    columns = ", ".join(fact.links.fact)
    test = held = f"{of} IN (SELECT {columns} FROM backed WHERE held)"
    if past:
        test = f"""(
            (open_rows > 0 AND {held})
            OR (ended_rows > 0 AND {of} IN (SELECT {columns} FROM backed)))"""
    return f"({fact.exempt} OR {test})" if fact.exempt else test
