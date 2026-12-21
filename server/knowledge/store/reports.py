"""Every statement over loom.knowledge_reports.

A ReplacingMergeTree(version) sorted by (org, namespace, report_id): submit writes
version 1 and each change the next version of the whole row, so a read takes the latest
with FINAL. Every read filters on the (org, namespace) prefix.

Under the Postgres authority a report is a Postgres head (`pg_reports`): each read here
answers from there, with the same arguments and rows, and no build writes this table. The
first boot copies its rows there (`FROZEN`), and they stay here frozen, where the
ClickHouse erasure steps still reach them; a report whose note a speaker erasure replaces
has its frozen versions rewritten too (`rewrite_frozen_note`).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from server.core import mode_steps, pg
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.reports import (
    COLUMNS,
    FINAL_STATES,
    NOTE_REMOVED,
    OPEN_STATES,
    SAGA_COMPLETED,
    ReportPage,
)
from server.knowledge.store import pg_reports

TABLE = "loom.knowledge_reports"
_SELECT = ", ".join(f"`{c}`" for c in COLUMNS)
# The queue serves no search reference, the widest column of a report: a page reads the
# namespace's reports before its limit, so it leaves the column unread.
_LIST_SELECT = ", ".join(f"`{c}`" for c in COLUMNS if c != "search")
# A change reads the head another replica just wrote: a stale head would pass a version
# check and write a second version with the same number.
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"
# The removal requests one read of `taken_by_erasure` or `taken_by_document` answers.
TAKEN_PAGE = 100  # not a setting: a page size; the finishers read every page


async def insert_version(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """One version of a report, every column, inserted synchronously so it is written
    before the change answers; a sequential read on any replica then sees it."""
    await (ch or _default_client()).insert(
        TABLE,
        [{c: row[c] for c in COLUMNS}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def latest(
    org: str, namespace: str, report_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of one report, or None when it does not exist, read with
    sequential consistency."""
    if pg.enabled():
        return await pg_reports.latest(org, namespace, report_id)
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND report_id = {id:String}"
        " LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "id": report_id},
    )
    return dict(row) if row else None


async def latest_in(
    org: str, namespaces: list[str], report_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of the report `report_id` in any of `namespaces`, or None, read
    with sequential consistency: a report id hashes its namespace, so at most one holds
    it."""
    if pg.enabled():
        return await pg_reports.latest_in(org, namespaces, report_id)
    if not namespaces:
        return None
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND report_id = {id:String} LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "nss": namespaces, "id": report_id},
    )
    return dict(row) if row else None


async def latest_many(
    org: str, namespace: str, report_ids: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The latest versions of the given reports that exist, read with sequential
    consistency."""
    if pg.enabled():
        return await pg_reports.latest_many(org, namespace, report_ids)
    if not report_ids:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND report_id IN {ids:Array(String)}" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "ids": report_ids},
    )
    return [dict(r) for r in rows]


async def reporters(
    org: str, pairs: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], str]:
    """The reporter of each `(namespace, report_id)` pair that exists, read with
    sequential consistency: one statement for a record that names reports of several
    namespaces."""
    if pg.enabled():
        return await pg_reports.reporters(org, pairs)
    if not pairs:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, report_id, reporter FROM {TABLE} FINAL"
        " WHERE org = {org:String}"
        " AND (namespace, report_id) IN {pairs:Array(Tuple(String, String))}" + _SEQUENTIAL,
        params={"org": org, "pairs": pairs},
    )
    return {(str(r["namespace"]), str(r["report_id"])): str(r["reporter"]) for r in rows}


