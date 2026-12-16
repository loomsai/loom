"""`namespace.summary` and the Flow summary answer how many memories a namespace served
to agents in seven days, against a live server: pins a member's context packs print from
a namespace the member took up are counted under that namespace, where no search is."""

from __future__ import annotations

import statistics
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration._taken_up import Shared, shared_namespace

_PINS = {
    "rules/lint": "Run make lint and the focused tests before a change is sent for review.",
    "rules/deploys": "Production deploys go out on Tuesday after the release review ends.",
}


@pytest.fixture
def shared(control_plane_url: str, mint_test_token: Any) -> Shared:
    """A team namespace with two pinned memories, taken up by a member whose home is
    another namespace."""
    s = shared_namespace(control_plane_url, mint_test_token)
    for key, value in _PINS.items():
        s.ok(
            s.owner,
            "memory.pin",
            {"namespace": s.team, "agent": "setup", "memory_key": key, "value": value},
        )
    s.take_up()
    return s


def _pack(s: Shared, session: str, **more: Any) -> bool:
    """One pack of the member's home namespace; whether it printed both of the team's
    pins."""
    body = {"namespace": s.home, "agent": "claude-code", "session_id": session, "mode": "startup"}
    out = s.ok(s.member, "context.pack", {**body, **more})
    section = out["sections"].get("other_namespaces", "")
    return all(f"[memory:{s.team}/{key} " in section for key in _PINS)


def _summary(s: Shared) -> dict[str, Any]:
    return s.ok(s.owner, "namespace.summary", {"namespace": s.team})


def _served_packs(s: Shared, sessions: list[str]) -> int:
    """Sends a pack from each of `sessions` once the first one prints the team's pins;
    how many packs printed them."""
    first, *rest = sessions
    wait_until(lambda: _pack(s, first), max_wait=30.0, description="the team's pins in the pack")
    return 1 + sum(_pack(s, session) for session in rest)


def _settled(s: Shared, at_least: int) -> dict[str, Any]:
    """The owner's summary once the served rows, written after each answer, reach
    `at_least`."""

    def reached() -> dict[str, Any] | None:
        out = _summary(s)
        return out if (out["served_7d"] or 0) >= at_least else None

    return wait_until(reached, max_wait=30.0, description=f"{at_least} served memories")


def test_three_sessions_served_the_pins_raise_served_7d_and_recent_recalls_stays_zero(
    shared: Shared,
) -> None:
    """Fails when the owner's summary does not count two served memories for each pack
    that printed the team's two pins, or counts those packs as recalls of the team
    namespace. It is also the proof that a pin served from a taken-up namespace is
    recorded under that namespace."""
    before = _summary(shared)
    assert before["served_7d"] == 0 and before["recent_recalls"] == 0
    # A pack sent while waiting for the take-up to be adopted prints no pin and records
    # none, so the count is of the packs that printed them.
    printed = _served_packs(shared, ["s1", "s2", "s3"])
    assert printed == 3
    after = _settled(shared, 2 * printed)
    assert after["served_7d"] == 2 * printed
    assert after["recent_recalls"] == 0
    # The member's own namespace served nothing of its own.
    home = shared.ok(shared.member, "namespace.summary", {"namespace": shared.home})
    assert home["served_7d"] == 0


def test_a_dashboard_read_is_not_counted(shared: Shared) -> None:
    """Fails when a pack the dashboard sends adds to the figure: a person looking at a
    namespace is not an agent it served."""
    wait_until(
        lambda: _pack(shared, "ui", consumer="loom-ui"),
        max_wait=30.0,
        description="the team's pins in the dashboard's pack",
    )
    assert _pack(shared, "ui", consumer="loom-ui")
    # The agent's pack is sent after the dashboard's, so its rows landing show that the
    # dashboard's, sent first, were not written.
    assert _pack(shared, "s1")
    assert _settled(shared, 2)["served_7d"] == 2


def test_rows_older_than_seven_days_are_not_counted(shared: Shared, ch_client: Any) -> None:
    """Fails when a served row dated seven days ago is counted, or one dated six days
    ago is not."""
    [[memory_id]] = ch_client.query(
        "SELECT toString(memory_id) FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = 'rules/lint'",
        parameters={"org": shared.org, "ns": shared.team},
    ).result_rows
    today = datetime.now(UTC).date()
    for days_ago, served in ((7, 100), (6, 3)):
        day = today - timedelta(days=days_ago)
        ch_client.insert(
            "loom.memory_served_daily",
            [[shared.org, shared.team, uuid.UUID(memory_id), "claude-code", day, served]],
            column_names=["org", "namespace", "memory_id", "agent", "day", "served"],
        )
    assert _summary(shared)["served_7d"] == 3


