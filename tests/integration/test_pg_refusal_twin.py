"""The refusal probes under the Postgres authority against a plain digest match of
each key's scopes, on a real Postgres migrated from empty.

A read of the past probes the refusal scopes of every served key in one batch
(`refusals._matched_many_postgres`), and the write fence one key at a time
(`refusals._matches_postgres`), both through the same index lookups. The reference,
`_reference`, reads every scope through one plain filter and finds a long literal by
its missing mark rather than by its hint: for every user, scope and text both probes
must agree with it, or a read serves a text its writer deleted, or a write stores one,
or either refuses one nobody deleted. The rows of a deletion of a user everywhere and
of a namespace erasure carry each recorded row's own user, and a long literal stored
without its mark is looked for at every position; the cases cover both.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC
from typing import Any

import pytest

from server.core import pg
from server.memory.domain.refusals import ANCHOR
from server.memory.store import refusals
from server.memory.store.refusals import ReadProbe, read_probe
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG, NS = "o", "refusal-twin"
# Longer than one anchor hashes, so its deletion is found through its anchor.
_LONG = "the vault behind the third door opens with the phrase tangerine harbour at dusk"
_SHORT = "gate code blue seven"
_NAMESPACE_WIDE = (
    "every laptop of the finance team is wiped on the first monday of the quarter at noon"
)
_EVERYWHERE = "carol left the company"
_RECORD = {"pin": 4411, "door": "east"}
# A row an erasure of carol captured under user '-', as a dependent of hers.
_CAROL_DEPENDENT = "the offsite summary carol asked for"
# A row of erin's that an erasure of the namespace captured.
_ERIN_WIDE = "the shared drive moves to the new tenant after the audit closes in march"
# A long literal of dave's stored without its mark or anchor, as a build before the
# mark wrote it.
_LEGACY = "the spare key to the archive room hangs behind the second filing cabinet"
_FRANK_RECORD = {"badge": 7, "floor": "nine"}
# A long value carol deleted everywhere, found through its anchor in that scope.
_CAROL_LONG = "the badge reader on the loading dock logs every entry after nine at night"
USERS = ("alice", "bob", "carol", "dave", "erin", "frank")
TEXTS: list[Any] = [
    _SHORT,
    f"remember that the {_SHORT} until friday",
    f"a note: {_LONG}, and nothing else",
    _RECORD,
    {"note": "a record that holds another", "inner": _RECORD},
    f"the policy says {_NAMESPACE_WIDE} without exception",
    f"hr wrote that {_EVERYWHERE} last week",
    "a text nobody deleted, of about the same length as the others here",
    "short",
    f"from the offsite: {_CAROL_DEPENDENT}",
    f"as erin noted, {_ERIN_WIDE}",
    f"dave once wrote that {_LEGACY} and then moved on",
    {"kept": _FRANK_RECORD},
    f"security says {_CAROL_LONG} from now on",
]


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(c)
            yield c
        finally:
            await c.close()


# A key's scopes as one filter, written apart from the index lookups the probes share:
# the user's own scopes, a deletion of the user everywhere and the namespace's own.
_SCOPE = (
    "((scope_kind IN ('identity','erased_identity') AND scope_value=$2 AND user_id=$3) "
    "OR (scope_kind='namespace' AND scope_value=$2) "
    "OR (scope_kind='user_id' AND scope_value=$3))"
)


async def _reference(conn: Any, probe: ReadProbe) -> bool:
    """Whether a scope of `probe` holds one of its fingerprints, each read a filter over
    `_SCOPE`: the literal lengths, a long one only where its mark is missing, then the
    candidates, the anchors and the full-length passages where an anchor matched."""
    scope = _SCOPE.replace("'identity',", "") if probe.erasure_only else _SCOPE
    inspected = list(probe.inspected)
    longest = refusals._max_units(inspected)
    sizes = await conn.fetch(
        "SELECT DISTINCT units FROM loom.memory_refusals l WHERE org=$1 AND "
        + scope
        + " AND kind='literal' AND units<=$4 AND (units<=$5 OR NOT EXISTS (SELECT 1 "
        "FROM loom.memory_refusals m WHERE (m.org, m.scope_kind, m.scope_value, m.user_id, "
        "m.kind, m.units, m.digest) = (l.org, l.scope_kind, l.scope_value, l.user_id, "
        "'anchored', l.units, l.digest))) UNION SELECT 0 FROM loom.memory_refusals "
        "WHERE org=$1 AND " + scope + " AND kind='anchor' AND units<=$4",
        *probe.key,
        longest,
        ANCHOR,
    )
    scans = refusals._scans(inspected, [int(r["units"]) for r in sizes])

    async def holds(fingerprints: list[Any]) -> bool:
        found = await conn.fetchval(
            "SELECT 1 FROM loom.memory_refusals JOIN unnest($4::text[], $5::integer[], "
            "$6::text[]) AS k(kind, units, digest) USING (kind, units, digest) "
            "WHERE org=$1 AND " + scope + " LIMIT 1",
            *probe.key,
            *([f[at] for f in fingerprints] for at in range(3)),
        )
        return found is not None

    if await holds(refusals._candidates(scans)):
        return True
    anchors = await conn.fetch(
        "SELECT DISTINCT units, digest FROM loom.memory_refusals WHERE org=$1 AND "
        + scope
        + " AND kind='anchor' AND units<=$4 AND digest = ANY($5::text[])",
        *probe.key,
        longest,
        refusals._anchors(scans),
    )
    hits = {(int(r["units"]), str(r["digest"])) for r in anchors}
    return await holds(refusals._passages(scans, hits))


async def _delete(conn: Any, user: str, value: Any, **scope: Any) -> None:
    row = refusals.content_policy_row({"org": ORG, "namespace": NS, "user_id": user}, value)
    await refusals.record_postgres(conn, [row], **scope)


async def _delete_unmarked(conn: Any, user: str, value: str) -> None:
    """The literal and value rows of `value` with no mark and no anchor, through the
    table's writer, as an import of an old bundle stores them."""
    row = refusals.content_policy_row({"org": ORG, "namespace": NS, "user_id": user}, value)
    policy = [
        {**r, "created_at": r["created_at"].replace(tzinfo=UTC)}
        for r in refusals._recording_policy([row])
        if r["kind"] not in ("anchored", "anchor")
    ]
    assert any(r["kind"] == "literal" and r["units"] > ANCHOR for r in policy)
    await refusals.insert_postgres(conn, policy)


