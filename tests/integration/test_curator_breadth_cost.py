"""The pin section of `curator.status` over a large read record.

The section counts the readers of every memory key a namespace's receipts name in the
pin window, in one statement under a row bound and a time bound. Two million receipts
of one namespace are counted inside the bound, beside two million of another namespace
of the org that the statement does not read. Over the bound, or with the statement
refused, the section lists the facts served on enough days, says that the facts read by
many readers are missing, and the scheduled pass still counts it.

The section's function runs in process against the configured ClickHouse, so the bound
and the statement can be patched; rows are seeded with `INSERT ... SELECT FROM numbers()`
and the statement's cost is read from system.query_log. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

_RECEIPTS = 2_000_000
# The keys of the seed that five readers read; every other key has one reader on one day.
_WIDE_KEYS = 1_000
_WIDE_READERS = 5
# The readers and the sessions of the planted fact: one reader named no session.
_READERS, _SESSIONS = 4, 3
_DAILY = ("daily-0", "daily-1", "daily-2")
_BROAD = "broad-fact"


@dataclass(frozen=True)
class _Seeded:
    org: str
    ns: str
    ch: Any


def _receipts(org: str, ns: str) -> str:
    """Two million receipts of recall reads inside the window: the first rows give each
    of the wide keys its readers, and every row after them is the one read of its key."""
    wide = _WIDE_KEYS * _WIDE_READERS
    return f"""
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, operation, actor, session_id)
        SELECT now() - toIntervalSecond(number % 400000), '{org}', '{ns}', 'memory',
               if(number < {wide}, concat('wide-', toString(number % {_WIDE_KEYS})),
                  concat('one-', toString(number))),
               'memory.search',
               if(number < {wide}, concat('reader-', toString(intDiv(number, {_WIDE_KEYS}))),
                  'reader-0'),
               concat('s-', toString(number % 7))
        FROM numbers({_RECEIPTS})
    """


@pytest.fixture(scope="module")
async def seeded() -> AsyncIterator[_Seeded]:
    """One namespace with the receipts, three facts served on three days and one fact
    four readers read, beside as many receipts of another namespace of the org."""
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    org, ns = unique_org("breadth-cost"), "team"
    await ch.execute(_receipts(org, ns))
    await ch.execute(_receipts(org, "other-team"))
    ids = {key: str(uuid.uuid4()) for key in (*_DAILY, _BROAD)}
    for key, memory_id in ids.items():
        await ch.execute(
            f"""
            INSERT INTO loom.memory
                (org, namespace, agent, user_id, session_id, memory_key, memory_type,
                 value, version, memory_id)
            VALUES ('{org}', '{ns}', 'bot', '-', '-', '{key}', 'semantic',
                    'a fact of {key}', 1, '{memory_id}')
            """
        )
    for key in _DAILY:
        await ch.execute(
            f"""
            INSERT INTO loom.memory_served_daily
                (org, namespace, memory_id, agent, day, served, last_at)
            SELECT '{org}', '{ns}', '{ids[key]}', 'bot', today() - number, 1, now()
            FROM numbers(3)
            """
        )
    await ch.execute(
        f"""
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, operation, actor, session_id)
        SELECT now(), '{org}', '{ns}', 'memory', '{_BROAD}', 'context.pack',
               concat('person-', toString(number)),
               if(number < {_SESSIONS}, concat('p-', toString(number)), '-')
        FROM numbers({_READERS})
        """
    )
    yield _Seeded(org, ns, ch)


async def _pin(seeded: _Seeded, tag: str) -> Any:
    """The pin section of the seeded namespace, its statements tagged `tag`."""
    from server.core.ch import set_query_tag
    from server.memory.app import curator_status

    set_query_tag(tag)
    try:
        return await curator_status._pin(seeded.org, seeded.ns, 50)
    finally:
        set_query_tag("")


async def _breadth_cost(ch: Any, tag: str) -> list[dict[str, Any]]:
    """What the breadth statement cost each time it ran under `tag`."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return await ch.query_all(
        """
        SELECT read_rows, query_duration_ms
        FROM system.query_log
        WHERE type = 'QueryFinish'
          AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
          AND query LIKE '%FROM loom.read_receipts%'
        ORDER BY event_time_microseconds
        """,
        params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
    )


def _listed(section: Any) -> list[tuple[int, int | None, int | None]]:
    return [(f.count, f.readers, f.sessions) for f in section.listed]


async def test_two_million_receipts_in_the_window_are_counted_inside_the_bound(
    seeded: _Seeded,
) -> None:
    from server.memory.store import receipt_reads

    tag = f"it.breadth_cost.{secrets.token_hex(4)}"
    section = await _pin(seeded, tag)
    (cost,) = await _breadth_cost(seeded.ch, tag)
    rows, ms = int(cost["read_rows"]), int(cost["query_duration_ms"])
    said = f"the breadth statement read {rows} rows in {ms} ms"
    print(said)
    # The namespace's receipts, and not the other namespace's two million.
    assert rows <= 2_200_000, said
    assert ms <= receipt_reads.BREADTH_MAX_SECONDS * 1000, said
    assert (section.unavailable, section.partial) == ("", ""), said
    # The three facts of the day rule, then the fact read by four readers on one day.
    # No wide key of the seed holds a fact, so none is listed.
    assert _listed(section) == [(3, None, None)] * 3 + [(0, _READERS, _SESSIONS)], said


async def _unread(seeded: _Seeded) -> Any:
    """The section when the breadth read fails: it answers, and says what is missing."""
    section = await _pin(seeded, "")
    assert (section.unavailable, section.partial) == ("", "breadth_unread")
    # The day candidates, each with no reader count, and not the fact read by four.
    assert _listed(section) == [(3, None, None)] * 3
    return section


async def test_a_window_over_the_bound_says_breadth_unread_and_keeps_the_day_candidates(
    seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store import receipt_reads

    monkeypatch.setattr(receipt_reads, "BREADTH_MAX_ROWS", 100_000)
    await _unread(seeded)


async def test_a_failing_receipts_read_still_lists_the_day_candidates(
    seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import curator_status
    from server.memory.store import receipt_reads

    gone = receipt_reads._BROAD_READERS_SQL.replace("loom.read_receipts", "loom.no_such_table")
    monkeypatch.setattr(receipt_reads, "_BROAD_READERS_SQL", gone)
    await _unread(seeded)
    # The scheduled pass counts the section through the same function.
    counted = await curator_status.count_sections(seeded.org, seeded.ns, ("pin",), 20)
    assert counted == {"pin": (3, "")}
