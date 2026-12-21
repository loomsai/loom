"""An org near its limit: a standing's share and state, the counted usages of many orgs in
one read, the count of orgs near a limit the recount publishes as `loom.quota.orgs_near`
at most every five minutes, and the gauge that reports it for an hour."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import org_quota, pg
from server.identity.workers import org_usage_recount
from server.observability import metrics_gauges
from server.settings import settings
from tests.unit.test_org_usage_counts import _Recount

DOCS, MEMS, REPOS = org_quota.DOCUMENTS, org_quota.MEMORIES, org_quota.CODE_REPOS


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "org_default_max_memories", 0)
    monkeypatch.setattr(settings, "org_default_max_documents", 0)
    monkeypatch.setattr(settings, "code_self_service_max_repos", 20)
    yield
    org_quota.reset()


class _Pg:
    """`pg.fetch`: the rows each statement answers, and what it was sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        monkeypatch.setattr(pg, "fetch", self.fetch)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        return self.rows


def _standing(usage: int | None, limit: int, *, enforced: bool = True) -> org_quota.Standing:
    return org_quota.Standing("acme", DOCS, None, limit, usage, enforced)


@pytest.mark.parametrize(
    ("usage", "ratio", "near", "at_limit", "percent"),
    [
        (790, 0.79, False, False, 79),
        (800, 0.8, True, False, 80),
        (1000, 1.0, True, True, 100),
        (1050, 1.05, True, True, 105),
    ],
)
def test_a_standing_is_near_from_80_percent_and_at_its_limit_from_100(
    usage: int, ratio: float, near: bool, at_limit: bool, percent: int
) -> None:
    s = _standing(usage, 1000)
    assert (s.ratio, s.near, s.at_limit, s.percent) == (ratio, near, at_limit, percent)


def test_no_limit_or_no_usage_has_no_share_and_is_never_near() -> None:
    for s in (_standing(900, 0), _standing(None, 1000)):
        assert (s.ratio, s.percent, s.near, s.at_limit) == (None, None, False, False)
    # The percent is whole and rounded down, never from a float product.
    assert _standing(29, 100).percent == 29 and _standing(2, 3).percent == 66


def test_an_own_limit_replaces_the_default_and_the_default_is_limit_with_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "org_default_max_documents", 50)
    assert org_quota.default_limit(DOCS) == org_quota.limit("acme", DOCS) == 50
    assert org_quota.default_limit(REPOS) == org_quota.limit("acme", REPOS) == 20
    org_quota.set_limit("acme", DOCS, 5)
    (s,) = [s for s in org_quota.standings(["acme"], {("acme", DOCS): 4}, {}) if s.unit == DOCS]
    assert (s.own, s.default, s.limit, s.usage, s.near) == (5, 50, 5, 4, True)
    # The stored limits, when given, stand in for this process's.
    got = org_quota.standings(["acme"], {("acme", DOCS): 4}, {}, {("acme", REPOS): 2})
    assert [(s.unit, s.own, s.limit) for s in got] == [
        (MEMS, None, 0),
        (DOCS, None, 50),
        (REPOS, 2, 2),
    ]


def test_standings_list_every_unit_and_a_counted_unit_holds_only_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "org_default_max_documents", 10)
    usages = {("a", DOCS): 9, ("a", MEMS): None}
    got = org_quota.standings(["a", "b"], usages, {"a": 19})
    assert [(s.org, s.unit, s.usage, s.enforced) for s in got] == [
        ("a", MEMS, None, True),
        ("a", DOCS, 9, True),
        ("a", REPOS, 19, True),
        ("b", MEMS, None, True),
        ("b", DOCS, None, True),
        ("b", REPOS, None, True),
    ]
    assert [s.unit for s in got if s.near] == [DOCS, REPOS]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    got = org_quota.standings(["a"], usages, {"a": 19})
    assert [(s.unit, s.enforced) for s in got] == [(MEMS, False), (DOCS, False), (REPOS, True)]
    # A limit no commit checks is never near, whatever the org holds.
    assert [s.unit for s in got if s.near] == [REPOS]


