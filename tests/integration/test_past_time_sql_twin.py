"""The statement that reduces a scope to the keys held at a record time, against the
rule it is the SQL form of, against the row ceiling of one request, and against the
erasure ledger whose users it leaves out.

Each test sends the statement the server sends (`store.past_time.keys_at`) from this
process to the ClickHouse the run started.
"""

from __future__ import annotations

import itertools
import random
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_past_time_get import _ledger_row, _ledger_version

pytestmark = pytest.mark.usefixtures("ch_target_required")

_STATUSES = (
    "active",
    "conflicted",
    "tombstoned",
    "duplicate",
    "superseded",
    "rejected",
    "proposed",
)
_HISTORIES = 1_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _fence() -> dict[str, int]:
    """The start of a read, now, and the ledger's clock margin, as the server binds them
    for the erasure fence the statement applies."""
    return {"since_s": int(datetime.now(UTC).timestamp()), "margin_s": 60}


@pytest.fixture
async def store_client() -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    client = CHClient()
    await client.connect()
    yield client
    await client.disconnect()


def _stamp(at: datetime) -> int:
    delta = at - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _history(rng: random.Random, start: datetime) -> list[SimpleNamespace]:
    """One key's versions: writes, edits, deletes, restores, judged retirements,
    redactions and expiries, in every status."""
    rows: list[SimpleNamespace] = []
    at = start + timedelta(seconds=rng.randrange(0, 3_000), microseconds=rng.randrange(1_000_000))
    for _ in range(rng.randrange(1, 7)):
        at += timedelta(seconds=rng.randrange(1, 900), microseconds=rng.randrange(1_000_000))
        version = _stamp(at)
        invalid_at = None
        if rows and rng.random() < 0.15:
            # A judged retirement: stamped one above the version it retires, and
            # counted from the second it names, which may lie well after its stamp.
            version = rows[-1].version + 1
            invalid_at = (at + timedelta(seconds=rng.randrange(0, 2_000))).replace(microsecond=0)
        deleted = rng.random() < 0.2
        redacted = rng.random() < 0.1
        rows.append(
            SimpleNamespace(
                version=version,
                invalid_at=invalid_at,
                tombstoned_at=at.replace(microsecond=0) if deleted else None,
                expires_at=at.replace(microsecond=0) if rng.random() < 0.15 else None,
                valid_at=None,
                valid_to=None,
                temporal_anchor=None,
                created_at=start,
                status=rng.choice(_STATUSES) if rng.random() < 0.5 else "active",
                redacted_at=at.replace(microsecond=0) if redacted else None,
                redaction_reason=rng.choice(["pii", "expired:anonymize"]) if redacted else "",
                source_trace="",
            )
        )
    return rows


def _insert(
    ch: Any, org: str, histories: dict[str, list[SimpleNamespace]], user_id: str = "-"
) -> None:
    columns = [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
        "memory_id",
        "memory_type",
        "value",
        "version",
        "created_at",
        "status",
        "tombstoned_at",
        "invalid_at",
        "expires_at",
        "redacted_at",
        "redaction_reason",
        "tags",
        "source_trace",
        "pinned",
    ]
    data = [
        [
            org,
            "twin",
            "a",
            user_id,
            "-",
            key,
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{user_id}/{key}")),
            getattr(r, "memory_type", "semantic"),
            "" if r.redacted_at else f"text {r.version}",
            r.version,
            r.created_at,
            r.status,
            r.tombstoned_at,
            r.invalid_at,
            r.expires_at,
            r.redacted_at,
            r.redaction_reason,
            getattr(r, "tags", []),
            getattr(r, "source_trace", ""),
            getattr(r, "pinned", 0),
        ]
        for key, rows in histories.items()
        for r in rows
    ]
    ch.insert("loom.memory_versions", data, column_names=columns)


