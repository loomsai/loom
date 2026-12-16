"""The statement of `docs/architecture/copy-rules.md` that counts the copies a person
removed, run as the page holds it against real rows.

Every test reads the statement from the page, makes its copies through the served
operations in an org of its own, and runs the statement with that org bound. The
statement compares `updated_at`, which holds whole seconds, so a test waits for the
clock to read a later second between a copy's last write and its removal.

Skips without LOOM_BASE_URL and LOOM_CH_HOST (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.integration._consolidation import process_stores
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration.test_copy_rule_preview import ok
from tests.integration.test_copy_rule_run import _proposed, _Run

_PAGE = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "copy-rules.md"
_HEADING = "## Counting copies a person removed\n"
_NEWEST_WRITE = "SELECT max(updated_at) FROM loom.memory_versions WHERE org = {org:String}"
# One (live_copies, removed_copies, removed_rule_copies) a namespace.
_Counts = dict[str, tuple[int, int, int]]


def _statement() -> str:
    """The one `sql` block of the page's section, up to the next heading of its level."""
    section = _PAGE.read_text().split(_HEADING, 1)[1].split("\n## ", 1)[0]
    (sql,) = re.findall(r"```sql\n(.*?)```", section, re.S)
    return str(sql)


def _answer(ch: Any, org: str, **settings: Any) -> tuple[_Counts, tuple[int, int, int]]:
    """The statement's rows by namespace and its totals row, for `org`. Read as JSON,
    which names the totals apart from the rows."""
    raw = ch.raw_query(_statement(), parameters={"org": org}, settings=settings, fmt="JSON")
    out = json.loads(raw)

    def counts(row: dict[str, Any]) -> tuple[int, int, int]:
        live, removed, by_rule = (
            int(row[name]) for name in ("live_copies", "removed_copies", "removed_rule_copies")
        )
        return live, removed, by_rule

    return {str(row["namespace"]): counts(row) for row in out["data"]}, counts(out["totals"])


def _a_later_second(pair: _Run) -> None:
    """Wait until the clock reads a later second than the org's newest write."""

    def later() -> bool:
        [[newest]] = pair.ch.query(_NEWEST_WRITE, parameters={"org": pair.org}).result_rows
        return bool(datetime.now(UTC).replace(tzinfo=None, microsecond=0) > newest)

    wait_until(later, max_wait=10, description="a second after the newest write")


def _hand_copy(pair: _Run, key: str, text: str, target_agent: str = "-") -> None:
    """A source memory the rule does not select, copied into the destination by hand."""
    pair.write(key, text, tags=[])
    body = {"from_org": pair.org, "from_namespace": pair.source, "to_namespace": pair.team}
    ok(
        pair.base,
        pair.alice,
        "memory.copy_to",
        {**body, "memory_key": key, "target_agent": target_agent},
    )


def _at(pair: _Run, key: str) -> dict[str, Any]:
    return {**pair.scope, "agent": "-", "memory_key": key}


def test_the_documented_query_counts_a_removed_hand_copy_and_a_removed_rule_copy(
    control_plane_url: str, ch_client: Any
) -> None:
    """A delete blanks the tombstone's `source_trace`: the rule's copy is counted as a
    rule's only when the origin is read from the last live version."""
    pair = _proposed(control_plane_url, ch_client, "share/a")
    pair.decided("accept", "share/a")
    _hand_copy(pair, "hand/b", "badge readers are replaced every third year")
    assert _answer(ch_client, pair.org) == ({pair.team: (2, 0, 0)}, (2, 0, 0))

    _a_later_second(pair)
    pair.delete_copy("share/a")
    pair.delete_copy("hand/b")
    assert pair.copies()["share/a"]["source_trace"] == ""
    assert _answer(ch_client, pair.org) == ({pair.team: (0, 2, 1)}, (0, 2, 1))


def test_a_live_copy_and_an_expired_copy_are_not_counted_as_removed(
    control_plane_url: str, ch_client: Any
) -> None:
    """The sweep's tombstone carries `updated_at`: an expired copy is in no column."""
    pair = _Run(control_plane_url, ch_client)
    _hand_copy(pair, "live/a", "the print queue is cleared at midnight")
    _hand_copy(pair, "gone/b", "visitor badges expire at the end of the day")
    touched = ok(
        pair.base,
        pair.bob,
        "memory.touch",
        {**_at(pair, "gone/b"), "ttl_seconds": 1, "on_expire": "tombstone"},
    )
    assert touched["touched"] == 1, touched
    _a_later_second(pair)

    def swept() -> bool:
        return bool(ok(pair.base, pair.bob, "memory.sweep_expired", pair.scope)["tombstoned"])

    wait_until(swept, max_wait=20, interval=0.5, description="the expired copy to be swept")
    assert pair.copies()["gone/b"]["deleted"] == 1
    assert _answer(ch_client, pair.org) == ({pair.team: (1, 0, 0)}, (1, 0, 0))


