"""Statements on the entity identity tables: the alias map, read by name and by canonical
(its `by_canonical` projection), and `loom.entity_decisions`, the identity decisions
people make about stored names (docs/architecture/storage-layout.md). Every read that
matches entity names reaches them through `server.memory.app.identity`.

A decision is stored as one row per name it names, sorted by `(org, namespace, name,
decision_id)`, so the decisions naming a set of names are a primary-key read. A revoke
inserts a new version of every row of the decision. Map and decision rows are inserted
committed: the map is partitioned by org, so a shared flush spanning many orgs would fail
every insert waiting on it, and a decision is read on another replica right after it is
answered.

`loom.entity_name_keys` files each name the resolver maps under its blocking keys
(`server.memory.domain.entity_blocking`), sorted by `(org, namespace, kind, key, clen,
name)`, so the stored names a new name may join are primary-key reads. Its rows are
inserted asynchronously and waited for: the table is not partitioned by org."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.ch_writes import async_insert_settings, committed_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient
from server.memory.domain.entity_blocking import TOKEN_SPLIT, WINDOW_KINDS, name_keys
from server.memory.domain.entity_identity import PERSON_KINDS, Decision, MapRow
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.trust import fold_principal
from server.memory.store import fact_relations
from server.memory.store.graph_support import read_once_sql

DECISIONS = "loom.entity_decisions"
MAP = "loom.entity_canonical_map"
KEYS = "loom.entity_name_keys"
# not a setting: confirmed members one head answers; one more than a read uses marks it capped
MEMBERS_CAP: Final = 257
# not a setting: candidate rows one head reads from the projection before confirming them
INNER_CAP: Final = 1024
# not a setting: names one blocking key answers a new name; a key holding more is cut
PER_KEY: Final = 500
# not a setting: longer file names one prefix range answers a new name
RANGE_CAP: Final = 200


@dataclass(frozen=True, slots=True)
class DecisionRow:
    """One decision as a read gives it. `revoked_at`, `version` and the detail columns
    are filled by the reads that select them."""

    decision_id: str
    kind: str
    entity: str
    other: str
    keep: str
    actor: str
    decided_at: datetime
    revoked_at: datetime | None = None
    version: int = 0
    gate_reason: str = ""
    reason: str = ""
    revoked_by: str = ""
    revoke_reason: str = ""
    source_class: str = ""
    # The row a listing read the decision by (`history_page`), and whether a `same` in
    # force names the pair of an `upgrade_separated` entry.
    name: str = ""
    restored: bool = False

    def decision(self) -> Decision:
        """The decision as reads apply it."""
        return Decision(
            self.decision_id,
            self.kind,
            self.entity,
            self.other,
            self.keep,
            self.actor,
            self.decided_at,
        )


def decision_rows(
    *,
    org: str,
    namespace: str,
    decision_id: str,
    kind: str,
    entity: str,
    other: str = "",
    keep: str = "",
    reason: str = "",
    gate_reason: str = "",
    agent: str = "-",
    actor: str,
    source_class: str,
    decided_at: datetime,
    version: int,
    revoked_at: datetime | None = None,
    revoked_by: str = "",
    revoke_reason: str = "",
) -> list[dict[str, Any]]:
    """The rows of one decision, one per name it names: `entity` and `other` (one row
    when `other` is empty or the same name), and the name '' for a `pass_summary`. A
    revoke builds them again with `revoked_at` set and a later `version`. `actor` and
    `revoked_by` are stored case-folded, the form a user erasure matches
    (`server.erasure.store.predicates.label_actors`). They are the only people a decision
    names: `user_id` and `session_id` are '-' on every row, so neither a user nor a
    session erasure has a decision row to find by them."""
    names = (
        ("",) if kind == "pass_summary" else tuple(dict.fromkeys(n for n in (entity, other) if n))
    )
    row = {
        "org": org,
        "namespace": namespace,
        "decision_id": decision_id,
        "kind": kind,
        "entity": entity,
        "other": other,
        "keep": keep,
        "reason": reason,
        "gate_reason": gate_reason,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "actor": fold_principal(actor),
        "source_class": source_class,
        "decided_at": decided_at,
        "revoked_at": revoked_at,
        "revoked_by": fold_principal(revoked_by),
        "revoke_reason": revoke_reason,
        "version": version,
    }
    return [{**row, "name": name} for name in names]


_COLUMNS = (
    "toString(decision_id) AS decision_id, toString(kind) AS kind, entity, other, keep, "
    "actor, decided_at"
)
_DETAIL = ", gate_reason, reason, revoked_by, revoke_reason, source_class"


async def decisions_naming(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    names: Sequence[str],
    include_revoked: bool = False,
    kinds: Sequence[str] = PERSON_KINDS,
    detail: bool = False,
) -> list[DecisionRow]:
    """The decisions of `kinds` that name any of `names`, in force unless
    `include_revoked`: one granule per name at most. A decision naming two of them comes
    once per name; callers deduplicate by id. `detail` adds the gate reason and the
    words, which only a listing of decisions shows."""
    if not names:
        return []
    rows = await ch.query_all(
        f"""
        SELECT {_COLUMNS}, revoked_at, version{_DETAIL if detail else ""}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND name IN {{names:Array(String)}} AND kind IN {{kinds:Array(String)}}
          AND (revoked_at IS NULL OR {{include_revoked:UInt8}})
        """,
        params={
            "org": org,
            "ns": namespace,
            "names": list(names),
            "kinds": list(kinds),
            "include_revoked": int(include_revoked),
        },
    )
    return [DecisionRow(**r) for r in rows]


async def hidden_names(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> set[str]:
    """Those of `names` a `not_entity` in force hides: the far side of a read, the names
    its gather did not reach. One granule per name at most."""
    if not names:
        return set()
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT name FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND name IN {{names:Array(String)}} AND kind = 'not_entity' AND revoked_at IS NULL
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return {str(r["name"]) for r in rows}


async def namespace_decisions(ch: _CHClient, *, org: str, namespace: str) -> list[DecisionRow]:
    """Every person decision in force in the namespace, once each: the namespace's
    decision rows, at most 2 x 10^4 at 10^4 decisions."""
    rows = await ch.query_all(
        f"""
        SELECT {_COLUMNS}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND kind IN {{kinds:Array(String)}} AND revoked_at IS NULL
        LIMIT 1 BY decision_id
        """,
        params={"org": org, "ns": namespace, "kinds": list(PERSON_KINDS)},
    )
    return [DecisionRow(**r) for r in rows]


async def pass_summary(ch: _CHClient, *, org: str, namespace: str) -> DecisionRow | None:
    """The namespace's `pass_summary` row (name ''), whose `reason` holds the one-time
    pass's counts as JSON; None when the pass has not written one."""
    row = await ch.query_one(
        f"""
        SELECT {_COLUMNS}, revoked_at, version{_DETAIL}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND name = '' AND kind = 'pass_summary'
        LIMIT 1
        """,
        params={"org": org, "ns": namespace},
    )
    return DecisionRow(**row) if row else None