def _instants(rng: random.Random, histories: dict[str, list[SimpleNamespace]]) -> list[int]:
    """Record bounds at a stamp, one microsecond before it, and between stamps; and at
    the second a judged retirement names, and just before it."""
    stamps = sorted({r.version for rows in histories.values() for r in rows})
    bounds: set[int] = set()
    for version in rng.sample(stamps, 6):
        micro = version // 1_000 * 1_000
        bounds |= {micro + 999, micro - 1}
    low, high = stamps[0], stamps[-1]
    bounds |= {rng.randrange(low, high) // 1_000 * 1_000 + 999 for _ in range(4)}
    retired = [r.invalid_at for rows in histories.values() for r in rows if r.invalid_at]
    for at in rng.sample(retired, 3):
        bounds |= {_stamp(at) + 999, _stamp(at) - 1}
    return sorted(bounds)


async def test_sql_reduction_agrees_with_function(store_client, ch_client) -> None:
    """For seeded random histories, every record bound and every combination of the
    three include flags, the keys the statement returns and the version it names for
    each are those `decide` serves about the record alone."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.past_time import decide, list_served_statuses
    from server.memory.store.past_time import HeadFilters, ScopeQuery, keys_at

    seed = random.SystemRandom().randrange(2**32)
    rng = random.Random(seed)
    org = unique_org("past-twin")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    histories = {f"k{i:04d}": _history(rng, start) for i in range(_HISTORIES)}
    _insert(ch_client, org, histories)
    for record_ns, flags in itertools.product(
        _instants(rng, histories), itertools.product((False, True), repeat=3)
    ):
        served = list_served_statuses(
            include_duplicates=flags[0], include_superseded=flags[1], include_proposed=flags[2]
        )
        expected: dict[str, int] = {}
        for key, rows in histories.items():
            decision = decide(
                rows, record_ns, None, served=served, ends_apply=False, expiry_applies=False
            )
            if decision.verdict in ("value", "redacted") and decision.row is not None:
                expected[key] = decision.row.version
        query = ScopeQuery(org, "twin", "a", "-", "-", head=HeadFilters(served=served))
        got = await keys_at(
            query,
            record_ns,
            scope=WHOLE_NAMESPACE,
            after=None,
            limit=_HISTORIES + 1,
            **_fence(),
            ch=store_client,
        )
        listed = {r.key[3]: r.head_version for r in got}
        assert listed == expected, f"seed {seed}, record bound {record_ns}, flags {flags}"
        assert [r.key[3] for r in got] == sorted(expected), f"seed {seed}: not in key order"
        assert not any(r.head_differs for r in got), f"seed {seed}"


async def test_scope_too_large_refused_on_the_count(
    store_client, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope that holds more rows than one request may read is refused on ClickHouse's
    count of the rows the statement would read, with the way to ask for less; under the
    ceiling it is served. `loom.memory_versions` carries a projection, and ClickHouse
    checks the ceiling of a read of such a table as the read starts, not while it plans
    the statement: the refused statement reads the erasure ledger, which leaves out the
    users under an erasure, and its first block of the scope, then stops."""
    from server.core.ch import caller_shaped, query_tag
    from server.core.errors import ValidationError
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.past_time import list_served_statuses
    from server.memory.store.past_time import HeadFilters, ScopeQuery, keys_at
    from server.settings import settings

    rng = random.Random(7)
    org = unique_org("past-cap")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    histories = {f"k{i:05d}": _history(rng, start) for i in range(20_000)}
    _insert(ch_client, org, histories)
    rows = sum(len(h) for h in histories.values())
    query = ScopeQuery(org, "twin", "a", "-", "-", head=HeadFilters(list_served_statuses()))
    record_ns = _stamp(datetime.now(UTC))
    tag = f"past-list-cap-{uuid.uuid4().hex}"

    async def page() -> list[Any]:
        with query_tag(tag), caller_shaped(narrow="a prefix, an agent, a user or a session"):
            return await keys_at(
                query,
                record_ns,
                scope=WHOLE_NAMESPACE,
                after=None,
                limit=10,
                **_fence(),
                ch=store_client,
            )

    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", rows // 2)
    with pytest.raises(ValidationError, match=r"narrow it \(a prefix, an agent"):
        await page()
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT type, read_rows FROM system.query_log WHERE position(log_comment, {tag:String}) > 0"
        " AND type != 'QueryStart'",
        parameters={"tag": tag},
    ).result_rows
    assert logged and all(str(kind).startswith("Exception") for kind, _ in logged), logged
    # Refused on the count and not on the rows read: the rows logged are the ledger's,
    # which a FINAL read may count more than once, and one block of the scope, together
    # under the ceiling.
    assert max(read for _, read in logged) < rows // 2, logged
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", rows * 4)
    assert len(await page()) == 10


