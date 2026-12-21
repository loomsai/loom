"""`catalog_stats.refresh`: one generation of a source's catalogue rows, its items and
their states, its copies counted per item and access list, and its four clocks, with the
stores and the time faked."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.knowledge.app import catalog_stats
from server.knowledge.domain import modes
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.settings import settings
from tests.unit.catalog_stats_world import NOW, NS, ORG, Stores, source
from tests.unit.catalog_stats_world import stores as stores  # the fixture

MIRROR = "acl-" + "d" * 24
MEMBER_LIST = json.dumps({"users": ["m@example.com"]})
OTHER_LIST = json.dumps({"users": ["o@example.com"]})


def _ts(at: datetime) -> str:
    return f"{int(at.timestamp())}.000100"


def _group(
    item: str, documents: int, access: str = "", *, days: int = 1, owner_tag: str = ""
) -> dict[str, Any]:
    return {
        "owner_tag": owner_tag,
        "actor": "",
        "item_key": item,
        "access_json": access,
        "documents": documents,
        "oldest_at": NOW - timedelta(days=days + 10),
        "newest_at": NOW - timedelta(days=days),
    }


def _refresh(src: KnowledgeSource, **kw: Any) -> int:
    return asyncio.run(catalog_stats.refresh(src, **kw))


def _raises_incident(body: dict[str, Any], at: datetime = NOW) -> bool:
    """Whether a clocks row's source raises the deletion incident at `at`, as the
    incidents read judges it."""
    raw = body["deletion_incident_at"]
    return raw is not None and datetime.fromisoformat(raw) <= at


def test_a_channel_past_its_content_bound_reads_behind(stores: Stores) -> None:
    stores.detail = {
        "slack_channels": {
            "C1": {
                "name": "general",
                "status": "ok",
                "since": _ts(NOW - timedelta(seconds=4 * 900)),
            },
            "C2": {
                "name": "random",
                "status": "not_in_channel",
                "since": _ts(NOW - timedelta(seconds=600)),
            },
        },
        "last_synced_at": NOW.isoformat(),
    }
    _refresh(source())
    items = {r["item_key"]: r for r in stores.rows("item")}
    assert items["channel:C1"]["content_state"] == "behind"
    assert items["channel:C2"]["content_state"] == "current"
    assert items["channel:C2"]["follow_state"] == "not_in_channel"
    assert items["channel:C1"]["item_name"] == "general"
    assert {r["namespace"] for r in stores.written} == {NS}
    assert all(not r["item_private"] and r["listing_state"] == "" for r in items.values())


def test_counts_are_keyed_by_item_and_summed_for_a_namespace_source(stores: Stores) -> None:
    stores.groups = [_group("channel:C1", 3), _group("channel:C1", 2, days=3), _group("", 1)]
    _refresh(source())
    counts = {(r["item_key"], r["access_digest"]): r for r in stores.rows("count")}
    assert set(counts) == {("channel:C1", ""), ("", "")}
    assert counts[("channel:C1", "")]["documents"] == 5
    assert counts[("channel:C1", "")]["oldest_at"] == NOW - timedelta(days=13)
    assert counts[("channel:C1", "")]["newest_at"] == NOW - timedelta(days=1)
    assert stores.clocks()["counts"]["read_at"] == NOW.isoformat()
    [read] = stores.count_reads
    assert read["namespace"] == NS and read["tags"] == ["source:chat"]
    assert read["per_owner"] == catalog_stats.STATS_ROWS_MAX + 1


def test_a_mirrored_source_keeps_every_row_in_its_mirror_per_access_list(
    stores: Stores,
) -> None:
    stores.groups = [
        _group("channel:P", 2, MEMBER_LIST),
        _group("channel:P", 4, OTHER_LIST),
    ]
    stores.listed_at = NOW - timedelta(minutes=5)
    src = source(access=MIRRORED_ACCESS, mirror=MIRROR, items=[{"type": "channel", "id": "P"}])
    _refresh(src)
    assert {r["namespace"] for r in stores.written} == {MIRROR}
    assert {r["home_namespace"] for r in stores.written} == {NS}
    counts = stores.rows("count")
    assert sorted(r["documents"] for r in counts) == [2, 4]
    assert len({r["access_digest"] for r in counts}) == 2
    assert {r["access_json"] for r in counts} == {MEMBER_LIST, OTHER_LIST}
    [item] = stores.rows("item")
    assert item["item_private"] and item["listing_state"] == "fresh"
    # The mirror's own state row, under the source id.
    assert stores.state_reads == [(MIRROR, {"src-chat": "src-chat"})]
    assert stores.count_reads[0]["tags"] == ["source-id:src-chat"]


def test_a_refresh_stamps_its_rows_once_it_has_counted_the_copies(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows carry the time the refresh's own count of the copies ended, not the time
    it began: a row stamped before a long count lands after a catalogue's first page read
    the stats, yet a later page of that chain, which reads the rows stamped by its first
    page's time, would read it. The count is still judged due, and read, as of the
    refresh's start."""
    count_rows = catalog_stats.catalog_store.count_rows  # the fake `stores` installed

    async def slow_count(org: str, namespace: str, **kw: Any) -> Any:
        stores.now = NOW + timedelta(seconds=20)  # a count statement that ran 20 s
        return await count_rows(org, namespace, **kw)

    monkeypatch.setattr(catalog_stats.catalog_store, "count_rows", slow_count)
    stores.groups = [_group("channel:C1", 3)]
    asyncio.run(catalog_stats.refresh(source()))
    counted = NOW + timedelta(seconds=20)
    assert {r["computed_at"] for r in stores.written} == {counted}
    clocks = stores.clocks()
    assert clocks["items"]["at"] == clocks["counts"]["at"] == counted.isoformat()
    assert clocks["counts"]["read_at"] == NOW.isoformat()