async def decision_by_id(
    ch: _CHClient, *, org: str, namespace: str, decision_id: str
) -> DecisionRow | None:
    """The person decision `decision_id` (lowercase UUID text, as `_COLUMNS` selects it),
    in force or revoked, with its words; None when the namespace holds none. Reads the
    namespace's decision rows (by id, not by name)."""
    row = await ch.query_one(
        f"""
        SELECT {_COLUMNS}, revoked_at, version{_DETAIL}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND decision_id = {{id:String}} AND kind IN {{kinds:Array(String)}}
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "id": decision_id, "kinds": list(PERSON_KINDS)},
    )
    return DecisionRow(**row) if row else None


# Every pair a `same` in force names, smaller name first: the restored pairs of the
# `upgrade_separated` list. One constant, so `restored` and `exclude_restored` name the
# identical subquery and ClickHouse builds one set for both.
_RESTORED = f"""
    SELECT least(entity, other), greatest(entity, other) FROM {DECISIONS} FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND kind = 'same' AND revoked_at IS NULL"""
_PAIR = "(least(entity, other), greatest(entity, other))"


def _matches(column: str) -> str:
    """Whether the name in `column` starts with `{p:String}`, or one of its parts between
    separators does: `entity_blocking.token_keys`' rule, tested on the rows read."""
    split = TOKEN_SPLIT.pattern
    return (
        f"(startsWith({column}, {{p:String}}) OR "
        f"arrayExists(t -> startsWith(t, {{p:String}}), splitByRegexp('{split}', {column})))"
    )


def _listed(prefix: str | None) -> str:
    """The one row of a decision a listing reads: the `name = entity` row, or under a
    prefix the row whose name it matches, the smaller name when both do."""
    if prefix is None:
        return "name = entity"
    other = "if(name = entity, other, entity)"
    return f"{_matches('name')} AND NOT ({_matches(other)} AND {other} < name)"


def _history_where(*, gate_reason: str | None, prefix: str | None, exclude_restored: bool) -> str:
    """The filters of a listing of decisions; `kinds` and `include_revoked` are bound."""
    where = [
        "org = {org:String} AND namespace = {ns:String}",
        "kind IN {kinds:Array(String)}",
        "(revoked_at IS NULL OR {include_revoked:UInt8})",
        _listed(prefix),
    ]
    if gate_reason is not None:
        where.append("gate_reason = {gate_reason:String}")
    if exclude_restored:
        where.append(f"{_PAIR} NOT IN ({_RESTORED})")
    return " AND ".join(where)


async def history_page(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    kinds: Sequence[str],
    prefix: str | None,
    include_revoked: bool,
    gate_reason: str | None = None,
    exclude_restored: bool = False,
    after: tuple[str, str] | None,
    limit: int,
) -> list[DecisionRow]:
    """One page of the namespace's decisions of `kinds`, one row per decision, in
    `(name, decision_id)` order past `after`: the `name = entity` row, or under `prefix`
    (lowercase) the row whose name the prefix matches. An `upgrade_separated` page also
    says whether a `same` in force restores each pair. Reads the namespace's decision
    rows whatever the number of names."""
    restored = f", {_PAIR} IN ({_RESTORED}) AS restored" if "upgrade_separated" in kinds else ""
    where = _history_where(
        gate_reason=gate_reason, prefix=prefix, exclude_restored=exclude_restored
    )
    if after is not None:
        where += " AND (name, decision_id) > ({after_n:String}, {after_id:String})"
    rows = await ch.query_all(
        f"""
        SELECT {_COLUMNS}, name, revoked_at, version{_DETAIL}{restored}
        FROM {DECISIONS} FINAL
        WHERE {where}
        ORDER BY name, decision_id
        LIMIT {{limit:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "kinds": list(kinds),
            "include_revoked": int(include_revoked),
            "gate_reason": gate_reason or "",
            "p": prefix or "",
            "after_n": after[0] if after else "",
            "after_id": after[1] if after else "",
            "limit": limit,
        },
    )
    return [DecisionRow(**{**r, "restored": bool(r.get("restored", False))}) for r in rows]


async def history_counts(
    ch: _CHClient, *, org: str, namespace: str, prefix: str | None, exclude_restored: bool
) -> dict[str, int]:
    """The `upgrade_separated` entries per gate reason, over the rows `history_page`
    lists under every filter but the gate reason and the cursor."""
    where = _history_where(gate_reason=None, prefix=prefix, exclude_restored=exclude_restored)
    rows = await ch.query_all(
        f"""
        SELECT gate_reason, count() AS n FROM {DECISIONS} FINAL
        WHERE {where}
        GROUP BY gate_reason
        """,
        params={
            "org": org,
            "ns": namespace,
            "kinds": ["upgrade_separated"],
            "include_revoked": 1,
            "p": prefix or "",
        },
    )
    return {str(r["gate_reason"]): int(r["n"]) for r in rows}


_MAP_COLUMNS = "mention_text, canonical_text, strategy, confidence, created_at"


def _map_rows(rows: list[dict[str, Any]]) -> dict[str, MapRow]:
    return {
        str(r["mention_text"]): MapRow(
            mention=str(r["mention_text"]),
            canonical=str(r["canonical_text"]),
            strategy=str(r["strategy"]),
            confidence=float(r["confidence"]),
            created_at=r["created_at"],
        )
        for r in rows
    }


async def map_rows(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> dict[str, MapRow]:
    """Each of `names`' own newest map row; a name with none is absent. A primary-key
    point read per name."""
    if not names:
        return {}
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text IN {{names:Array(String)}} AND tombstoned_at IS NULL
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return _map_rows(rows)


async def map_page(
    ch: _CHClient, *, org: str, namespace: str, after: str, limit: int
) -> list[MapRow]:
    """The namespace's next `limit` newest map rows past the mention `after`, in mention
    order: the one-time pass's page."""
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text > {{after:String}} AND tombstoned_at IS NULL
        ORDER BY mention_text
        LIMIT {{limit:UInt32}}
        """,
        params={"org": org, "ns": namespace, "after": after, "limit": limit},
    )
    return list(_map_rows(rows).values())


async def next_namespace(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    refused: Collection[str],
    within_org: bool = False,
) -> tuple[str, str] | None:
    """The first (org, namespace) after (`org`, `namespace`) that holds a map row, leaving
    out the orgs `refused` lists; with `within_org`, the next namespace of `org` alone.
    None past the last."""
    where = (
        "org = {org:String} AND namespace > {ns:String}"
        if within_org
        else "(org > {org:String} OR (org = {org:String} AND namespace > {ns:String}))"
    )
    row = await ch.query_one(
        f"""
        SELECT org, namespace FROM {MAP}
        WHERE {where} AND org NOT IN {{refused:Array(String)}}
        ORDER BY org, namespace
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "refused": sorted(refused)},
    )
    return (str(row["org"]), str(row["namespace"])) if row else None