async def test_a_key_whose_head_rows_differ_is_returned_for_the_caller_to_judge(
    store_client, ch_client
) -> None:
    """The statement reads without FINAL, so a key whose head version holds two rows of
    different state is returned and flagged whatever its head passes; a statement that
    tested one of the rows would drop a key a read serves, or miss that it cannot tell.
    A merge may fold the two rows into one, which then holds no difference: the test
    asserts on the rows the history held at the call."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.past_time import list_served_statuses
    from server.memory.store.past_time import HeadFilters, ScopeQuery, keys_at

    org = unique_org("past-differs")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    version = _stamp(start)

    def row(status: str, deleted: bool = False) -> SimpleNamespace:
        return SimpleNamespace(
            version=version,
            invalid_at=None,
            tombstoned_at=start if deleted else None,
            expires_at=None,
            created_at=start,
            status=status,
            redacted_at=None,
            redaction_reason="",
        )

    # One insert a row: rows of one insert are folded before they are stored.
    for histories in (
        {"same": [row("active")], "status": [row("active")], "delete": [row("active")]},
        {"same": [row("active")], "status": [row("rejected")], "delete": [row("active", True)]},
    ):
        _insert(ch_client, org, histories)

    def held() -> dict[str, int]:
        rows = ch_client.query(
            "SELECT memory_key, count() FROM loom.memory_versions WHERE org = {org:String}"
            " GROUP BY memory_key",
            parameters={"org": org},
        ).result_rows
        return {str(key): int(n) for key, n in rows}

    query = ScopeQuery(org, "twin", "a", "-", "-", head=HeadFilters(list_served_statuses()))
    for _ in range(5):
        before = held()
        got = await keys_at(
            query,
            version + 999,
            scope=WHOLE_NAMESPACE,
            after=None,
            limit=10,
            **_fence(),
            ch=store_client,
        )
        if before == held():  # no merge folded rows while the statement ran
            break
    differs = {r.key[3]: r.head_differs for r in got}
    assert differs["same"] is False
    for key in ("status", "delete"):
        if before[key] == 2:
            assert differs[key] is True, (key, differs)
        else:
            assert not differs.get(key), (key, differs)


async def test_the_as_of_set_holds_a_key_whose_head_rows_differ(store_client, ch_client) -> None:
    """The as-of set of a search reads without FINAL too: a key whose head version holds
    an `active` row and a `rejected` row is in the set, for the caller to judge, whichever
    of the two the statement reads as the head; a key whose one head row is `rejected`
    is not, and a key whose one head row is `active` is. The keys differ in their
    expiry, so the statement reads the `active` row as the head of some and the
    `rejected` row as the head of others. A merge may fold two rows into one: the test
    asserts on the rows the history held at the call."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import ScopeQuery
    from server.memory.store.past_time_search import SearchSet, as_of_set

    org = unique_org("past-search-differs")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    version = _stamp(start)
    twice = [f"status-{i}" for i in range(4)]

    def row(status: str, day: int = 1) -> SimpleNamespace:
        return SimpleNamespace(
            version=version,
            invalid_at=None,
            tombstoned_at=None,
            expires_at=datetime(2090, 1, day, tzinfo=UTC),
            created_at=start,
            status=status,
            redacted_at=None,
            redaction_reason="",
        )

    # One insert a row: rows of one insert are folded before they are stored.
    for status in ("active", "rejected"):
        both = {key: [row(status, day)] for day, key in enumerate(twice, start=1)}
        _insert(ch_client, org, both | {"same" if status == "active" else "refused": [row(status)]})

    def held() -> dict[str, int]:
        rows = ch_client.query(
            "SELECT memory_key, count() FROM loom.memory_versions WHERE org = {org:String}"
            " GROUP BY memory_key",
            parameters={"org": org},
        ).result_rows
        return {str(key): int(n) for key, n in rows}

    search = SearchSet(
        query=ScopeQuery(org, "twin", "a", "-", "-"),
        served=("active", "conflicted"),
        excluded_types=("episodic",),
    )
    as_of = as_of_set(search, version + 999, scope=WHOLE_NAMESPACE, **_fence())
    for _ in range(5):
        before = held()
        rows = await store_client.query_all(as_of.by_version(), as_of.params)
        if before == held():  # no merge folded rows while the statement ran
            break
    heads = {str(r["memory_key"]): int(r["head_version"]) for r in rows}
    assert heads.get("same") == version and "refused" not in heads, heads
    for key in twice:
        if before[key] == 2:
            assert heads.get(key) == version, (key, heads)