def _filters(
    org: str,
    namespace: str,
    *,
    states: list[str],
    kinds: list[str],
    target_kind: str,
    target_key: str,
    target_version: int | None,
    assignee: str,
    reporter: str,
    copies: list[str] | None,
) -> tuple[list[str], dict[str, Any]]:
    """The predicates and parameters of the queue's filters, for the list and for the
    fold, so the two never match different reports. An empty filter matches every
    report; `reporter` and `assignee` compare exactly; `target_version` None is no
    filter and 0 is revision 0. With `copies`, a document report matches only when its
    copy is one of them."""
    where = ["org = {org:String}", "namespace = {ns:String}"]
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if states:
        where.append("state IN {states:Array(String)}")
        params["states"] = states
    if kinds:
        where.append("kind IN {kinds:Array(String)}")
        params["kinds"] = kinds
    if target_kind:
        where.append("target_kind = {tk:String}")
        params["tk"] = target_kind
    if target_key:
        where.append("target_key = {tkey:String}")
        params["tkey"] = target_key
    if target_version is not None:
        where.append("target_version = {tv:UInt64}")
        params["tv"] = int(target_version)
    if assignee:
        where.append("assignee = {assignee:String}")
        params["assignee"] = assignee
    if reporter:
        where.append("reporter = {reporter:String}")
        params["reporter"] = reporter
    if copies is not None:
        where.append("(target_kind != 'document' OR has({copies:Array(String)}, target_copy))")
        params["copies"] = copies
    return where, params


async def list_reports(
    org: str,
    namespace: str,
    *,
    states: list[str],
    kinds: list[str],
    target_kind: str,
    target_key: str,
    assignee: str,
    reporter: str,
    limit: int,
    target_version: int | None = None,
    copies: list[str] | None = None,
    oldest_first: bool = False,
    ch: _CHClient | None = None,
) -> ReportPage:
    """The namespace's reports, newest change first, or with `oldest_first` the oldest
    filed first, read with sequential consistency so a page shows every acknowledged
    change, under the queue's filters (`_filters`), which apply before the limit. A row
    holds every column but `search`. The whole namespace is read, so the page is never
    `capped`; under the Postgres authority a walk of at most the scan cap's rows is."""
    if pg.enabled():
        return await pg_reports.list_reports(
            org,
            namespace,
            states=states,
            kinds=kinds,
            target_kind=target_kind,
            target_key=target_key,
            assignee=assignee,
            reporter=reporter,
            limit=limit,
            target_version=target_version,
            copies=copies,
            oldest_first=oldest_first,
        )
    where, params = _filters(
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
    order = "created_at ASC, report_id" if oldest_first else "updated_at DESC, report_id"
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_LIST_SELECT} FROM {TABLE} FINAL WHERE {' AND '.join(where)}"
        f" ORDER BY {order} LIMIT {{limit:UInt32}}" + _SEQUENTIAL,
        params={**params, "limit": limit},
    )
    return ReportPage([dict(r) for r in rows])