@pytest.mark.asyncio
async def test_counted_usages_reads_many_orgs_at_once_and_none_without_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _Pg(
        monkeypatch,
        [
            {"org": "a", "unit": DOCS, "n": 7, "counted": True},
            {"org": "a", "unit": MEMS, "n": 3, "counted": False},
        ],
    )
    assert await org_quota.counted_usages(["a", "b"]) == {("a", DOCS): 7, ("a", MEMS): None}
    ((sql, args),) = db.sent
    assert "org = ANY($1::text[])" in sql and args == (["a", "b"],)
    assert await org_quota.counted_usages([]) == {}
    # One org's count in one unit is the same read.
    assert await org_quota.counted_usage("a", DOCS) == 7
    assert await org_quota.counted_usage("a", MEMS) is None
    assert db.sent[-1] == (sql, (["a"],))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await org_quota.counted_usages(["a"]) == {}
    assert len(db.sent) == 3


@pytest.mark.asyncio
async def test_near_counts_count_the_counted_orgs_at_80_percent_of_their_own_or_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "org_default_max_documents", 100)
    org_quota.set_limit("own", DOCS, 10)
    org_quota.set_limit("big", MEMS, 1000)
    db = _Pg(
        monkeypatch,
        [
            {"org": "default", "unit": DOCS, "n": 80},
            {"org": "under", "unit": DOCS, "n": 79},
            {"org": "own", "unit": DOCS, "n": 8},
            {"org": "big", "unit": MEMS, "n": 801},
            # The default memories limit is 0, which holds no org.
            {"org": "unlimited", "unit": MEMS, "n": 10**9},
        ],
    )
    assert await org_quota.near_counts() == {MEMS: 1, DOCS: 2}
    ((sql, (units, *floors)),) = db.sent
    # Uncounted orgs are left out in the statement, and so are those under the near share
    # of their unit's lowest limit.
    assert "HAVING max(counted_at) IS NOT NULL" in sql
    assert "sum(n) >= CASE unit WHEN 'memories' THEN $2::bigint ELSE $3::bigint END" in sql
    assert units == [MEMS, DOCS] and floors == [800, 8]


@pytest.mark.asyncio
async def test_near_counts_leave_out_a_unit_with_no_limit_and_keep_a_limit_of_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no memories limit no memories row is read; a documents limit of 1 rounds its
    floor to 0 and still counts the org that holds one document."""
    org_quota.set_limit("tiny", DOCS, 1)
    db = _Pg(monkeypatch, [{"org": "tiny", "unit": DOCS, "n": 1}])
    assert await org_quota.near_counts() == {MEMS: 0, DOCS: 1}
    ((_, (units, *floors)),) = db.sent
    assert units == [DOCS] and floors == [0, 0]


@pytest.mark.asyncio
async def test_near_counts_read_nothing_while_no_counted_limit_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _Pg(monkeypatch, [])
    org_quota.set_limit("a", REPOS, 3)
    assert await org_quota.near_counts() == {MEMS: 0, DOCS: 0}
    assert db.sent == []


@pytest.mark.asyncio
async def test_the_recount_publishes_the_near_counts_at_most_every_five_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = _Recount(monkeypatch, {"o": 0})
    published: list[dict[str, int]] = []
    counts = [{MEMS: 0, DOCS: 2}, RuntimeError("down"), {MEMS: 1, DOCS: 0}]

    async def near() -> dict[str, int]:
        answer = counts.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(org_quota, "near_counts", near)
    monkeypatch.setattr(metrics_gauges, "set_quota_near", published.append)
    assert await org_usage_recount.run_pass() == 1
    assert await org_usage_recount.run_pass() == 1
    assert published == [{MEMS: 0, DOCS: 2}]
    # A failed count fails no pass, and is tried again an interval later.
    stores.now += org_usage_recount.NEAR_EVERY_S
    assert await org_usage_recount.run_pass() == 1
    assert published == [{MEMS: 0, DOCS: 2}]
    stores.now += org_usage_recount.NEAR_EVERY_S
    await org_usage_recount.run_pass()
    assert published == [{MEMS: 0, DOCS: 2}, {MEMS: 1, DOCS: 0}]


def test_the_gauge_reports_each_unit_by_count_for_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1_000_000.0]
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: now[0])
    monkeypatch.setattr(metrics_gauges, "_quota_near", [])
    metrics_gauges.set_quota_near({MEMS: 0, DOCS: 3})
    seen = metrics_gauges._quota_near_orgs(None)
    assert [(o.value, dict(o.attributes)) for o in seen] == [
        (0, {"unit": MEMS}),
        (3, {"unit": DOCS}),
    ]
    now[0] += 3601
    assert metrics_gauges._quota_near_orgs(None) == []