async def test_head_rows_that_differ_in_a_filtered_column_are_returned_and_flagged(
    store_client, ch_client
) -> None:
    """Two rows of a key's head version differ only in a column a head filter tests:
    its type, its tags, its `source_trace` or its pin. Under a filter on that column,
    whichever value it asks for, the key is returned and flagged, so the caller judges
    it over the versions it reads with FINAL and counts it under `below_precision`; a
    statement whose row state left the column out would test one of the two rows and
    drop the key with no gap. Under no filter on the column the statement does not
    judge the head by it and flags nothing. A merge may fold the two rows into one:
    the test asserts on the rows the history held at the call."""
    from server.core.tag_sql import TagFilter
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.past_time import list_served_statuses
    from server.memory.store.past_time import HeadFilters, ScopeQuery, keys_at

    org = unique_org("past-differs-filtered")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    version = _stamp(start)

    def row(**columns: Any) -> SimpleNamespace:
        return SimpleNamespace(
            version=version,
            invalid_at=None,
            tombstoned_at=None,
            expires_at=None,
            created_at=start,
            status="active",
            redacted_at=None,
            redaction_reason="",
            **columns,
        )

    # One insert a row: rows of one insert are folded before they are stored.
    for histories in (
        {
            "type": [row(memory_type="semantic")],
            "tags": [row(tags=["red"])],
            "trace": [row(source_trace="trace-one")],
            "pin": [row(pinned=1)],
        },
        {
            "type": [row(memory_type="procedural")],
            "tags": [row(tags=["blue"])],
            "trace": [row(source_trace="trace-two")],
            "pin": [row(pinned=0)],
        },
    ):
        _insert(ch_client, org, histories)

    def held() -> dict[str, int]:
        rows = ch_client.query(
            "SELECT memory_key, count() FROM loom.memory_versions WHERE org = {org:String}"
            " GROUP BY memory_key",
            parameters={"org": org},
        ).result_rows
        return {str(key): int(n) for key, n in rows}

    served = list_served_statuses()

    async def flagged(**filters: Any) -> tuple[dict[str, int], dict[str, bool]]:
        """The rows each key held at the call, and whether each key returned differs."""
        query = ScopeQuery(org, "twin", "a", "-", "-", head=HeadFilters(served, **filters))
        for _ in range(5):
            before = held()
            got = await keys_at(
                query,
                version + 999,
                scope=WHOLE_NAMESPACE,
                after=None,
                limit=10,
                **_fence(),
                ch=store_client,
            )
            if before == held():  # no merge folded rows while the statement ran
                break
        return before, {r.key[3]: r.head_differs for r in got}

    before, differs = await flagged()
    assert differs == dict.fromkeys(("pin", "tags", "trace", "type"), False)
    for key, filters in (
        ("type", {"memory_type": "semantic"}),
        ("type", {"memory_type": "procedural"}),
        ("tags", {"tag_filter": TagFilter(("red",), "folded_any")}),
        ("tags", {"tag_filter": TagFilter(("blue",), "folded_any")}),
        ("trace", {"source_trace": "trace-one"}),
        ("trace", {"source_trace": "trace-two"}),
        ("pin", {"pinned_only": True}),
    ):
        before, differs = await flagged(**filters)
        if before[key] == 2:
            assert differs.get(key) is True, (key, filters, differs)
        else:
            assert not differs.get(key), (key, filters, differs)


