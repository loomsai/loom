from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from server.memory.app.health import footprint, summarise

_NOW = datetime.now(UTC).replace(tzinfo=None)


def _r(key, t="semantic", rc=0, uc=0, age=0, last=None, hc=0):
    return {
        "memory_key": key,
        "memory_type": t,
        "recall_count": rc,
        "used_count": uc,
        "harm_count": hc,
        "created_at": _NOW - timedelta(days=age),
        "last_recalled_at": last,
    }


def test_summarise_counts_silent_by_type_and_ranks_top() -> None:
    rows = [
        _r("a", rc=5, uc=2, age=40, last=_NOW),
        _r("b", rc=1, age=2),
        _r("c", age=45),
        _r("d", age=3),
        _r("e", t="preference", age=90),
    ]
    out = summarise(rows, silent_after_days=30, top_k=1)
    assert (out["live"], out["recalled_ever"], out["used_ever"]) == (5, 2, 1)
    assert out["silent"] == 3 and out["silent_older"] == 2 and out["silent_share"] == 0.6
    assert out["by_type"][0] == {"memory_type": "semantic", "live": 4, "recalled": 2}
    assert out["by_type"][1] == {"memory_type": "preference", "live": 1, "recalled": 0}
    assert [t["memory_key"] for t in out["top_recalled"]] == ["a"]
    assert out["top_recalled"][0]["used_count"] == 2


def test_summarise_counts_harmed_rows_and_carries_harm_on_top_rows() -> None:
    """A row relied on in a failed run shows up as harmed —
    visible while the harm weight is still 0."""
    rows = [_r("a", rc=5, uc=2, hc=1, last=_NOW), _r("b", rc=1), _r("c", hc=2)]
    out = summarise(rows, silent_after_days=30, top_k=2)
    assert out["harmed_ever"] == 2
    assert out["top_recalled"][0]["harm_count"] == 1
    assert out["top_recalled"][1]["harm_count"] == 0


def test_summarise_empty_namespace() -> None:
    out = summarise([], silent_after_days=30, top_k=5)
    assert out["live"] == 0 and out["silent_share"] == 0.0 and out["top_recalled"] == []


def test_memory_health_is_registered_read_only() -> None:
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.mcp_descriptions import TOOL_DESCRIPTIONS

    op = OPERATIONS_BY_NAME["memory.health"]
    assert op.required_role == Role.VIEWER and op.idempotent
    assert "memory.health" in TOOL_DESCRIPTIONS


def test_staleness_distribution_buckets_ages_and_counts_validity_expiry_pinned() -> None:
    """A staleness distribution, not just a silent count: how many active
    rows carry a validity end becomes visible here."""
    from server.memory.app.health import staleness

    rows = [
        {**_r("a", age=1), "valid_to": _NOW + timedelta(days=3)},
        {**_r("b", age=10), "invalid_at": _NOW - timedelta(days=1), "pinned": 1},
        {**_r("c", age=45), "expires_at": _NOW + timedelta(days=2)},
        {
            **_r("d", age=200),
            "expires_at": _NOW + timedelta(days=60),
            "last_reinforced_at": _NOW - timedelta(days=100),
        },
        {**_r("e", age=7)},
    ]
    out = staleness(rows)
    assert out["by_age"] == {"lt7d": 1, "d7_30": 2, "d30_90": 1, "gt90d": 1}
    assert out["with_validity_end"] == 2 and out["with_validity_end_share"] == 0.4
    assert out["with_expiry"] == 2 and out["expiring_7d"] == 1
    assert out["pinned"] == 1
    assert out["days_since_reinforced_p50"] == 100  # the only row with a reinforcement stamp


def test_staleness_of_empty_namespace_is_all_zero() -> None:
    from server.memory.app.health import staleness

    out = staleness([])
    assert out["by_age"] == {"lt7d": 0, "d7_30": 0, "d30_90": 0, "gt90d": 0}
    assert out["with_validity_end_share"] == 0.0 and out["days_since_reinforced_p50"] == 0


def test_summarise_carries_the_staleness_section() -> None:
    out = summarise([_r("a", age=40)], silent_after_days=30, top_k=1)
    assert out["staleness"]["by_age"]["d30_90"] == 1
    from server.memory.api.models_admin import MemoryHealthOutput

    MemoryHealthOutput(**out)  # the wire model accepts the section


def test_footprint_sums_value_chars_and_estimates_tokens() -> None:
    """The report carries tokens stored as chars/4 over the live rows, so a bench
    reads it from one health call instead of paging memory.list per identity."""
    rows = [dict(_r("a"), value_chars=400), dict(_r("b"), value_chars=41), _r("c")]
    fp = footprint(rows)
    assert fp == {"value_chars": 441, "value_tokens_est": 110, "tokens_per_row_est": 36.8}
    assert footprint([]) == {"value_chars": 0, "value_tokens_est": 0, "tokens_per_row_est": 0.0}
    assert summarise(rows, silent_after_days=30, top_k=1)["footprint"] == fp