async def test_the_batch_and_the_write_fence_agree_with_the_reference(conn: Any) -> None:
    """Deletions of each kind lie in the scopes of six users: a point deletion, an
    erasure's, the namespace's own, a deletion of a user everywhere (with a dependent
    recorded under user '-', and a long value found through its anchor), a namespace
    erasure of another user's row, a long literal stored without its mark, and a scope
    that holds only a whole record. Each user's texts, some holding a deleted passage
    inside a longer one, are probed in both scopes. Fails when the batch or the write
    fence's match answers any of them other than `_reference`."""
    await _delete(conn, "alice", _SHORT)
    await _delete(conn, "alice", _LONG)
    await _delete(conn, "bob", _RECORD, scope_kind="erased_identity")
    await _delete(conn, "bob", _LONG, scope_kind="erased_identity")
    await _delete(conn, "-", _NAMESPACE_WIDE, scope_kind="namespace")
    await _delete(conn, "carol", _EVERYWHERE, scope_kind="user_id", scope_value="carol")
    await _delete(conn, "-", _CAROL_DEPENDENT, scope_kind="user_id", scope_value="carol")
    await _delete(conn, "carol", _CAROL_LONG, scope_kind="user_id", scope_value="carol")
    await _delete(conn, "erin", _ERIN_WIDE, scope_kind="namespace")
    await _delete_unmarked(conn, "dave", _LEGACY)
    await _delete(conn, "frank", _FRANK_RECORD)
    reads = [
        (user, erasure_only, [value])
        for user in USERS
        for erasure_only in (False, True)
        for value in TEXTS
    ]
    # And probes of several texts, as a page of one user's keys is: every text under
    # alice, and under dave every text but those a scope of his refuses.
    reads += [("alice", False, TEXTS), ("dave", False, TEXTS[:5] + TEXTS[6:10] + TEXTS[12:])]
    probes = [
        read_probe((ORG, NS, user), values, erasure_only=erasure_only)
        for user, erasure_only, values in reads
    ]
    reference = [await _reference(conn, p) for p in probes]
    batch = await refusals._matched_many_postgres(conn, probes)
    own = [
        await refusals._matches_postgres(
            conn, p.key, list(p.inspected), erasure_only=p.erasure_only, wait=False
        )
        for p in probes
    ]
    differ = [
        (read, expected, ours, theirs)
        for read, expected, ours, theirs in zip(reads, reference, batch, own, strict=True)
        if not expected == ours == theirs
    ]
    assert not differ, differ
    refused = {
        (user, erasure_only, TEXTS.index(values[0]))
        for (user, erasure_only, values), hit in zip(reads, reference, strict=True)
        if hit and len(values) == 1
    }
    both = (False, True)
    # A point deletion is the user's alone and no erasure's; a passage is found inside
    # a longer text; an erasure's refusal holds in both scopes.
    assert {("alice", False, n) for n in (0, 1, 2)} <= refused
    assert not {("alice", True, n) for n in (0, 1, 2)} & refused
    assert {("bob", only, n) for only in both for n in (2, 3, 4)} <= refused
    # The namespace's scope reaches every user, whoever the erased row was under.
    assert {(user, only, n) for user in USERS for only in both for n in (5, 10)} <= refused
    # A deletion of carol everywhere reaches her rows and the '-' rows it captured, in
    # her scope, and no other user's.
    assert {("carol", only, n) for only in both for n in (6, 9, 13)} <= refused
    assert {user for user, _, n in refused if n == 13} == {"carol"}
    assert {n for user, _, n in refused if user == "dave"} == {5, 10, 11}
    assert ("dave", True, 11) not in refused
    assert {n for user, _, n in refused if user == "frank"} == {5, 10, 12}
    assert ("frank", True, 12) not in refused
    assert batch[-2:] == [True, False]