async def test_the_keys_of_a_user_under_an_unfinished_erasure_are_not_named(
    store_client, ch_client
) -> None:
    """While a `user_id` erasure is unfinished the statement names no key of that user,
    and names them again once the erasure completed before the read's margin. An
    erasure of another scope type whose value is a user's id leaves that user's keys
    named. A leg that tested another scope type, or another state of the ledger, would
    name the erased user's keys, each of which the page then reads and drops."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.past_time import list_served_statuses
    from server.memory.store.past_time import HeadFilters, ScopeQuery, keys_at

    org = unique_org("past-unfenced")
    me = {"org": org}
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    version = _stamp(start)
    row = SimpleNamespace(
        version=version,
        invalid_at=None,
        tombstoned_at=None,
        expires_at=None,
        created_at=start,
        status="active",
        redacted_at=None,
        redaction_reason="",
    )
    for user in ("erased", "kept"):
        _insert(ch_client, org, {"k1": [row], "k2": [row]}, user_id=user)
    query = ScopeQuery(org, "twin", "a", "*", "-", head=HeadFilters(list_served_statuses()))

    async def named() -> list[tuple[str, str]]:
        got = await keys_at(
            query,
            version + 999,
            scope=WHOLE_NAMESPACE,
            after=None,
            limit=10,
            **_fence(),
            ch=store_client,
        )
        return [(r.key[1], r.key[3]) for r in got]

    both = [("erased", "k1"), ("erased", "k2"), ("kept", "k1"), ("kept", "k2")]
    assert await named() == both
    _ledger_row(ch_client, me, "namespace", "kept", "in_progress")
    assert await named() == both
    erasure_id = _ledger_row(ch_client, me, "user_id", "erased", "in_progress")
    assert await named() == [("kept", "k1"), ("kept", "k2")]
    # Completed an hour before the read started: outside the margin.
    _ledger_version(ch_client, me, erasure_id, "user_id", "erased", "completed", 2)
    assert await named() == both


def _expected_change(rows: list[SimpleNamespace], since_ns: int, until_ns: int) -> Any:
    """What `change_kind` says of one key between two record bounds, with the two
    versions it compares; None for a key the window does not list."""
    from server.memory.domain.past_time import _counts, change_kind

    at_since = [r for r in rows if _counts(r, since_ns)]
    at_until = [r for r in rows if _counts(r, until_ns)]
    if not any(not _counts(r, since_ns) for r in at_until):
        return None
    before = max(at_since, key=lambda r: r.version) if at_since else None
    after = max(at_until, key=lambda r: r.version)
    if before is not None and before.version == after.version:
        return None
    kind = change_kind(
        before_status=None if before is None else before.status,
        before_deleted=before is not None and before.tombstoned_at is not None,
        after_status=after.status,
        after_deleted=after.tombstoned_at is not None,
        deleted_between=before is not None
        and any(r.tombstoned_at is not None and r.version > before.version for r in at_until),
    )
    return kind, None if before is None else before.version, after.version


async def test_change_kinds_sql_agrees_with_function(store_client, ch_client) -> None:
    """For seeded random histories and windows, the keys the change statement returns,
    the kind and the two versions of each, and the counts by kind are those
    `change_kind` gives over the versions the rule counts at each bound. Fails when the
    `multiIf` and the function disagree for any key, or a key is listed or left out
    against the rule."""
    from collections import Counter

    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import ChangeQuery, change_counts, changed_keys

    seed = random.SystemRandom().randrange(2**32)
    rng = random.Random(seed)
    org = unique_org("past-twin-changes")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    histories = {f"k{i:04d}": _history(rng, start) for i in range(_HISTORIES)}
    _insert(ch_client, org, histories)
    bounds = _instants(rng, histories)
    windows = [tuple(sorted(rng.sample(bounds, 2))) for _ in range(12)]
    windows.append((bounds[0] - 10**12, bounds[-1] + 10**12))
    kinds_seen: Counter[str] = Counter()
    for since_ns, until_ns in windows:
        expected = {
            key: change
            for key, rows in histories.items()
            if (change := _expected_change(rows, since_ns, until_ns)) is not None
        }
        query = ChangeQuery(org, "twin", "a", None, None, since_ns, until_ns)
        got = await changed_keys(
            query,
            scope=WHOLE_NAMESPACE,
            kinds=[],
            after=None,
            limit=_HISTORIES + 1,
            ch=store_client,
        )
        where = f"seed {seed}, window {since_ns}..{until_ns}"
        # A page that holds every history: nothing follows it.
        assert got is not None and not got.more, where
        listed = {r.key[3]: (r.kind, r.version_before, r.version_after) for r in got.keys}
        assert listed == expected, where
        assert [r.key[3] for r in got.keys] == sorted(expected), f"{where}: not in key order"
        counts = await change_counts(query, scope=WHOLE_NAMESPACE, ch=store_client)
        assert counts == dict(Counter(kind for kind, _, _ in expected.values())), where
        kinds_seen.update(counts)
        # The page of some kinds holds those kinds alone, and after a key the keys after it.
        some = sorted(counts)[:2]
        middle = sorted(expected)[len(expected) // 2] if expected else "k"
        page = await changed_keys(
            query,
            scope=WHOLE_NAMESPACE,
            kinds=some,
            after=("a", "-", "-", middle),
            limit=_HISTORIES + 1,
            ch=store_client,
        )
        assert page is not None and not page.more, where
        assert [r.key[3] for r in page.keys] == [
            key for key in sorted(expected) if key > middle and expected[key][0] in some
        ], where
    assert set(kinds_seen) == {"added", "revised", "retired", "deleted", "restored"}, (
        f"seed {seed}: the histories exercised {sorted(kinds_seen)} only"
    )