async def fold_by_target(
    org: str,
    namespace: str,
    *,
    states: list[str],
    kinds: list[str],
    target_kind: str,
    target_key: str,
    assignee: str,
    reporter: str,
    limit: int,
    target_version: int | None = None,
    copies: list[str] | None = None,
    ch: _CHClient | None = None,
) -> ReportPage:
    """Up to `limit` of the revisions the namespace's reports are about, the one reported
    last first: each with how many reports name it (`report_count`), from how many
    reporters (`reporter_count`) and runs (`run_count`; a report that names no run adds
    none) and when the newest was filed (`last_reported_at`). One row is a kind, a key,
    a document's copy, a revision and, for a memory, the row identity (`at_agent`,
    `at_user`, `at_session`): two copies at one address and two rows at one key fold
    apart. A report with no target is in no row. The queue's filters (`_filters`) apply
    before the grouping. The order ends in the whole group key, so two reads cut the
    same rows. Read with sequential consistency, over the whole namespace, so the page is
    never `capped`."""
    if pg.enabled():
        return await pg_reports.fold_by_target(
            org,
            namespace,
            states=states,
            kinds=kinds,
            target_kind=target_kind,
            target_key=target_key,
            assignee=assignee,
            reporter=reporter,
            limit=limit,
            target_version=target_version,
            copies=copies,
        )
    where, params = _filters(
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
    # No alias is a column of the table: a same-name alias shadows the column in every
    # clause, the GROUP BY included.
    rows = await (ch or _default_client()).query_all(
        "SELECT target_kind, target_key, target_copy, target_version,"
        " if(target_kind = 'memory', agent, '') AS at_agent,"
        " if(target_kind = 'memory', user_id, '') AS at_user,"
        " if(target_kind = 'memory', session_id, '') AS at_session,"
        " count() AS report_count,"
        " uniqExact(reporter) AS reporter_count,"
        " uniqExactIf(run_id, run_id != '') AS run_count,"
        " max(created_at) AS last_reported_at"
        f" FROM {TABLE} FINAL WHERE {' AND '.join(where)} AND target_kind != ''"
        " GROUP BY target_kind, target_key, target_copy, target_version,"
        " at_agent, at_user, at_session"
        " ORDER BY last_reported_at DESC, target_kind, target_key, target_copy,"
        " target_version, at_agent, at_user, at_session"
        " LIMIT {n:UInt32}" + _SEQUENTIAL,
        params={**params, "n": int(limit)},
    )
    return ReportPage([dict(r) for r in rows])


async def item_report_refs(
    org: str,
    namespace: str,
    target_kind: str,
    target_key: str,
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the reports about the namespace's own item at `target_key`,
    newest filed first: each report's id, state, the version and content hash it named
    and the revision that resolved it, and no one's words. A report on a mirrored copy
    at the same address is not one of them. Read with sequential consistency."""
    if pg.enabled():
        return await pg_reports.item_report_refs(
            org, namespace, target_kind, target_key, limit=limit
        )
    rows = await (ch or _default_client()).query_all(
        "SELECT report_id, state, target_version, target_sha256, resolution_revision,"
        f" created_at FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND target_kind = {tk:String} AND target_key = {tkey:String} AND target_copy = ''"
        " ORDER BY created_at DESC, report_id"
        " LIMIT {limit:UInt32}" + _SEQUENTIAL,
        params={
            "org": org,
            "ns": namespace,
            "tk": target_kind,
            "tkey": target_key,
            "limit": int(limit),
        },
    )
    return [dict(r) for r in rows]


async def copies_at(
    org: str, namespace: str, target_key: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The copies the namespace's document reports at `target_key` are about: the
    namespace's own ('') and one per mirrored source. Read with sequential consistency:
    the list keeps only these copies, so a copy this read missed drops its reports."""
    if pg.enabled():
        return await pg_reports.copies_at(org, namespace, target_key)
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT target_copy FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND target_kind = 'document' AND target_key = {tkey:String}" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "tkey": target_key},
    )
    return [str(r["target_copy"]) for r in rows]


async def open_counts(org: str, namespace: str, *, ch: _CHClient | None = None) -> dict[str, Any]:
    """The namespace's open reports counted by kind (`missing`, `incorrect`, `outdated`,
    `remove`) and when the oldest was filed (`oldest_at`, None when none is open). An
    aggregate with no GROUP BY answers exactly one row, so an answer of any other size
    raises. Read with sequential consistency."""
    if pg.enabled():
        return await pg_reports.open_counts(org, namespace)
    (row,) = await (ch or _default_client()).query_all(
        "SELECT countIf(kind = 'missing') AS missing,"
        " countIf(kind = 'incorrect') AS incorrect,"
        " countIf(kind = 'outdated') AS outdated,"
        " countIf(kind = 'remove') AS remove,"
        " minOrNull(created_at) AS oldest_at"
        f" FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND state IN {states:Array(String)}" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "states": list(OPEN_STATES)},
    )
    return dict(row)


