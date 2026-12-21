"""The knowledge reports under the Postgres authority: loom.knowledge_reports in Postgres,
one row per report, its head (schemas/pg_migrations/131_knowledge_reports.sql), beside the
ClickHouse table of the same name, which no build writes there once the first boot copied
it (`server/knowledge/app/reports_boot.py`). Each read of
`server/knowledge/store/reports.py` answers from here under the Postgres authority, with
the same arguments and the same rows.

The writes and the row codec are those of every head table (`pg_heads.HeadTable`): a
report's first version is an insert that a filing of the same report, whose id is a hash of
the filing, meets as a primary-key conflict, and every later version replaces the head under
the version it was read at. Each write runs in a transaction that holds the org's report
lock shared (`pg.REPORTS_LOCK_KEY`, `record_writes.committed`); each transaction of the
erasure step `pg_reports.delete` holds it alone. The reporter's and the maintainers' words
(`WORDS`) are stored as json.dumps of their text; `search` and `resolution_action` are
stored as the ASCII JSON text the writer gives. `person_keys` is computed from the columns a
user erasure reads (`reports.row_person_keys`).

A namespace's reports grow without a cap, so a read that serves a page or a fold walks one
index in that index's order, under its own predicate, at most `knowledge_reports_scan_cap`
rows, and applies the caller's other filters to the rows it walked (`_Walk`): what it reads
is bounded whatever the filters match, and the answer says when the walk's range held more
rows than the cap (`ReportPage.capped`). A statement that a partial index serves writes the
index's predicate as literals, which a generic plan can prove; the caller's own lists
apply over the walk as parameters.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Any, NamedTuple, get_args

from server.core import pg
from server.core.errors import OverloadedError
from server.knowledge.domain.reports import (
    COLUMNS,
    OPEN_STATES,
    SAGA_COMPLETED,
    ReportPage,
    TargetKind,
    parse_resolution_action,
    row_person_keys,
)
from server.knowledge.store.pg_heads import BIGINT_MAX, HeadTable
from server.settings import settings

TABLE = "loom.knowledge_reports"
KEY = ("org", "namespace", "report_id")
# The reporter's and the maintainers' words, stored as json.dumps of their text.
WORDS = frozenset({"problem", "suggested_correction", "reason", "resolution_revision"})
# The columns that are not text. The counts are UInt64 in ClickHouse.
_TYPES = {
    "version": "bigint",
    "target_version": "bigint",
    "evidence": "text[]",
    "related": "text[]",
    "created_at": "timestamptz",
    "updated_at": "timestamptz",
}
HEADS = HeadTable(TABLE, KEY, COLUMNS, words=WORDS, types=_TYPES, person_keys=row_person_keys)
refuse_unstorable = HEADS.refuse_unstorable
copyable = HEADS.copyable
insert_new = HEADS.insert_new
update_at_version = HEADS.update_at_version
latest = HEADS.latest
copied = HEADS.copied
copy_columns = HEADS.copy_columns
copy = HEADS.copy

_SELECT = ", ".join(COLUMNS)
_LATEST_MANY = (
    f"SELECT {_SELECT} FROM {TABLE} WHERE org = $1 AND namespace = $2 "
    "AND report_id = ANY($3::text[])"
)


class ReportsBusy(OverloadedError):
    """A report write waited past `pg_commit_lock_timeout_ms` for the org's report lock,
    which a page of an erasure holds, or for the report's row, which another write holds."""


async def latest_many(org: str, namespace: str, report_ids: Sequence[str]) -> list[dict[str, Any]]:
    """The heads of the given reports that exist."""
    ids = [i for i in report_ids if not pg.unstorable(i)]
    if pg.unstorable((org, namespace)) or not ids:
        return []
    return [HEADS.out(r) for r in await pg.fetch(_LATEST_MANY, org, namespace, ids)]


async def latest_in(org: str, namespaces: Sequence[str], report_id: str) -> dict[str, Any] | None:
    """The head of the report `report_id` in any of `namespaces`, or None: a report id
    hashes its namespace, so at most one holds it."""
    names = [n for n in namespaces if not pg.unstorable(n)]
    if pg.unstorable((org, report_id)) or not names:
        return None
    row = await pg.fetchrow(
        f"SELECT {_SELECT} FROM {TABLE} WHERE org = $1 AND namespace = ANY($2::text[]) "
        "AND report_id = $3 LIMIT 1",
        org,
        names,
        report_id,
    )
    return None if row is None else HEADS.out(row)