def test_a_key_served_to_an_agent_is_not_silent_on_any_of_its_copies() -> None:
    """A context pack or ask writes `served`, not a recall credit, and an agent read puts its
    event on the newest copy of the key: every live copy of that key in the namespace counts as read."""
    rows = [
        # the query sums the served rows per key over its live copies, onto every copy
        {**_r("k", age=40), "served_count": 3},  # the newest copy, served by a context pack
        {**_r("k", age=40), "served_count": 3},  # another session's copy of the same key
        _r("credited", rc=1, age=40),
        _r("never", age=40),
    ]
    out = summarise(rows, silent_after_days=30, top_k=5)
    assert out["recalled_ever"] == 3
    assert (out["silent"], out["silent_older"]) == (1, 1)
    assert out["by_type"][0] == {"memory_type": "semantic", "live": 4, "recalled": 3}
    # the ranking list stays the credited rows
    assert [t["memory_key"] for t in out["top_recalled"]] == ["credited"]


def test_a_recall_credit_counts_for_its_own_row_only() -> None:
    """Credits are read per row, as ever: a second copy of a credited key with no credit
    and no served row stays silent."""
    rows = [_r("k", rc=5, age=40), _r("k", age=40)]
    out = summarise(rows, silent_after_days=30, top_k=5)
    assert (out["recalled_ever"], out["silent"]) == (1, 1)


# --- the out-of-date memories (`staleness.event_*`) ---------------------------------------

WIDGETS = "https://github.com/acme/widgets.git"


# What ClickHouse answers the store-write totals over no run: one row, a zero count and
# null sums.
NO_TOTALS = {
    "sessions": 0,
    "loom": None,
    "native": None,
    "harness": None,
    "loom_paired": None,
    "native_paired": None,
}


class _NoRows:
    """A ClickHouse client whose every read answers no rows, but the store-write totals
    `totals` (NO_TOTALS by default, none when they raise `fails`); the statements it was
    asked and their parameters."""

    def __init__(self, totals: dict | None = None, fails: Exception | None = None) -> None:
        self.sqls: list[str] = []
        self.params: list[object] = []
        self.totals = totals or NO_TOTALS
        self.fails = fails

    async def query_all(self, sql: str, params: object = None) -> list[dict]:
        self.sqls.append(sql)
        self.params.append(params)
        return []

    async def query_one(self, sql: str, params: object = None) -> dict:
        self.sqls.append(sql)
        self.params.append(params)
        if self.fails is not None:
            raise self.fails
        return self.totals


async def _no_identity(org: str, namespace: str) -> None:
    return None


async def _health(
    monkeypatch,
    *,
    events_only: bool = True,
    repo: str = "",
    totals: dict | None = None,
    fails: Exception | None = None,
):
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.app import health
    from server.memory.domain import request_repo

    ch = _NoRows(totals, fails)
    monkeypatch.setattr(health, "get_client", lambda: ch)
    monkeypatch.setattr(health, "_identity", _no_identity)
    monkeypatch.setattr("server.memory.store.store_writes._default_client", lambda: ch)
    token = request_repo.set_request_repo(repo)
    try:
        out = await health.handle_memory_health(
            MemoryHealthInput(org="o", namespace="personal", events_only=events_only)
        )
    finally:
        request_repo._REQUEST_REPO.reset(token)
    return out, ch