async def _populate(conn: Any) -> None:
    """A namespace erasure of 4,000 rows under 1,000 users, a deletion of each of 50
    users everywhere and point deletions of 1,000 users, each deleted string with its
    value, literal, mark and anchor rows."""
    await conn.execute(
        "INSERT INTO loom.memory_refusals (org, namespace, agent, user_id, session_id, "
        "scope_kind, scope_value, actor, source_class, kind, units, digest) "
        "SELECT 'o', 'ns', 'a', 'u' || (g % 1000), '-', s.scope_kind, "
        "CASE s.scope_kind WHEN 'user_id' THEN 'u' || (g % 50) ELSE 'ns' END, "
        "'process:test', 'derived', k.kind, k.units, md5(s.scope_kind || g || k.kind) "
        "FROM generate_series(1, 4000) AS g, "
        "(VALUES ('namespace'), ('user_id'), ('identity')) AS s(scope_kind), "
        "LATERAL (VALUES ('value', 0), ('literal', 3 + g % 30), ('anchored', 3 + g % 30), "
        "('anchor', 3 + g % 30)) AS k(kind, units)"
    )
    await conn.execute("ANALYZE loom.memory_refusals")


async def _plan(conn: Any, sql: str, *args: Any) -> list[dict[str, Any]]:
    """The nodes of `sql`'s plan that read loom.memory_refusals, with no sequential
    scan to fall back on."""
    async with conn.transaction():
        await conn.execute("SET LOCAL enable_seqscan = off")
        explained = await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args)
    plan = json.loads(explained) if isinstance(explained, str) else explained
    nodes, stack = [], [plan[0]["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(node.get("Plans", []))
    scans = [n for n in nodes if n.get("Relation Name") == "memory_refusals"]
    assert scans and all("Index Name" in n for n in scans), scans
    return scans


def _probes() -> list[ReadProbe]:
    long = " ".join(f"word{n}" for n in range(ANCHOR + 4))
    return [
        read_probe(("o", "ns", f"u{n}"), [long, {"k": n}], erasure_only=n % 2 == 1)
        for n in range(4)
    ]


def _every_scope(probes: list[ReadProbe]) -> set[tuple[str, str]]:
    users = {p.key[2] for p in probes}
    held = {(kind, u) for u in users for kind in ("identity", "erased_identity", "user_id")}
    return held | {("namespace", "")}


async def test_every_lookup_is_an_index_equality(conn: Any) -> None:
    """The sizes, candidate and anchor statements read loom.memory_refusals only through
    an index whose collation they compare in: a user's own scopes through the primary
    key, a deletion everywhere and the namespace's scope through
    memory_refusals_by_fingerprint, every anchor through memory_refusals_by_anchor with
    its digest in the index condition. A comparison outside an index's collation, or an
    anchor lookup that misses the partial index's predicate, falls back to another
    index or to a filter and fails here."""
    await _populate(conn)
    probes = _probes()
    users = sorted({p.key[2] for p in probes})
    sizes = await _plan(conn, refusals._PG_SIZES, "o", "ns", users, ANCHOR + 4, ANCHOR)
    assert {n["Index Name"] for n in sizes} == {
        "memory_refusals_pkey",
        "memory_refusals_by_fingerprint",
    }
    assert "anchored" not in json.dumps(sizes)
    # A kind compared outside the index's collation still reads this index, with the
    # kind as a filter over every row of the scope.
    for node in sizes:
        if node["Index Name"] == "memory_refusals_by_fingerprint":
            assert "(kind " in node["Index Cond"] and "Filter" not in node, node
    fingerprints = sorted(refusals._candidates(refusals._scans(list(probes[0].inspected), [3])))
    pairs = refusals._pairs(probes, [fingerprints] * len(probes))
    (chunk,) = refusals._chunked(pairs)
    held = _every_scope(probes)
    candidates = await _plan(
        conn, refusals._PG_CANDIDATES, "o", "ns", *refusals._legs(pairs, chunk, held, width=3)
    )
    by_index = {n["Index Name"]: n for n in candidates}
    assert set(by_index) == {"memory_refusals_pkey", "memory_refusals_by_fingerprint"}
    assert len(candidates) == 3
    for node in candidates:
        assert "digest" in node["Index Cond"] and "scope_value" in node["Index Cond"]
    assert "user_id" in by_index["memory_refusals_pkey"]["Index Cond"]
    for node in candidates:
        if node["Index Name"] == "memory_refusals_by_fingerprint":
            assert "(user_id =" not in node["Index Cond"]
    digests = [[("a" * 64,), ("b" * 64,)]] * len(probes)
    anchor_pairs = refusals._pairs(probes, digests)
    (chunk,) = refusals._chunked(anchor_pairs)
    legs = refusals._legs(anchor_pairs, chunk, held, width=1)
    anchors = await _plan(conn, refusals._PG_ANCHORS, "o", "ns", ANCHOR + 4, *legs)
    assert len(anchors) == 3
    for node in anchors:
        assert node["Index Name"] == "memory_refusals_by_anchor"
        assert "digest" in node["Index Cond"]


async def test_a_writes_check_reads_each_scope_through_its_index(conn: Any) -> None:
    """A write's policy read (`_PG_POLICY`) and its one statement of fingerprints and
    anchors (`_PG_PROBE`), both inside the commit's locks, read loom.memory_refusals as
    the batch's lookups do: the user's own scopes through the primary key, a deletion
    everywhere and the namespace's scope through memory_refusals_by_fingerprint, every
    anchor through memory_refusals_by_anchor, each probe lookup with its digest in the
    index condition. A comparison outside an index's collation reads a scope's whole
    range or every row instead and fails here."""
    await _populate(conn)
    probe = _probes()[0]
    user = probe.key[2]
    policy = await _plan(
        conn, refusals._PG_POLICY, "o", "ns", [user], ANCHOR + 4, ANCHOR, refusals._ERASURE_ROWS
    )
    assert {n["Index Name"] for n in policy} == {
        "memory_refusals_pkey",
        "memory_refusals_by_fingerprint",
    }
    candidates = refusals._candidates(refusals._scans(list(probe.inspected), [3]))
    fingerprints = [(user, fingerprint) for fingerprint in candidates]
    digests = [(user, ("a" * 64,)), (user, ("b" * 64,))]
    pairs = dict.fromkeys([*fingerprints, *digests], True)
    held = _every_scope([probe])
    scans = await _plan(
        conn,
        refusals._PG_PROBE,
        "o",
        "ns",
        *refusals._legs(pairs, fingerprints, held, width=3),
        ANCHOR + 4,
        *refusals._legs(pairs, digests, held, width=1),
    )
    assert sorted(n["Index Name"] for n in scans) == [
        *["memory_refusals_by_anchor"] * 3,
        *["memory_refusals_by_fingerprint"] * 2,
        "memory_refusals_pkey",
    ]
    for node in scans:
        assert "digest" in node["Index Cond"] and "scope_value" in node["Index Cond"], node