async def open_missing(
    org: str, namespace: str, day: date, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's `missing` reports with no target that are `open`
    or `taken`, each with its id, its words and when it was filed, oldest filed first.
    Which of them are read is decided by a hash of the report's id with `day`, so the
    window moves each day and a report behind others no document answers is read on
    another one. `day` is bound, never read inside the statement: two reads of one day
    name the same reports. Read with sequential consistency."""
    if pg.enabled():
        return await pg_reports.open_missing(org, namespace, day, limit)
    rows = await (ch or _default_client()).query_all(
        "SELECT report_id, problem, created_at FROM ("
        f"SELECT report_id, problem, created_at FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND kind = 'missing' AND target_kind = '' AND state IN ('open', 'taken')"
        " ORDER BY sipHash64(report_id, {day:Date}), report_id"
        " LIMIT {n:UInt32}"
        ") ORDER BY created_at, report_id" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "day": day, "n": int(limit)},
    )
    return [dict(r) for r in rows]


async def open_on_targets(
    org: str, namespace: str, limit: int, *, ch: _CHClient | None = None
) -> ReportPage:
    """Up to `limit` of the memory rows and documents an open `incorrect` or `outdated`
    report is about, most reports first: each with its count (`reports`) and its newest
    report's id (`newest`). A memory is one row identity (`at_agent`, `at_user`,
    `at_session`); a document is one copy at one address, whoever reported it. A mirrored
    copy is `mirrored` with an empty `shown_key`, and the order names neither its address
    nor its copy, so neither leaves the statement. Read with sequential consistency.
    Under the Postgres authority the counts read at most `knowledge_reports_scan_cap`
    reports (`pg_reports.open_on_targets`)."""
    if pg.enabled():
        return await pg_reports.open_on_targets(org, namespace, limit)
    # No alias is a column of the table: a same-name alias shadows the column in every
    # clause, the GROUP BY included.
    rows = await (ch or _default_client()).query_all(
        "SELECT target_kind,"
        " if(target_copy = '', target_key, '') AS shown_key,"
        " target_copy != '' AS mirrored,"
        " if(target_kind = 'memory', agent, '') AS at_agent,"
        " if(target_kind = 'memory', user_id, '') AS at_user,"
        " if(target_kind = 'memory', session_id, '') AS at_session,"
        " count() AS reports,"
        " argMax(report_id, (created_at, report_id)) AS newest"
        f" FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND state IN {states:Array(String)}"
        " AND kind IN ('incorrect', 'outdated') AND target_kind != ''"
        " GROUP BY target_kind, target_key, target_copy, at_agent, at_user, at_session"
        " ORDER BY reports DESC, target_kind, mirrored, shown_key,"
        " at_agent, at_user, at_session, newest"
        " LIMIT {n:UInt32}" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "states": list(OPEN_STATES), "n": int(limit)},
    )
    return ReportPage([dict(r) for r in rows])


async def open_on_memory_claims(
    org: str,
    namespace: str,
    claims: list[tuple[str, str]],
    *,
    reporter: str | None,
    per_claim: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `per_claim` of the reports that are not closed on each of `claims`, a
    namespace-wide memory row's `(memory_key, content_sha256)`: by key, newest change
    first, each with its id, kind, state and reporter and no one's words. A report on
    another identity's row of the key, or on another text of it, is on another target
    and takes no place among them. With `reporter`, only that person's. No claim, no
    statement. The caller opens `own_write_reads` to read a report it just filed."""
    if pg.enabled():
        return await pg_reports.open_on_memory_claims(
            org, namespace, claims, reporter=reporter, per_claim=per_claim
        )
    if not claims:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "claims": claims,
        "closed": sorted(FINAL_STATES),
        "each": int(per_claim),
        "total": int(per_claim) * len(claims),
    }
    mine = ""
    if reporter is not None:
        mine = " AND reporter = {reporter:String}"
        params["reporter"] = reporter
    rows = await (ch or _default_client()).query_all(
        "SELECT report_id, kind, state, target_key, target_sha256, reporter, updated_at"
        f" FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND target_kind = 'memory'"
        " AND agent = '-' AND user_id = '-' AND session_id = '-'"
        " AND (target_key, target_sha256) IN {claims:Array(Tuple(String, String))}"
        " AND state NOT IN {closed:Array(String)}"
        + mine
        + " ORDER BY target_key, updated_at DESC, report_id"
        " LIMIT {each:UInt32} BY target_key LIMIT {total:UInt32}",
        params=params,
    )
    return [dict(r) for r in rows]


# The `resolution_action` filter of a removal request taken by a speaker erasure.
_TAKEN_BY_ERASURE = (
    " WHERE org = {org:String} AND kind = 'remove' AND state = 'taken'"
    " AND JSONExtractString(resolution_action, 'kind') = 'speaker_erasure'"
)


async def taken_by_erasure(
    org: str,
    erasure_id: str,
    *,
    after: tuple[str, str] = ("", ""),
    limit: int = TAKEN_PAGE,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """The `(namespace, report_id)` of the org's removal requests held `taken` for the
    speaker erasure `erasure_id`, in that order after `after`, at most `limit`. Read with
    sequential consistency: the erasure's finish runs right after a version that took the
    report."""
    if pg.enabled():
        return await pg_reports.taken_by_erasure(org, erasure_id, after=after, limit=limit)
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, report_id FROM {TABLE} FINAL"
        + _TAKEN_BY_ERASURE
        + " AND JSONExtractString(resolution_action, 'ref') = {eid:String}"
        " AND (namespace, report_id) > ({ns:String}, {id:String})"
        " ORDER BY namespace, report_id LIMIT {limit:UInt32}" + _SEQUENTIAL,
        params={"org": org, "eid": erasure_id, "ns": after[0], "id": after[1], "limit": limit},
    )
    return [(str(r["namespace"]), str(r["report_id"])) for r in rows]