@pytest.fixture
def _widgets(monkeypatch):
    """The widgets repository is configured and named by the namespace's refs; three of
    its memories are out of date, and more were not read."""
    from server.auth import authz
    from server.code.domain.index.repos import set_registry_repos
    from server.memory.app import event_ref_reads
    from server.memory.store import event_refs
    from server.settings import settings
    from tests.unit.event_ref_fakes import marked, repo_entry

    async def marked_memories(org, ns, **kw):
        return [marked(n) for n in (1, 2, 3)], True

    async def code_namespaces_of(org, ns, *, limit):
        return ["code-widgets"]

    async def row_reach(org, namespace, role=None):
        return True

    for name in ("code_pr_history_enabled", "code_gh_items_enabled", "memory_code_links_enabled"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(event_ref_reads, "marked_memories", marked_memories)
    monkeypatch.setattr(event_refs, "code_namespaces_of", code_namespaces_of)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    set_registry_repos([repo_entry(WIDGETS, "code-widgets", "acme/widgets")], frozenset())
    yield
    set_registry_repos([], frozenset())


@pytest.mark.asyncio
@pytest.mark.usefixtures("_widgets")
async def test_event_fields_ride_the_staleness_section(monkeypatch) -> None:
    from server.code.domain.index.remote import repo_tag

    out, ch = await _health(monkeypatch, events_only=False)
    s = out.staleness
    assert (s.event_flagged, s.event_flagged_lower_bound) == (3, True)
    assert [r.memory_key for r in s.event_flagged_rows] == [
        f"project/status/{n}" for n in (1, 2, 3)
    ]
    assert s.event_flagged_rows[0].phrase and s.event_flagged_rows[0].by == "human:ana"
    assert [(c.repo, c.repo_tag, c.state) for c in s.event_coverage] == [
        ("github.com/acme/widgets", repo_tag(WIDGETS), "on")
    ]
    assert len(ch.sqls) == 2  # the live-row scan and the store-write totals ran beside them


@pytest.mark.asyncio
@pytest.mark.usefixtures("_widgets")
async def test_events_only_skips_the_live_row_scan(monkeypatch) -> None:
    out, ch = await _health(monkeypatch)
    assert ch.sqls == [] and out.live == 0 and out.staleness.event_flagged == 3


@pytest.mark.asyncio
async def test_an_unread_registry_leaves_the_event_fields_empty_and_says_so(monkeypatch) -> None:
    from server.code.domain.index import repos
    from server.observability import degradations
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    degradations.begin()
    out, _ = await _health(monkeypatch)
    s = out.staleness
    assert (s.event_flagged, s.event_flagged_rows, s.event_coverage) == (0, [], [])
    assert any(n.startswith("memory.health: events_unread") for n in degradations.current())


@pytest.mark.asyncio
async def test_event_coverage_without_any_repository(monkeypatch) -> None:
    """No repository is configured: nothing is read, and the coverage says so once, as
    the entry of the X-Loom-Repo repository when the request names one."""
    from server.code.app.event_coverage import event_coverage
    from server.code.domain.event_coverage import NO_REPOSITORY
    from server.code.domain.index.remote import repo_tag

    out, _ = await _health(monkeypatch)
    assert out.staleness.event_coverage == [NO_REPOSITORY]
    assert out.staleness.event_flagged == 0

    tag = repo_tag(WIDGETS)
    out, _ = await _health(monkeypatch, repo=tag)
    assert out.staleness.event_coverage == [await event_coverage("o", tag, cfg=None)]
    assert out.staleness.event_coverage[0].cause == "repo_not_indexed"


@pytest.fixture
def review_counts() -> Iterator[None]:
    """The Review queue's cached counts, empty before the test and after it, pass or fail."""
    from server.memory.app import conflicts_ops

    conflicts_ops.reset_conflicts_count_cache()
    yield
    conflicts_ops.reset_conflicts_count_cache()


@pytest.mark.asyncio
async def test_health_reports_conflicted_from_the_review_count(monkeypatch, review_counts) -> None:
    """The count the Review queue badge reads, from its cache: a second call reads none."""
    from server.memory.store import conflicts as conflicts_repo

    reads: list[tuple[str, str]] = []

    async def count_review(org: str, namespace: str, **_: object) -> tuple[int, int, int]:
        reads.append((org, namespace))
        return 4, 2, 3

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)
    out, _ = await _health(monkeypatch)
    assert out.conflicted == 4
    assert (await _health(monkeypatch))[0].conflicted == 4 and reads == [("o", "personal")]


@pytest.mark.asyncio
async def test_health_answers_without_conflicted_when_the_count_fails(
    monkeypatch, review_counts
) -> None:
    from server.memory.store import conflicts as conflicts_repo
    from server.observability import degradations

    async def count_review(*_: object, **__: object) -> tuple[int, int, int]:
        raise ConnectionError("ClickHouse is down")

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)
    degradations.begin()
    out, _ = await _health(monkeypatch)
    assert out.conflicted is None
    assert any(n.startswith("memory.health: conflicted_unread") for n in degradations.current())


# --- where the coding agents saved (`store_writes`) -----------------------------------------


@pytest.mark.asyncio
async def test_store_writes_totals_and_native_share(monkeypatch) -> None:
    """The totals of the window's sessions, and the native share over the sessions that
    measured both counts: 2 of 2 + 6 agent saves went to native memory."""
    from server.memory.api.models_admin import MemoryHealthStoreWrites
    from server.memory.app import health
    from server.memory.store.store_writes import STORE_WRITE_TOTALS_SQL

    monkeypatch.setattr(health, "naive_utc_now", lambda: datetime(2026, 9, 11, 15, 30))
    totals = {"sessions": 4, "loom": 9, "native": 3, "harness": None}
    out, ch = await _health(
        monkeypatch, events_only=False, totals={**totals, "loom_paired": 6, "native_paired": 2}
    )
    assert out.store_writes == MemoryHealthStoreWrites(**totals, native_share=0.25)
    (params,) = [
        p for sql, p in zip(ch.sqls, ch.params, strict=True) if sql == STORE_WRITE_TOTALS_SQL
    ]
    # The report's window: the served rows' cutoff date, from 00:00 UTC.
    assert params == {"org": "o", "ns": "personal", "since": datetime(2026, 8, 12)}