def test_an_unchanged_generation_writes_only_its_clocks_row(stores: Stores) -> None:
    stores.groups = [_group("channel:C1", 3)]
    _refresh(source())
    first = stores.clocks()
    assert first["items"]["at"] == first["counts"]["at"] == NOW.isoformat()
    stores.refreshed(NOW - timedelta(hours=1))

    # Its copies moved (a write or a delete of one): counted again, and the same counts
    # write no row; the generations that stand stay named.
    stores.mark = "8:80"
    _refresh(source())
    assert [r["kind"] for r in stores.written] == ["clocks"]
    assert len(stores.count_reads) == 2
    body = stores.clocks()
    assert (body["items"], body["counts"]["at"]) == (first["items"], first["counts"]["at"])
    assert body["counts"]["mark"] == "8:80"
    stores.refreshed(NOW - timedelta(minutes=30))

    # Nothing moved since: no count read at all.
    _refresh(source())
    assert len(stores.count_reads) == 2
    assert stores.clocks()["counts"] == body["counts"]

    # Past STATS_REWRITE_S both generations are counted and written again, unchanged.
    old = NOW - timedelta(seconds=catalog_stats.STATS_REWRITE_S)
    stale = {
        **body,
        "items": {**body["items"], "at": old.isoformat()},
        "counts": {**body["counts"], "read_at": old.isoformat(), "at": old.isoformat()},
    }
    stores.newest = (old, json.dumps(stale))
    stores.written.clear()
    _refresh(source())
    assert sorted(r["kind"] for r in stores.written) == ["clocks", "count", "item", "item"]
    assert len(stores.count_reads) == 3


def test_another_sources_write_in_its_mirror_counts_nothing_again(stores: Stores) -> None:
    """Mirrored sources share their namespace's mirror: a write of another source's copies
    moves that source's mark alone, so this source keeps its count and reads none."""
    src = source(access=MIRRORED_ACCESS, mirror=MIRROR)
    stores.groups = [_group("channel:C1", 3, MEMBER_LIST)]
    _refresh(src)
    stores.refreshed(NOW - timedelta(hours=1))
    stores.marks["source-id:another"] = "8:80"
    _refresh(src)
    assert len(stores.count_reads) == 1 and stores.clocks()["counts"]["mark"] == "7:70"
    stores.refreshed(NOW - timedelta(minutes=30))
    stores.marks["source-id:src-chat"] = "8:80"
    _refresh(src)
    assert len(stores.count_reads) == 2 and stores.clocks()["counts"]["mark"] == "8:80"


def test_a_sync_turn_that_wrote_nothing_counts_nothing_again(stores: Stores) -> None:
    """A turn stamps its sync state whether or not it wrote: the copies are counted again
    for a change of their own copies, never for a turn alone."""
    stores.groups = [_group("channel:C1", 3)]
    stores.detail = {"last_synced_at": (NOW - timedelta(hours=2)).isoformat()}
    _refresh(source())
    stores.refreshed(NOW - timedelta(hours=1))
    stores.detail = {"last_synced_at": NOW.isoformat()}
    _refresh(source())
    assert len(stores.count_reads) == 1