async def reporters(org: str, pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """The reporter of each `(namespace, report_id)` pair that exists."""
    kept = [p for p in pairs if not pg.unstorable(p)]
    if pg.unstorable(org) or not kept:
        return {}
    rows = await pg.fetch(
        f"SELECT namespace, report_id, reporter FROM {TABLE} WHERE org = $1 "
        "AND (namespace, report_id) IN (SELECT * FROM unnest($2::text[], $3::text[]))",
        org,
        [ns for ns, _ in kept],
        [report_id for _, report_id in kept],
    )
    return {(str(r["namespace"]), str(r["report_id"])): str(r["reporter"]) for r in rows}


# OPEN_STATES as the partial indexes write them (a unit test ties the two).
_OPEN = "state IN ('open', 'taken', 'needs_evidence')"
_TARGETED = "target_kind <> ''"
_KINDS: tuple[str, ...] = get_args(TargetKind)  # what a targeted report's target_kind holds
_TAKEN = "kind = 'remove' AND state = 'taken'"
# A queue row holds every column but `search`, as the ClickHouse list's does.
_LIST_COLUMNS = ", ".join(c for c in COLUMNS if c != "search")
# What a fold reads of each walked row: its group, what it counts, what it filters on and
# the walk's order.
_FOLD_COLUMNS = (
    "target_kind, target_key, target_copy, target_version, agent, user_id, session_id, "
    "reporter, run_id, created_at, state, kind, assignee, report_id"
)
_NEWEST_CHANGE = "updated_at DESC, report_id"
_NEWEST_FILED = "created_at DESC, report_id"
_OLDEST_FILED = "created_at, report_id"
# Index rows one statement of a walk over the taken removal requests reads.
_TAKEN_BATCH = 500  # not a setting: a bound on one statement


class _Walk(NamedTuple):
    """The index a page or a fold reads, in that index's order: its predicate past org
    and namespace with `{}` for each parameter, and the caller's filters the predicate
    already holds. With `kinds`, one read a target kind, as for an address named without
    its kind: the index leads with the kind, so each read follows its order."""

    where: str
    params: tuple[Any, ...]
    order: str
    holds: frozenset[str] = frozenset()
    kinds: tuple[str, ...] = ()

    def reads(self, args: pg.Args, columns: str, limit: int) -> list[str]:
        """The walk's statements, each its index's first `limit` rows in its order."""
        where = self.where.format(*(args(v) for v in self.params))
        wheres = [f"target_kind = '{k}' AND {where}" for k in self.kinds] or [where]
        n = args(limit)
        return [
            f"SELECT {columns} FROM {TABLE} WHERE org = $1 AND namespace = $2 AND {w}"
            f" ORDER BY {self.order} LIMIT {n}"
            for w in wheres
        ]


def _filters(
    org: str,
    namespace: str,
    *,
    states: Sequence[str],
    kinds: Sequence[str],
    target_kind: str,
    target_key: str,
    target_version: int | None,
    assignee: str,
    reporter: str,
    copies: Sequence[str] | None,
) -> dict[str, tuple[str, Any]] | None:
    """The queue's filters the caller sent, by name: each a predicate with `{}` for its
    parameter, those of the ClickHouse list (`reports._filters`) one for one. None when
    one binds a value no row holds: text Postgres cannot store, or a version past bigint."""
    named = (org, namespace, states, kinds, target_kind, target_key, assignee, reporter)
    if pg.unstorable(named) or (target_version is not None and target_version > BIGINT_MAX):
        return None
    out: dict[str, tuple[str, Any]] = {}
    if states:
        out["states"] = ("state = ANY({}::text[])", list(states))
    if kinds:
        out["kinds"] = ("kind = ANY({}::text[])", list(kinds))
    if target_kind:
        out["target_kind"] = ("target_kind = {}", target_kind)
    if target_key:
        out["target_key"] = ("target_key = {}", target_key)
    if target_version is not None:
        out["target_version"] = ("target_version = {}::bigint", int(target_version))
    if assignee:
        out["assignee"] = ("assignee = {}", assignee)
    if reporter:
        out["reporter"] = ("reporter = {}", reporter)
    if copies is not None:
        kept = [c for c in copies if not pg.unstorable(c)]
        out["copies"] = ("(target_kind <> 'document' OR target_copy = ANY({}::text[]))", kept)
    return out


def _open_walk(states: Sequence[str]) -> frozenset[str] | None:
    """For `states` inside OPEN_STATES, the filters an open index's predicate holds (the
    states, when they are all of OPEN_STATES); None when an open index cannot serve them."""
    if not states or not set(states) <= set(OPEN_STATES):
        return None
    return frozenset({"states"}) if set(states) == set(OPEN_STATES) else frozenset()


def _at_address(f: Mapping[str, tuple[str, Any]], order: str) -> _Walk:
    """The reports at one address in `order`: newest filed first
    (`knowledge_reports_by_target`) or newest change first
    (`knowledge_reports_by_target_changed`)."""
    if "target_kind" in f:
        return _Walk(
            "target_kind = {} AND target_key = {}",
            (f["target_kind"][1], f["target_key"][1]),
            order,
            frozenset({"target_kind", "target_key"}),
        )
    return _Walk("target_key = {}", (f["target_key"][1],), order, frozenset({"target_key"}), _KINDS)


def _by_assignee(f: Mapping[str, tuple[str, Any]]) -> _Walk:
    """An assignee's reports, newest change first (`knowledge_reports_by_assignee`)."""
    return _Walk(
        "assignee = {} AND assignee <> ''",
        (f["assignee"][1],),
        _NEWEST_CHANGE,
        frozenset({"assignee"}),
    )


def _list_walk(f: Mapping[str, tuple[str, Any]], states: Sequence[str], order: str) -> _Walk:
    """The walk a page in `order` reads, the first that applies: a reporter's reports, an
    assignee's, the reports at an address, the open reports, else the queue. A page holds
    the first rows of its walk, so the walk must read in the page's order: ValueError for
    an order its walk does not read, which only the open reports read oldest filed first."""
    if "reporter" in f:
        walk = _Walk("reporter = {}", (f["reporter"][1],), _NEWEST_CHANGE, frozenset({"reporter"}))
    elif "assignee" in f:
        walk = _by_assignee(f)
    elif "target_key" in f:
        walk = _at_address(f, _NEWEST_CHANGE)
    elif (holds := _open_walk(states)) is not None:
        walk = _Walk(_OPEN, (), order, holds)
    else:
        walk = _Walk("TRUE", (), _NEWEST_CHANGE)
    if walk.order != order:
        raise ValueError(f"no walk of the reports reads {order!r} under {sorted(f)}")
    return walk


def _fold_walk(f: Mapping[str, tuple[str, Any]], states: Sequence[str]) -> _Walk:
    """The walk a fold reads, the first that applies: a reporter's targeted reports, the
    reports at an address, an assignee's, the open targeted reports, else the targeted
    reports; newest filed first but for the assignee's, newest changed first."""
    if "reporter" in f:
        return _Walk(
            "reporter = {} AND " + _TARGETED,
            (f["reporter"][1],),
            _NEWEST_FILED,
            frozenset({"reporter"}),
        )
    if "target_key" in f:
        return _at_address(f, _NEWEST_FILED)
    if "assignee" in f:
        return _by_assignee(f)
    if (holds := _open_walk(states)) is not None:
        return _Walk(f"{_OPEN} AND {_TARGETED}", (), _NEWEST_FILED, holds)
    return _Walk(_TARGETED, (), _NEWEST_FILED)


def _walked(walk: _Walk, args: pg.Args, columns: str, cap: int) -> str:
    """The walk as a subquery: its index's first `cap` rows in its order. A subquery with
    a LIMIT is not flattened, so the caller's filters apply over these rows alone."""
    reads = walk.reads(args, columns, cap)
    if len(reads) == 1:
        return reads[0]
    # One read a target kind: the first `cap` rows of their union.
    union = " UNION ALL ".join(f"({r})" for r in reads)
    return f"{union} ORDER BY {walk.order} LIMIT {args(cap)}"


def _rest(f: Mapping[str, tuple[str, Any]], walk: _Walk, args: pg.Args) -> list[str]:
    """The caller's filters the walk's predicate does not hold, bound in `args`."""
    return [sql.format(args(v)) for name, (sql, v) in f.items() if name not in walk.holds]


async def _capped(org: str, namespace: str, walk: _Walk, cap: int) -> bool:
    """Whether the walk's range holds more rows than `cap`: index-only reads of at most
    `cap` + 1 rows each."""
    args = pg.Args(org, namespace)
    union = " UNION ALL ".join(f"({r})" for r in walk.reads(args, "1", cap + 1))
    sql = f"SELECT 1 FROM ({union}) w OFFSET {args(cap)} LIMIT 1"
    return await pg.fetchval(sql, *args.values) is not None


async def list_reports(
    org: str,
    namespace: str,
    *,
    states: Sequence[str],
    kinds: Sequence[str],
    target_kind: str,
    target_key: str,
    assignee: str,
    reporter: str,
    limit: int,
    target_version: int | None = None,
    copies: Sequence[str] | None = None,
    oldest_first: bool = False,
) -> ReportPage:
    """The namespace's reports, newest change first, or with `oldest_first` the oldest
    filed first, under the queue's filters, each row every column but `search`: the
    ClickHouse list's answer over the rows of one walk in the page's order (`_list_walk`),
    at most `knowledge_reports_scan_cap` of them. A page short of `limit` asks whether the
    walk stopped at the cap (`capped`) when its filters could have left matches past it."""
    f = _filters(
        org,
        namespace,
        states=states,
        kinds=kinds,
        target_kind=target_kind,
        target_key=target_key,
        target_version=target_version,
        assignee=assignee,
        reporter=reporter,
        copies=copies,
    )
    if f is None:
        return ReportPage([])
    order = _OLDEST_FILED if oldest_first else _NEWEST_CHANGE
    walk = _list_walk(f, states, order)
    cap = settings.knowledge_reports_scan_cap
    args = pg.Args(org, namespace)
    inner = _walked(walk, args, _LIST_COLUMNS, cap)
    rest = _rest(f, walk, args)
    where = f" WHERE {' AND '.join(rest)}" if rest else ""
    sql = f"SELECT {_LIST_COLUMNS} FROM ({inner}) w{where} ORDER BY {order} LIMIT {args(limit)}"
    rows = [HEADS.out(r) for r in await pg.fetch(sql, *args.values)]
    # A full page says more match by itself; a short one walked to its range's end unless a
    # filter dropped walked rows or the walk read the cap.
    short = len(rows) < limit
    capped = short and (bool(rest) or len(rows) >= cap) and await _capped(org, namespace, walk, cap)
    return ReportPage(rows, capped)


async def fold_by_target(
    org: str,
    namespace: str,
    *,
    states: Sequence[str],
    kinds: Sequence[str],
    target_kind: str,
    target_key: str,
    assignee: str,
    reporter: str,
    limit: int,
    target_version: int | None = None,
    copies: Sequence[str] | None = None,
) -> ReportPage:
    """The ClickHouse fold (`reports.fold_by_target`) over the rows of one walk
    (`_fold_walk`), at most `knowledge_reports_scan_cap` of them: its grouping, counts and
    order run over those rows alone. `capped` says whether the walk's range held more, so
    the counts are floors; a walk that read fewer rows than the cap needs no probe."""
    f = _filters(
        org,
        namespace,
        states=states,
        kinds=kinds,
        target_kind=target_kind,
        target_key=target_key,
        target_version=target_version,
        assignee=assignee,
        reporter=reporter,
        copies=copies,
    )
    if f is None:
        return ReportPage([])
    walk = _fold_walk(f, states)
    cap = settings.knowledge_reports_scan_cap
    args = pg.Args(org, namespace)
    inner = _walked(walk, args, _FOLD_COLUMNS, cap)
    where = " AND ".join([_TARGETED, *_rest(f, walk, args)])
    # `walked` counts the walk's rows before the filters drop any.
    sql = (
        "SELECT target_kind, target_key, target_copy, target_version,"
        " CASE WHEN target_kind = 'memory' THEN agent ELSE '' END AS at_agent,"
        " CASE WHEN target_kind = 'memory' THEN user_id ELSE '' END AS at_user,"
        " CASE WHEN target_kind = 'memory' THEN session_id ELSE '' END AS at_session,"
        " count(*) AS report_count,"
        " count(DISTINCT reporter) AS reporter_count,"
        " count(DISTINCT run_id) FILTER (WHERE run_id <> '') AS run_count,"
        " max(created_at) AS last_reported_at,"
        " max(walked) AS walked"
        f" FROM (SELECT *, count(*) OVER () AS walked FROM ({inner}) r) w WHERE {where}"
        " GROUP BY 1, 2, 3, 4, 5, 6, 7"
        " ORDER BY last_reported_at DESC, 1, 2, 3, 4, 5, 6, 7"
        f" LIMIT {args(limit)}"
    )
    rows = [HEADS.out(r) for r in await pg.fetch(sql, *args.values)]
    walked = int(rows[0]["walked"]) if rows else None
    for row in rows:
        del row["walked"]
    # With no row left after the filters the walk's size is unknown, so the probe answers.
    capped = (walked is None or walked >= cap) and await _capped(org, namespace, walk, cap)
    return ReportPage(rows, capped)


async def item_report_refs(
    org: str, namespace: str, target_kind: str, target_key: str, *, limit: int
) -> list[dict[str, Any]]:
    """Up to `limit` of the reports about the namespace's own item at `target_key`,
    newest filed first, through the target index."""
    if pg.unstorable((org, namespace, target_kind, target_key)):
        return []
    rows = await pg.fetch(
        "SELECT report_id, state, target_version, target_sha256, resolution_revision,"
        f" created_at FROM {TABLE} WHERE org = $1 AND namespace = $2"
        " AND target_kind = $3 AND target_key = $4 AND target_copy = ''"
        " ORDER BY created_at DESC, report_id LIMIT $5",
        org,
        namespace,
        target_kind,
        target_key,
        int(limit),
    )
    return [HEADS.out(r) for r in rows]


async def copies_at(org: str, namespace: str, target_key: str) -> list[str]:
    """The copies the namespace's document reports at `target_key` are about, read from
    the target index alone."""
    if pg.unstorable((org, namespace, target_key)):
        return []
    rows = await pg.fetch(
        f"SELECT DISTINCT target_copy FROM {TABLE} WHERE org = $1 AND namespace = $2"
        " AND target_kind = 'document' AND target_key = $3",
        org,
        namespace,
        target_key,
    )
    return [str(r["target_copy"]) for r in rows]


_OPEN_COUNTS = (
    "SELECT count(*) FILTER (WHERE kind = 'missing') AS missing,"
    " count(*) FILTER (WHERE kind = 'incorrect') AS incorrect,"
    " count(*) FILTER (WHERE kind = 'outdated') AS outdated,"
    " count(*) FILTER (WHERE kind = 'remove') AS remove,"
    f" min(created_at) AS oldest_at FROM {TABLE}"
    f" WHERE org = $1 AND namespace = $2 AND {_OPEN}"
)


async def open_counts(org: str, namespace: str) -> dict[str, Any]:
    """The namespace's open reports counted by kind and when the oldest was filed, read
    from the open index alone."""
    if pg.unstorable((org, namespace)):
        return {"missing": 0, "incorrect": 0, "outdated": 0, "remove": 0, "oldest_at": None}
    return HEADS.out(await pg.fetchrow(_OPEN_COUNTS, org, namespace))


# Main's `sipHash64(report_id, day)` order: any order stable for a day serves it. The ids
# are chosen from the open index alone, the words read for those only.
_OPEN_MISSING = (
    f"SELECT report_id, problem, created_at FROM {TABLE} WHERE org = $1 AND namespace = $2"
    " AND report_id = ANY(ARRAY("
    f"SELECT report_id FROM {TABLE} WHERE org = $1 AND namespace = $2"
    " AND state IN ('open', 'taken') AND kind = 'missing' AND target_kind = ''"
    " ORDER BY hashtextextended(report_id || $3, 0), report_id LIMIT $4"
    ")) ORDER BY created_at, report_id"
)


async def open_missing(org: str, namespace: str, day: date, limit: int) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's open or taken `missing` reports with no target,
    chosen by a hash of each id with `day`, oldest filed first."""
    if pg.unstorable((org, namespace)):
        return []
    rows = await pg.fetch(_OPEN_MISSING, org, namespace, day.isoformat(), int(limit))
    return [HEADS.out(r) for r in rows]


# The reports a count of the reported targets reads, newest filed first
# (`knowledge_reports_open_targeted`, whose INCLUDE holds the kind).
_ON_TARGETS = _Walk(
    f"{_OPEN} AND {_TARGETED} AND kind IN ('incorrect', 'outdated')", (), _NEWEST_FILED
)
# No alias is a column of the table: a same-name alias would hide the column in the
# GROUP BY. `walked` is how many reports the walk read, which tells whether it may have
# stopped at the cap.
_OPEN_ON_TARGETS = (
    "SELECT target_kind,"
    " CASE WHEN target_copy = '' THEN target_key ELSE '' END AS shown_key,"
    " target_copy <> '' AS mirrored,"
    " CASE WHEN target_kind = 'memory' THEN agent ELSE '' END AS at_agent,"
    " CASE WHEN target_kind = 'memory' THEN user_id ELSE '' END AS at_user,"
    " CASE WHEN target_kind = 'memory' THEN session_id ELSE '' END AS at_session,"
    " count(*) AS reports,"
    " (array_agg(report_id ORDER BY created_at DESC, report_id DESC))[1] AS newest,"
    " sum(count(*)) OVER () AS walked"
    " FROM (SELECT target_kind, target_key, target_copy, agent, user_id, session_id,"
    f" created_at, report_id FROM {TABLE} WHERE org = $1 AND namespace = $2"
    f" AND {_ON_TARGETS.where} ORDER BY {_ON_TARGETS.order} LIMIT $4) w"
    " GROUP BY target_kind, target_key, target_copy, at_agent, at_user, at_session"
    " ORDER BY reports DESC, target_kind, mirrored, shown_key,"
    " at_agent, at_user, at_session, newest"
    " LIMIT $3"
)


async def open_on_targets(org: str, namespace: str, limit: int) -> ReportPage:
    """Up to `limit` of the memory rows and documents an open `incorrect` or `outdated`
    report is about, most reports first, counted over the newest
    `knowledge_reports_scan_cap` of those reports. With more of them open the counts are
    floors and the order is theirs (`capped`)."""
    if pg.unstorable((org, namespace)):
        return ReportPage([])
    cap = settings.knowledge_reports_scan_cap
    rows = [HEADS.out(r) for r in await pg.fetch(_OPEN_ON_TARGETS, org, namespace, int(limit), cap)]
    walked = int(rows[0]["walked"]) if rows else 0
    for row in rows:
        del row["walked"]
    capped = walked >= cap and await _capped(org, namespace, _ON_TARGETS, cap)
    return ReportPage(rows, capped)


async def open_on_memory_claims(
    org: str,
    namespace: str,
    claims: Sequence[tuple[str, str]],
    *,
    reporter: str | None,
    per_claim: int,
) -> list[dict[str, Any]]:
    """Up to `per_claim` of the open reports on each of `claims`, a namespace-wide memory
    row's `(memory_key, content_sha256)`, by key, newest change first, through the target
    index; with `reporter`, only that person's."""
    kept = [c for c in claims if not pg.unstorable(c)]
    if pg.unstorable((org, namespace, reporter)) or not kept:
        return []
    args = pg.Args(org, namespace, [k for k, _ in kept], [sha for _, sha in kept])
    mine = "" if reporter is None else f" AND reporter = {args(reporter)}"
    each, total = args(int(per_claim)), args(int(per_claim) * len(kept))
    rows = await pg.fetch(
        "SELECT report_id, kind, state, target_key, target_sha256, reporter, updated_at FROM ("
        "SELECT report_id, kind, state, target_key, target_sha256, reporter, updated_at,"
        " row_number() OVER (PARTITION BY target_key ORDER BY updated_at DESC, report_id) AS n"
        f" FROM {TABLE} WHERE org = $1 AND namespace = $2 AND target_kind = 'memory'"
        " AND target_key = ANY($3::text[])"
        " AND agent = '-' AND user_id = '-' AND session_id = '-'"
        " AND (target_key, target_sha256) IN (SELECT * FROM unnest($3::text[], $4::text[]))"
        f" AND {_OPEN}{mine}"
        f") r WHERE n <= {each} ORDER BY target_key, updated_at DESC, report_id LIMIT {total}",
        *args.values,
    )
    return [HEADS.out(r) for r in rows]


_TAKEN_IN_ORG = (
    f"SELECT namespace, report_id, resolution_action FROM {TABLE} WHERE org = $1 AND {_TAKEN}"
    " AND (namespace, report_id) > ($2, $3) ORDER BY namespace, report_id LIMIT $4"
)
_TAKEN_IN_NAMESPACE = (
    f"SELECT namespace, report_id, resolution_action FROM {TABLE}"
    f" WHERE org = $1 AND namespace = $2 AND {_TAKEN}"
    " AND report_id > $3 ORDER BY report_id LIMIT $4"
)


class _Taken(NamedTuple):
    """A removal request held taken, with its stored action read back (`{}` for none)."""

    namespace: str
    report_id: str
    action: dict[str, str]


async def _taken_batch(org: str, after: tuple[str, str], namespace: str | None) -> list[_Taken]:
    """The next _TAKEN_BATCH removal requests held taken past `after`, in the org's
    `(namespace, report_id)` order or, with `namespace`, in that namespace's id order,
    through the index of taken removal requests. A request's action is decided here, by
    the parser the writers use, never by a Postgres JSON function: an action that is not
    one matches nothing, as ClickHouse's JSONExtractString '' does."""
    if namespace is None:
        rows = await pg.fetch(_TAKEN_IN_ORG, org, after[0], after[1], _TAKEN_BATCH)
    else:
        rows = await pg.fetch(_TAKEN_IN_NAMESPACE, org, namespace, after[1], _TAKEN_BATCH)
    return [
        _Taken(
            str(r["namespace"]),
            str(r["report_id"]),
            parse_resolution_action(str(r["resolution_action"])) or {},
        )
        for r in rows
    ]


async def taken_by_erasure(
    org: str, erasure_id: str, *, after: tuple[str, str], limit: int
) -> list[tuple[str, str]]:
    """The `(namespace, report_id)` of the org's removal requests held taken for the
    speaker erasure `erasure_id`, in that order after `after`, at most `limit`. The walk
    goes on past a batch until it holds `limit` or the taken requests end, so a page may
    read one batch past its last row, which the next page reads again."""
    if pg.unstorable((org, erasure_id, after)):
        return []
    out: list[tuple[str, str]] = []
    while True:
        batch = await _taken_batch(org, after, None)
        for t in batch:
            if t.action.get("kind") == "speaker_erasure" and t.action.get("ref") == erasure_id:
                out.append((t.namespace, t.report_id))
                if len(out) >= limit:
                    return out
        if len(batch) < _TAKEN_BATCH:
            return out
        after = (batch[-1].namespace, batch[-1].report_id)


async def completed_taking(org: str, erasure_ids: Collection[str]) -> set[str]:
    """The ids among `erasure_ids` that hold a removal request taken whose action records
    the saga completed; the walk ends once each id is found."""
    wanted = {e for e in erasure_ids if not pg.unstorable(e)}
    if pg.unstorable(org) or not wanted:
        return set()
    found: set[str] = set()
    after = ("", "")
    while True:
        batch = await _taken_batch(org, after, None)
        for t in batch:
            ref = t.action.get("ref", "")
            if (
                ref in wanted
                and t.action.get("kind") == "speaker_erasure"
                and t.action.get("saga") == SAGA_COMPLETED
            ):
                found.add(ref)
        if found == wanted or len(batch) < _TAKEN_BATCH:
            return found
        after = (batch[-1].namespace, batch[-1].report_id)


async def taken_by_document(
    org: str, namespace: str, addresses: Collection[str], *, after: str, limit: int
) -> list[str]:
    """The ids of the namespace's removal requests held taken until the item at one of
    `addresses` is removed, in id order after `after`, at most `limit`, walked in batches
    as `taken_by_erasure` walks."""
    if pg.unstorable((org, namespace, after)) or not addresses:
        return []
    wanted = set(addresses)
    out: list[str] = []
    cursor = ("", after)
    while True:
        batch = await _taken_batch(org, cursor, namespace)
        for t in batch:
            if (
                t.action.get("kind") in ("rule_added", "deleted_for_good")
                and t.action.get("address") in wanted
            ):
                out.append(t.report_id)
                if len(out) >= limit:
                    return out
        if len(batch) < _TAKEN_BATCH:
            return out
        cursor = ("", batch[-1].report_id)