async def completed_taking(
    org: str, erasure_ids: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The ids among `erasure_ids` that hold a removal request `taken` whose action
    records the saga completed (`saga` `completed`). Read with sequential consistency: a
    release pass decides on it right after marking the saga's last waits done, while the
    saga may be marking its requests on another replica."""
    if pg.enabled():
        return await pg_reports.completed_taking(org, erasure_ids)
    if not erasure_ids:
        return set()
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT JSONExtractString(resolution_action, 'ref') AS erasure_id"
        f" FROM {TABLE} FINAL"
        + _TAKEN_BY_ERASURE
        + " AND JSONExtractString(resolution_action, 'ref') IN {eids:Array(String)}"
        " AND JSONExtractString(resolution_action, 'saga') = {completed:String}"
        " LIMIT {n:UInt32}" + _SEQUENTIAL,
        params={
            "org": org,
            "eids": erasure_ids,
            "completed": SAGA_COMPLETED,
            "n": len(erasure_ids),
        },
    )
    return {str(r["erasure_id"]) for r in rows}


async def taken_by_document(
    org: str,
    namespace: str,
    addresses: list[str],
    *,
    after: str = "",
    ch: _CHClient | None = None,
) -> list[str]:
    """The ids of the namespace's removal requests held `taken` until the item at one of
    `addresses` is removed (`rule_added`, `deleted_for_good`), in id order after `after`,
    at most TAKEN_PAGE. Read with sequential consistency, as `taken_by_erasure` is."""
    if pg.enabled():
        return await pg_reports.taken_by_document(
            org, namespace, addresses, after=after, limit=TAKEN_PAGE
        )
    if not addresses:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT report_id FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND kind = 'remove' AND state = 'taken'"
        " AND JSONExtractString(resolution_action, 'kind') IN ('rule_added', 'deleted_for_good')"
        " AND JSONExtractString(resolution_action, 'address') IN {uris:Array(String)}"
        " AND report_id > {after:String}"
        " ORDER BY report_id LIMIT {limit:UInt32}" + _SEQUENTIAL,
        params={
            "org": org,
            "ns": namespace,
            "uris": addresses,
            "after": after,
            "limit": TAKEN_PAGE,
        },
    )
    return [str(r["report_id"]) for r in rows]


# ---- the first Postgres-mode boot's copy, and the frozen rows ----------------------------

# The table the first boot copies (`mode_steps.heads_step`), with the part of a row's size
# that varies: its large columns.
FROZEN = mode_steps.Frozen(
    TABLE,
    ("org", "namespace", "report_id"),
    "length(problem) + length(suggested_correction) + length(search) + length(reason)"
    " + length(resolution_revision) + length(resolution_action)"
    " + arraySum(arrayMap(x -> length(x), evidence))"
    " + arraySum(arrayMap(x -> length(x), related))",
    _SELECT,
    "report",
)


async def rewrite_frozen_note(
    org: str, namespace: str, report_id: str, *, ch: _CHClient | None = None
) -> None:
    """Under the Postgres authority, the note of every frozen ClickHouse version of a
    report the first boot copied replaced by NOTE_REMOVED, as a speaker erasure's finish
    replaces the head's: no build writes a later version here that a merge would keep in
    their place. An UPDATE adds no row, so it brings back none an erasure deleted; it is
    sent only for a copied report, rarely, and waited for, so the head changes after it."""
    await (ch or _default_client()).execute(
        "ALTER TABLE loom.knowledge_reports UPDATE problem = {note:String}"
        " WHERE org = {org:String} AND namespace = {ns:String} AND report_id = {id:String}"
        " SETTINGS mutations_sync = 2",
        params={"note": NOTE_REMOVED, "org": org, "ns": namespace, "id": report_id},
    )