def test_a_source_with_too_many_groups_gets_no_count_rows(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_stats, "STATS_ROWS_MAX", 2)
    stores.groups = [_group(f"channel:C{i}", 1) for i in range(3)]
    _refresh(source())
    assert stores.rows("count") == []
    assert stores.clocks()["counts"] == {"read_at": NOW.isoformat(), "mark": "7:70", "at": None}
    assert stores.count_reads[0]["per_owner"] == 3
    assert catalog_stats.standing(stores.rows("clocks")[0]["body"]).count_generation is None

    # It is not counted again at each refresh, even after a write, until STATS_REWRITE_S.
    stores.refreshed(NOW - timedelta(hours=1))
    stores.mark = "8:80"
    _refresh(source())
    assert len(stores.count_reads) == 1
    stores.refreshed(NOW)
    later = stores.now = NOW + timedelta(seconds=catalog_stats.STATS_REWRITE_S)
    _refresh(source())
    assert stores.clocks()["counts"] == {"read_at": later.isoformat(), "mark": "8:80", "at": None}
    assert len(stores.count_reads) == 2


def test_an_empty_generation_writes_no_row_and_stands(stores: Stores) -> None:
    _refresh(source(items=[]))
    assert [r["kind"] for r in stores.written] == ["clocks"]
    standing = catalog_stats.standing(stores.rows("clocks")[0]["body"])
    assert standing.items is not None and standing.items.at == NOW
    assert standing.count_generation is not None


def test_a_source_refreshed_within_the_cadence_is_left(stores: Stores) -> None:
    stores.newest = (NOW - timedelta(seconds=60), "{}")
    assert _refresh(source()) == 0
    assert stores.written == [] and stores.state_reads == []
    stores.newest = (NOW - timedelta(seconds=catalog_stats.REFRESH_AFTER_S), "{}")
    assert _refresh(source()) == len(stores.written) > 0


def test_a_count_read_by_the_caller_is_used_and_none_is_read(stores: Stores) -> None:
    counted = catalog_stats.Counted(NOW, "9:90", [_group("channel:C1", 6, owner_tag="x")])
    _refresh(source(), counted=counted, read_counts=False)
    assert stores.count_reads == []
    [row] = stores.rows("count")
    assert row["documents"] == 6 and stores.clocks()["counts"]["mark"] == "9:90"
    last = stores.clocks()["counts"]
    stores.refreshed(NOW - timedelta(hours=1))
    _refresh(source(), read_counts=False)
    assert stores.clocks()["counts"] == last and stores.count_reads == []


def test_a_count_kept_through_failed_reads_stops_standing_a_day_before_the_ttl(
    stores: Stores,
) -> None:
    """A pass whose count read failed hands no count: the one that stands is kept until
    its generation is STANDS_MAX_S old. Then the clocks row names none, so the card
    answers no count rather than one of rows the TTL took, and the next refresh counts."""
    stores.groups = [_group("channel:C1", 3)]
    _refresh(source())
    stores.refreshed(NOW)
    stores.now = NOW + timedelta(seconds=catalog_stats.STANDS_MAX_S - 1)
    _refresh(source(), read_counts=False)
    assert stores.clocks()["counts"]["at"] == NOW.isoformat()
    cadence = timedelta(seconds=catalog_stats.REFRESH_AFTER_S)
    expired = NOW + timedelta(seconds=catalog_stats.STANDS_MAX_S)
    stores.refreshed(expired - cadence)
    stores.now = expired
    _refresh(source(), read_counts=False)
    assert stores.clocks()["counts"] is None
    assert catalog_stats.STANDS_MAX_S < catalog_stats.STATS_TTL_S
    stores.refreshed(expired)
    stores.now = expired + cadence
    _refresh(source())
    counts = stores.clocks()["counts"]
    assert counts["read_at"] == (expired + cadence).isoformat() and counts["at"] is not None