async def namespace_count(ch: _CHClient) -> int:
    """How many namespaces hold a map row, in every org."""
    row = await ch.query_one(f"SELECT uniqExact(org, namespace) AS n FROM {MAP}")
    return int((row or {}).get("n") or 0)


def map_row(
    org: str,
    namespace: str,
    mention: str,
    canonical: str,
    *,
    strategy: str,
    confidence: float = 1.0,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """One `loom.entity_canonical_map` row: `mention` points at `canonical` (itself for a
    self row). `created_at` keeps when the mention was first mapped; now for none."""
    now = naive_utc_now()
    return {
        "org": org,
        "namespace": namespace,
        "mention_text": mention,
        "canonical_text": canonical,
        "confidence": confidence,
        "strategy": strategy,
        "evidence_count": 1,
        "created_at": created_at or now,
        "updated_at": now,
        "tombstoned_at": None,
    }


async def namespace_joins(ch: _CHClient, *, org: str, namespace: str) -> dict[str, MapRow]:
    """Every join of the namespace: each name whose own newest map row points at another
    name. Reads the namespace's whole map range and returns its joins, a small share of
    its rows (a name's self row is no join)."""
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text != canonical_text AND tombstoned_at IS NULL
        """,
        params={"org": org, "ns": namespace},
    )
    return _map_rows(rows)


async def joins_window_end(ch: _CHClient, *, org: str, namespace: str, scan: int = 100_000) -> str:
    """The mention `scan` map rows into the namespace, '' when it holds fewer: the end of
    the window `joins_page` lists. Read without FINAL, so it counts unmerged versions and
    differs by replica; a listing reads it on its first page and keeps it."""
    row = await ch.query_one(
        f"""
        SELECT mention_text FROM {MAP}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        ORDER BY mention_text LIMIT 1 OFFSET {{scan:UInt32}}
        """,
        params={"org": org, "ns": namespace, "scan": scan},
    )
    return str(row["mention_text"]) if row else ""


async def joins_page(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    end: str,
    after: tuple[float, str] | None,
    limit: int,
) -> list[MapRow]:
    """One page of the namespace's joins in `(confidence, mention)` order past `after`,
    lowest confidence first, among the mentions before `end` (every mention when it is
    '')."""
    window = " AND mention_text < {end:String}" if end else ""
    past = " AND (confidence, mention_text) > ({after_c:Float32}, {after_m:String})"
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}{window}
          AND tombstoned_at IS NULL AND mention_text != canonical_text{past if after else ""}
        ORDER BY confidence, mention_text
        LIMIT {{limit:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "end": end,
            "after_c": after[0] if after else 0.0,
            "after_m": after[1] if after else "",
            "limit": limit,
        },
    )
    return list(_map_rows(rows).values())


async def taxonomy_versions(ch: _CHClient, *, org: str, namespace: str) -> tuple[int, int, int]:
    """The namespace's newest memory, map and decision versions, 0 for a table that holds
    none of its rows: the key of `namespace.taxonomy`'s memo. A decision, a revoke and a
    join each insert a newer version, so each moves the key as a memory write does."""
    row = await ch.query_one(
        f"""
        SELECT
          (SELECT max(version) FROM loom.memory
           WHERE org = {{org:String}} AND namespace = {{ns:String}}) AS v,
          (SELECT max(version) FROM {MAP}
           WHERE org = {{org:String}} AND namespace = {{ns:String}}) AS mv,
          (SELECT max(version) FROM {DECISIONS}
           WHERE org = {{org:String}} AND namespace = {{ns:String}}) AS dv
        """,
        params={"org": org, "ns": namespace},
    )
    row = row or {}
    return int(row.get("v") or 0), int(row.get("mv") or 0), int(row.get("dv") or 0)


async def degree(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> dict[str, int]:
    """Each of `names`' summed co-occurrence degree (`loom.entity_degree`); a name with
    no edge is absent."""
    if not names:
        return {}
    rows = await ch.query_all(
        """
        SELECT entity, sum(degree) AS n FROM loom.entity_degree
        WHERE org = {org:String} AND namespace = {ns:String}
          AND entity IN {names:Array(String)}
        GROUP BY entity
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return {str(r["entity"]): int(r["n"]) for r in rows}


async def link_counts(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> dict[str, tuple[int, int]]:
    """Each of `names`' (triples, rows): the triple rows naming it as subject or object,
    and the memory rows whose entity edges name it. A name with neither is absent."""
    if not names:
        return {}
    rows = await ch.query_all(
        """
        SELECT name, sum(triples) AS triples, sum(memories) AS memories FROM (
            SELECT name, uniqExact(memory_id, subject, relation, object) AS triples,
                   0 AS memories
            FROM (
                SELECT subject AS name, memory_id, subject, relation, object
                FROM loom.entity_triple_rows
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND subject IN {names:Array(String)}
                UNION ALL
                SELECT object AS name, memory_id, subject, relation, object
                FROM loom.entity_triple_rows
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND object IN {names:Array(String)})
            GROUP BY name
            UNION ALL
            SELECT name, 0 AS triples, uniqExact(memory_id) AS memories
            FROM (
                SELECT entity_a AS name, memory_id FROM loom.entity_edge_rows
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND entity_a IN {names:Array(String)}
                UNION ALL
                SELECT entity_b AS name, memory_id FROM loom.entity_edge_rows
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND entity_b IN {names:Array(String)})
            GROUP BY name)
        GROUP BY name
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return {str(r["name"]): (int(r["triples"]), int(r["memories"])) for r in rows}


# not a setting: the relations of a decision's names a preview judges
SUBJECT_FACTS_CAP: Final = 10_000


async def subject_facts(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str], supported: bool
) -> list[tuple[str, str, str, datetime]]:
    """The relations `facts.list` serves now whose subject is one of `names`: (subject,
    relation, object, last seen), read by its own statement
    (`fact_relations.list_sql`), at most `SUBJECT_FACTS_CAP` + 1, so a caller can tell a
    full read from a cut one. `supported`: only those a live row stands behind, as
    `facts.list` reads them once the relink pass has gone past the namespace."""
    if not names:
        return []
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "subject IN {names:Array(String)}",
        fact_relations.interval_sql(past=False),
    ]
    rows = await ch.query_all(
        fact_relations.list_sql(where, having="", sort_by="recency", supported=supported),
        params={"org": org, "ns": namespace, "names": list(names), "lim": SUBJECT_FACTS_CAP + 1},
    )
    return [(str(r["subject"]), str(r["relation"]), str(r["object"]), r["last_seen"]) for r in rows]


# not a setting: the rows a preview reads for the residue of one pair
RESIDUE_CAP: Final = 10_000


async def pair_residue_heads(
    ch: _CHClient, *, org: str, namespace: str, pair: tuple[str, str]
) -> list[tuple[str, list[str]]]:
    """(value, entities) of every served head whose key has a version naming either name
    of `pair` in its entities, at most `RESIDUE_CAP` + 1: first the sort keys without
    FINAL, which the `entities_skip` index prunes, then their heads under FINAL."""
    rows = await ch.query_all(
        f"""
        SELECT value, entities
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key FROM loom.memory
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND hasAny(entities, {{pair:Array(String)}}))
        WHERE tombstoned_at IS NULL AND {served_status_sql()}
        LIMIT {RESIDUE_CAP + 1}
        """,
        params={"org": org, "ns": namespace, "pair": list(pair)},
    )
    return [(str(r["value"]), [str(e) for e in r["entities"]]) for r in rows]


# The members of each head from `by_canonical`, read once: no FINAL, so a mention appears
# once per stored version that points at the head, deduplicated before the per-head cap.
_MEMBER_ROWS = read_once_sql(
    (
        "member_rows",
        f"""
        SELECT canonical_text, mention_text
        FROM {MAP}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND canonical_text IN {{heads:Array(String)}} AND mention_text != canonical_text
        GROUP BY canonical_text, mention_text
        ORDER BY canonical_text, mention_text
        LIMIT {INNER_CAP} BY canonical_text""",
        ("canonical_text", "mention_text"),
    )
)
# Each member confirmed by its own newest map row, then each head's inner row count, so a
# head whose inner read hit INNER_CAP is capped even when fewer than MEMBERS_CAP confirm.
_MEMBERS_OF = f"""{_MEMBER_ROWS}
    SELECT canonical_text, mention_text, toUInt64(0) AS inner_rows FROM (
        SELECT canonical_text, mention_text
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text IN (SELECT mention_text FROM member_rows)
          AND canonical_text IN {{heads:Array(String)}} AND mention_text != canonical_text
          AND tombstoned_at IS NULL
        ORDER BY canonical_text, mention_text
        LIMIT {MEMBERS_CAP} BY canonical_text)
    UNION ALL
    SELECT canonical_text, '' AS mention_text, count() AS inner_rows
    FROM member_rows GROUP BY canonical_text"""


async def members_of(
    ch: _CHClient, *, org: str, namespace: str, heads: Sequence[str]
) -> tuple[dict[str, list[str]], set[str]]:
    """Each head's members, the mentions whose newest map row points at it, and the
    heads that are capped: `MEMBERS_CAP` confirmed members, or `INNER_CAP` rows read
    for them. One statement for every head; a head with no member is absent."""
    if not heads:
        return {}, set()
    rows = await ch.query_all(
        _MEMBERS_OF, params={"org": org, "ns": namespace, "heads": list(heads)}
    )
    members: dict[str, list[str]] = {}
    capped: set[str] = set()
    for r in rows:
        head = str(r["canonical_text"])
        if int(r["inner_rows"]) >= INNER_CAP:
            capped.add(head)
        elif r["mention_text"]:
            members.setdefault(head, []).append(str(r["mention_text"]))
    capped |= {head for head, names in members.items() if len(names) >= MEMBERS_CAP}
    for names in members.values():
        names.sort()
    return members, capped


async def members_page(
    ch: _CHClient, *, org: str, namespace: str, head: str, after: str, limit: int
) -> tuple[list[str], str]:
    """One page of `head`'s members past `after`, in name order, with no cap on the
    pages: the members, and where the next page starts ('' after the last). A page
    reads `limit` mentions from `by_canonical` and keeps those whose newest map row
    still points at the head, so a page can hold fewer than `limit` members and still
    not be the last."""
    rows = await ch.query_all(
        f"""
        SELECT mention_text, canonical_text = {{head:String}} AND tombstoned_at IS NULL AS held
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text IN (
              SELECT mention_text FROM {MAP}
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND canonical_text = {{head:String}} AND mention_text != canonical_text
                AND mention_text > {{after:String}}
              GROUP BY mention_text ORDER BY mention_text LIMIT {{limit:UInt32}})
        ORDER BY mention_text
        """,
        params={"org": org, "ns": namespace, "head": head, "after": after, "limit": limit},
    )
    members = [str(r["mention_text"]) for r in rows if r["held"]]
    return members, str(rows[-1]["mention_text"]) if rows and len(rows) >= limit else ""


def key_rows(org: str, namespace: str, names: Iterable[str]) -> list[dict[str, Any]]:
    """The `entity_name_keys` rows that file each of `names` under its blocking keys."""
    return [
        {
            "org": org,
            "namespace": namespace,
            "kind": k.kind,
            "key": k.key,
            "clen": k.clen,
            "name": name,
        }
        for name in names
        for k in name_keys(name)
    ]


async def candidates_by_point(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    windowed: Sequence[tuple[str, str, int]],
    plain: Sequence[tuple[str, str]],
    per_key: int = PER_KEY,
) -> list[tuple[str, str, int, str]]:
    """The (kind, key, clen, name) rows filed under the window keys `windowed` (each at
    one length) and the keys `plain` (at any length): primary-key ranges, each window
    key at each length and each other key cut at `per_key` names in key order, so a cut
    is the same on every replica and for every batch the key is read in. No FINAL: rows
    of one sort key are identical, and DISTINCT drops the copies unmerged parts hold."""
    if not windowed and not plain:
        return []
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT kind, key, clen, name FROM {KEYS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ((kind, key, clen) IN {{windowed:Array(Tuple(String, String, UInt16))}}
               OR (kind, key) IN {{plain:Array(Tuple(String, String))}})
        ORDER BY kind, key, clen, name
        LIMIT {{per_key:UInt32}} BY kind, key, if(kind IN {{window_kinds:Array(String)}}, clen, 0)
        """,
        params={
            "org": org,
            "ns": namespace,
            "windowed": list(windowed),
            "plain": list(plain),
            "per_key": per_key,
            "window_kinds": list(WINDOW_KINDS),
        },
    )
    return [(str(r["kind"]), str(r["key"]), int(r["clen"]), str(r["name"])) for r in rows]


def _like_escaped(text: str) -> str:
    """`text` with the characters `LIKE` reads as patterns escaped."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def candidates_by_range(
    ch: _CHClient, *, org: str, namespace: str, prefix: str, cap: int = RANGE_CAP
) -> list[str]:
    """The names filed under an `i` key that continues `prefix` with no `/` after it (a
    fixed prefix, so a primary-key range), the first `cap` in key order."""
    escaped = _like_escaped(prefix)
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT key, clen, name FROM {KEYS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND kind = 'i' AND key LIKE {{longer:String}} AND key NOT LIKE {{deeper:String}}
        ORDER BY key, clen, name
        LIMIT {{cap:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "longer": f"{escaped}_%",
            "deeper": f"{escaped}%/%",
            "cap": cap,
        },
    )
    return [str(r["name"]) for r in rows]


async def prefix_names(
    ch: _CHClient, *, org: str, namespace: str, kind: str, prefix: str, limit: int
) -> list[str]:
    """The names filed under a `kind` key (`w`, the whole name; `t`, one of its parts)
    that starts with `prefix` (lowercase), the first `limit` rows in key order, each
    name once."""
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT key, clen, name FROM {KEYS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND kind = {{kind:String}} AND key LIKE {{like:String}}
        ORDER BY key, clen, name
        LIMIT {{limit:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "kind": kind,
            "like": f"{_like_escaped(prefix)}%",
            "limit": limit,
        },
    )
    return list(dict.fromkeys(str(r["name"]) for r in rows))


async def insert_keys(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Key rows (`key_rows`), waited for: a name's keys land before its map row."""
    if rows:
        await ch.insert(KEYS, rows, settings=async_insert_settings())


async def insert_map_rows(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Map rows, committed; `version` defaults to the insert's nanosecond time."""
    if rows:
        await ch.insert(MAP, rows, settings=committed_insert_settings())


async def insert_decision_rows(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Decision rows (`decision_rows`), committed."""
    if rows:
        await ch.insert(DECISIONS, rows, settings=committed_insert_settings())