def test_the_flow_summary_answers_the_same_figure(shared: Shared) -> None:
    """Fails when the member's Flow summary row of the team namespace holds another
    number than `namespace.summary` answers for it."""
    assert _served_packs(shared, ["s1"]) == 1
    figure = _settled(shared, 2)["served_7d"]
    r = httpx.get(
        f"{shared.base}/v1/me/sharing-summary",
        headers={"Authorization": f"Bearer {shared.member}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text
    rows = {n["namespace"]: n for n in r.json()["namespaces"]}
    assert rows[shared.team]["served_7d"] == figure == 2


# --- stress ---------------------------------------------------------------------------

_DAYS = 40


def _seed(ch: Any, org: str, namespaces: int, rows_each: int, today: date) -> None:
    """`rows_each` served rows over the `_DAYS` days that end on `today` for each of
    `namespaces` namespaces of `org`, one memory a row."""
    ch.command(
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served)"
        " SELECT {org:String}, concat('ns-', toString(number % {n:UInt32})),"
        " toUUID(concat('00000000-0000-0000-0000-', leftPad(toString(number), 12, '0'))),"
        " concat('agent-', toString(number % 7)),"
        f" {{today:Date}} - intDiv(number, {{n:UInt32}}) % {_DAYS}, 1"
        " FROM numbers({total:UInt64})",
        parameters={"org": org, "n": namespaces, "total": namespaces * rows_each, "today": today},
    )


def _measured(ch: Any, tag: str) -> list[tuple[int, int]]:
    """`(query_duration_ms, read_rows)` of each finished statement tagged `tag`."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    rows = ch.query(
        "SELECT query_duration_ms, read_rows FROM system.query_log"
        " WHERE log_comment = {tag:String} AND type = 'QueryFinish'"
        " AND query LIKE '%loom.memory_served_daily%' AND event_date >= yesterday()",
        parameters={"tag": tag},
    ).result_rows
    return [(int(ms), int(read)) for ms, read in rows]


@pytest.mark.slow
async def test_a_namespace_with_a_million_served_rows_sums_inside_the_bound(ch_client: Any) -> None:
    """Fails when the sum over a namespace of 1,000,000 served rows takes more than
    150 ms at the 95th percentile of twenty runs, or reads the rows of a neighbour of
    the same size in the same organization."""
    from server.core.ch import get_client, query_tag
    from server.memory.store import served

    org, rows_each = unique_org("served-sum"), 1_000_000
    today = datetime.now(UTC).date()
    since = today - timedelta(days=7)
    _seed(ch_client, org, 2, rows_each, today)
    # The namespace's rows in the monthly parts the window reaches: the day is not in
    # the sort key's prefix, so the read takes every one of them and no other row.
    [[own]] = ch_client.query(
        "SELECT count() FROM loom.memory_served_daily WHERE org = {org:String}"
        " AND namespace = 'ns-0' AND toYYYYMM(day) >= toYYYYMM({since:Date} + 1)",
        parameters={"org": org, "since": since},
    ).result_rows
    tag = f"test.served-sum-{uuid.uuid4().hex[:12]}"
    client = get_client()
    await client.connect()
    try:
        with query_tag(tag):
            sums = [await served.served_sum(org, "ns-0", since, ch=client) for _ in range(20)]
    finally:
        await client.disconnect()
    # Seven of the forty days hold the window's rows.
    assert set(sums) == {rows_each * 7 // _DAYS}
    runs = _measured(ch_client, tag)
    assert len(runs) == 20
    p95 = statistics.quantiles([ms for ms, _ in runs], n=20)[18]
    read = max(read for _, read in runs)
    print(f"served_sum over {rows_each} rows: p95={p95:.0f} ms, read_rows={read}")
    assert p95 <= 150, runs
    # The namespace's own rows and the granules at its two ends: not the neighbour's.
    assert read <= int(own) + 2 * 8192, (read, own)


@pytest.mark.slow
async def test_fifty_namespaces_sum_inside_the_bound(ch_client: Any) -> None:
    """Fails when the grouped sum over fifty namespaces of 20,000 served rows each takes
    more than 500 ms at the 95th percentile of twenty runs, or answers another sum than
    the rows of the window."""
    from server.core.ch import get_client, query_tag
    from server.memory.store import served

    org, namespaces, rows_each = unique_org("served-sums"), 50, 20_000
    today = datetime.now(UTC).date()
    since = today - timedelta(days=7)
    _seed(ch_client, org, namespaces, rows_each, today)
    names = [f"ns-{n}" for n in range(namespaces)]
    tag = f"test.served-sums-{uuid.uuid4().hex[:12]}"
    client = get_client()
    await client.connect()
    try:
        with query_tag(tag):
            answers = [await served.served_sums(org, names, since, ch=client) for _ in range(20)]
    finally:
        await client.disconnect()
    assert answers[0] == dict.fromkeys(names, rows_each * 7 // _DAYS)
    runs = _measured(ch_client, tag)
    assert len(runs) == 20
    p95 = statistics.quantiles([ms for ms, _ in runs], n=20)[18]
    print(f"served_sums over {namespaces} namespaces of {rows_each} rows: p95={p95:.0f} ms")
    assert p95 <= 500, runs