async def _retire_as_a_merge(base: str, org: str, namespace: str, memory_id: str) -> None:
    """Tombstone one row as `memory.consolidate` retires a merged row: through
    `write_versions_by_ids` with the overrides of `_retire_merged`, on the stores of the
    server under test."""
    import server.memory.store as memory_repo

    def tombstone(existing: Any) -> dict[str, Any]:
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        version = memory_repo.version_over(existing)
        return {"tombstoned_at": now, "expires_at": None, "version": version}

    async with process_stores(base) as ch:
        written = await memory_repo.write_versions_by_ids(
            org, [memory_id], tombstone, namespace=namespace, ch=ch, strong=True
        )
    assert written == 1


def test_a_copy_retired_by_a_merge_is_not_counted_as_removed(
    control_plane_url: str, ch_client: Any
) -> None:
    """A merge clusters by vector, and a copy is embedded by a worker the server under
    test does not run, so `memory.consolidate` merges no copy here. The copy's tombstone
    is written by the writer the merge uses, with the merge's overrides, which carry
    `updated_at`."""
    pair = _Run(control_plane_url, ch_client)
    _hand_copy(pair, "cat/food", "the office cat eats sixty grams of kibble at eight")
    _a_later_second(pair)
    copy_id = pair.copies()["cat/food"]["memory_id"]
    asyncio.run(_retire_as_a_merge(control_plane_url, pair.org, pair.team, copy_id))
    assert pair.copies()["cat/food"]["deleted"] == 1
    assert _answer(ch_client, pair.org) == ({pair.team: (0, 0, 0)}, (0, 0, 0))