def test_one_read_counts_every_due_owner_of_a_namespace(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`count_owners` reads the namespace once for every owner whose count is due, splits
    the groups by ownership tag and writer, and leaves an owner counted under the same
    mark."""
    from server.knowledge.app import catalog_tags

    def owner(name: str) -> Any:
        found = catalog_tags.source_owner(source(name=name, source_id=f"id-{name}"))
        assert found is not None
        return found

    reads: list[dict[str, Any]] = []

    async def count_rows(org: str, namespace: str, **kw: Any) -> Any:
        reads.append(kw)
        return [
            {**_group("channel:C1", 2), "owner_tag": "source:a", "actor": owner("a").actor},
            {**_group("channel:C1", 5), "owner_tag": "source:b", "actor": owner("b").actor},
            {**_group("channel:C1", 9), "owner_tag": "source:b", "actor": "someone-else"},
        ]

    monkeypatch.setattr(catalog_stats.catalog_store, "count_rows", count_rows)
    fresh = catalog_stats.CountRead(NOW, stores.mark, catalog_stats.Generation(NOW, "d"))
    found = asyncio.run(
        catalog_stats.count_owners(
            ORG, NS, [(owner("a"), None), (owner("b"), None), (owner("c"), fresh)], NOW
        )
    )
    [read] = reads
    assert sorted(read["tags"]) == ["source:a", "source:b"]
    assert {sid: [g["documents"] for g in c.groups or []] for sid, c in found.items()} == {
        "id-a": [2],
        "id-b": [5],
    }


@pytest.mark.parametrize(
    ("over", "deletion", "permissions", "incident"),
    [
        ({}, "behind", "not_applicable", True),
        ({"access": MIRRORED_ACCESS, "mirror": MIRROR}, "withheld", "withheld", False),
        (
            {"credential_mode": "worker", "kind": "acme_tracker"},
            "withheld",
            "not_applicable",
            False,
        ),
    ],
)
def test_clocks_by_source_class_with_no_full_listing(
    stores: Stores, over: dict[str, Any], deletion: str, permissions: str, incident: bool
) -> None:
    stores.detail = {"last_synced_at": NOW.isoformat()}
    _refresh(source(**over))
    body = stores.clocks()
    assert body["clocks"]["deletion"]["state"] == deletion
    assert body["clocks"]["permissions"]["state"] == permissions
    assert body["clocks"]["discoverability"]["state"] == "not_applicable"
    assert _raises_incident(body) is incident
    if not incident:
        assert body["deletion_incident_at"] is None


def test_the_deletion_incident_starts_at_twice_its_bound(stores: Stores) -> None:
    """The clocks row says from when the incident holds, so a read judges it at its own
    time, with no refresh since."""
    bound = 86_400
    for age, state in [
        (bound - 1, "current"),
        (2 * bound - 1, "behind"),
        (2 * bound + 1, "behind"),
    ]:
        listed = NOW - timedelta(seconds=age)
        stores.detail = {"full_listed_at": listed.isoformat()}
        stores.written.clear()
        _refresh(source())
        body = stores.clocks()
        assert body["clocks"]["deletion"]["bound_s"] == bound
        assert body["clocks"]["deletion"]["state"] == state
        starts = max(listed + timedelta(seconds=2 * bound), NOW)
        assert datetime.fromisoformat(body["deletion_incident_at"]) == starts
        assert _raises_incident(body) is (age > 2 * bound)
        assert _raises_incident(body, starts)


def test_a_new_source_raises_no_deletion_incident_before_a_listing_could_complete(
    stores: Stores,
) -> None:
    """With no complete listing yet, the deletion clock is judged from when the source was
    added: none within twice its bound, then the incident."""
    bound = 86_400
    for added, incident in [
        (NOW - timedelta(minutes=5), False),
        (NOW - timedelta(seconds=2 * bound - 1), False),
        (NOW - timedelta(seconds=2 * bound + 1), True),
    ]:
        stores.written.clear()
        _refresh(source(created_at=added))
        body = stores.clocks()
        assert body["clocks"]["deletion"]["at"] is None
        assert _raises_incident(body) is incident
        assert _raises_incident(body, max(added + timedelta(seconds=2 * bound), NOW))


def test_the_deletion_bound_clamps_to_the_setting(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_deletion_lag_max_seconds", 7200)
    assert catalog_stats.bounds_for(source()).deletion_s == 7200
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_withhold_seconds", 99_999)
    worker = source(credential_mode="worker", kind="acme_tracker")
    assert catalog_stats.bounds_for(worker).deletion_s == 7200


def test_the_clocks_round_trip_and_each_lag_is_observed(stores: Stores) -> None:
    stores.detail = {
        "last_synced_at": (NOW - timedelta(seconds=30)).isoformat(),
        "full_listed_at": (NOW - timedelta(seconds=90)).isoformat(),
    }
    _refresh(source())
    [row] = stores.rows("clocks")
    clocks = catalog_stats.clocks_from_body(row["body"])
    assert clocks is not None
    assert clocks.content.state == "current" and clocks.deletion.state == "current"
    assert dict(stores.lags) == {"content": 30.0, "deletion": 90.0}
    assert catalog_stats.clocks_from_body("{}") is None
    assert catalog_stats.clocks_from_body('{"clocks": {"content": {}}}') is None


def test_the_listing_state_follows_the_permissions_clock() -> None:
    def clocks(at: datetime | None, state: modes.ClockState) -> modes.Clocks:
        c = modes.Clock(at, 3600, state)
        return modes.Clocks(c, c, c, c)

    assert catalog_stats.listing_state(clocks(NOW, "current"), mirrored=False) == ""
    assert catalog_stats.listing_state(clocks(NOW, "current"), mirrored=True) == "fresh"
    assert catalog_stats.listing_state(clocks(NOW, "withheld"), mirrored=True) == "stale"
    assert catalog_stats.listing_state(clocks(None, "withheld"), mirrored=True) == "unknown"


def test_nothing_is_written_until_the_fleet_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []
    state: list[bool | None] = [False]

    async def fleet_state(client: Any, migration: int) -> bool | None:
        asked.append(migration)
        return state[0]

    monkeypatch.setattr(catalog_stats.machines, "fleet_state", fleet_state)
    monkeypatch.setattr(catalog_stats.ch, "get_client", lambda: object())
    assert asyncio.run(catalog_stats.require_stats_fleet()) is False
    assert asked == [catalog_stats.catalog_store.STATS_MIGRATION]
    state[0] = True
    assert asyncio.run(catalog_stats.require_stats_fleet()) is True
    # Heartbeats that could not be read are a failed read, never a fleet that is behind.
    state[0] = None
    with pytest.raises(BackendUnavailableError):
        asyncio.run(catalog_stats.require_stats_fleet())


def test_the_ttl_constant_is_the_tables() -> None:
    """STANDS_MAX_S keeps a generation a day short of the table's TTL, which STATS_TTL_S
    copies from its DDL."""
    from tests.unit.schema_ddl import ddl

    [days] = re.findall(
        r"TTL toDateTime\(computed_at\) \+ toIntervalDay\((\d+)\)", ddl("knowledge_source_stats")
    )
    assert int(days) * 86_400 == catalog_stats.STATS_TTL_S


def test_the_row_builder_holds_every_column_of_the_table() -> None:
    """Each generation's rows go through `stat_row`, which sets every column but the
    version, whose DEFAULT orders the versions of one key."""
    from server.knowledge.store.catalog import STAT_COLUMNS, stat_row
    from tests.unit.schema_ddl import column_names

    assert set(column_names("knowledge_source_stats")) == {*STAT_COLUMNS, "version"}
    row = stat_row(ORG, NS, "src", home_namespace=NS, source_name="s", kind="item", computed_at=NOW)
    assert tuple(row) == STAT_COLUMNS
    with pytest.raises(ValueError, match="not a stats column"):
        stat_row(
            ORG, NS, "src", home_namespace=NS, source_name="s", kind="item", computed_at=NOW, size=1
        )


def test_a_follow_items_channels_are_items_and_the_waiting_ones_say_since_when(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A followed channel read or past the follow limit is an item; one waiting for its
    notice is an item waiting since it began, until a confirmation of the current notice
    given since; one the patterns no longer match is none; a channel item of its own is
    listed once."""
    notices: list[str] = []

    async def follow_notice_sha256(src: KnowledgeSource, detail: Any) -> str:
        notices.append(src.name)
        return "n" * 64

    monkeypatch.setattr(catalog_stats.slack_sources, "follow_notice_sha256", follow_notice_sha256)
    since = "2026-03-01T10:00:00Z"
    stores.detail = {
        "slack_channels": {
            "CA": {"name": "alpha", "follow": "reading", "since": _ts(NOW - timedelta(hours=1))},
            "CB": {"name": "beta", "follow": "follow_capped"},
            "CW": {"name": "welcome", "follow": "pending_notice", "pending_since": since},
            "CO": {"name": "old", "follow": "pending_notice", "pending_since": since},
            "CN": {"name": "renewed", "follow": "pending_notice", "pending_since": since},
            "CX": {"name": "gone-x", "follow": "pending_notice", "pending_since": since},
            "CS": {"name": "stopped", "follow": "stopped"},
            "CI": {"name": "own", "follow": "reading"},
        },
        "follow_confirmed": {
            "CO": {"at": "2026-03-01T11:00:00Z", "notice_sha256": "o" * 64},  # another notice
            "CN": {"at": "2026-03-01T11:00:00Z", "notice_sha256": "n" * 64},
        },
    }
    src = source(
        kind="slack",
        items=[
            {"type": "follow", "include": ["*"], "exclude": ["gone-*"]},
            {"type": "channel", "id": "CI", "name": "own"},
        ],
    )
    _refresh(src)
    items = {r["item_key"]: r for r in stores.rows("item")}
    assert sorted(items) == [
        "channel:CA",
        "channel:CB",
        "channel:CI",
        "channel:CN",
        "channel:CO",
        "channel:CW",
    ]
    waiting = {k for k, r in items.items() if r["confirmation"] == "pending_notice"}
    assert waiting == {"channel:CO", "channel:CW"}
    assert items["channel:CW"]["pending_since"] == datetime.fromisoformat(since)
    assert items["channel:CW"]["follow_state"] == "pending_notice"
    assert (items["channel:CN"]["confirmation"], items["channel:CN"]["pending_since"]) == (
        "confirmed",
        None,
    )
    assert items["channel:CB"]["follow_state"] == "follow_capped"
    assert items["channel:CA"]["content_at"].replace(microsecond=0) == NOW - timedelta(hours=1)
    assert notices == ["chat"]


@pytest.mark.parametrize("access", ["namespace", "members"])
def test_a_waiting_channel_of_a_source_of_private_channels_is_private(
    stores: Stores, access: str
) -> None:
    """No viewer of the namespace learns of a channel a source that reads private
    channels waits to read: its row is private, so only admins see it, whoever reads the
    source's copies. A channel it reads keeps the source's own rule."""
    stores.detail = {
        "slack_channels": {
            "CA": {"name": "alpha", "follow": "reading"},
            "CW": {"name": "welcome", "follow": "pending_notice", "pending_since": NOW.isoformat()},
        },
    }
    options = {"private_channels": {"access": access}, "audience_attested": True}
    mirrored = access == "members"
    over: dict[str, Any] = {"access": MIRRORED_ACCESS, "mirror": MIRROR} if mirrored else {}
    src = source(
        kind="slack",
        kind_options=options,
        items=[{"type": "follow", "include": ["*"], "exclude": []}],
        **over,
    )
    _refresh(src)
    items = {r["item_key"]: r["item_private"] for r in stores.rows("item")}
    assert items == {"channel:CA": mirrored, "channel:CW": True}


def test_a_follow_item_with_no_confirmed_waiting_channel_builds_no_notice(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmation that settles no waiting channel (one now read, one given before its
    channel began to wait again) leaves the notice unbuilt: no read of it can fail the
    refresh, and the waiting channel still waits."""
    notices: list[str] = []

    async def follow_notice_sha256(src: KnowledgeSource, detail: Any) -> str:
        notices.append(src.name)
        return "n" * 64

    monkeypatch.setattr(catalog_stats.slack_sources, "follow_notice_sha256", follow_notice_sha256)
    stores.detail = {
        "slack_channels": {
            "CA": {"name": "alpha", "follow": "reading"},
            "CW": {
                "name": "welcome",
                "follow": "pending_notice",
                "pending_since": "2026-03-01T10:00:00Z",
            },
        },
        "follow_confirmed": {
            "CA": {"at": "2026-02-01T11:00:00Z", "notice_sha256": "n" * 64},
            "CW": {"at": "2026-02-01T11:00:00Z", "notice_sha256": "n" * 64},
        },
    }
    _refresh(source(kind="slack", items=[{"type": "follow", "include": ["*"], "exclude": []}]))
    items = {r["item_key"]: r["confirmation"] for r in stores.rows("item")}
    assert items == {"channel:CA": "confirmed", "channel:CW": "pending_notice"}
    assert notices == []