@pytest.mark.asyncio
async def test_store_writes_null_without_sessions(monkeypatch) -> None:
    """No counted session in the window is no data, as is a share with nothing to
    divide; `events_only` reads no totals."""
    out, _ = await _health(monkeypatch, events_only=False, totals=NO_TOTALS)
    assert out.store_writes is None
    measured = {**NO_TOTALS, "sessions": 2, "loom_paired": 0, "native_paired": 0}
    out, _ = await _health(monkeypatch, events_only=False, totals=measured)
    assert out.store_writes is not None
    assert (out.store_writes.sessions, out.store_writes.native_share) == (2, None)
    out, ch = await _health(monkeypatch, totals=measured)
    assert out.store_writes is None and ch.sqls == []


@pytest.mark.asyncio
async def test_store_writes_read_failure_is_null(monkeypatch) -> None:
    """A failed read leaves the rest of the report and says so."""
    from server.observability import degradations

    degradations.begin()
    out, _ = await _health(monkeypatch, events_only=False, fails=RuntimeError("down"))
    assert out.store_writes is None
    assert any(n.startswith("memory.health: store_writes_unread") for n in degradations.current())


@pytest.mark.asyncio
async def test_weekly_rate_series(monkeypatch) -> None:
    """The last `weeks` ISO weeks, oldest first, zero-filled: corrections per 100 user
    turns and per session, None for a week whose captures examined no turn."""
    from datetime import date

    from server.memory.app import user_corrections_ops as ops
    from server.memory.store import user_corrections as store

    asked: list[datetime] = []

    async def weekly_counts(org: str, namespace: str, since: datetime) -> list[dict]:
        asked.append(since)
        return [
            {"week": date(2026, 11, 2), "turns": 30, "sessions": 3, "corrections": 2},
            {"week": date(2026, 11, 16), "turns": 12, "sessions": 1, "corrections": 1},
        ]

    async def counts_now(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(ops, "every_live_replica_at", lambda migration: True)
    monkeypatch.setattr(ops, "naive_utc_now", lambda: datetime(2026, 11, 19, 15))
    monkeypatch.setattr(store, "weekly_counts", weekly_counts)
    monkeypatch.setattr(ops, "counts_now", counts_now)
    rate = await ops.user_corrections_rate("o", "n", 4)
    assert asked == [datetime(2026, 10, 26)]
    assert rate is not None and rate.counting is True
    assert [(w.week, w.start, w.turns, w.corrections) for w in rate.weeks] == [
        ("2026-W44", date(2026, 10, 26), 0, 0),
        ("2026-W45", date(2026, 11, 2), 30, 2),
        ("2026-W46", date(2026, 11, 9), 0, 0),
        ("2026-W47", date(2026, 11, 16), 12, 1),
    ]
    assert [(w.per_100_turns, w.per_session) for w in rate.weeks] == [
        (None, None),
        (6.7, 0.67),
        (None, None),
        (8.3, 1.0),
    ]


@pytest.mark.asyncio
async def test_weekly_rate_no_data(monkeypatch) -> None:
    """No rate before every replica keeps the events, and none on a failed read, which
    the response names; with `events_only` the rate is not read."""
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.app import health
    from server.memory.app import user_corrections_ops as ops
    from server.memory.store import user_corrections as store
    from server.observability import degradations

    reads: list[str] = []

    async def weekly_counts(*a: object, **kw: object) -> list[dict]:
        reads.append("weekly")
        raise ConnectionError("ClickHouse is down")

    monkeypatch.setattr(store, "weekly_counts", weekly_counts)
    monkeypatch.setattr(ops, "every_live_replica_at", lambda migration: False)
    assert await ops.user_corrections_rate("o", "n", 12) is None and reads == []
    monkeypatch.setattr(ops, "every_live_replica_at", lambda migration: True)
    degradations.begin()
    assert await ops.user_corrections_rate("o", "n", 12) is None and reads == ["weekly"]
    assert any(
        n.startswith("memory.health: user_corrections_unread") for n in degradations.current()
    )
    with pytest.raises(ValueError):
        MemoryHealthInput(org="o", namespace="n", correction_weeks=13)

    async def unread(*a: object) -> object:
        raise AssertionError("the rate is read with events_only")

    monkeypatch.setattr(health, "user_corrections_rate", unread)
    out, _ = await _health(monkeypatch)
    assert out.user_corrections is None