def test_an_erased_namespace_has_no_row(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """An erasure deletes the history of what it erases: the removed copy the namespace
    held is counted before the erasure and is in no column after it."""
    pair = _Run(control_plane_url, ch_client)
    _hand_copy(pair, "hand/a", "the loading dock opens at seven")
    _a_later_second(pair)
    pair.delete_copy("hand/a")
    assert _answer(ch_client, pair.org) == ({pair.team: (0, 1, 0)}, (0, 1, 0))

    admin = mint_test_token(org=pair.org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    request = {"scope_type": "namespace", "scope_value": pair.team, "requester": "sa:ops"}
    result = ok(control_plane_url, admin, "erasure.request", {"org": pair.org, **request})
    assert result["status"] == "completed", result
    assert _answer(ch_client, pair.org) == ({}, (0, 0, 0))


def test_an_undecided_and_a_rejected_proposal_count_as_live(
    control_plane_url: str, ch_client: Any
) -> None:
    """Neither was removed: a rejection is a status of a live row, not a tombstone."""
    pair = _proposed(control_plane_url, ch_client, "share/a", "share/b")
    _a_later_second(pair)
    pair.decided("reject", "share/b")
    held = pair.copies()
    assert (held["share/a"]["status"], held["share/b"]["status"]) == ("proposed", "rejected")
    assert _answer(ch_client, pair.org) == ({pair.team: (2, 0, 0)}, (2, 0, 0))


def test_a_copy_removed_and_live_again_counts_as_live(
    control_plane_url: str, ch_client: Any
) -> None:
    """A deleted copy the rule proposed again from its edited source, and a swept copy
    that was restored. Both keys hold a tombstone under a live version: an aggregate
    over the nullable `tombstoned_at` would answer that tombstone's time."""
    pair = _proposed(control_plane_url, ch_client, "share/a")
    _hand_copy(pair, "back/b", "the cafeteria closes at three on fridays")
    _a_later_second(pair)
    pair.delete_copy("share/a")
    expiry = {"ttl_seconds": 1, "on_expire": "tombstone"}
    assert ok(pair.base, pair.bob, "memory.touch", {**_at(pair, "back/b"), **expiry})["touched"]
    assert _answer(ch_client, pair.org)[0] == {pair.team: (1, 1, 1)}

    _a_later_second(pair)
    pair.write("share/a", "the staging cluster drains twice before a deploy")
    assert pair.real()["applied"] == 1

    def swept() -> bool:
        return bool(ok(pair.base, pair.bob, "memory.sweep_expired", pair.scope)["tombstoned"])

    wait_until(swept, max_wait=20, interval=0.5, description="the expired copy to be swept")
    assert ok(pair.base, pair.bob, "memory.restore", _at(pair, "back/b"))["restored"] is True
    held = pair.copies()
    assert (held["share/a"]["deleted"], held["back/b"]["deleted"]) == (0, 0)
    assert _answer(ch_client, pair.org) == ({pair.team: (2, 0, 0)}, (2, 0, 0))


def test_a_cleared_copy_is_not_counted(control_plane_url: str, ch_client: Any) -> None:
    """The stated undercount: `memory.clear` is a person's act whose tombstone carries
    `updated_at`, as maintenance does."""
    pair = _Run(control_plane_url, ch_client)
    _hand_copy(pair, "hand/a", "the server room door code changes monthly", target_agent="kb")
    assert _answer(ch_client, pair.org) == ({pair.team: (1, 0, 0)}, (1, 0, 0))
    _a_later_second(pair)
    cleared = ok(
        pair.base, pair.bob, "memory.clear", {**pair.scope, "agent": "kb", "confirm_subject": "kb"}
    )
    assert cleared["rows_affected"]["loom.memory"] == 1, cleared
    assert _answer(ch_client, pair.org) == ({pair.team: (0, 0, 0)}, (0, 0, 0))


def test_the_query_runs_under_a_read_only_session(ch_client: Any) -> None:
    """The statement carries its own SETTINGS clause, which `readonly = 2` allows and
    `readonly = 1` refuses; neither session writes."""
    from clickhouse_connect.driver.exceptions import DatabaseError

    org = unique_org("copy-count-ro")
    assert _answer(ch_client, org, readonly=2) == ({}, (0, 0, 0))
    with pytest.raises(DatabaseError, match="READONLY"):
        _answer(ch_client, org, readonly=1)
    insert = "INSERT INTO loom.memory (org, namespace, agent, memory_key) VALUES ({org:String}, 'n', '-', 'k')"
    with pytest.raises(DatabaseError, match="READONLY"):
        ch_client.command(insert, parameters={"org": org}, settings={"readonly": 2})
    [[stored]] = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {org:String}", parameters={"org": org}
    ).result_rows
    assert stored == 0


# 100,000 copy keys of one namespace: every key a live version, every fifth key a later
# tombstone with a later `updated_at`, and every second key a rule's trace.
_SEED_LIVE = """
INSERT INTO loom.memory
    (org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,
     source_trace, cross_promoted_from_memory_id, cross_promoted_from_namespace, updated_at)
SELECT {org:String}, {ns:String}, '-', '-', '-', concat('k/', toString(number)), 'semantic',
       'v', 1, if(number % 2 = 0, 'copy_rule:seed@1', 'memory.copy_to'),
       generateUUIDv4(), 'source', toDateTime('2025-01-01 00:00:00')
FROM numbers(100000)
"""
_SEED_TOMBSTONES = """
INSERT INTO loom.memory
    (org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,
     source_trace, cross_promoted_from_memory_id, cross_promoted_from_namespace, updated_at,
     tombstoned_at)
SELECT {org:String}, {ns:String}, '-', '-', '-', concat('k/', toString(number)), 'semantic',
       'v', 2, '', generateUUIDv4(), 'source', toDateTime('2025-01-02 00:00:00'),
       toDateTime('2025-01-02 00:00:00')
FROM numbers(100000) WHERE number % 5 = 0
"""


def test_the_query_over_100k_copies_finishes_inside_its_time_limit(ch_client: Any) -> None:
    """Stress: the counts are exact over 120,000 versions of 100,000 keys, and the
    statement ends well inside the 60 seconds it allows itself."""
    org, namespace = unique_org("copy-count-load"), f"team-{uuid.uuid4().hex[:6]}"
    scope = {"org": org, "ns": namespace}
    ch_client.command(_SEED_LIVE, parameters=scope)
    ch_client.command(_SEED_TOMBSTONES, parameters=scope)
    started = time.monotonic()
    answer = _answer(ch_client, org)
    elapsed = time.monotonic() - started
    assert answer == ({namespace: (80_000, 20_000, 10_000)}, (80_000, 20_000, 10_000))
    assert elapsed < 60, f"the statement took {elapsed:.1f} s"
